"""Leave extras: two-level approval, comp-off (claim, credit, expiry) and encashment (incl. payroll payout)."""

from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from apps.attendance.models import AttendanceRecord
from apps.attendance.services import local_today
from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.leave import services
from apps.leave.models import CompOffClaim, LeaveBalance

from .conftest import add_member, login

pytestmark = pytest.mark.django_db

BASE = "/api/v1/leave"
D = Decimal


@pytest.fixture
def org(tenant_a):
    tenant, admin = tenant_a
    add_member(tenant, "hr@acme.test", Role.HR, first="Hana")
    _, mgr = add_member(tenant, "mgr@acme.test", Role.MANAGER, first="Max")
    _, emp = add_member(tenant, "emp@acme.test", Role.EMPLOYEE, first="Eve", manager=mgr)
    _, other = add_member(tenant, "other@acme.test", Role.EMPLOYEE, first="Otto")
    return {"tenant": tenant, "mgr": mgr, "emp": emp, "other": other}


def leave_type(api, expect=201, **kw):
    """Create a leave type as the company admin (setup data is admin-only), then carry on as HR."""
    body = {"name": kw.pop("name", "Earned Leave"), "code": kw.pop("code", "EL"), **kw}
    login(api, "admin@acme.test")
    r = api.post(f"{BASE}/types/", body, format="json")
    login(api, "hr@acme.test")
    assert r.status_code == expect, r.content
    return r.data


def balance(org_, lt_id):
    tenant = org_["tenant"]
    with tenant_context(tenant):
        year = services.leave_year_for(tenant, local_today(tenant))
        return LeaveBalance.objects.get(employee=org_["emp"], leave_type_id=lt_id, year=year)


def next_weekday(n=7):
    d = timezone.localdate() + timedelta(days=n)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def last_saturday():
    d = timezone.localdate() - timedelta(days=1)
    while d.weekday() != 5:
        d -= timedelta(days=1)
    return d


def worked(org_, day, minutes):
    tenant = org_["tenant"]
    with tenant_context(tenant):
        start = timezone.make_aware(datetime.combine(day, time(9, 0)))
        AttendanceRecord.objects.create(
            tenant=tenant, employee=org_["emp"], date=day, check_in=start,
            check_out=start + timedelta(minutes=minutes), worked_minutes=minutes,
            status=AttendanceRecord.Status.PRESENT,
        )


# --------------------------------------------------------------------------- two-level approval
def test_two_level_leave_approval(api, org):
    login(api, "hr@acme.test")
    lt = leave_type(api, approval_levels=2, policy={"accrual": "yearly", "days_per_year": "12"})
    day = next_weekday().isoformat()

    login(api, "emp@acme.test")
    r = api.post(f"{BASE}/requests/", {"leave_type": lt["id"], "start_date": day, "end_date": day}, format="json")
    assert r.status_code == 201, r.content
    rid = r.data["id"]
    assert r.data["approval_levels"] == 2 and r.data["approval_stage"] == 1

    login(api, "mgr@acme.test")
    assert [x["id"] for x in api.get(f"{BASE}/requests/pending/").data] == [rid]
    r = api.post(f"{BASE}/requests/{rid}/approve/", {"note": "fine by me"}, format="json")
    assert r.status_code == 200, r.content
    assert r.data["status"] == "pending" and r.data["approval_stage"] == 2
    assert r.data["manager_approver_name"] and r.data["manager_note"] == "fine by me"
    assert balance(org, lt["id"]).pending == D("1")  # still reserved, not used
    # the manager's part is done: it leaves their queue and they cannot act again
    assert api.get(f"{BASE}/requests/pending/").data == []
    assert api.post(f"{BASE}/requests/{rid}/approve/", {}, format="json").status_code == 403
    assert api.post(f"{BASE}/requests/{rid}/reject/", {}, format="json").status_code == 403

    login(api, "hr@acme.test")
    assert rid in [x["id"] for x in api.get(f"{BASE}/requests/pending/").data]
    r = api.post(f"{BASE}/requests/{rid}/approve/", {}, format="json")
    assert r.data["status"] == "approved"
    bal = balance(org, lt["id"])
    assert bal.pending == 0 and bal.used == D("1")


def test_hr_approval_is_final_and_single_level_unchanged(api, org):
    login(api, "hr@acme.test")
    two = leave_type(api, approval_levels=2)
    one = leave_type(api, name="Casual", code="CL")
    d1, d2 = next_weekday(7), next_weekday(14)

    login(api, "emp@acme.test")
    r1 = api.post(f"{BASE}/requests/", {"leave_type": two["id"], "start_date": d1, "end_date": d1}, format="json").data
    r2 = api.post(f"{BASE}/requests/", {"leave_type": one["id"], "start_date": d2, "end_date": d2}, format="json").data

    login(api, "hr@acme.test")  # HR may approve a two-level request directly
    assert api.post(f"{BASE}/requests/{r1['id']}/approve/", {}, format="json").data["status"] == "approved"
    login(api, "mgr@acme.test")  # a single-level type is final at the manager
    assert api.post(f"{BASE}/requests/{r2['id']}/approve/", {}, format="json").data["status"] == "approved"


# --------------------------------------------------------------------------- comp-off
def test_comp_off_type_rules(api, org):
    login(api, "hr@acme.test")
    co = leave_type(api, name="Comp off", code="CO", is_comp_off=True, policy={"accrual": "yearly", "days_per_year": "12"})
    assert co["policy"]["accrual"] == "none" and D(co["policy"]["days_per_year"]) == 0  # never accrues
    leave_type(api, expect=400, name="Comp 2", code="CO2", is_comp_off=True)  # only one
    leave_type(api, expect=400, name="X", code="X", is_comp_off=True, allow_encashment=True)


def test_comp_off_claim_credit_and_use(api, org):
    sat = last_saturday()
    login(api, "emp@acme.test")
    r = api.post(f"{BASE}/comp-off/", {"work_date": sat.isoformat()}, format="json")
    assert r.status_code == 400  # not set up yet

    login(api, "hr@acme.test")
    co = leave_type(api, name="Comp off", code="CO", is_comp_off=True, comp_off_validity_days=30)

    login(api, "emp@acme.test")
    assert api.post(f"{BASE}/comp-off/", {"work_date": sat.isoformat()}, format="json").status_code == 400  # no check-in
    worked(org, sat, 300)  # 5h: enough for a half day only
    r = api.post(f"{BASE}/comp-off/", {"work_date": sat.isoformat(), "days": "1.0"}, format="json")
    assert r.status_code == 400 and "days" in r.data["errors"]
    weekday = sat - timedelta(days=1)  # a Friday: a regular working day
    worked(org, weekday, 540)
    assert api.post(f"{BASE}/comp-off/", {"work_date": weekday.isoformat()}, format="json").status_code == 400
    r = api.post(f"{BASE}/comp-off/", {"work_date": sat.isoformat(), "days": "0.5", "reason": "Release"}, format="json")
    assert r.status_code == 201, r.content
    cid = r.data["id"]
    assert api.post(f"{BASE}/comp-off/", {"work_date": sat.isoformat(), "days": "0.5"}, format="json").status_code == 400
    assert api.post(f"{BASE}/comp-off/{cid}/approve/", {}, format="json").status_code == 403  # own claim

    login(api, "other@acme.test")
    assert api.get(f"{BASE}/comp-off/{cid}/").status_code == 404

    login(api, "mgr@acme.test")
    assert [c["id"] for c in api.get(f"{BASE}/comp-off/pending/").data] == [cid]
    r = api.post(f"{BASE}/comp-off/{cid}/approve/", {}, format="json")
    assert r.status_code == 200 and r.data["status"] == "approved", r.content
    assert r.data["expires_on"] == (sat + timedelta(days=30)).isoformat()
    assert balance(org, co["id"]).available == D("0.5")

    # the credit can be spent as leave
    login(api, "emp@acme.test")
    day = next_weekday().isoformat()
    r = api.post(
        f"{BASE}/requests/",
        {"leave_type": co["id"], "start_date": day, "end_date": day, "start_half": "first", "end_half": "first"},
        format="json",
    )
    assert r.status_code == 201, r.content


def test_comp_off_expiry_uses_oldest_first(api, org):
    login(api, "hr@acme.test")
    co = leave_type(api, name="Comp off", code="CO", is_comp_off=True, comp_off_validity_days=60)
    sat = last_saturday()
    old_day, new_day = sat - timedelta(days=14), sat
    for d in (old_day, new_day):
        worked(org, d, 540)
    login(api, "emp@acme.test")
    ids = [api.post(f"{BASE}/comp-off/", {"work_date": d.isoformat()}, format="json").data["id"] for d in (old_day, new_day)]
    login(api, "mgr@acme.test")
    for i in ids:
        api.post(f"{BASE}/comp-off/{i}/approve/", {}, format="json")
    assert balance(org, co["id"]).available == D("2")

    tenant = org["tenant"]
    with tenant_context(tenant):
        # one day was taken as leave, then the older credit lapses
        bal = balance(org, co["id"])
        LeaveBalance.objects.filter(pk=bal.pk).update(used=D("1"))
        CompOffClaim.objects.filter(pk=ids[0]).update(expires_on=local_today(tenant) - timedelta(days=1))
        assert services.expire_comp_offs(tenant) == 1
        expired = CompOffClaim.objects.get(pk=ids[0])
        assert expired.status == "expired" and expired.expired_days == 0  # the day used came from it
        assert services.expire_comp_offs(tenant) == 0  # idempotent
    assert balance(org, co["id"]).available == D("1")


# --------------------------------------------------------------------------- encashment
def test_encashment_rules_and_payroll_payout(api, org):
    from .test_payroll import create_structure

    login(api, "hr@acme.test")
    el = leave_type(
        api, allow_encashment=True, encashment_max_days="5", encashment_min_balance="3",
        policy={"accrual": "yearly", "days_per_year": "12", "prorate_on_joining": False},
    )
    cl = leave_type(api, name="Casual", code="CL")
    create_structure(api, org["emp"], 600000)

    login(api, "emp@acme.test")
    assert api.post(f"{BASE}/encashments/", {"leave_type": cl["id"], "days": "1"}, format="json").status_code == 400
    assert api.post(f"{BASE}/encashments/", {"leave_type": el["id"], "days": "6"}, format="json").status_code == 400  # > max
    assert api.post(f"{BASE}/encashments/", {"leave_type": el["id"], "days": "0.3"}, format="json").status_code == 400
    r = api.post(f"{BASE}/encashments/", {"leave_type": el["id"], "days": "4", "reason": "Unused"}, format="json")
    assert r.status_code == 201, r.content
    eid = r.data["id"]
    assert balance(org, el["id"]).available == D("8")  # reserved while pending
    # 5/year cap: only 1 more day allowed
    assert api.post(f"{BASE}/encashments/", {"leave_type": el["id"], "days": "2"}, format="json").status_code == 400
    assert api.post(f"{BASE}/encashments/{eid}/approve/", {}, format="json").status_code == 403

    login(api, "mgr@acme.test")  # money decisions are HR's
    assert api.post(f"{BASE}/encashments/{eid}/approve/", {}, format="json").status_code == 403

    login(api, "hr@acme.test")
    assert [e["id"] for e in api.get(f"{BASE}/encashments/pending/").data] == [eid]
    quote = api.get(f"{BASE}/encashments/{eid}/quote/").data
    assert quote["per_day_rate"] and D(str(quote["amount"])) == D(str(quote["per_day_rate"])) * 4
    r = api.post(f"{BASE}/encashments/{eid}/approve/", {}, format="json")
    assert r.status_code == 200 and r.data["status"] == "approved", r.content
    amount = D(r.data["amount"])
    assert amount == D(str(quote["amount"]))
    bal = balance(org, el["id"])
    assert bal.pending == 0 and bal.encashed == D("4") and bal.available == D("8")

    # the next pay run pays it as a one-off earning, and marks it paid when the run is paid
    today = local_today(org["tenant"])
    run = api.post("/api/v1/payroll/runs/", {"year": today.year, "month": today.month}, format="json").data
    slips = {str(s["employee"]): s for s in api.get(f"/api/v1/payroll/runs/{run["id"]}/payslips/").data}
    slip = api.get(f"/api/v1/payroll/payslips/{slips[str(org['emp'].id)]['id']}/").data
    lines = [x for x in slip["lines"] if x["code"] == "LEAVE_ENC"]
    assert len(lines) == 1 and D(lines[0]["amount"]) == amount
    assert api.get(f"{BASE}/encashments/{eid}/").data["pay_run_label"] == f"{today.year}-{today.month:02d}"
    api.post(f"/api/v1/payroll/runs/{run['id']}/process/")
    api.post(f"/api/v1/payroll/runs/{run['id']}/mark-paid/", {"payment_date": today.isoformat()}, format="json")
    assert api.get(f"{BASE}/encashments/{eid}/").data["status"] == "paid"


def test_encashment_reject_cancel_and_manual_amount(api, org):
    login(api, "hr@acme.test")
    el = leave_type(api, allow_encashment=True, policy={"accrual": "yearly", "days_per_year": "12", "prorate_on_joining": False})

    login(api, "emp@acme.test")
    e1 = api.post(f"{BASE}/encashments/", {"leave_type": el["id"], "days": "2"}, format="json").data
    e2 = api.post(f"{BASE}/encashments/", {"leave_type": el["id"], "days": "1"}, format="json").data
    e3 = api.post(f"{BASE}/encashments/", {"leave_type": el["id"], "days": "1"}, format="json").data
    assert api.post(f"{BASE}/encashments/{e1['id']}/cancel/").data["status"] == "cancelled"

    login(api, "hr@acme.test")
    assert api.post(f"{BASE}/encashments/{e2['id']}/reject/", {"note": ""}, format="json").status_code == 400
    assert api.post(f"{BASE}/encashments/{e2['id']}/reject/", {"note": "Budget"}, format="json").data["status"] == "rejected"
    # no salary structure: HR must type the amount
    assert api.post(f"{BASE}/encashments/{e3['id']}/approve/", {}, format="json").status_code == 400
    r = api.post(f"{BASE}/encashments/{e3['id']}/approve/", {"amount": "1500"}, format="json")
    assert r.status_code == 200 and D(r.data["amount"]) == D("1500")
    bal = balance(org, el["id"])
    assert bal.pending == 0 and bal.encashed == D("1") and bal.available == D("11")

    login(api, "other@acme.test")
    assert api.get(f"{BASE}/encashments/{e3['id']}/").status_code == 404
