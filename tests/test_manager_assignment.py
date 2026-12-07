"""Picking someone as a reporting manager gives their login the Manager role (so they can approve what
they are emailed about), leave notifications go to that manager only, and HR can reassign many
employees at once without creating reporting loops."""

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.accounts.models import Membership
from apps.audit.models import AuditLog
from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.employees.models import Employee, EmploymentHistory
from apps.leave.models import LeaveRequest, LeaveType
from apps.notifications.services import approvers_for

from .conftest import add_member, login

pytestmark = pytest.mark.django_db


def role_of(tenant, user):
    return Membership.objects.get(tenant=tenant, user=user).role


@pytest.fixture
def team(tenant_a):
    tenant, admin = tenant_a
    riya_user, riya = add_member(tenant, "riya@acme.test", Role.EMPLOYEE, first="Riya")
    hr_user, hr = add_member(tenant, "hr@acme.test", Role.HR, first="Hema")
    staff = [add_member(tenant, f"e{i}@acme.test", Role.EMPLOYEE, first=f"Emp{i}")[1] for i in range(3)]
    return {"tenant": tenant, "admin": admin, "riya_user": riya_user, "riya": riya,
            "hr_user": hr_user, "hr": hr, "staff": staff}


def test_assigning_manager_in_edit_form_promotes_employee_login(api, team):
    login(api, team["admin"].email)
    emp = team["staff"][0]
    r = api.patch(f"/api/v1/employees/{emp.pk}/", {"manager": str(team["riya"].pk)}, format="json")
    assert r.status_code == 200, r.content
    assert role_of(team["tenant"], team["riya_user"]) == Role.MANAGER
    with tenant_context(team["tenant"]):
        assert AuditLog.objects.filter(object_repr__contains="role set to Manager").exists()


def test_hr_or_admin_as_manager_keeps_their_role(api, team):
    login(api, team["admin"].email)
    emp = team["staff"][0]
    r = api.patch(f"/api/v1/employees/{emp.pk}/", {"manager": str(team["hr"].pk)}, format="json")
    assert r.status_code == 200, r.content
    assert role_of(team["tenant"], team["hr_user"]) == Role.HR


def test_leave_goes_to_manager_only_and_they_can_approve(api, team):
    tenant, emp = team["tenant"], team["staff"][0]
    login(api, team["admin"].email)
    api.patch(f"/api/v1/employees/{emp.pk}/", {"manager": str(team["riya"].pk)}, format="json")
    with tenant_context(tenant):
        emp.refresh_from_db()
        assert approvers_for(emp, tenant) == [team["riya_user"]]
        day = timezone.localdate() + timedelta(days=3)
        lt = LeaveType.objects.create(name="Casual", code="CL")
        leave = LeaveRequest.objects.create(employee=emp, leave_type=lt, start_date=day, end_date=day, days=1)

    login(api, "riya@acme.test")
    pending = {str(x["id"]) for x in api.get("/api/v1/leave/requests/pending/").data}
    assert str(leave.pk) in pending
    r = api.post(f"/api/v1/leave/requests/{leave.pk}/approve/", {"note": "ok"}, format="json")
    assert r.status_code == 200, r.content


def test_bulk_change_manager(api, team):
    tenant = team["tenant"]
    login(api, team["admin"].email)
    ids = [str(e.pk) for e in team["staff"]]
    r = api.post("/api/v1/employees/bulk-manager/", {"employee_ids": ids, "manager": str(team["riya"].pk)}, format="json")
    assert r.status_code == 200, r.content
    assert r.data["updated"] == 3 and r.data["manager_promoted"] is True
    assert role_of(tenant, team["riya_user"]) == Role.MANAGER
    with tenant_context(tenant):
        assert set(Employee.objects.filter(manager=team["riya"]).values_list("id", flat=True)) == {e.pk for e in team["staff"]}
        assert EmploymentHistory.objects.filter(note="Manager changed").count() == 3

    # running it again changes nothing; clearing works
    r = api.post("/api/v1/employees/bulk-manager/", {"employee_ids": ids, "manager": str(team["riya"].pk)}, format="json")
    assert r.data["updated"] == 0
    r = api.post("/api/v1/employees/bulk-manager/", {"employee_ids": ids[:1], "manager": None}, format="json")
    assert r.status_code == 200 and r.data["updated"] == 1
    with tenant_context(tenant):
        assert Employee.objects.get(pk=ids[0]).manager_id is None


def test_bulk_rejects_loops_and_self_without_saving_anything(api, team):
    tenant, riya, staff = team["tenant"], team["riya"], team["staff"]
    with tenant_context(tenant):
        riya.manager = staff[0]  # Emp0 manages Riya
        riya.save(update_fields=["manager"])
    login(api, team["admin"].email)
    body = {"employee_ids": [str(staff[0].pk), str(staff[1].pk)], "manager": str(riya.pk)}
    r = api.post("/api/v1/employees/bulk-manager/", body, format="json")
    assert r.status_code == 400
    assert "reporting loop" in str(r.data)
    body = {"employee_ids": [str(riya.pk)], "manager": str(riya.pk)}
    r = api.post("/api/v1/employees/bulk-manager/", body, format="json")
    assert r.status_code == 400 and "own manager" in str(r.data)
    with tenant_context(tenant):
        assert Employee.objects.get(pk=staff[1].pk).manager_id is None


def test_bulk_is_hr_admin_only(api, team):
    login(api, "riya@acme.test")
    body = {"employee_ids": [str(team["staff"][0].pk)], "manager": str(team["riya"].pk)}
    assert api.post("/api/v1/employees/bulk-manager/", body, format="json").status_code == 403
