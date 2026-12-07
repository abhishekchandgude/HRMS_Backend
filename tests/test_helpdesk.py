"""Helpdesk tickets (numbering, scoping, thread, status) and HR letters."""

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.helpdesk.services import render_letter
from apps.notifications.models import Notification

from .conftest import add_member, login

pytestmark = pytest.mark.django_db

BASE = "/api/v1/helpdesk"


@pytest.fixture(autouse=True)
def _media(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)


@pytest.fixture
def org(tenant_a):
    tenant, admin = tenant_a
    hr_user, _ = add_member(tenant, "hr@acme.test", Role.HR, first="Hana")
    mgr_user, mgr = add_member(tenant, "mgr@acme.test", Role.MANAGER, first="Max")
    emp_user, emp = add_member(tenant, "emp@acme.test", Role.EMPLOYEE, first="Eve", last="Stone", manager=mgr)
    other_user, _ = add_member(tenant, "other@acme.test", Role.EMPLOYEE, first="Otto")
    return {
        "tenant": tenant,
        "admin": admin,
        "hr": hr_user,
        "mgr": mgr_user,
        "emp": emp_user,
        "emp_profile": emp,
    }


def category_id(api, name="Payroll"):
    r = api.get(f"{BASE}/categories/")
    assert r.status_code == 200, r.content
    return next(c["id"] for c in r.data if c["name"] == name)


def raise_ticket(api, subject="Payslip missing", **extra):
    data = {
        "subject": subject,
        "description": "I cannot see my November payslip.",
        "priority": "high",
        **extra,
    }
    r = api.post(f"{BASE}/tickets/", data, format="multipart")
    assert r.status_code == 201, r.content
    return r.data


def test_ticket_numbering_scoping_and_isolation(api, org, tenant_b):
    login(api, "emp@acme.test")
    cat = category_id(api)
    t1 = raise_ticket(api, category=cat)
    t2 = raise_ticket(api, "Wrong tax", category=cat)
    assert (t1["code"], t2["code"]) == ("HR-0001", "HR-0002")
    assert t1["status"] == "open" and t1["priority"] == "high"

    with tenant_context(org["tenant"]):
        assert Notification.objects.filter(user=org["hr"], kind=Notification.Kind.HELPDESK).count() == 2

    # the manager sees only their own tickets, not their team's
    login(api, "mgr@acme.test")
    assert api.get(f"{BASE}/tickets/").data["count"] == 0
    assert api.get(f"{BASE}/tickets/{t1['id']}/").status_code == 404
    own = raise_ticket(api, "VPN access")
    assert own["code"] == "HR-0003"
    login(api, "other@acme.test")
    assert api.get(f"{BASE}/tickets/{t1['id']}/").status_code == 404

    login(api, "hr@acme.test")
    assert api.get(f"{BASE}/tickets/").data["count"] == 3
    assert api.get(f"{BASE}/tickets/", {"mine": 1}).data["count"] == 0

    tb, b_admin = tenant_b
    login(api, b_admin.email)
    assert api.get(f"{BASE}/tickets/").data["count"] == 0
    assert api.get(f"{BASE}/tickets/{t1['id']}/").status_code == 404
    assert api.post(f"{BASE}/tickets/{t1['id']}/comments/", {"body": "hi"}).status_code == 404
    assert raise_ticket(api, "Globex first")["code"] == "HR-0001"


def test_category_default_assignee_and_attachment_validation(api, org):
    login(api, "hr@acme.test")
    cat = category_id(api, "IT access")
    r = api.patch(f"{BASE}/categories/{cat}/", {"default_assignee": str(org["emp"].pk)}, format="json")
    assert r.status_code == 400  # must be HR/admin
    r = api.patch(f"{BASE}/categories/{cat}/", {"default_assignee": str(org["hr"].pk)}, format="json")
    assert r.status_code == 200, r.content

    login(api, "emp@acme.test")
    bad = SimpleUploadedFile("script.exe", b"MZ", content_type="application/octet-stream")
    r = api.post(
        f"{BASE}/tickets/", {"subject": "x", "description": "y", "attachment": bad}, format="multipart"
    )
    assert r.status_code == 400 and isinstance(r.data["errors"]["attachment"], list)  # flat, not nested
    shot = SimpleUploadedFile("screen.png", b"\x89PNG fake", content_type="image/png")
    t = raise_ticket(api, "Laptop locked", category=cat, attachment=shot)
    assert t["assignee"] == str(org["hr"].pk) and t["attachment"]
    assert t["attachment"] == f"/api/v1/helpdesk/tickets/{t['id']}/attachment/" and t["attachment_name"] == "screen.png"


def test_thread_status_reopen_and_rating(api, org):
    login(api, "emp@acme.test")
    t = raise_ticket(api)
    tid = t["id"]
    # employees cannot change status / assign
    assert api.patch(f"{BASE}/tickets/{tid}/", {"status": "resolved"}, format="json").status_code == 403

    login(api, "hr@acme.test")
    assignees = api.get(f"{BASE}/tickets/assignees/").data
    assert str(org["hr"].pk) in {a["id"] for a in assignees}
    r = api.patch(f"{BASE}/tickets/{tid}/", {"assignee": str(org["emp"].pk)}, format="json")
    assert r.status_code == 400
    r = api.patch(
        f"{BASE}/tickets/{tid}/", {"assignee": str(org["admin"].pk), "status": "in_progress"}, format="json"
    )
    assert r.status_code == 200 and r.data["assignee_name"] and r.data["status"] == "in_progress"
    api.post(f"{BASE}/tickets/{tid}/comments/", {"body": "Checking with payroll", "is_internal": True})
    api.post(f"{BASE}/tickets/{tid}/comments/", {"body": "We are looking into it"})
    assert len(api.get(f"{BASE}/tickets/{tid}/comments/").data) == 2
    # rating not allowed before resolution
    login(api, "emp@acme.test")
    assert api.post(f"{BASE}/tickets/{tid}/rate/", {"rating": 5}).status_code == 400
    thread = api.get(f"{BASE}/tickets/{tid}/comments/").data
    assert [c["body"] for c in thread] == ["We are looking into it"]
    # an employee cannot post internal notes
    r = api.post(f"{BASE}/tickets/{tid}/comments/", {"body": "secret?", "is_internal": True})
    assert r.status_code == 201 and r.data["is_internal"] is False

    login(api, "hr@acme.test")
    r = api.patch(f"{BASE}/tickets/{tid}/", {"status": "resolved"}, format="json")
    assert r.data["status"] == "resolved" and r.data["resolved_at"]
    with tenant_context(org["tenant"]):
        assert Notification.objects.filter(user=org["emp"], title__contains="resolved").exists()
        assert Notification.objects.filter(user=org["admin"], title__contains="assigned").exists()

    login(api, "emp@acme.test")
    r = api.post(f"{BASE}/tickets/{tid}/rate/", {"rating": 6})
    assert r.status_code == 400
    r = api.post(f"{BASE}/tickets/{tid}/rate/", {"rating": 4, "comment": "Quick"})
    assert r.status_code == 200 and r.data["rating"] == 4
    # replying to a resolved ticket reopens it
    api.post(f"{BASE}/tickets/{tid}/comments/", {"body": "Still missing October"})
    t = api.get(f"{BASE}/tickets/{tid}/").data
    assert t["status"] == "open" and t["resolved_at"] is None
    r = api.post(f"{BASE}/tickets/{tid}/close/")
    assert r.status_code == 200 and r.data["status"] == "closed"
    assert api.post(f"{BASE}/tickets/{tid}/comments/", {"body": "again"}).status_code == 400


def test_letter_request_issue_and_reject(api, org):
    login(api, "emp@acme.test")
    assert api.get(f"{BASE}/letter-templates/").status_code == 403
    r = api.post(
        f"{BASE}/letter-requests/", {"kind": "employment_verification", "purpose": "Visa"}, format="json"
    )
    assert r.status_code == 201, r.content
    req_id = r.data["id"]
    r = api.post(f"{BASE}/letter-requests/", {"kind": "employment_verification"}, format="json")
    assert r.status_code == 400  # duplicate pending
    r2 = api.post(f"{BASE}/letter-requests/", {"kind": "address_proof", "purpose": "Bank"}, format="json")
    assert api.post(f"{BASE}/letter-requests/{req_id}/issue/", {}, format="json").status_code == 403

    login(api, "other@acme.test")
    assert api.get(f"{BASE}/letter-requests/").data["count"] == 0

    login(api, "hr@acme.test")
    templates = api.get(f"{BASE}/letter-templates/").data
    assert {t["kind"] for t in templates} >= {"experience", "salary_certificate", "relieving"}
    assert api.get(f"{BASE}/letter-requests/", {"status": "pending"}).data["count"] == 2
    preview = api.get(f"{BASE}/letter-requests/{req_id}/preview/").data
    assert "Eve Stone" in preview["body"] and "Acme Corp" in preview["body"] and "{{" not in preview["body"]
    edited = preview["body"] + "\n\nValid for visa purposes."
    r = api.post(f"{BASE}/letter-requests/{req_id}/issue/", {"body": edited}, format="json")
    assert r.status_code == 200, r.content
    assert r.data["status"] == "issued" and r.data["letter"]
    assert api.post(f"{BASE}/letter-requests/{req_id}/issue/", {}, format="json").status_code == 400
    assert api.post(f"{BASE}/letter-requests/{r2.data['id']}/reject/", {}, format="json").status_code == 400
    r = api.post(f"{BASE}/letter-requests/{r2.data['id']}/reject/", {"reason": "Use Aadhaar"}, format="json")
    assert r.status_code == 200 and r.data["status"] == "rejected"

    # direct issue for another employee
    r = api.post(
        f"{BASE}/letters/",
        {"employee": str(org["emp_profile"].pk), "kind": "experience", "title": "Experience letter"},
        format="json",
    )
    assert r.status_code == 201, r.content
    assert "Eve Stone" in r.data["body"]

    login(api, "emp@acme.test")
    letters = api.get(f"{BASE}/letters/").data
    assert letters["count"] == 2
    letter = api.get(f"{BASE}/letters/{letters['results'][-1]['id']}/").data
    assert letter["letterhead"]["name"] == "Acme Corp" and "Valid for visa purposes." in letter["body"]
    assert api.post(f"{BASE}/letters/", {"employee": str(org["emp_profile"].pk)}).status_code == 403
    with tenant_context(org["tenant"]):
        assert Notification.objects.filter(user=org["emp"], kind=Notification.Kind.HELPDESK).count() == 3

    login(api, "other@acme.test")
    assert api.get(f"{BASE}/letters/").data["count"] == 0
    assert api.get(f"{BASE}/letters/{letter['id']}/").status_code == 404


def test_template_management_and_safe_rendering(api, org, tenant_b):
    login(api, "hr@acme.test")
    body = "Hi {{ employee.first_name }} {{employee.__class__}} {% now %} {{ctc}}|{{company.name}}"
    r = api.post(f"{BASE}/letter-templates/", {"name": "Note", "kind": "custom", "body": body}, format="json")
    assert r.status_code == 201, r.content
    r = api.post(
        f"{BASE}/letter-templates/preview/",
        {"employee": str(org["emp_profile"].pk), "template": r.data["id"]},
        format="json",
    )
    assert r.status_code == 200
    assert r.data["body"].startswith("Hi Eve {{employee.__class__}} {% now %} ")
    assert r.data["body"].endswith("|Acme Corp")
    assert "{{company.name}}" in api.get(f"{BASE}/letter-templates/placeholders/").data

    with tenant_context(org["tenant"]):
        assert render_letter("{{unknown}} {{today}}", org["emp_profile"], org["tenant"]).startswith(
            "{{unknown}} "
        )

    tb, b_admin = tenant_b
    login(api, b_admin.email)
    # tenant B cannot render tenant A's employee
    r = api.post(f"{BASE}/letter-templates/preview/", {"employee": str(org["emp_profile"].pk), "body": "x"})
    assert r.status_code == 400
    assert "Note" not in {t["name"] for t in api.get(f"{BASE}/letter-templates/").data}
