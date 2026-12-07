"""New companies get starter data; only the company admin can change setup data."""

import pytest
from django.core.management import call_command

from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.leave.models import LeavePolicy, LeaveType
from apps.organization.models import Department, Designation, Shift
from apps.tenants.defaults import (
    DEFAULT_DEPARTMENTS,
    DEFAULT_DESIGNATIONS,
    DEFAULT_LEAVE_TYPES,
    seed_tenant_defaults,
)
from apps.tenants.models import Tenant

from .conftest import add_member, login

pytestmark = pytest.mark.django_db

SIGNUP = {
    "company_name": "Initech",
    "first_name": "Bill",
    "last_name": "Lumbergh",
    "email": "bill@initech.test",
    "password": "Str0ngPass!2024",
}


def counts(tenant):
    with tenant_context(tenant):
        return {
            "leave_types": LeaveType.objects.count(),
            "policies": LeavePolicy.objects.count(),
            "shifts": Shift.objects.count(),
            "default_shifts": Shift.objects.filter(is_default=True).count(),
            "departments": Department.objects.count(),
            "designations": Designation.objects.count(),
        }


EXPECTED = {
    "leave_types": len(DEFAULT_LEAVE_TYPES),
    "policies": len(DEFAULT_LEAVE_TYPES),
    "shifts": 1,
    "default_shifts": 1,
    "departments": len(DEFAULT_DEPARTMENTS),
    "designations": len(DEFAULT_DESIGNATIONS),
}


def test_signup_seeds_starter_data_for_the_new_company_only(api, tenant_a):
    tenant_a, _ = tenant_a
    before = counts(tenant_a)
    r = api.post("/api/v1/tenants/signup/", SIGNUP, format="json")
    assert r.status_code == 201, r.content

    initech = Tenant.objects.get(slug="initech")
    assert counts(initech) == EXPECTED
    with tenant_context(initech):
        el = LeaveType.objects.select_related("policy").get(code="EL")
        assert el.policy.accrual == "monthly" and el.policy.carry_forward_max == 30
        assert not LeaveType.objects.get(code="LWP").is_paid
    assert counts(tenant_a) == before  # other companies untouched


def test_seeding_is_safe_to_repeat_and_keeps_existing_setup(tenant_a):
    tenant_a, _ = tenant_a
    # make_tenant already gave Acme a shift; everything else is empty
    assert seed_tenant_defaults(tenant_a) == ["leave types", "departments", "designations"]
    with tenant_context(tenant_a):
        assert list(Shift.objects.values_list("name", flat=True)) == ["General"]
    assert seed_tenant_defaults(tenant_a) == []
    after = counts(tenant_a)
    assert after["leave_types"] == len(DEFAULT_LEAVE_TYPES) and after["departments"] == len(
        DEFAULT_DEPARTMENTS
    )


def test_management_command_seeds_existing_company(tenant_a, capsys):
    call_command("seed_tenant_defaults", "--tenant", "acme")
    assert "acme: seeded leave types, departments, designations" in capsys.readouterr().out
    call_command("seed_tenant_defaults", "--all")
    assert "acme: already set up" in capsys.readouterr().out


SETUP_ENDPOINTS = [
    ("/api/v1/org/departments/", {"name": "Legal"}),
    ("/api/v1/org/designations/", {"title": "Analyst", "level": 2}),
    ("/api/v1/org/locations/", {"name": "Pune office"}),
    (
        "/api/v1/org/shifts/",
        {"name": "Night", "start_time": "22:00", "end_time": "06:00", "is_night_shift": True},
    ),
    ("/api/v1/org/holidays/", {"name": "Founders Day", "date": "2026-03-01"}),
    ("/api/v1/leave/types/", {"name": "Bereavement", "code": "BL"}),
]


@pytest.mark.parametrize("role", [Role.HR, Role.MANAGER, Role.EMPLOYEE])
@pytest.mark.parametrize("url,payload", SETUP_ENDPOINTS)
def test_only_admin_can_change_setup_data(api, tenant_a, role, url, payload):
    tenant_a, _ = tenant_a
    add_member(tenant_a, f"{role}@acme.test", role)
    login(api, f"{role}@acme.test")
    assert api.get(url).status_code == 200  # everyone can still read
    r = api.post(url, payload, format="json")
    assert r.status_code == 403, r.content

    login(api, "admin@acme.test")
    r = api.post(url, payload, format="json")
    assert r.status_code == 201, r.content
    item = f"{url}{r.data['id']}/"

    login(api, f"{role}@acme.test")
    assert api.patch(item, {"description": "x"}, format="json").status_code == 403
    assert api.delete(item).status_code == 403

    login(api, "admin@acme.test")
    assert api.delete(item).status_code == 204
