"""HR reports with JSON and XLSX output. `?format=xlsx` downloads a workbook."""

import io
from datetime import date

from django.conf import settings
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.attendance.models import AttendanceRecord
from apps.core.permissions import HasRole, Role
from apps.core.utils import month_bounds
from apps.employees.models import Employee
from apps.employees.views import current_employee
from apps.leave.models import LeaveBalance, LeaveRequest


def xlsx_response(title: str, headers: list[str], rows: list[list]) -> HttpResponse:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = title[:30]
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True)
    for r in rows[: settings.HRMS["MAX_EXPORT_ROWS"]]:
        ws.append(r)
    for i, h in enumerate(headers, start=1):
        ws.column_dimensions[get_column_letter(i)].width = max(12, min(40, len(str(h)) + 4))
    buf = io.BytesIO()
    wb.save(buf)
    resp = HttpResponse(
        buf.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    resp["Content-Disposition"] = f'attachment; filename="{title}.xlsx"'
    return resp


def _ym(request):
    today = timezone.localdate()
    try:
        y, m = (
            int(request.query_params.get("year", today.year)),
            int(request.query_params.get("month", today.month)),
        )
        date(y, m, 1)
    except (TypeError, ValueError):
        raise ValidationError({"detail": ["Invalid year/month."]})
    return y, m


class ReportView(APIView):
    permission_classes = [HasRole(Role.ADMIN, Role.HR, Role.MANAGER)]
    title = "report"
    headers: list[str] = []

    def scoped_employees(self, request):
        qs = Employee.objects.select_related("department", "designation", "location", "manager")
        if request.query_params.get("include_exited") != "1":
            qs = qs.exclude(status=Employee.Status.EXITED)
        if request.membership.role == Role.MANAGER:
            me = current_employee(request)
            qs = qs.filter(manager=me) if me else qs.none()
        for f in ("department", "location", "designation", "status"):
            v = request.query_params.get(f)
            if v:
                qs = qs.filter(**{f"{f}_id" if f != "status" else f: v})
        return qs

    def rows(self, request):  # -> (headers, rows, meta)
        raise NotImplementedError

    def get(self, request):
        headers, rows, meta = self.rows(request)
        if (request.query_params.get("format") or request.query_params.get("export")) == "xlsx":
            return xlsx_response(self.title, headers, rows)
        return Response({"headers": headers, "rows": rows, **meta})


class HeadcountReport(ReportView):
    title = "headcount"

    def rows(self, request):
        emps = self.scoped_employees(request)
        by_dept = emps.values("department__name").annotate(n=Count("id")).order_by("-n")
        by_status = emps.values("status").annotate(n=Count("id"))
        by_type = emps.values("employment_type").annotate(n=Count("id"))
        by_loc = emps.values("location__name").annotate(n=Count("id")).order_by("-n")
        rows = [["Department", d["department__name"] or "Unassigned", d["n"]] for d in by_dept]
        rows += [["Status", s["status"], s["n"]] for s in by_status]
        rows += [["Employment type", t["employment_type"], t["n"]] for t in by_type]
        rows += [["Location", loc["location__name"] or "Unassigned", loc["n"]] for loc in by_loc]
        return ["Dimension", "Value", "Employees"], rows, {"total": emps.count()}


class EmployeeDirectoryReport(ReportView):
    title = "employees"

    def rows(self, request):
        emps = self.scoped_employees(request).order_by("employee_code")
        rows = [
            [
                e.employee_code,
                e.full_name,
                e.work_email,
                e.phone,
                e.department.name if e.department else "",
                e.designation.title if e.designation else "",
                e.location.name if e.location else "",
                e.manager.full_name if e.manager else "",
                e.get_employment_type_display(),
                e.get_status_display(),
                e.date_joined.isoformat() if e.date_joined else "",
            ]
            for e in emps
        ]
        return (
            [
                "Code",
                "Name",
                "Work email",
                "Phone",
                "Department",
                "Designation",
                "Location",
                "Manager",
                "Type",
                "Status",
                "Joined",
            ],
            rows,
            {"total": len(rows)},
        )


class AttendanceMonthlyReport(ReportView):
    title = "attendance_monthly"

    def rows(self, request):
        y, m = _ym(request)
        start, end = month_bounds(y, m)
        emps = list(self.scoped_employees(request).order_by("employee_code"))
        agg = (
            AttendanceRecord.objects.filter(date__range=(start, end), employee__in=emps)
            .values("employee_id")
            .annotate(
                present=Count("id", filter=Q(status="present")),
                half=Count("id", filter=Q(status="half_day")),
                absent=Count("id", filter=Q(status="absent")),
                leave=Count("id", filter=Q(status="on_leave")),
                holiday=Count("id", filter=Q(status="holiday")),
                weekend=Count("id", filter=Q(status="weekend")),
                missing=Count("id", filter=Q(status="missing_checkout")),
                late=Count("id", filter=Q(is_late=True)),
                minutes=Sum("worked_minutes"),
            )
        )
        by = {a["employee_id"]: a for a in agg}
        rows = []
        for e in emps:
            a = by.get(e.id, {})
            rows.append(
                [
                    e.employee_code,
                    e.full_name,
                    e.department.name if e.department else "",
                    a.get("present", 0),
                    a.get("half", 0),
                    a.get("absent", 0),
                    a.get("leave", 0),
                    a.get("holiday", 0),
                    a.get("weekend", 0),
                    a.get("missing", 0),
                    a.get("late", 0),
                    round((a.get("minutes") or 0) / 60, 1),
                ]
            )
        return (
            [
                "Code",
                "Name",
                "Department",
                "Present",
                "Half day",
                "Absent",
                "On leave",
                "Holiday",
                "Weekly off",
                "Missing check-out",
                "Late days",
                "Hours worked",
            ],
            rows,
            {"year": y, "month": m},
        )


class AttendanceDailyReport(ReportView):
    title = "attendance_daily"

    def rows(self, request):
        d = request.query_params.get("date")
        day = date.fromisoformat(d) if d else timezone.localdate()
        emps = list(self.scoped_employees(request).order_by("employee_code"))
        recs = {r.employee_id: r for r in AttendanceRecord.objects.filter(date=day, employee__in=emps)}
        rows = []
        for e in emps:
            r = recs.get(e.id)
            rows.append(
                [
                    e.employee_code,
                    e.full_name,
                    e.department.name if e.department else "",
                    r.get_status_display() if r else "Not marked",
                    r.check_in.isoformat(timespec="minutes") if r and r.check_in else "",
                    r.check_out.isoformat(timespec="minutes") if r and r.check_out else "",
                    round(r.worked_minutes / 60, 1) if r else 0,
                    r.late_minutes if r else 0,
                ]
            )
        return (
            ["Code", "Name", "Department", "Status", "Check-in", "Check-out", "Hours", "Late (min)"],
            rows,
            {"date": str(day)},
        )


class LeaveSummaryReport(ReportView):
    title = "leave_summary"

    def rows(self, request):
        year = request.query_params.get("year")
        from apps.leave.services import leave_year_for, local_today

        year = int(year) if year else leave_year_for(request.tenant, local_today(request.tenant))
        emps = list(self.scoped_employees(request).order_by("employee_code"))
        bals = LeaveBalance.objects.filter(year=year, employee__in=emps).select_related(
            "leave_type", "employee__department"
        )
        rows = [
            [
                b.employee.employee_code,
                b.employee.full_name,
                b.employee.department.name if b.employee.department else "",
                b.leave_type.name,
                float(b.opening),
                float(b.accrued),
                float(b.adjusted),
                float(b.used),
                float(b.pending),
                float(b.available),
            ]
            for b in bals.order_by("employee__employee_code", "leave_type__name")
        ]
        return (
            [
                "Code",
                "Name",
                "Department",
                "Leave type",
                "Opening",
                "Accrued",
                "Adjusted",
                "Used",
                "Pending",
                "Available",
            ],
            rows,
            {"year": year},
        )


class LeaveRequestsReport(ReportView):
    title = "leave_requests"

    def rows(self, request):
        emps = self.scoped_employees(request)
        qs = LeaveRequest.objects.filter(employee__in=emps).select_related(
            "employee", "leave_type", "approver"
        )
        for f in ("status", "leave_type"):
            v = request.query_params.get(f)
            if v:
                qs = qs.filter(**{f"{f}_id" if f == "leave_type" else f: v})
        s, e = request.query_params.get("from"), request.query_params.get("to")
        if s:
            qs = qs.filter(end_date__gte=s)
        if e:
            qs = qs.filter(start_date__lte=e)
        rows = [
            [
                r.employee.employee_code,
                r.employee.full_name,
                r.leave_type.name,
                r.start_date.isoformat(),
                r.end_date.isoformat(),
                float(r.days),
                r.get_status_display(),
                r.approver.full_name if r.approver else "",
                r.created_at.date().isoformat(),
                r.reason[:200],
            ]
            for r in qs.order_by("-start_date")[: settings.HRMS["MAX_EXPORT_ROWS"]]
        ]
        return (
            [
                "Code",
                "Name",
                "Leave type",
                "From",
                "To",
                "Days",
                "Status",
                "Approver",
                "Applied on",
                "Reason",
            ],
            rows,
            {"total": len(rows)},
        )
