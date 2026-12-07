import pytest
from rest_framework.test import APIClient

from apps.accounts.models import Membership, User
from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.employees.models import Employee
from apps.organization.models import Shift
from apps.tenants.models import Tenant


@pytest.fixture(scope="session", autouse=True)
def _rls(django_db_setup, django_db_blocker):
    """Enable RLS policies in the test DB once (outside any test transaction)."""
    from django.core.management import call_command

    with django_db_blocker.unblock():
        call_command("apply_rls", verbosity=0)


def make_tenant(name, slug=None, admin_email=None):
    tenant = Tenant.objects.create(name=name, slug=slug or name.lower().replace(" ", "-"))
    admin = User.objects.create_user(
        email=admin_email or f"admin@{tenant.slug}.test",
        password="Passw0rd!xyz",
        first_name="Admin",
        last_name=name,
    )
    Membership.objects.create(user=admin, tenant=tenant, role=Role.ADMIN, is_default=True)
    with tenant_context(tenant):
        Shift.objects.create(tenant=tenant, name="General", is_default=True)
        Employee.objects.create(
            tenant=tenant,
            user=admin,
            first_name="Admin",
            last_name=name,
            work_email=admin.email,
            employee_code=tenant.next_employee_code(),
            date_joined="2024-01-01",
        )
    return tenant, admin


def add_member(tenant, email, role, first="Test", last="User", manager=None, **emp):
    user = User.objects.create_user(email=email, password="Passw0rd!xyz", first_name=first, last_name=last)
    Membership.objects.create(user=user, tenant=tenant, role=role, is_default=True)
    with tenant_context(tenant):
        employee = Employee.objects.create(
            tenant=tenant,
            user=user,
            first_name=first,
            last_name=last,
            work_email=email,
            employee_code=tenant.next_employee_code(),
            manager=manager,
            date_joined=emp.pop("date_joined", "2024-01-01"),
            **emp,
        )
    return user, employee


@pytest.fixture
def tenant_a(db):
    return make_tenant("Acme Corp", "acme")


@pytest.fixture
def tenant_b(db):
    return make_tenant("Globex Inc", "globex")


def login(client: APIClient, email, password="Passw0rd!xyz"):
    client.credentials()
    r = client.post("/api/v1/auth/login/", {"email": email, "password": password}, format="json")
    assert r.status_code == 200, r.content
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {r.data['access']}")
    return r.data


@pytest.fixture
def api():
    return APIClient()
