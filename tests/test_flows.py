"""End-to-end API flows: signup -> invite -> org setup -> attendance -> leave -> reports."""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core import mail

from apps.accounts.models import Invitation
from apps.core.tenancy import tenant_context
from apps.employees.models import Employee

from .conftest import add_member, login

pytestmark = pytest.mark.django_db


def next_weekday(d: date, offset_days=7):
    d = d + timedelta(days=offset_days)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def test_signup_creates_tenant_admin_and_employee(api):
    r = api.post(
        "/api/v1/tenants/signup/",
        {
            "company_name": "Initech",
            "first_name": "Bill",
            "last_name": "Lumbergh",
            "email": "bill@initech.test",
            "password": "Str0ngPass!2024",
        },
        format="json",
    )
    assert r.status_code == 201, r.content
    assert r.data["status"] == "pending" and "access" not in r.data
    # the company waits for a platform super-admin before anyone can sign in
    from apps.tenants.models import Tenant

    Tenant.objects.filter(slug="initech").update(status="active")
    login(api, "bill@initech.test", "Str0ngPass!2024")
    me = api.get("/api/v1/auth/me/").data
    assert me["role"] == "admin" and me["employee_id"]
    assert api.get("/api/v1/employees/").data["count"] == 1
    # duplicate email refused
    r = api.post(
        "/api/v1/tenants/signup/",
        {
            "company_name": "Other",
            "first_name": "B",
            "email": "bill@initech.test",
            "password": "Str0ngPass!2024",
        },
        format="json",
    )
    assert r.status_code == 400


def test_invite_and_accept(api, tenant_a):
    ta, admin = tenant_a
    login(api, admin.email)
    r = api.post("/api/v1/auth/invitations/", {"email": "new@acme.test", "role": "hr"}, format="json")
    assert r.status_code == 201, r.content
    assert len(mail.outbox) == 1 and "new@acme.test" in mail.outbox[0].to
    token = Invitation.objects.get(email="new@acme.test").token
    api.credentials()
    info = api.get(f"/api/v1/auth/invitation-info/?token={token}")
    assert info.status_code == 200 and info.data["existing_user"] is False
    r = api.post(
        "/api/v1/auth/accept-invite/",
        {"token": token, "first_name": "Nina", "password": "Str0ngPass!2024"},
        format="json",
    )
    assert r.status_code == 200 and r.data["tenant"]["role"] == "hr"
    api.credentials(HTTP_AUTHORIZATION=f"Bearer {r.data['access']}")
    assert api.get("/api/v1/employees/").data["count"] == 2
    # second use of the token fails
    assert (
        api.post(
            "/api/v1/auth/accept-invite/", {"token": token, "password": "Str0ngPass!2024"}, format="json"
        ).status_code
        == 400
    )


def test_employee_crud_and_role_restrictions(api, tenant_a):
    ta, admin = tenant_a
    login(api, admin.email)
    dept = api.post("/api/v1/org/departments/", {"name": "Engineering"}, format="json").data
    desig = api.post("/api/v1/org/designations/", {"title": "Engineer", "level": 2}, format="json").data
    r = api.post(
        "/api/v1/employees/",
        {
            "first_name": "Asha",
            "last_name": "Verma",
            "work_email": "asha@acme.test",
            "department": dept["id"],
            "designation": desig["id"],
            "date_joined": "2025-01-10",
        },
        format="json",
    )
    assert r.status_code == 201, r.content
    assert r.data["employee_code"] == "EMP0002"
    emp_id = r.data["id"]
    # history recorded
    assert len(api.get(f"/api/v1/employees/{emp_id}/history/").data) == 1
    # employee role cannot create employees nor edit protected fields
    user, me = add_member(ta, "emp@acme.test", "employee")
    login(api, user.email)
    assert api.post("/api/v1/employees/", {"first_name": "X"}, format="json").status_code == 403
    assert api.get(f"/api/v1/employees/{emp_id}/").status_code == 403  # not self, not team
    r = api.patch(f"/api/v1/employees/{me.id}/", {"phone": "123", "department": dept["id"]}, format="json")
    assert r.status_code == 400 and "department" in r.data["errors"]
    assert api.patch(f"/api/v1/employees/{me.id}/", {"phone": "123"}, format="json").status_code == 200
    # directory list still visible to everyone
    assert api.get("/api/v1/employees/").data["count"] == 3
    # audit log has entries, only for HR/Admin
    assert api.get("/api/v1/audit/logs/").status_code == 403
    login(api, admin.email)
    assert api.get("/api/v1/audit/logs/").data["count"] >= 3


def test_attendance_checkin_checkout_and_regularization(api, tenant_a):
    ta, admin = tenant_a
    mgr_user, mgr = add_member(ta, "mgr@acme.test", "manager", first="Maya")
    emp_user, emp = add_member(ta, "emp@acme.test", "employee", first="Eli", manager=mgr)
    login(api, emp_user.email)
    today = api.get("/api/v1/attendance/today/").data
    assert today["can_check_in"] is True
    r = api.post("/api/v1/attendance/check-in/", {}, format="json")
    assert r.status_code == 201 and r.data["check_in"]
    assert api.post("/api/v1/attendance/check-in/", {}, format="json").status_code == 400  # twice
    r = api.post("/api/v1/attendance/check-out/", {}, format="json")
    assert r.status_code == 200 and r.data["check_out"]
    assert api.get("/api/v1/attendance/records/me/").data["results"][0]["status"] in (
        "absent",
        "half_day",
        "present",
    )
    # regularization for yesterday, approved by manager -> record created
    yday = (date.today() - timedelta(days=1)).isoformat()
    r = api.post(
        "/api/v1/attendance/regularizations/",
        {
            "date": yday,
            "requested_check_in": f"{yday}T09:00:00Z",
            "requested_check_out": f"{yday}T18:30:00Z",
            "reason": "Forgot to mark",
        },
        format="json",
    )
    assert r.status_code == 201, r.content
    reg_id = r.data["id"]
    assert (
        api.post(f"/api/v1/attendance/regularizations/{reg_id}/approve/", {}, format="json").status_code
        == 403
    )
    login(api, mgr_user.email)
    pend = api.get("/api/v1/attendance/regularizations/pending/").data
    assert [p["id"] for p in pend] == [reg_id]
    r = api.post(f"/api/v1/attendance/regularizations/{reg_id}/approve/", {"note": "ok"}, format="json")
    assert r.status_code == 200 and r.data["status"] == "approved"
    recs = api.get(f"/api/v1/attendance/records/?employee={emp.id}&date={yday}").data["results"]
    assert len(recs) == 1 and recs[0]["status"] == "present" and recs[0]["source"] == "regularized"
    assert recs[0]["worked_minutes"] == 9 * 60 + 30 - 60  # minus default 60 min break
    # manager sees team today; HR manual override works
    assert api.get("/api/v1/attendance/records/team/").data["results"][0]["employee"]["id"] == str(emp.id)
    login(api, admin.email)
    r = api.post(
        "/api/v1/attendance/records/manual/",
        {"employee": str(emp.id), "date": yday, "status": "absent"},
        format="json",
    )
    assert r.status_code == 200 and r.data["status"] == "absent"


def test_close_day_marks_absent_weekend_holiday_and_leave(api, tenant_a):
    from apps.attendance.models import AttendanceRecord
    from apps.attendance.services import close_day
    from apps.organization.models import Holiday

    ta, admin = tenant_a
    _, emp = add_member(ta, "emp@acme.test", "employee")
    monday = date(2025, 6, 2)
    with tenant_context(ta):
        Holiday.objects.create(name="Founders day", date=date(2025, 6, 3))
        res = close_day(ta, monday)
        assert res["created"] == 2  # admin + emp
        assert set(AttendanceRecord.objects.filter(date=monday).values_list("status", flat=True)) == {
            "absent"
        }
        close_day(ta, date(2025, 6, 3))
        assert set(
            AttendanceRecord.objects.filter(date=date(2025, 6, 3)).values_list("status", flat=True)
        ) == {"holiday"}
        close_day(ta, date(2025, 6, 7))  # Saturday
        assert set(
            AttendanceRecord.objects.filter(date=date(2025, 6, 7)).values_list("status", flat=True)
        ) == {"weekend"}
        # idempotent
        assert close_day(ta, monday)["created"] == 0


def test_leave_full_cycle(api, tenant_a):
    ta, admin = tenant_a
    mgr_user, mgr = add_member(ta, "mgr@acme.test", "manager", first="Maya")
    emp_user, emp = add_member(ta, "emp@acme.test", "employee", first="Eli", manager=mgr)
    login(api, admin.email)
    r = api.post(
        "/api/v1/leave/types/",
        {
            "name": "Casual Leave",
            "code": "cl",
            "is_paid": True,
            "policy": {"accrual": "yearly", "days_per_year": "12"},
        },
        format="json",
    )
    assert r.status_code == 201, r.content
    lt = r.data["id"]
    assert r.data["code"] == "CL" and r.data["policy"]["days_per_year"] == "12.0"

    login(api, emp_user.email)
    bals = api.get("/api/v1/leave/balances/me/").data
    assert len(bals) == 1 and Decimal(bals[0]["available"]) == Decimal("12.0")
    start = next_weekday(date.today())
    end = start + timedelta(days=1)
    while end.weekday() >= 5:
        end += timedelta(days=1)
    prev = api.post(
        "/api/v1/leave/requests/preview/",
        {"leave_type": lt, "start_date": start, "end_date": end},
        format="json",
    )
    assert prev.status_code == 200 and Decimal(prev.data["days"]) >= 1
    r = api.post(
        "/api/v1/leave/requests/",
        {"leave_type": lt, "start_date": start, "end_date": end, "reason": "Trip"},
        format="json",
    )
    assert r.status_code == 201, r.content
    req_id, days = r.data["id"], Decimal(r.data["days"])
    assert r.data["status"] == "pending"
    # the reporting manager (and only the manager) is emailed about the request
    leave_mails = [m for m in mail.outbox if "Leave request from" in m.subject]
    assert [m.to for m in leave_mails] == [[mgr_user.email]]
    bal = api.get("/api/v1/leave/balances/me/").data[0]
    assert Decimal(bal["pending"]) == days and Decimal(bal["available"]) == Decimal("12.0") - days
    # overlap refused
    r = api.post(
        "/api/v1/leave/requests/", {"leave_type": lt, "start_date": start, "end_date": start}, format="json"
    )
    assert r.status_code == 400
    # cannot approve own
    assert api.post(f"/api/v1/leave/requests/{req_id}/approve/", {}, format="json").status_code == 403
    # manager got notified and approves
    login(api, mgr_user.email)
    assert api.get("/api/v1/notifications/unread-count/").data["count"] == 1
    assert len(api.get("/api/v1/leave/requests/pending/").data) == 1
    r = api.post(f"/api/v1/leave/requests/{req_id}/approve/", {"note": "Enjoy"}, format="json")
    assert r.status_code == 200 and r.data["status"] == "approved"
    # balance moved pending -> used; attendance marked on_leave
    login(api, emp_user.email)
    bal = api.get("/api/v1/leave/balances/me/").data[0]
    assert Decimal(bal["used"]) == days and Decimal(bal["pending"]) == 0
    recs = api.get(f"/api/v1/attendance/records/?date__gte={start}&date__lte={end}").data["results"]
    assert recs and all(x["status"] == "on_leave" for x in recs)
    assert api.get("/api/v1/notifications/").data["count"] == 1
    # insufficient balance refused
    far = next_weekday(date.today(), 30)
    r = api.post(
        "/api/v1/leave/requests/",
        {"leave_type": lt, "start_date": far, "end_date": far + timedelta(days=20)},
        format="json",
    )
    assert r.status_code == 400 and "leave_type" in r.data["errors"]
    # cancel approved future leave restores balance and removes attendance rows
    r = api.post(f"/api/v1/leave/requests/{req_id}/cancel/", {}, format="json")
    assert r.status_code == 200 and r.data["status"] == "cancelled"
    bal = api.get("/api/v1/leave/balances/me/").data[0]
    assert Decimal(bal["used"]) == 0 and Decimal(bal["available"]) == Decimal("12.0")
    assert api.get(f"/api/v1/attendance/records/?date__gte={start}&date__lte={end}").data["count"] == 0
    # HR adjusts balance, reports and dashboard respond
    login(api, admin.email)
    r = api.post(
        "/api/v1/leave/balances/adjust/",
        {"employee": str(emp.id), "leave_type": lt, "delta": "2.5", "note": "bonus"},
        format="json",
    )
    assert r.status_code == 200 and Decimal(r.data["available"]) == Decimal("14.5")
    assert api.get("/api/v1/reports/leave/summary/").status_code == 200
    assert api.get("/api/v1/reports/attendance/monthly/?format=xlsx")["Content-Type"].startswith(
        "application/vnd"
    )
    dash = api.get("/api/v1/dashboard/summary/").data
    assert dash["org"]["headcount"] == 3 and "pending_approvals" in dash


def test_monthly_accrual_is_idempotent(tenant_a):
    from apps.leave.models import LeaveBalance, LeavePolicy, LeaveType
    from apps.leave.services import run_monthly_accrual

    ta, admin = tenant_a
    _, emp = add_member(ta, "emp@acme.test", "employee")
    with tenant_context(ta):
        lt = LeaveType.objects.create(name="Earned", code="EL")
        LeavePolicy.objects.create(leave_type=lt, accrual="monthly", days_per_year=Decimal("12"))
        run_monthly_accrual(ta)
        first = LeaveBalance.objects.get(employee=emp, leave_type=lt).accrued
        assert first >= 1
        run_monthly_accrual(ta)
        assert LeaveBalance.objects.get(employee=emp, leave_type=lt).accrued == first


def test_employee_csv_import(api, tenant_a):
    from django.core.files.uploadedfile import SimpleUploadedFile

    ta, admin = tenant_a
    login(api, admin.email)
    api.post("/api/v1/org/departments/", {"name": "Engineering"}, format="json")
    csv = (
        "employee_code,first_name,last_name,work_email,phone,department,designation,location,manager_code,date_joined,employment_type\n"
        "E100,Asha,Verma,asha@acme.test,,Engineering,,,,2025-01-15,full_time\n"
        "E101,Ravi,Kumar,ravi@acme.test,,Engineering,,,E100,2025-02-01,contract\n"
        ",Bad,,not-an-email,,,,,,,full_time\n"
    )
    f = SimpleUploadedFile("emps.csv", csv.encode(), content_type="text/csv")
    r = api.post("/api/v1/employees/import/", {"file": f}, format="multipart")
    assert r.status_code == 200, r.content
    assert r.data["created"] == 2 and len(r.data["errors"]) == 1
    with tenant_context(ta):
        ravi = Employee.objects.get(employee_code="E101")
        assert ravi.manager.employee_code == "E100" and ravi.department.name == "Engineering"


def test_requests_without_manager_notify_hr(api, tenant_a):
    """No reporting manager -> HR/admin are notified (in-app + email) instead of nobody."""
    from apps.leave.models import LeavePolicy, LeaveType

    ta, admin = tenant_a
    hr_user, _ = add_member(ta, "hr@acme.test", "hr", first="Hema")
    emp_user, emp = add_member(ta, "solo@acme.test", "employee", first="Solo")  # no manager
    with tenant_context(ta):
        lt = LeaveType.objects.create(name="Casual", code="CL")
        LeavePolicy.objects.create(leave_type=lt, accrual="yearly", days_per_year=Decimal("12"))
    login(api, emp_user.email)
    day = next_weekday(date.today())
    mail.outbox.clear()
    r = api.post(
        "/api/v1/leave/requests/",
        {"leave_type": str(lt.id), "start_date": day, "end_date": day},
        format="json",
    )
    assert r.status_code == 201, r.content
    recipients = sorted(sum((m.to for m in mail.outbox), []))
    assert recipients == sorted([admin.email, hr_user.email])
    login(api, hr_user.email)
    assert api.get("/api/v1/notifications/unread-count/").data["count"] == 1
    # regularization follows the same rule
    login(api, emp_user.email)
    mail.outbox.clear()
    yday = (date.today() - timedelta(days=1)).isoformat()
    r = api.post(
        "/api/v1/attendance/regularizations/",
        {"date": yday, "requested_check_in": f"{yday}T09:00:00Z", "reason": "Forgot"},
        format="json",
    )
    assert r.status_code == 201, r.content
    assert sorted(sum((m.to for m in mail.outbox), [])) == sorted([admin.email, hr_user.email])
