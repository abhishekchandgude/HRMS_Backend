"""Platform super-admin: signup approval and cross-company management."""

import pytest
from django.core import mail

from apps.accounts.models import Invitation, Membership, User
from apps.audit.models import AuditLog
from apps.core.tenancy import tenant_context
from apps.tenants.models import Tenant

from .conftest import add_member, login, make_tenant

pytestmark = pytest.mark.django_db

SIGNUP = {
    "company_name": "Initech",
    "first_name": "Bill",
    "last_name": "Lumbergh",
    "email": "bill@initech.test",
    "password": "Str0ngPass!2024",
}


@pytest.fixture
def superadmin(db):
    return User.objects.create_superuser(
        email="root@platform.test", password="Passw0rd!xyz", first_name="Root"
    )


def login_error(api, email, password):
    api.credentials()
    r = api.post("/api/v1/auth/login/", {"email": email, "password": password}, format="json")
    assert r.status_code == 400, r.content
    return r.data["errors"]["non_field_errors"][0]


def test_signup_waits_for_approval_then_admin_can_sign_in(
    api, superadmin, django_capture_on_commit_callbacks
):
    r = api.post("/api/v1/tenants/signup/", SIGNUP, format="json")
    assert r.status_code == 201 and r.data["status"] == "pending"
    assert any("waiting for approval" in m.subject for m in mail.outbox)  # super-admin emailed
    assert "waiting for approval" in login_error(api, SIGNUP["email"], SIGNUP["password"])

    login(api, superadmin.email)
    stats = api.get("/api/v1/platform/stats/").data
    assert stats["companies"]["pending"] == 1 and stats["pending"][0]["name"] == "Initech"
    tid = stats["pending"][0]["id"]
    with django_capture_on_commit_callbacks(execute=True):
        r = api.post(f"/api/v1/platform/companies/{tid}/approve/", {"status": "trial"}, format="json")
    assert r.status_code == 200 and r.data["status"] == "trial"
    assert r.data["reviewed_by_name"] == "Root"
    assert any("approved" in m.subject for m in mail.outbox)  # company admin emailed
    # approving twice is refused
    assert api.post(f"/api/v1/platform/companies/{tid}/approve/", {}, format="json").status_code == 400

    data = login(api, SIGNUP["email"], SIGNUP["password"])
    assert data["tenant"]["role"] == "admin"
    # the decision is visible in the company's own audit log
    with tenant_context(Tenant.objects.get(pk=tid)):
        assert AuditLog.objects.filter(action="approve").exists()


def test_rejected_company_cannot_sign_in(api, superadmin):
    api.post("/api/v1/tenants/signup/", SIGNUP, format="json")
    tid = Tenant.objects.get(slug="initech").id
    login(api, superadmin.email)
    r = api.post(f"/api/v1/platform/companies/{tid}/reject/", {"note": "Duplicate"}, format="json")
    assert r.status_code == 200 and r.data["status"] == "rejected" and r.data["review_note"] == "Duplicate"
    assert "not approved" in login_error(api, SIGNUP["email"], SIGNUP["password"])


def test_suspend_blocks_existing_tokens_and_activate_restores(api, superadmin):
    tenant, admin = make_tenant("Acme Corp", "acme")
    login(api, admin.email)
    company_client_token = api._credentials["HTTP_AUTHORIZATION"]

    login(api, superadmin.email)
    assert (
        api.post(f"/api/v1/platform/companies/{tenant.id}/suspend/", {}, format="json").data["status"]
        == "suspended"
    )
    api.credentials(HTTP_AUTHORIZATION=company_client_token)
    assert api.get("/api/v1/auth/me/").status_code == 401
    assert "suspended" in login_error(api, admin.email, "Passw0rd!xyz")

    login(api, superadmin.email)
    assert (
        api.post(f"/api/v1/platform/companies/{tenant.id}/activate/", {}, format="json").data["status"]
        == "active"
    )
    login(api, admin.email)


def test_only_super_admins_reach_the_platform_api(api, tenant_a):
    _, admin = tenant_a
    login(api, admin.email)
    for url in ("/api/v1/platform/stats/", "/api/v1/platform/companies/", "/api/v1/platform/users/"):
        assert api.get(url).status_code == 403


def test_super_admin_with_a_company_membership_still_sees_every_company(api, tenant_a, tenant_b):
    """RLS would narrow a tenant-bound token to one company; platform views must clear it."""
    ta, admin_a = tenant_a
    tb, _ = tenant_b
    add_member(tb, "bob@globex.test", "employee", first="Bob")
    admin_a.is_superuser = True
    admin_a.save()
    data = login(api, admin_a.email)
    assert data["tenant"]["slug"] == "acme"  # token is bound to Acme

    rows = {c["slug"]: c for c in api.get("/api/v1/platform/companies/").data["results"]}
    assert set(rows) == {"acme", "globex"}
    assert (
        rows["globex"]["employee_count"] == 2 and rows["globex"]["admins"][0]["email"] == "admin@globex.test"
    )
    emps = api.get(f"/api/v1/platform/companies/{tb.id}/employees/").data
    assert {e["full_name"] for e in emps["results"]} == {"Admin Globex Inc", "Bob User"}
    detail = api.get(f"/api/v1/platform/companies/{tb.id}/").data
    assert detail["overview"]["employees"]["active"] == 2 and detail["overview"]["admins"] == 1


def test_create_company_edit_plan_and_manage_members(api, superadmin):
    login(api, superadmin.email)
    r = api.post(
        "/api/v1/platform/companies/",
        {**SIGNUP, "company_name": "Hooli", "email": "gavin@hooli.test", "plan": "pro", "max_employees": 200},
        format="json",
    )
    assert r.status_code == 201, r.content
    assert r.data["status"] == "active" and r.data["plan"] == "pro" and r.data["max_employees"] == 200
    tid = r.data["id"]
    assert User.objects.get(email="gavin@hooli.test").must_change_password

    r = api.patch(
        f"/api/v1/platform/companies/{tid}/", {"plan": "enterprise", "name": "Hooli XYZ"}, format="json"
    )
    assert r.status_code == 200 and r.data["plan"] == "enterprise" and r.data["name"] == "Hooli XYZ"

    members = api.get(f"/api/v1/platform/companies/{tid}/members/").data
    assert len(members) == 1 and members[0]["role"] == "admin"
    only_admin = members[0]["id"]
    # the only admin cannot be demoted or switched off
    assert (
        api.patch(f"/api/v1/platform/members/{only_admin}/", {"role": "hr"}, format="json").status_code == 400
    )

    r = api.post(f"/api/v1/platform/companies/{tid}/invite/", {"email": "Richard@Hooli.test"}, format="json")
    assert r.status_code == 201 and r.data["role"] == "admin"
    assert Invitation.objects.filter(tenant_id=tid, email="richard@hooli.test", role="admin").exists()
    assert (
        api.post(
            f"/api/v1/platform/companies/{tid}/invite/", {"email": "gavin@hooli.test"}, format="json"
        ).status_code
        == 400
    )


def test_users_list_and_deactivate(api, superadmin, tenant_a):
    _, admin = tenant_a
    login(api, superadmin.email)
    r = api.get("/api/v1/platform/users/", {"search": "acme"})
    row = next(u for u in r.data["results"] if u["email"] == admin.email)
    assert row["companies"][0]["name"] == "Acme Corp" and row["companies"][0]["role"] == "admin"
    assert (
        api.patch(f"/api/v1/platform/users/{admin.id}/", {"is_active": False}, format="json").status_code
        == 200
    )
    assert not User.objects.get(pk=admin.id).is_active
    # cannot lock yourself out
    assert (
        api.patch(f"/api/v1/platform/users/{superadmin.id}/", {"is_active": False}, format="json").status_code
        == 400
    )
    assert Membership.objects.filter(user=admin).exists()
