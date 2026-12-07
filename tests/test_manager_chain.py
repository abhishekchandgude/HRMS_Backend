"""A manager sees and decides leave, regularizations and overtime for everyone below them in
the reporting chain (skip-level), not only direct reports; unrelated managers see nothing."""

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.attendance.models import AttendanceRecord, RegularizationRequest
from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.leave.models import LeaveRequest, LeaveType

from .conftest import add_member, login

pytestmark = pytest.mark.django_db


@pytest.fixture
def chain(tenant_a):
    tenant, _ = tenant_a
    _, director = add_member(tenant, "dir@acme.test", Role.MANAGER, first="Dora")
    _, mgr = add_member(tenant, "mgr@acme.test", Role.MANAGER, first="Max", manager=director)
    _, emp = add_member(tenant, "emp@acme.test", Role.EMPLOYEE, first="Eve", manager=mgr)
    add_member(tenant, "mgr2@acme.test", Role.MANAGER, first="Mia")
    day = timezone.localdate() - timedelta(days=2)
    with tenant_context(tenant):
        lt = LeaveType.objects.create(name="Casual", code="CL")
        leave = LeaveRequest.objects.create(employee=emp, leave_type=lt, start_date=day, end_date=day, days=1)
        reg = RegularizationRequest.objects.create(employee=emp, date=day, reason="Forgot to punch")
        rec = AttendanceRecord.objects.create(
            employee=emp, date=day, status="present", overtime_minutes=90, overtime_status="pending"
        )
    return {"leave": leave, "reg": reg, "rec": rec}


def ids(rows):
    return {str(r["id"]) for r in rows}


def test_skip_level_manager_sees_and_decides(api, chain):
    login(api, "dir@acme.test")
    assert str(chain["leave"].pk) in ids(api.get("/api/v1/leave/requests/pending/").data)
    assert str(chain["reg"].pk) in ids(api.get("/api/v1/attendance/regularizations/pending/").data)
    assert str(chain["rec"].pk) in ids(api.get("/api/v1/attendance/records/overtime/").data)

    r = api.post(f"/api/v1/leave/requests/{chain['leave'].pk}/approve/", {"note": "ok"}, format="json")
    assert r.status_code == 200, r.content
    r = api.post(f"/api/v1/attendance/records/{chain['rec'].pk}/overtime-approve/", {"note": ""}, format="json")
    assert r.status_code == 200, r.content
    approved = api.get("/api/v1/attendance/records/overtime/", {"status": "approved"}).data
    assert ids(approved) == {str(chain["rec"].pk)}
    assert api.get("/api/v1/attendance/records/overtime/").data == []  # nothing pending now


def test_unrelated_manager_sees_nothing(api, chain):
    login(api, "mgr2@acme.test")
    assert api.get("/api/v1/leave/requests/pending/").data == []
    assert api.get("/api/v1/attendance/regularizations/pending/").data == []
    assert api.get("/api/v1/attendance/records/overtime/", {"status": "all"}).data == []
    r = api.post(f"/api/v1/leave/requests/{chain['leave'].pk}/approve/", {"note": ""}, format="json")
    assert r.status_code in (403, 404)
