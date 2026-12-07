"""The most important tests in the project: tenant A must never see tenant B."""

import pytest
from django.db import connection

from apps.core.tenancy import no_tenant, tenant_context
from apps.employees.models import Employee
from apps.organization.models import Department

from .conftest import add_member, login

pytestmark = pytest.mark.django_db


def test_orm_manager_scopes_to_active_tenant(tenant_a, tenant_b):
    ta, _ = tenant_a
    tb, _ = tenant_b
    with tenant_context(ta):
        Department.objects.create(name="Engineering")
    with tenant_context(tb):
        Department.objects.create(name="Sales")
        assert list(Department.objects.values_list("name", flat=True)) == ["Sales"]
    with tenant_context(ta):
        assert list(Department.objects.values_list("name", flat=True)) == ["Engineering"]
    with no_tenant():
        assert Department.objects.count() == 0  # no tenant -> nothing, never everything
        assert Department.unscoped.count() == 2


def test_save_without_tenant_context_fails(db):
    from apps.core.tenancy import TenantContextError

    with pytest.raises(TenantContextError):
        Department(name="Orphan").save()


def test_postgres_rls_blocks_cross_tenant_raw_sql(tenant_a, tenant_b):
    ta, _ = tenant_a
    tb, _ = tenant_b
    with tenant_context(ta):
        Department.objects.create(name="Engineering")
    with tenant_context(tb):
        Department.objects.create(name="Sales")
    # Raw SQL that forgets the WHERE tenant_id clause: RLS must still filter.
    with tenant_context(ta):
        with connection.cursor() as cur:
            cur.execute("SELECT name FROM organization_department")
            assert [r[0] for r in cur.fetchall()] == ["Engineering"]
        # Even Model.unscoped is clamped by RLS while a tenant is active.
        assert list(Department.unscoped.values_list("name", flat=True)) == ["Engineering"]
    # And RLS refuses to INSERT a row for another tenant while tenant A is active.
    from django.db import ProgrammingError, transaction

    with tenant_context(ta):
        with pytest.raises(ProgrammingError), transaction.atomic():
            Department.unscoped.create(tenant=tb, name="Smuggled")


def test_api_lists_are_tenant_scoped(api, tenant_a, tenant_b):
    ta, admin_a = tenant_a
    tb, admin_b = tenant_b
    login(api, admin_a.email)
    api.post("/api/v1/org/departments/", {"name": "Engineering"}, format="json")
    login(api, admin_b.email)
    r = api.post("/api/v1/org/departments/", {"name": "Sales"}, format="json")
    assert r.status_code == 201
    r = api.get("/api/v1/org/departments/")
    assert [d["name"] for d in r.data["results"]] == ["Sales"]
    r = api.get("/api/v1/employees/")
    assert {e["work_email"] for e in r.data["results"]} == {admin_b.email}


def test_cannot_fetch_other_tenants_object_by_id(api, tenant_a, tenant_b):
    ta, admin_a = tenant_a
    tb, admin_b = tenant_b
    with tenant_context(ta):
        emp_a = Employee.objects.get(user=admin_a)
    login(api, admin_b.email)
    assert api.get(f"/api/v1/employees/{emp_a.id}/").status_code == 404
    assert (
        api.patch(f"/api/v1/employees/{emp_a.id}/", {"first_name": "Hacked"}, format="json").status_code
        == 404
    )


def test_token_from_revoked_membership_is_rejected(api, tenant_a):
    ta, admin = tenant_a
    user, _ = add_member(ta, "emp@acme.test", "employee")
    login(api, user.email)
    assert api.get("/api/v1/auth/me/").status_code == 200
    user.memberships.update(is_active=False)
    r = api.get("/api/v1/auth/me/")
    assert r.status_code == 401
    assert r.data["code"] == "tenant_revoked"


def test_switch_tenant_changes_dataset(api, tenant_a, tenant_b):
    ta, admin_a = tenant_a
    tb, admin_b = tenant_b
    from apps.accounts.models import Membership

    Membership.objects.create(user=admin_a, tenant=tb, role="hr")
    with tenant_context(tb):
        Department.objects.create(name="Sales")
    login(api, admin_a.email)
    assert api.get("/api/v1/org/departments/").data["count"] == 0
    r = api.post("/api/v1/auth/switch-tenant/", {"tenant_id": str(tb.id)}, format="json")
    assert r.status_code == 200 and r.data["tenant"]["slug"] == "globex"
    api.credentials(HTTP_AUTHORIZATION=f"Bearer {r.data['access']}")
    assert api.get("/api/v1/org/departments/").data["count"] == 1
