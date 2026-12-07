"""Signup for an existing organisation: the company's admins decide, not the platform."""

import pytest
from django.core import mail

from apps.accounts.models import JoinRequest, Membership
from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.employees.models import Employee
from apps.notifications.models import Notification
from apps.tenants.models import Tenant

from .conftest import add_member, login

pytestmark = pytest.mark.django_db

PASSWORD = "Str0ngPass!2024"


def join_payload(tenant, email="newbie@example.test"):
    return {
        "tenant_id": str(tenant.id),
        "first_name": "New",
        "last_name": "Joiner",
        "email": email,
        "password": PASSWORD,
    }


def login_error(api, email, password=PASSWORD):
    api.credentials()
    r = api.post("/api/v1/auth/login/", {"email": email, "password": password}, format="json")
    assert r.status_code == 400, r.content
    return r.data["errors"]["non_field_errors"][0]


def lookup(api, **body):
    r = api.post("/api/v1/tenants/lookup/", body, format="json")
    assert r.status_code == 200, r.content
    return r.data


def test_company_list_is_not_public(api, tenant_a):
    assert api.get("/api/v1/tenants/directory/").status_code == 404


def test_lookup_by_code_finds_only_approved_companies(api, tenant_a, tenant_b):
    (tenant_a, _), (tenant_b, _) = tenant_a, tenant_b
    Tenant.objects.filter(pk=tenant_b.pk).update(status=Tenant.Status.PENDING)
    assert lookup(api, code=" ACME ")["matches"] == [{"id": str(tenant_a.id), "name": "Acme Corp"}]
    assert lookup(api, code="globex")["matches"] == []  # pending: not joinable
    assert lookup(api, code="acm")["matches"] == []  # exact match only, no prefix search


def test_lookup_by_work_email_domain(api, tenant_a, tenant_b):
    (tenant_a, _), (tenant_b, _) = tenant_a, tenant_b
    # fixtures' admins are admin@acme.test / admin@globex.test
    assert lookup(api, domain="ACME.test")["matches"] == [{"id": str(tenant_a.id), "name": "Acme Corp"}]
    # website and contact address also identify the company
    Tenant.objects.filter(pk=tenant_b.pk).update(website="https://www.globex.example/about", contact_email="")
    assert [m["name"] for m in lookup(api, domain="globex.example")["matches"]] == ["Globex Inc"]
    Tenant.objects.filter(pk=tenant_b.pk).update(contact_email="hr@initech.example")
    assert [m["name"] for m in lookup(api, domain="initech.example")["matches"]] == ["Globex Inc"]
    # a look-alike domain does not match
    assert lookup(api, domain="notacme.test")["matches"] == []
    assert lookup(api, domain="acme.test.evil")["matches"] == []


def test_lookup_ignores_personal_email_domains(api, tenant_a):
    tenant_a, _ = tenant_a
    add_member(tenant_a, "someone@gmail.com", Role.EMPLOYEE)
    data = lookup(api, domain="gmail.com")
    assert data == {"matches": [], "personal_email": True}


def test_lookup_needs_code_or_valid_domain(api):
    assert api.post("/api/v1/tenants/lookup/", {}, format="json").status_code == 400
    r = api.post("/api/v1/tenants/lookup/", {"domain": "acme.test/.*"}, format="json")
    assert r.status_code == 400


@pytest.mark.parametrize(("field", "value"), [("timezone", "Mars/Olympus"), ("country", "India")])
def test_new_company_signup_rejects_bad_timezone_or_country(api, field, value):
    body = {"company_name": "Initech", "first_name": "Bill", "email": "bill@initech.example", "password": PASSWORD}
    r = api.post("/api/v1/tenants/signup/", {**body, field: value}, format="json")
    assert r.status_code == 400 and field in r.data["errors"], r.content
    assert not Tenant.objects.filter(name="Initech").exists()


def test_join_request_notifies_company_then_admin_approves(api, tenant_a, django_capture_on_commit_callbacks):
    tenant_a, admin = tenant_a
    with django_capture_on_commit_callbacks(execute=True):
        r = api.post("/api/v1/tenants/signup/", join_payload(tenant_a), format="json")
    assert r.status_code == 201 and r.data["status"] == "join_pending" and r.data["company"] == "Acme Corp"
    # no new company was created and the platform was not involved
    assert Tenant.objects.count() == 1
    # the company admin is told by email and in-app
    assert any("wants to join" in m.subject and admin.email in m.to for m in mail.outbox)
    with tenant_context(tenant_a):
        assert Notification.objects.filter(user=admin, link="/settings/join-requests").exists()
    # cannot sign in yet, and the reason says why
    assert "waiting for approval" in login_error(api, "newbie@example.test")

    login(api, admin.email)
    pending = api.get("/api/v1/auth/join-requests/", {"status": "pending"}).data["results"]
    assert len(pending) == 1 and pending[0]["email"] == "newbie@example.test"
    with django_capture_on_commit_callbacks(execute=True):
        r = api.post(f"/api/v1/auth/join-requests/{pending[0]['id']}/approve/", {"role": "manager"}, format="json")
    assert r.status_code == 200 and r.data["status"] == "approved" and r.data["role"] == "manager"
    assert any("You can now sign in" in m.subject and "newbie@example.test" in m.to for m in mail.outbox)
    # deciding twice is refused
    assert api.post(f"/api/v1/auth/join-requests/{pending[0]['id']}/reject/", {}, format="json").status_code == 400

    data = login(api, "newbie@example.test", PASSWORD)
    assert data["tenant"]["role"] == "manager"
    with tenant_context(tenant_a):
        assert Employee.objects.filter(user__email="newbie@example.test").count() == 1


def test_rejected_request_cannot_sign_in(api, tenant_a, django_capture_on_commit_callbacks):
    tenant_a, admin = tenant_a
    api.post("/api/v1/tenants/signup/", join_payload(tenant_a), format="json")
    jr = JoinRequest.objects.get()
    login(api, admin.email)
    with django_capture_on_commit_callbacks(execute=True):
        r = api.post(f"/api/v1/auth/join-requests/{jr.id}/reject/", {"note": "Not our staff"}, format="json")
    assert r.status_code == 200 and r.data["status"] == "rejected"
    assert any("Not our staff" in m.body for m in mail.outbox)
    assert not Membership.objects.filter(user=jr.user).exists()
    assert "was not approved" in login_error(api, "newbie@example.test")


def test_requests_are_private_to_their_company(api, tenant_a, tenant_b):
    (tenant_a, _), (tenant_b, admin_b) = tenant_a, tenant_b
    api.post("/api/v1/tenants/signup/", join_payload(tenant_a), format="json")
    jr = JoinRequest.objects.get()
    login(api, admin_b.email)
    assert api.get("/api/v1/auth/join-requests/").data["results"] == []
    assert api.post(f"/api/v1/auth/join-requests/{jr.id}/approve/", {}, format="json").status_code == 404


def test_hr_can_approve_but_not_grant_admin_and_employees_cannot_see(api, tenant_a):
    tenant_a, _ = tenant_a
    add_member(tenant_a, "hr@acme.test", Role.HR)
    add_member(tenant_a, "emp@acme.test", Role.EMPLOYEE)
    api.post("/api/v1/tenants/signup/", join_payload(tenant_a), format="json")
    jr = JoinRequest.objects.get()

    login(api, "emp@acme.test")
    assert api.get("/api/v1/auth/join-requests/").status_code == 403

    login(api, "hr@acme.test")
    r = api.post(f"/api/v1/auth/join-requests/{jr.id}/approve/", {"role": "admin"}, format="json")
    assert r.status_code == 400
    r = api.post(f"/api/v1/auth/join-requests/{jr.id}/approve/", {"role": "employee"}, format="json")
    assert r.status_code == 200 and r.data["role"] == "employee"


def test_cannot_join_a_pending_company_or_reuse_an_email(api, tenant_a, tenant_b):
    (tenant_a, _), (tenant_b, _) = tenant_a, tenant_b
    Tenant.objects.filter(pk=tenant_b.pk).update(status=Tenant.Status.PENDING)
    r = api.post("/api/v1/tenants/signup/", join_payload(tenant_b), format="json")
    assert r.status_code == 400 and "tenant_id" in r.data["errors"]
    r = api.post("/api/v1/tenants/signup/", join_payload(tenant_a, email="admin@acme.test"), format="json")
    assert r.status_code == 400 and "email" in r.data["errors"]
    assert not JoinRequest.objects.exists()


def test_new_company_signup_still_goes_to_platform(api, tenant_a):
    r = api.post(
        "/api/v1/tenants/signup/",
        {"company_name": "Initech", "first_name": "Bill", "email": "bill@initech.test", "password": PASSWORD},
        format="json",
    )
    assert r.status_code == 201 and r.data["status"] == "pending"
    assert Tenant.objects.get(slug="initech").status == Tenant.Status.PENDING
    assert not JoinRequest.objects.exists()


def _join_mails_to(address):
    return [m for m in mail.outbox if "wants to join" in m.subject and address in m.to]


def test_join_email_reaches_admin_even_with_email_turned_off(api, tenant_a, django_capture_on_commit_callbacks):
    from apps.notifications.models import NotificationPreference

    tenant_a, admin = tenant_a
    pref = NotificationPreference.for_user(admin, tenant_a)
    pref.email_enabled, pref.muted_kinds = False, ["employee"]
    pref.save()
    tenant_a.contact_email = "office@acme.test"
    tenant_a.save(update_fields=["contact_email"])
    with django_capture_on_commit_callbacks(execute=True):
        assert api.post("/api/v1/tenants/signup/", join_payload(tenant_a), format="json").status_code == 201
    assert len(_join_mails_to(admin.email)) == 1  # exactly once, despite preferences
    assert len(_join_mails_to("office@acme.test")) == 1  # the company's contact address too
    with tenant_context(tenant_a):
        assert Notification.objects.filter(user=admin, link="/settings/join-requests").exists()


def test_join_email_goes_to_platform_when_company_has_no_admin(api, tenant_a, django_capture_on_commit_callbacks):
    from apps.accounts.models import User

    tenant_a, admin = tenant_a
    Membership.objects.filter(tenant=tenant_a).update(is_active=False)
    User.objects.create_superuser(email="root@platform.test", password=PASSWORD)
    with django_capture_on_commit_callbacks(execute=True):
        assert api.post("/api/v1/tenants/signup/", join_payload(tenant_a), format="json").status_code == 201
    assert _join_mails_to("root@platform.test")
    assert not _join_mails_to(admin.email)
