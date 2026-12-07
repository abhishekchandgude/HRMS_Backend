"""Lifecycle: checklist templates, onboarding tasks, resignation workflow, exit interview, settlement."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from apps.accounts.models import Membership
from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.employees.models import Employee
from apps.lifecycle.models import Checklist

from .conftest import add_member, login

pytestmark = pytest.mark.django_db

BASE = "/api/v1/lifecycle"


@pytest.fixture
def org(tenant_a):
    tenant, admin = tenant_a
    add_member(tenant, "hr@acme.test", Role.HR, first="Hana")
    _, mgr = add_member(tenant, "mgr@acme.test", Role.MANAGER, first="Max")
    _, emp = add_member(tenant, "emp@acme.test", Role.EMPLOYEE, first="Eve", manager=mgr)
    _, other = add_member(tenant, "other@acme.test", Role.EMPLOYEE, first="Otto")
    return {"tenant": tenant, "mgr": mgr, "emp": emp, "other": other}


def templates(api):
    r = api.get(f"{BASE}/templates/")
    assert r.status_code == 200, r.content
    return {t["kind"]: t for t in r.data}


def resign(api, days=45, expect=201):
    last = (timezone.localdate() + timedelta(days=days)).isoformat()
    r = api.post(f"{BASE}/resignations/", {"reason": "New role elsewhere", "requested_last_day": last}, format="json")
    assert r.status_code == expect, r.content
    return r.data


# --------------------------------------------------------------------------- onboarding
def test_default_templates_and_staff_only(api, org):
    login(api, "emp@acme.test")
    assert api.get(f"{BASE}/templates/").status_code == 403
    login(api, "hr@acme.test")
    tpls = templates(api)
    assert set(tpls) == {"onboarding", "offboarding"}
    assert len(templates(api)) == 2  # seeded only once


def test_onboarding_checklist_tasks_and_permissions(api, org):
    login(api, "hr@acme.test")
    tpl = templates(api)["onboarding"]
    body = {"employee": str(org["emp"].pk), "template": tpl["id"]}
    r = api.post(f"{BASE}/checklists/", body, format="json")
    assert r.status_code == 201, r.content
    checklist = r.data
    assert api.post(f"{BASE}/checklists/", body, format="json").status_code == 400  # one in progress at a time

    tasks = checklist["tasks"]
    own = next(t for t in tasks if t["assignee_role"] == "employee")
    hr_task = next(t for t in tasks if t["assignee_role"] == "hr")

    login(api, "emp@acme.test")
    mine = api.get(f"{BASE}/tasks/mine/").data
    assert own["id"] in {t["id"] for t in mine} and hr_task["id"] not in {t["id"] for t in mine}
    assert api.post(f"{BASE}/tasks/{own['id']}/complete/", {"note": "uploaded"}, format="json").status_code == 200
    assert api.post(f"{BASE}/tasks/{hr_task['id']}/complete/", {}, format="json").status_code == 403
    assert api.post(f"{BASE}/checklists/", body, format="json").status_code == 403

    # a colleague cannot see the checklist
    login(api, "other@acme.test")
    assert api.get(f"{BASE}/checklists/{checklist['id']}/").status_code == 404

    # HR finishes the rest -> completed; reopening one task puts it back in progress
    login(api, "hr@acme.test")
    for t in tasks:
        if t["id"] != own["id"]:
            assert api.post(f"{BASE}/tasks/{t['id']}/complete/", {}, format="json").status_code == 200
    assert api.get(f"{BASE}/checklists/{checklist['id']}/").data["status"] == "completed"
    api.post(f"{BASE}/tasks/{hr_task['id']}/reopen/", {}, format="json")
    assert api.get(f"{BASE}/checklists/{checklist['id']}/").data["status"] == "in_progress"

    assert api.post(f"{BASE}/checklists/{checklist['id']}/cancel/").status_code == 200
    assert api.post(f"{BASE}/tasks/{hr_task['id']}/complete/", {}, format="json").status_code == 400


def test_new_employee_gets_default_onboarding(api, org):
    login(api, "hr@acme.test")
    templates(api)  # seeds the default templates
    _, newbie = add_member(org["tenant"], "new@acme.test", Role.EMPLOYEE, first="Nia")
    with tenant_context(org["tenant"]):
        assert Checklist.objects.filter(employee=newbie, kind="onboarding", status="in_progress").exists()


# --------------------------------------------------------------------------- resignation -> exit
def test_resignation_full_exit_flow(api, org):
    login(api, "emp@acme.test")
    resign(api, days=-1, expect=400)  # not in the past
    res = resign(api)
    resign(api, expect=400)  # one open at a time
    rid = res["id"]
    assert api.post(f"{BASE}/resignations/{rid}/approve/", {}, format="json").status_code == 403  # not own

    login(api, "other@acme.test")
    assert api.post(f"{BASE}/resignations/{rid}/approve/", {}, format="json").status_code == 404

    login(api, "mgr@acme.test")
    assert [x["id"] for x in api.get(f"{BASE}/resignations/pending/").data] == [rid]
    r = api.post(f"{BASE}/resignations/{rid}/approve/", {"note": "Sad to see you go"}, format="json")
    assert r.status_code == 200 and r.data["status"] == "approved", r.content
    assert api.post(f"{BASE}/resignations/{rid}/accept/", {}, format="json").status_code == 403  # HR only

    login(api, "emp@acme.test")
    assert api.post(f"{BASE}/resignations/{rid}/withdraw/").status_code == 400  # no longer pending
    # exit interview opens only after HR accepts
    interview = {
        "primary_reason": "career_growth",
        "rating_manager": 4,
        "rating_role": 3,
        "rating_culture": 4,
        "rating_pay": 2,
        "would_recommend": True,
    }
    assert api.post(f"{BASE}/resignations/{rid}/exit-interview/", interview, format="json").status_code == 400

    login(api, "hr@acme.test")
    lwd = (timezone.localdate() + timedelta(days=30)).isoformat()
    r = api.post(f"{BASE}/resignations/{rid}/accept/", {"last_working_day": lwd}, format="json")
    assert r.status_code == 200 and r.data["status"] == "accepted", r.content
    with tenant_context(org["tenant"]):
        emp = Employee.objects.get(pk=org["emp"].pk)
        assert emp.status == Employee.Status.NOTICE
        assert Checklist.objects.filter(employee=emp, kind="offboarding", status="in_progress").exists()

    login(api, "emp@acme.test")
    assert api.post(f"{BASE}/resignations/{rid}/exit-interview/", interview, format="json").status_code == 201
    assert api.get(f"{BASE}/resignations/{rid}/exit-interview/").status_code == 403  # HR only

    login(api, "hr@acme.test")
    assert api.get(f"{BASE}/resignations/{rid}/exit-interview/").data["primary_reason"] == "career_growth"
    # open offboarding tasks block the exit unless forced
    assert api.get(f"{BASE}/resignations/{rid}/exit-check/").data["blockers"]
    assert api.post(f"{BASE}/resignations/{rid}/complete/", {}, format="json").status_code == 400
    r = api.post(f"{BASE}/resignations/{rid}/complete/", {"force": True}, format="json")
    assert r.status_code == 200 and r.data["status"] == "completed", r.content
    with tenant_context(org["tenant"]):
        assert Employee.objects.get(pk=org["emp"].pk).status == Employee.Status.EXITED
    assert not Membership.objects.get(user=org["emp"].user, tenant=org["tenant"]).is_active
    r = api.post("/api/v1/auth/login/", {"email": "emp@acme.test", "password": "Passw0rd!xyz"}, format="json")
    assert r.status_code != 200


def test_withdraw_and_reject(api, org):
    login(api, "emp@acme.test")
    rid = resign(api)["id"]
    r = api.post(f"{BASE}/resignations/{rid}/withdraw/")
    assert r.status_code == 200 and r.data["status"] == "withdrawn"

    rid = resign(api)["id"]  # a new one is allowed after withdrawing
    login(api, "mgr@acme.test")
    assert api.post(f"{BASE}/resignations/{rid}/reject/", {"note": ""}, format="json").status_code == 400
    r = api.post(f"{BASE}/resignations/{rid}/reject/", {"note": "Let's talk first"}, format="json")
    assert r.status_code == 200 and r.data["status"] == "rejected"


# --------------------------------------------------------------------------- settlement
def test_settlement_lifecycle(api, org):
    login(api, "emp@acme.test")
    rid = resign(api)["id"]

    login(api, "hr@acme.test")
    body = {"resignation": rid, "per_day_salary": "1000.00", "pending_salary_days": "10", "leave_encashment_days": "5",
            "notice_recovery_days": "2", "other_earnings": "500.00", "other_deductions": "200.00"}
    assert api.post(f"{BASE}/settlements/", body, format="json").status_code == 400  # not accepted yet
    lwd = (timezone.localdate() + timedelta(days=30)).isoformat()
    api.post(f"{BASE}/resignations/{rid}/accept/", {"last_working_day": lwd}, format="json")

    r = api.post(f"{BASE}/settlements/", body, format="json")
    assert r.status_code == 201, r.content
    sid = r.data["id"]
    assert Decimal(r.data["final_amount"]) == Decimal("13300.00")  # 1000*(10+5-2) + 500 - 200
    assert api.post(f"{BASE}/settlements/", body, format="json").status_code == 400  # one per exit

    r = api.patch(f"{BASE}/settlements/{sid}/", {"other_deductions": "300.00"}, format="json")
    assert Decimal(r.data["final_amount"]) == Decimal("13200.00")
    assert api.post(f"{BASE}/settlements/{sid}/mark-paid/").status_code == 400  # approve first
    assert api.post(f"{BASE}/settlements/{sid}/approve/").status_code == 200
    assert api.patch(f"{BASE}/settlements/{sid}/", {"other_deductions": "0"}, format="json").status_code == 400
    r = api.post(f"{BASE}/settlements/{sid}/mark-paid/")
    assert r.status_code == 200 and r.data["status"] == "paid"

    login(api, "emp@acme.test")
    assert api.get(f"{BASE}/settlements/").status_code == 403


def test_lifecycle_is_tenant_isolated(api, org, tenant_b):
    login(api, "emp@acme.test")
    rid = resign(api)["id"]
    login(api, "admin@globex.test")
    assert api.get(f"{BASE}/resignations/{rid}/").status_code == 404
    assert api.get(f"{BASE}/resignations/pending/").data == []
