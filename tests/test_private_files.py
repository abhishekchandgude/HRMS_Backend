"""Private uploads (documents, leave attachments, receipts, ticket attachments, policy files,
resumes) are stored outside MEDIA_ROOT and are served only by API actions that apply each
module's own visibility rules."""

from pathlib import Path

import pytest
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from apps.announcements.models import Policy
from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.employees.models import Document
from apps.expenses.models import ExpenseCategory, ExpenseClaim, ExpenseItem
from apps.helpdesk.models import Ticket, TicketCategory
from apps.leave.models import LeaveRequest, LeaveType
from apps.recruitment.models import Candidate

from .conftest import add_member, login

pytestmark = pytest.mark.django_db

PDF = b"%PDF-1.4 private test file"


def pdf(name):
    return SimpleUploadedFile(name, PDF, content_type="application/pdf")


@pytest.fixture
def org(tenant_a, tenant_b):
    tenant, _ = tenant_a
    add_member(tenant, "hr@acme.test", Role.HR, first="Hana")
    _, mgr = add_member(tenant, "mgr@acme.test", Role.MANAGER, first="Max")
    add_member(tenant, "mgr2@acme.test", Role.MANAGER, first="Mia")
    _, emp = add_member(tenant, "emp@acme.test", Role.EMPLOYEE, first="Eve", manager=mgr)
    add_member(tenant, "other@acme.test", Role.EMPLOYEE, first="Otto")
    today = timezone.localdate()
    with tenant_context(tenant):
        lt = LeaveType.objects.create(name="Sick", code="SL")
        leave = LeaveRequest.objects.create(
            employee=emp, leave_type=lt, start_date=today, end_date=today, days=1, attachment=pdf("medical.pdf")
        )
        claim = ExpenseClaim.objects.create(employee=emp, title="Client visit", status="submitted")
        item = ExpenseItem.objects.create(
            claim=claim,
            category=ExpenseCategory.objects.create(name="Taxi"),
            date=today,
            amount=250,
            receipt=pdf("taxi.pdf"),
        )
        ticket = Ticket.objects.create(
            employee=emp,
            number=1,
            category=TicketCategory.objects.create(name="Payroll"),
            subject="Payslip",
            description="Wrong amount",
            attachment=pdf("screen.pdf"),
        )
        draft = Policy.objects.create(title="Draft policy", file=pdf("draft.pdf"))
        live = Policy.objects.create(title="Leave policy", file=pdf("leave-policy.pdf"), is_published=True)
        doc = Document.objects.create(employee=emp, title="PAN card", file=pdf("pan.pdf"))
        cand = Candidate.objects.create(full_name="Cara", email="cara@example.com", resume=pdf("cv.pdf"))
    return {
        "emp": emp,
        "urls": {
            "leave": f"/api/v1/leave/requests/{leave.pk}/attachment/",
            "receipt": f"/api/v1/expenses/items/{item.pk}/receipt/",
            "ticket": f"/api/v1/helpdesk/tickets/{ticket.pk}/attachment/",
            "draft": f"/api/v1/announcements/policies/{draft.pk}/file/",
            "policy": f"/api/v1/announcements/policies/{live.pk}/file/",
            "doc": f"/api/v1/employees/{emp.pk}/documents/{doc.pk}/download/",
            "resume": f"/api/v1/recruitment/candidates/{cand.pk}/resume/",
        },
        "objects": {"leave": leave, "item": item, "ticket": ticket, "doc": doc, "cand": cand, "live": live},
    }


def statuses(api, urls):
    return {k: api.get(u).status_code for k, u in urls.items()}


def test_files_are_stored_outside_public_media(org):
    media = Path(settings.MEDIA_ROOT).resolve()
    o = org["objects"]
    for f in (o["leave"].attachment, o["item"].receipt, o["ticket"].attachment, o["doc"].file, o["cand"].resume):
        path = Path(f.storage.path(f.name)).resolve()
        assert media not in path.parents, path
        assert path.read_bytes() == PDF


def test_download_follows_each_modules_visibility(api, org):
    urls = org["urls"]
    login(api, "emp@acme.test")  # the owner
    assert statuses(api, urls) == {
        "leave": 200, "receipt": 200, "ticket": 200, "draft": 404, "policy": 200, "doc": 200, "resume": 403,
    }
    r = api.get(urls["receipt"])
    assert r.content == PDF and r["Content-Type"] == "application/pdf"
    assert r["Content-Disposition"].startswith("inline") and r["Cache-Control"] == "private, no-store"

    login(api, "other@acme.test")  # an unrelated employee
    assert statuses(api, urls) == {
        "leave": 404, "receipt": 404, "ticket": 404, "draft": 404, "policy": 200, "doc": 403, "resume": 403,
    }

    login(api, "mgr@acme.test")  # the reporting manager
    s = statuses(api, urls)
    assert s["leave"] == 200 and s["receipt"] == 200 and s["doc"] == 200
    assert s["ticket"] == 404  # helpdesk tickets are between the employee and HR
    assert s["resume"] == 404  # not involved in this candidate

    login(api, "hr@acme.test")
    assert set(statuses(api, urls).values()) == {200}


def test_api_returns_download_paths_not_media_urls(api, org):
    o = org["objects"]
    login(api, "emp@acme.test")
    leave = api.get(f"/api/v1/leave/requests/{o['leave'].pk}/").data
    assert leave["attachment"] == org["urls"]["leave"] and leave["attachment_name"].startswith("medical")
    ticket = api.get(f"/api/v1/helpdesk/tickets/{o['ticket'].pk}/").data
    assert ticket["attachment"] == org["urls"]["ticket"] and ticket["attachment_name"].startswith("screen")
    item = api.get(f"/api/v1/expenses/items/{o['item'].pk}/").data
    assert item["receipt"] == org["urls"]["receipt"] and item["receipt_name"].startswith("taxi")
    docs = api.get(f"/api/v1/employees/{org['emp'].pk}/documents/").data
    assert docs[0]["file"] == org["urls"]["doc"] and docs[0]["file_name"].startswith("pan")
    policy = api.get(f"/api/v1/announcements/policies/{o['live'].pk}/").data
    assert policy["file"] == org["urls"]["policy"] and policy["file_name"].startswith("leave-policy")
    login(api, "hr@acme.test")
    cand = api.get(f"/api/v1/recruitment/candidates/{o['cand'].pk}/").data
    assert cand["resume"] == org["urls"]["resume"] and cand["resume_name"].startswith("cv")
    for body in (leave, ticket, item, docs, policy, cand):
        assert "/media/" not in str(body)


def test_other_tenant_cannot_download(api, org, tenant_b):
    login(api, "admin@globex.test")
    assert set(statuses(api, org["urls"]).values()) <= {403, 404}
