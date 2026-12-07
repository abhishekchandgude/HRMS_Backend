"""Shift roster (read / assign / clear / copy week, scoping) and attendance CSV import."""

from datetime import date, time, timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from apps.attendance.models import AttendanceRecord, ShiftAssignment
from apps.audit.models import AuditLog
from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.notifications.models import Notification
from apps.organization.models import Holiday, Shift

from .conftest import add_member, login, make_tenant

pytestmark = pytest.mark.django_db

BASE = "/api/v1/attendance"
MON = date(2025, 6, 2)  # a Monday; the default work week is Mon-Fri, week_start Monday


@pytest.fixture
def org(tenant_a):
    tenant, admin = tenant_a
    hr_user, hr = add_member(tenant, "hr@acme.test", Role.HR, first="Hana")
    mgr_user, mgr = add_member(tenant, "mgr@acme.test", Role.MANAGER, first="Max")
    emp_user, emp = add_member(tenant, "emp@acme.test", Role.EMPLOYEE, first="Eve", manager=mgr)
    _, emp2 = add_member(tenant, "emp2@acme.test", Role.EMPLOYEE, first="Eli", manager=mgr)
    _, other = add_member(tenant, "other@acme.test", Role.EMPLOYEE, first="Otto")
    with tenant_context(tenant):
        night = Shift.objects.create(
            tenant=tenant, name="Night", start_time=time(22, 0), end_time=time(6, 0), is_night_shift=True
        )
        general = Shift.objects.get(name="General")
    return {
        "tenant": tenant,
        "admin": admin,
        "hr": hr_user,
        "mgr": mgr_user,
        "mgr_profile": mgr,
        "emp": emp_user,
        "emp_profile": emp,
        "emp2": emp2,
        "other": other,
        "night": night,
        "general": general,
    }


def roster(api, start=MON, **params):
    r = api.get(f"{BASE}/roster/", {"start": start.isoformat(), **params})
    assert r.status_code == 200, r.content
    return r.data


def row_for(data, employee):
    rows = [x for x in data["results"] if x["employee"]["id"] == str(employee.pk)]
    assert len(rows) == 1, [x["employee"]["full_name"] for x in data["results"]]
    return {d["date"]: d for d in rows[0]["days"]}


def assign(api, employees, shift, start=MON, end=None, skip=False, expect=200):
    r = api.post(
        f"{BASE}/roster/assign/",
        {
            "employees": [str(e.pk) for e in employees],
            "start_date": start.isoformat(),
            "end_date": (end or start + timedelta(days=6)).isoformat(),
            "shift": str(shift.pk) if shift else None,
            "skip_weekly_off": skip,
        },
        format="json",
    )
    assert r.status_code == expect, r.content
    return r


# ---------------------------------------------------------------- roster
def test_roster_read_effective_shift_per_day(api, org):
    t = org["tenant"]
    with tenant_context(t):
        Holiday.objects.create(tenant=t, name="Founders day", date=MON + timedelta(days=2))
        ShiftAssignment.objects.create(
            tenant=t, employee=org["emp_profile"], date=MON + timedelta(days=5), shift=org["night"]
        )
    login(api, "hr@acme.test")
    data = roster(api)
    assert data["start"] == MON.isoformat() and data["end"] == (MON + timedelta(days=6)).isoformat()
    assert len(data["dates"]) == 7 and data["can_edit"] is True
    assert {s["name"] for s in data["shifts"]} == {"General", "Night"}
    days = row_for(data, org["emp_profile"])
    assert days["2025-06-02"]["kind"] == "regular" and days["2025-06-02"]["shift"]["name"] == "General"
    assert days["2025-06-04"]["kind"] == "holiday" and days["2025-06-04"]["holiday"] == "Founders day"
    assert days["2025-06-04"]["shift"] is None
    assert days["2025-06-07"]["kind"] == "rostered" and days["2025-06-07"]["shift"]["name"] == "Night"
    assert days["2025-06-07"]["assignment"]["shift_name"] == "Night"
    assert days["2025-06-08"]["kind"] == "weekly_off" and days["2025-06-08"]["shift"] is None
    # filters: search and an employee id
    assert [x["employee"]["first_name"] for x in roster(api, search="otto")["results"]] == ["Otto"]
    assert len(roster(api, employee=str(org["emp2"].pk))["results"]) == 1
    # default start is the current week (per tenant week_start); bad input is a 400
    r = api.get(f"{BASE}/roster/")
    assert r.status_code == 200 and len(r.data["dates"]) == 7
    assert date.fromisoformat(r.data["start"]).weekday() == 0
    r = api.get(f"{BASE}/roster/", {"start": "2025-06-02", "end": "2025-12-31"})
    assert r.status_code == 400 and "end_date" in r.data["errors"]
    assert api.get(f"{BASE}/roster/", {"start": "nope"}).status_code == 400


def test_week_start_setting_moves_default_week(api, org):
    t = org["tenant"]
    t.settings = {**(t.settings or {}), "week_start": 6}  # Sunday
    t.save()
    login(api, "hr@acme.test")
    r = api.get(f"{BASE}/roster/")
    assert r.status_code == 200 and r.data["week_start"] == 6
    assert date.fromisoformat(r.data["start"]).weekday() == 6


def test_assign_clear_and_copy_week(api, org):
    emp, emp2, night = org["emp_profile"], org["emp2"], org["night"]
    login(api, "hr@acme.test")
    r = assign(api, [emp, emp2], night, skip=True)  # Mon-Fri only
    assert r.data == {"assigned": 10, "cleared": 0}
    days = row_for(roster(api), emp)
    assert days["2025-06-06"]["kind"] == "rostered" and days["2025-06-06"]["shift"]["name"] == "Night"
    assert days["2025-06-07"]["kind"] == "weekly_off"
    # re-assigning the same shift is a no-op; without skip the weekend is rostered too
    assert assign(api, [emp], night, skip=True).data["assigned"] == 0
    assert assign(api, [emp], night).data["assigned"] == 2
    assert row_for(roster(api), emp)["2025-06-07"]["kind"] == "rostered"

    # clear one day for one employee
    r = api.post(
        f"{BASE}/roster/clear/",
        {"employees": [str(emp.pk)], "start_date": "2025-06-03"},
        format="json",
    )
    assert r.status_code == 200 and r.data["cleared"] == 1
    assert row_for(roster(api), emp)["2025-06-03"]["kind"] == "regular"
    # shift=null on assign clears too
    r = assign(api, [emp2], None, start=MON + timedelta(days=4), end=MON + timedelta(days=4))
    assert r.data == {"assigned": 0, "cleared": 1}

    # copy the week to the next one (6 for emp + 4 for emp2)
    nxt = MON + timedelta(days=7)
    r = api.post(
        f"{BASE}/roster/copy-week/",
        {"employees": [str(emp.pk), str(emp2.pk)], "start_date": nxt.isoformat()},
        format="json",
    )
    assert r.status_code == 200 and r.data == {"copied": 10}
    days = row_for(roster(api, start=nxt), emp)
    assert days["2025-06-09"]["kind"] == "rostered" and days["2025-06-10"]["kind"] == "regular"
    assert days["2025-06-14"]["kind"] == "rostered"
    # copying again replaces rather than duplicates
    r = api.post(
        f"{BASE}/roster/copy-week/",
        {"employees": [str(emp.pk)], "start_date": nxt.isoformat()},
        format="json",
    )
    assert r.data == {"copied": 6}
    with tenant_context(org["tenant"]):
        assert ShiftAssignment.objects.filter(employee=emp, date__gte=nxt).count() == 6
        logs = AuditLog.objects.filter(model="attendance.shiftassignment")
        assert logs.count() >= 6 and {"update", "delete"} <= set(logs.values_list("action", flat=True))

    # validation
    assert "end_date" in assign(api, [emp], night, end=MON + timedelta(days=90), expect=400).data["errors"]
    assert "end_date" in assign(api, [emp], night, end=MON - timedelta(days=1), expect=400).data["errors"]
    assert "employees" in assign(api, [], night, expect=400).data["errors"]
    with tenant_context(org["tenant"]):
        old = Shift.objects.create(tenant=org["tenant"], name="Retired", is_active=False)
    assert "shift" in assign(api, [emp], old, expect=400).data["errors"]


def test_employee_reads_own_roster_only_and_cannot_write(api, org):
    login(api, "emp@acme.test")
    data = roster(api)
    assert [x["employee"]["id"] for x in data["results"]] == [str(org["emp_profile"].pk)]
    assert data["can_edit"] is False
    assign(api, [org["emp_profile"]], org["night"], expect=403)
    r = api.post(f"{BASE}/roster/clear/", {"start_date": MON.isoformat()}, format="json")
    assert r.status_code == 403
    r = api.post(f"{BASE}/roster/copy-week/", {"start_date": MON.isoformat()}, format="json")
    assert r.status_code == 403
    assert not ShiftAssignment.unscoped.exists()


def test_manager_limited_to_team(api, org):
    emp, emp2, other, night = org["emp_profile"], org["emp2"], org["other"], org["night"]
    login(api, "mgr@acme.test")
    data = roster(api)
    assert {x["employee"]["id"] for x in data["results"]} == {str(emp.pk), str(emp2.pk)}
    assert data["can_edit"] is True
    assert assign(api, [emp, emp2], night, skip=True).data["assigned"] == 10
    assign(api, [emp, other], night, expect=403)  # not in the team
    assign(api, [org["mgr_profile"]], night, expect=403)  # not for themselves
    # clear / copy without an explicit list only touch the team
    with tenant_context(org["tenant"]):
        ShiftAssignment.objects.create(tenant=org["tenant"], employee=other, date=MON, shift=night)
    r = api.post(
        f"{BASE}/roster/clear/", {"start_date": MON.isoformat(), "end_date": "2025-06-08"}, format="json"
    )
    assert r.status_code == 200 and r.data["cleared"] == 10
    with tenant_context(org["tenant"]):
        assert list(ShiftAssignment.objects.values_list("employee_id", flat=True)) == [other.pk]


def test_roster_tenant_isolation(api, org):
    tb, admin_b = make_tenant("Globex Inc", "globex")
    with tenant_context(tb):
        night_b = Shift.objects.create(tenant=tb, name="Night B")
    login(api, admin_b.email)
    data = roster(api)
    assert {x["employee"]["work_email"] for x in data["results"]} == {admin_b.email}
    assert {s["name"] for s in data["shifts"]} == {"General", "Night B"}
    # tenant A employees are unknown here
    assert "employees" in assign(api, [org["emp_profile"]], night_b, expect=400).data["errors"]
    # and tenant B's shift is unknown in tenant A
    login(api, "hr@acme.test")
    assert "shift" in assign(api, [org["emp_profile"]], night_b, expect=400).data["errors"]
    assert not ShiftAssignment.unscoped.exists()


def test_my_week_and_today_week(api, org):
    t = org["tenant"]
    with tenant_context(t):
        ShiftAssignment.objects.create(
            tenant=t, employee=org["emp_profile"], date=MON + timedelta(days=6), shift=org["night"]
        )
    login(api, "emp@acme.test")
    r = api.get(f"{BASE}/roster/my-week/", {"start": (MON + timedelta(days=3)).isoformat()})
    assert r.status_code == 200 and r.data["start"] == MON.isoformat()
    days = {d["date"]: d for d in r.data["days"]}
    assert len(days) == 7
    assert days["2025-06-02"]["shift"]["name"] == "General" and days["2025-06-02"]["day_type"] is None
    assert days["2025-06-07"]["day_type"] == "weekend" and days["2025-06-07"]["shift"] is None
    assert days["2025-06-08"]["shift"]["name"] == "Night" and days["2025-06-08"]["day_type"] is None
    today = api.get(f"{BASE}/today/").data
    assert len(today["week"]) == 7 and sum(d["is_today"] for d in today["week"]) == 1


# ---------------------------------------------------------------- import
def csv_file(text, name="punches.csv"):
    return SimpleUploadedFile(name, text.encode(), content_type="text/csv")


def upload(api, text, dry_run, expect=200, name="att.csv"):
    r = api.post(
        f"{BASE}/records/import/",
        {"file": csv_file(text, name), "dry_run": "true" if dry_run else "false"},
        format="multipart",
    )
    assert r.status_code == expect, r.content
    return r


def test_import_template(api, org):
    login(api, "hr@acme.test")
    r = api.get(f"{BASE}/records/import-template/")
    assert r.status_code == 200 and r["Content-Type"].startswith("text/csv")
    assert r.content.decode().splitlines()[0] == "employee_code,date,check_in,check_out"
    r = api.get(f"{BASE}/records/import-template/", {"kind": "punches"})
    assert r.content.decode().splitlines()[0] == "employee_code,timestamp"
    assert api.get(f"{BASE}/records/import-template/", {"kind": "xml"}).status_code == 400
    login(api, "emp@acme.test")
    assert api.get(f"{BASE}/records/import-template/").status_code == 403


def test_import_preview_then_commit(api, org):
    emp, emp2 = org["emp_profile"], org["emp2"]
    d1 = date.today() - timedelta(days=2)
    d2 = date.today() - timedelta(days=1)
    future = date.today() + timedelta(days=3)
    text = "\n".join(
        [
            "employee_code,date,check_in,check_out,extra",
            f"{emp.employee_code},{d1},09:00,18:30,x",
            f"{emp2.employee_code.lower()},{d2},09:40,",
            f"NOPE999,{d1},09:00,18:00,",
            f"{emp.employee_code},31/02/2025,09:00,18:00,",
            f"{emp.employee_code},{d2},9am,18:00,",
            f"{emp.employee_code},{future},09:00,18:00,",
            f"{emp.employee_code},{d1},,18:00,",
        ]
    )
    login(api, "hr@acme.test")
    r = upload(api, text, dry_run=True)
    assert r.data["kind"] == "daily" and r.data["dry_run"] is True
    assert r.data["summary"] == {"created": 2, "updated": 0, "error": 5}
    by_row = {x["row"]: x for x in r.data["results"]}
    assert by_row[2]["result"] == "created" and by_row[3]["result"] == "created"
    assert "Unknown employee" in by_row[4]["message"]
    assert "Invalid date" in by_row[5]["message"]
    assert "Invalid time" in by_row[6]["message"]
    assert "future" in by_row[7]["message"]
    assert "check_in" in by_row[8]["message"]
    with tenant_context(org["tenant"]):
        assert not AttendanceRecord.objects.exists()  # preview saves nothing

    r = upload(api, text, dry_run=False)
    assert r.data["summary"] == {"created": 2, "updated": 0, "error": 5}
    with tenant_context(org["tenant"]):
        rec = AttendanceRecord.objects.get(employee=emp, date=d1)
        assert (
            rec.source == "biometric" and rec.status == "present" and rec.worked_minutes == 9 * 60 + 30 - 60
        )
        open_day = AttendanceRecord.objects.get(employee=emp2, date=d2)
        assert open_day.check_in and open_day.check_out is None
        assert AuditLog.objects.filter(model="attendance.attendancerecord", action="create").exists()
    # importing again updates instead of duplicating
    r = upload(api, text, dry_run=False)
    assert r.data["summary"]["updated"] == 2 and r.data["summary"]["created"] == 0
    with tenant_context(org["tenant"]):
        assert AttendanceRecord.objects.count() == 2


def test_import_punches_and_bad_files(api, org):
    emp = org["emp_profile"]
    d = date.today() - timedelta(days=1)
    text = "\n".join(
        [
            "employee_code,timestamp",
            f"{emp.employee_code},{d} 18:10",
            f"{emp.employee_code},{d} 09:05",
            f"{emp.employee_code},{d} 13:00",
            f"{emp.employee_code},yesterday",
        ]
    )
    login(api, "hr@acme.test")
    r = upload(api, text, dry_run=False)
    assert r.data["kind"] == "punches"
    assert r.data["summary"] == {"created": 1, "updated": 0, "error": 1}
    with tenant_context(org["tenant"]):
        rec = AttendanceRecord.objects.get(employee=emp, date=d)
        assert rec.check_out - rec.check_in == timedelta(hours=9, minutes=5)

    r = upload(api, "name,when\nx,y\n", dry_run=True, expect=400)
    assert "Unrecognised columns" in r.data["errors"]["file"][0]
    r = upload(api, "", dry_run=True, expect=400)
    assert "file" in r.data["errors"]
    r = api.post(f"{BASE}/records/import/", {"dry_run": "true"}, format="multipart")
    assert r.status_code == 400 and "file" in r.data["errors"]
    r = api.post(
        f"{BASE}/records/import/",
        {"file": SimpleUploadedFile("x.csv", b"\xff\xfe\x00bad", content_type="text/csv")},
        format="multipart",
    )
    assert r.status_code == 400 and "UTF-8" in r.data["errors"]["file"][0]


def test_import_scoping(api, org):
    emp = org["emp_profile"]
    text = f"employee_code,date,check_in,check_out\n{emp.employee_code},{date.today() - timedelta(days=1)},09:00,18:00\n"
    for email in ("emp@acme.test", "mgr@acme.test"):
        login(api, email)
        upload(api, text, dry_run=True, expect=403)
    # another tenant's HR cannot reach tenant A employees by code (B only has EMP0001)
    other_code = org["other"].employee_code
    assert other_code != "EMP0001"
    tb, admin_b = make_tenant("Globex Inc", "globex")
    login(api, admin_b.email)
    r = upload(api, text.replace(emp.employee_code, other_code), dry_run=False)
    assert r.data["summary"]["error"] == 1 and "Unknown employee" in r.data["results"][0]["message"]
    with tenant_context(org["tenant"]):
        assert not AttendanceRecord.objects.exists()


# ---------------------------------------------------------------- roster change notices
def roster_notices(org, user):
    with tenant_context(org["tenant"]):
        return list(Notification.objects.filter(user=user, title__startswith="Your shift roster").order_by("created_at"))


def test_roster_changes_notify_affected_employees_once(api, org):
    emp, night = org["emp_profile"], org["night"]
    login(api, "mgr@acme.test")
    assign(api, [emp, org["emp2"]], night, skip=True)
    notes = roster_notices(org, org["emp"])
    assert len(notes) == 1
    assert "02 Jun to 06 Jun" in notes[0].title and notes[0].link == "/attendance"
    assert notes[0].body.splitlines()[0] == "Mon 02 Jun: Night" and len(notes[0].body.splitlines()) == 5

    assign(api, [emp], night, skip=True)  # nothing actually changes: no new notice
    assert len(roster_notices(org, org["emp"])) == 1

    r = api.post(
        f"{BASE}/roster/clear/",
        {"employees": [str(emp.pk)], "start_date": MON.isoformat(), "end_date": MON.isoformat()},
        format="json",
    )
    assert r.status_code == 200
    last = roster_notices(org, org["emp"])[-1]
    assert last.body == "Mon 02 Jun: back to your regular shift" and "(02 Jun)" in last.title
    assert roster_notices(org, org["mgr"]) == []  # the person making the change is never notified


# ---------------------------------------------------------------- night shift punches
def test_import_punches_keeps_night_shift_together(api, org):
    emp = org["emp_profile"]
    d = date.today() - timedelta(days=3)
    n1, n2 = d + timedelta(days=1), d + timedelta(days=2)
    text = "\n".join(
        [
            "employee_code,timestamp",
            f"{emp.employee_code},{d} 21:58",
            f"{emp.employee_code},{n1} 02:00",
            f"{emp.employee_code},{n1} 06:05",
            f"{emp.employee_code},{n1} 22:01",
            f"{emp.employee_code},{n2} 06:00",
        ]
    )
    with tenant_context(org["tenant"]):  # rostered on nights for both evenings
        for day in (d, n1):
            ShiftAssignment.objects.create(tenant=org["tenant"], employee=emp, date=day, shift=org["night"])
    login(api, "hr@acme.test")
    r = upload(api, text, dry_run=False)
    assert r.data["summary"] == {"created": 2, "updated": 0, "error": 0}, r.data["results"]
    assert [x["date"] for x in r.data["results"]] == [str(d), str(n1)]
    with tenant_context(org["tenant"]):
        first = AttendanceRecord.objects.get(employee=emp, date=d)
        second = AttendanceRecord.objects.get(employee=emp, date=n1)
        assert first.check_out - first.check_in == timedelta(hours=8, minutes=7)
        assert second.check_out - second.check_in == timedelta(hours=7, minutes=59)
        assert not AttendanceRecord.objects.filter(employee=emp, date=n2).exists()
