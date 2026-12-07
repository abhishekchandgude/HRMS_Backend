"""Expense claims: categories, item validation, two-stage approval, reimbursement, scoping."""

from datetime import timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.notifications.models import Notification

from .conftest import add_member, login

pytestmark = pytest.mark.django_db

BASE = "/api/v1/expenses"


@pytest.fixture(autouse=True)
def _media(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)


def pdf(name="receipt.pdf"):
    return SimpleUploadedFile(name, b"%PDF-1.4 test receipt", content_type="application/pdf")


@pytest.fixture
def org(tenant_a):
    tenant, admin = tenant_a
    hr_user, hr = add_member(tenant, "hr@acme.test", Role.HR, first="Hana")
    mgr_user, mgr = add_member(tenant, "mgr@acme.test", Role.MANAGER, first="Max")
    emp_user, emp = add_member(tenant, "emp@acme.test", Role.EMPLOYEE, first="Eve", manager=mgr)
    other_user, other = add_member(tenant, "other@acme.test", Role.EMPLOYEE, first="Otto")
    return {
        "tenant": tenant,
        "admin": admin,
        "hr": hr_user,
        "mgr": mgr_user,
        "emp": emp_user,
        "emp_profile": emp,
        "other": other_user,
    }


def categories(api):
    r = api.get(f"{BASE}/categories/", {"page_size": 50})
    assert r.status_code == 200, r.content
    return {c["name"]: c for c in r.data["results"]}


def new_claim(api, title="Client visit"):
    r = api.post(f"{BASE}/claims/", {"title": title, "description": "Pune trip"}, format="json")
    assert r.status_code == 201, r.content
    return r.data


def add_item(api, claim_id, category_id, amount="1200.00", receipt=True, day=None, expect=201):
    data = {
        "claim": claim_id,
        "category": category_id,
        "date": (day or timezone.localdate()).isoformat(),
        "amount": amount,
        "description": "Cab",
    }
    if receipt:
        data["receipt"] = pdf()
    r = api.post(f"{BASE}/items/", data, format="multipart")
    assert r.status_code == expect, r.content
    return r


def test_default_categories_seeded_once(api, org):
    login(api, "emp@acme.test")
    cats = categories(api)
    assert {"Travel", "Food", "Internet & phone", "Office supplies", "Other"} <= set(cats)
    assert len(categories(api)) == 5
    # employees cannot manage categories
    r = api.post(f"{BASE}/categories/", {"name": "Gym"}, format="json")
    assert r.status_code == 403
    login(api, "hr@acme.test")
    r = api.post(f"{BASE}/categories/", {"name": "Gym", "max_per_claim": "1500", "receipt_required": False})
    assert r.status_code == 201, r.content


def test_item_validation(api, org):
    login(api, "emp@acme.test")
    cats = categories(api)
    claim = new_claim(api)
    travel, food = cats["Travel"]["id"], cats["Food"]["id"]

    r = add_item(api, claim["id"], travel, receipt=False, expect=400)
    assert isinstance(r.data["errors"]["receipt"], list)  # flat, not nested
    r = add_item(api, claim["id"], travel, amount="0", expect=400)
    assert "amount" in r.data["errors"]
    tomorrow = timezone.localdate() + timedelta(days=1)
    r = add_item(api, claim["id"], travel, day=tomorrow, expect=400)
    assert "date" in r.data["errors"]
    # Food is limited to 5000 per claim, across items
    add_item(api, claim["id"], food, amount="3000")
    r = add_item(api, claim["id"], food, amount="2500", expect=400)
    assert "amount" in r.data["errors"]
    bad = SimpleUploadedFile("virus.exe", b"MZ", content_type="application/octet-stream")
    r = api.post(
        f"{BASE}/items/",
        {
            "claim": claim["id"],
            "category": travel,
            "date": timezone.localdate(),
            "amount": "10",
            "receipt": bad,
        },
        format="multipart",
    )
    assert r.status_code == 400 and "receipt" in r.data["errors"]

    # cannot submit an empty claim
    empty = new_claim(api, "Empty")
    r = api.post(f"{BASE}/claims/{empty['id']}/submit/")
    assert r.status_code == 400

    detail = api.get(f"{BASE}/claims/{claim['id']}/").data
    assert detail["total"] == "3000.00" and len(detail["items"]) == 1
    assert detail["currency"] == "INR"


def test_two_stage_approval_and_reimbursement(api, org):
    login(api, "emp@acme.test")
    cats = categories(api)
    claim = new_claim(api)
    add_item(api, claim["id"], cats["Travel"]["id"], amount="1500.50")
    add_item(api, claim["id"], cats["Other"]["id"], amount="99.50", receipt=False)
    r = api.post(f"{BASE}/claims/{claim['id']}/submit/")
    assert r.status_code == 200, r.content
    assert r.data["status"] == "submitted" and r.data["total"] == "1600.00"
    assert r.data["manager_name"]
    # items are locked once submitted
    add_item(api, claim["id"], cats["Other"]["id"], amount="1", receipt=False, expect=400)
    # cannot approve own claim
    assert api.post(f"{BASE}/claims/{claim['id']}/approve/").status_code == 403

    # HR must wait for the manager
    login(api, "hr@acme.test")
    assert api.get(f"{BASE}/claims/pending/").data == []
    assert api.post(f"{BASE}/claims/{claim['id']}/approve/").status_code == 403

    login(api, "mgr@acme.test")
    pending = api.get(f"{BASE}/claims/pending/").data
    assert [c["id"] for c in pending] == [claim["id"]]
    r = api.post(f"{BASE}/claims/{claim['id']}/approve/", {"note": "ok"}, format="json")
    assert r.status_code == 200 and r.data["status"] == "manager_approved"
    assert api.get(f"{BASE}/claims/pending/").data == []

    login(api, "hr@acme.test")
    assert [c["id"] for c in api.get(f"{BASE}/claims/pending/").data] == [claim["id"]]
    r = api.post(f"{BASE}/claims/{claim['id']}/reimburse/", {"payment_reference": "X"}, format="json")
    assert r.status_code == 400  # not approved yet
    r = api.post(f"{BASE}/claims/{claim['id']}/approve/")
    assert r.status_code == 200 and r.data["status"] == "approved"
    r = api.post(f"{BASE}/claims/{claim['id']}/reimburse/", {}, format="json")
    assert r.status_code == 400
    r = api.post(
        f"{BASE}/claims/{claim['id']}/reimburse/",
        {"payment_reference": "NEFT-123", "reimbursed_on": timezone.localdate().isoformat()},
        format="json",
    )
    assert r.status_code == 200, r.content
    assert r.data["status"] == "reimbursed" and r.data["payment_reference"] == "NEFT-123"
    actions = [e["action"] for e in r.data["events"]]
    assert actions == ["created", "submitted", "manager_approved", "approved", "reimbursed"]

    with tenant_context(org["tenant"]):
        kinds = Notification.objects.filter(user=org["emp"], kind=Notification.Kind.EXPENSE).count()
        assert kinds == 3  # manager approved, approved, reimbursed
        assert Notification.objects.filter(user=org["mgr"], kind=Notification.Kind.EXPENSE).exists()
        assert Notification.objects.filter(user=org["hr"], kind=Notification.Kind.EXPENSE).exists()


def test_no_manager_goes_to_hr_reject_and_resubmit(api, org):
    login(api, "other@acme.test")  # no manager
    cats = categories(api)
    claim = new_claim(api, "Broadband")
    add_item(api, claim["id"], cats["Internet & phone"]["id"], amount="999")
    r = api.post(f"{BASE}/claims/{claim['id']}/submit/")
    assert r.status_code == 200 and r.data["manager_user"] is None

    login(api, "mgr@acme.test")  # not their manager
    assert api.get(f"{BASE}/claims/{claim['id']}/").status_code == 404
    login(api, "hr@acme.test")
    assert [c["id"] for c in api.get(f"{BASE}/claims/pending/").data] == [claim["id"]]
    assert api.post(f"{BASE}/claims/{claim['id']}/reject/", {}, format="json").status_code == 400
    r = api.post(f"{BASE}/claims/{claim['id']}/reject/", {"reason": "Bill is unreadable"}, format="json")
    assert r.status_code == 200 and r.data["status"] == "rejected"

    login(api, "other@acme.test")
    item = api.get(f"{BASE}/items/", {"claim": claim["id"]}).data[0]
    r = api.patch(f"{BASE}/items/{item['id']}/", {"amount": "899"}, format="multipart")
    assert r.status_code == 200, r.content
    r = api.post(f"{BASE}/claims/{claim['id']}/submit/")
    assert r.status_code == 200 and r.data["status"] == "submitted" and r.data["total"] == "899.00"
    assert r.data["rejection_reason"] == ""
    # only drafts can be deleted
    assert api.delete(f"{BASE}/claims/{claim['id']}/").status_code == 400
    draft = new_claim(api, "Throwaway")
    assert api.delete(f"{BASE}/claims/{draft['id']}/").status_code == 204


def test_reporting_manager_without_approver_role_goes_to_hr(api, org):
    """A reporting manager whose login is a plain employee cannot see the claim, so it must
    not wait for them (it would be stuck): it goes straight to HR."""
    _, lead = add_member(org["tenant"], "lead@acme.test", Role.EMPLOYEE, first="Lee")
    add_member(org["tenant"], "junior@acme.test", Role.EMPLOYEE, first="Juno", manager=lead)
    login(api, "junior@acme.test")
    cats = categories(api)
    claim = new_claim(api, "Team lunch")
    add_item(api, claim["id"], cats["Food"]["id"], amount="450")
    r = api.post(f"{BASE}/claims/{claim['id']}/submit/")
    assert r.status_code == 200 and r.data["manager_user"] is None

    login(api, "hr@acme.test")
    assert claim["id"] in [c["id"] for c in api.get(f"{BASE}/claims/pending/").data]
    r = api.post(f"{BASE}/claims/{claim['id']}/approve/", {}, format="json")
    assert r.status_code == 200 and r.data["status"] == "approved", r.content


def test_scoping_and_tenant_isolation(api, org, tenant_b):
    login(api, "emp@acme.test")
    cats = categories(api)
    claim = new_claim(api)
    add_item(api, claim["id"], cats["Travel"]["id"])

    # drafts are private, even from HR and the manager
    login(api, "hr@acme.test")
    assert api.get(f"{BASE}/claims/{claim['id']}/").status_code == 404
    login(api, "mgr@acme.test")
    assert api.get(f"{BASE}/claims/{claim['id']}/").status_code == 404

    login(api, "emp@acme.test")
    api.post(f"{BASE}/claims/{claim['id']}/submit/")
    login(api, "mgr@acme.test")
    assert api.get(f"{BASE}/claims/{claim['id']}/").status_code == 200
    # a manager cannot edit someone else's claim
    assert api.patch(f"{BASE}/claims/{claim['id']}/", {"title": "x"}, format="json").status_code == 403
    login(api, "other@acme.test")
    assert api.get(f"{BASE}/claims/{claim['id']}/").status_code == 404
    assert api.get(f"{BASE}/claims/").data["count"] == 0
    assert api.get(f"{BASE}/items/").data == []

    tb, b_admin = tenant_b
    login(api, b_admin.email)
    assert api.get(f"{BASE}/claims/{claim['id']}/").status_code == 404
    assert api.get(f"{BASE}/claims/").data["count"] == 0
    assert api.post(f"{BASE}/claims/{claim['id']}/approve/").status_code == 404
    # tenant B gets its own categories
    assert all(c["id"] not in {x["id"] for x in cats.values()} for c in categories(api).values())


def test_staff_claim_cannot_be_self_approved(api, org):
    login(api, "hr@acme.test")
    cats = categories(api)
    claim = new_claim(api, "Conference")
    add_item(api, claim["id"], cats["Other"]["id"], amount="500", receipt=False)
    api.post(f"{BASE}/claims/{claim['id']}/submit/")
    assert api.get(f"{BASE}/claims/pending/").data == []
    assert api.post(f"{BASE}/claims/{claim['id']}/approve/").status_code == 403
    login(api, org["admin"].email)
    assert api.post(f"{BASE}/claims/{claim['id']}/approve/").status_code == 200


def test_summary_and_export(api, org):
    login(api, "other@acme.test")
    cats = categories(api)
    claim = new_claim(api)
    add_item(api, claim["id"], cats["Travel"]["id"], amount="1000")
    add_item(api, claim["id"], cats["Food"]["id"], amount="250")
    api.post(f"{BASE}/claims/{claim['id']}/submit/")
    assert api.get(f"{BASE}/claims/summary/").status_code == 403
    assert api.get(f"{BASE}/claims/export/").status_code == 403

    login(api, "hr@acme.test")
    api.post(f"{BASE}/claims/{claim['id']}/approve/")
    r = api.get(f"{BASE}/claims/summary/")
    assert r.status_code == 200, r.content
    totals = {c["category"]: str(c["total"]) for c in r.data["by_category"]}
    assert totals == {"Travel": "1000.00", "Food": "250.00"}
    assert str(r.data["total"]) == "1250.00" and len(r.data["by_month"]) == 1
    assert str(r.data["awaiting_reimbursement"]) == "1250.00"
    assert api.get(f"{BASE}/claims/summary/", {"from": "bad"}).status_code == 400

    r = api.get(f"{BASE}/claims/export/")
    assert r.status_code == 200
    assert r["Content-Type"].startswith("application/vnd.openxmlformats")
