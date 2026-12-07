from datetime import date, timedelta

from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status as http
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.audit.mixins import record as audit
from apps.core.permissions import HasRole, IsTenantMember, Role
from apps.core.tenancy import get_current_tenant
from apps.core.utils import daterange, month_bounds
from apps.employees.models import Employee
from apps.employees.serializers import EmployeeLiteSerializer
from apps.employees.views import current_employee
from apps.notifications.models import Notification
from apps.notifications.services import approvers_for, notify
from apps.organization.models import Holiday, Shift

from . import importer, services
from .models import AttendanceRecord, RegularizationRequest, ShiftAssignment
from .serializers import (
    AttendanceImportSerializer,
    AttendanceRecordSerializer,
    CheckSerializer,
    DecisionSerializer,
    ManualAttendanceSerializer,
    RegularizationSerializer,
    RosterAssignSerializer,
    RosterRangeSerializer,
)

MAX_IMPORT_BYTES = 5 * 1024 * 1024

# Monthly summary: (response key, aggregate alias)
SUMMARY_FIELDS = (
    ("present", "present"),
    ("half_day", "half_day"),
    ("absent", "absent"),
    ("on_leave", "on_leave"),
    ("holiday", "holiday"),
    ("weekend", "weekend"),
    ("missing_checkout", "missing_checkout"),
    ("late", "late"),
    ("worked_minutes", "total_worked"),
    ("overtime_minutes", "ot_approved"),
    ("overtime_pending_minutes", "ot_pending"),
)


def client_ip(request):
    return request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")[0].strip() or request.META.get(
        "REMOTE_ADDR"
    )


def _month_params(request):
    today = timezone.localdate()
    try:
        y = int(request.query_params.get("year", today.year))
        m = int(request.query_params.get("month", today.month))
        date(y, m, 1)
    except (TypeError, ValueError):
        raise ValidationError({"detail": ["Invalid year/month."]})
    return y, m


class CheckInView(APIView):
    permission_classes = [IsTenantMember]
    serializer_class = CheckSerializer

    def post(self, request):
        emp = current_employee(request)
        if not emp:
            raise ValidationError({"detail": ["Your account is not linked to an employee profile."]})
        ser = CheckSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        rec = services.check_in(
            emp,
            request.tenant,
            ip=client_ip(request),
            note=d["note"],
            latitude=d.get("latitude"),
            longitude=d.get("longitude"),
            accuracy=d.get("accuracy"),
        )
        return Response(
            AttendanceRecordSerializer(rec, context={"request": request}).data, status=http.HTTP_201_CREATED
        )


class CheckOutView(APIView):
    permission_classes = [IsTenantMember]
    serializer_class = CheckSerializer

    def post(self, request):
        emp = current_employee(request)
        if not emp:
            raise ValidationError({"detail": ["Your account is not linked to an employee profile."]})
        ser = CheckSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        rec = services.check_out(
            emp,
            request.tenant,
            ip=client_ip(request),
            note=d["note"],
            latitude=d.get("latitude"),
            longitude=d.get("longitude"),
            accuracy=d.get("accuracy"),
        )
        return Response(AttendanceRecordSerializer(rec, context={"request": request}).data)


class TodayView(APIView):
    """My status for today: open check-in, record, server time."""

    permission_classes = [IsTenantMember]

    def get(self, request):
        emp = current_employee(request)
        geofence = services.geofence_mode(request.tenant)
        ip_restricted = bool(request.tenant.setting("attendance_ip_allowlist", []))
        if not emp:
            return Response(
                {
                    "employee": None,
                    "record": None,
                    "today": str(timezone.localdate()),
                    "geofence": geofence,
                    "ip_restricted": ip_restricted,
                    "week": [],
                }
            )
        today = services.local_today(request.tenant)
        rec = AttendanceRecord.objects.filter(employee=emp, date=today).select_related("shift").first()
        shift = services.shift_for(emp, request.tenant, today)
        return Response(
            {
                "today": str(today),
                "geofence": geofence,
                "ip_restricted": ip_restricted,
                "ip_allowed": services.ip_allowed(request.tenant, client_ip(request)),
                "week": services.my_week(emp, request.tenant, services.week_start(request.tenant, today)),
                "server_time": timezone.now(),
                "day_type": services.day_type(emp, today, request.tenant),
                "shift": {"name": shift.name, "start_time": shift.start_time, "end_time": shift.end_time}
                if shift
                else None,
                "record": AttendanceRecordSerializer(rec, context={"request": request}).data if rec else None,
                "can_check_in": rec is None or rec.check_in is None,
                "can_check_out": bool(rec and rec.check_in and not rec.check_out),
            }
        )


class AttendanceRecordViewSet(viewsets.ReadOnlyModelViewSet):
    """Records. Employees see their own; managers their team; HR everyone."""

    serializer_class = AttendanceRecordSerializer
    permission_classes = [IsTenantMember]
    filterset_fields = {
        "employee": ["exact"],
        "status": ["exact", "in"],
        "date": ["exact", "gte", "lte"],
        "employee__department": ["exact"],
        "is_late": ["exact"],
        "outside_geofence": ["exact"],
        "overtime_status": ["exact", "in"],
        "source": ["exact"],
    }
    ordering_fields = ("date", "check_in", "worked_minutes", "overtime_minutes")
    ordering = ("-date",)
    search_fields = ("employee__first_name", "employee__last_name", "employee__employee_code")

    def get_queryset(self):
        qs = AttendanceRecord.objects.select_related(
            "employee__designation", "employee__department", "shift", "overtime_approver"
        )
        role = request_role = self.request.membership.role
        if request_role in Role.STAFF:
            return qs
        me = current_employee(self.request)
        if not me:
            return qs.none()
        if role == Role.MANAGER:
            return qs.filter(Q(employee=me) | Q(employee_id__in=me.team_ids()))
        return qs.filter(employee=me)

    @action(detail=False, methods=["get"])
    def me(self, request):
        """My records for a month plus summary."""
        me = current_employee(request)
        if not me:
            return Response({"results": [], "summary": {}})
        y, m = _month_params(request)
        start, end = month_bounds(y, m)
        qs = (
            AttendanceRecord.objects.filter(employee=me, date__range=(start, end))
            .select_related("shift")
            .order_by("date")
        )
        return Response(
            {
                "results": AttendanceRecordSerializer(qs, many=True, context={"request": request}).data,
                "summary": summarize(qs),
            }
        )

    @action(detail=False, methods=["get"])
    def team(self, request):
        """Manager/HR: today's status for my direct reports (or whole org for HR with ?all=1)."""
        role = request.membership.role
        if role not in Role.APPROVERS:
            raise PermissionDenied()
        day = request.query_params.get("date")
        day = date.fromisoformat(day) if day else services.local_today(request.tenant)
        emps = Employee.objects.exclude(status=Employee.Status.EXITED).select_related(
            "designation", "department"
        )
        if not (role in Role.STAFF and request.query_params.get("all") == "1"):
            me = current_employee(request)
            emps = emps.filter(pk__in=me.team_ids()) if me else emps.none()
        recs = {
            r.employee_id: r
            for r in AttendanceRecord.objects.filter(date=day, employee__in=emps).select_related("shift")
        }
        rows = []
        for e in emps:
            r = recs.get(e.id)
            rows.append(
                {
                    "employee": EmployeeLiteSerializer(e, context={"request": request}).data,
                    "record": AttendanceRecordSerializer(r, context={"request": request}).data if r else None,
                    "status": r.status if r else ("not_marked"),
                }
            )
        return Response({"date": str(day), "results": rows})

    @action(detail=False, methods=["post"], permission_classes=[HasRole(Role.ADMIN, Role.HR)])
    def manual(self, request):
        ser = ManualAttendanceSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        emp = Employee.objects.filter(pk=d["employee"]).first()
        if not emp:
            raise ValidationError({"employee": ["Not found."]})
        rec = services.upsert_manual(
            emp,
            request.tenant,
            d["date"],
            d.get("check_in"),
            d.get("check_out"),
            status=d.get("status"),
            note=d.get("note", ""),
            actor=request.user,
        )
        audit(request, "update", rec, changes={"manual": {k: str(v) for k, v in d.items()}})
        return Response(AttendanceRecordSerializer(rec, context={"request": request}).data)

    # ------------------------------------------------------------ CSV / biometric import
    @action(
        detail=False,
        methods=["get"],
        url_path="import-template",
        permission_classes=[HasRole(Role.ADMIN, Role.HR)],
    )
    def import_template(self, request):
        """Sample CSV. ?kind=daily (default: one row per day) | punches (one row per punch)."""
        kind = request.query_params.get("kind", "daily")
        if kind not in importer.TEMPLATES:
            raise ValidationError({"kind": [f"Use one of: {', '.join(importer.TEMPLATES)}."]})
        resp = HttpResponse(importer.template_csv(kind), content_type="text/csv")
        resp["Content-Disposition"] = f'attachment; filename="attendance_import_{kind}.csv"'
        return resp

    @action(
        detail=False,
        methods=["post"],
        url_path="import",
        parser_classes=[MultiPartParser, FormParser],
        permission_classes=[HasRole(Role.ADMIN, Role.HR)],
    )
    def import_csv(self, request):
        """Upload a CSV. dry_run=true validates and previews; otherwise valid rows are saved.

        Rows that fail validation are reported per row and skipped; the rest are applied.
        """
        ser = AttendanceImportSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        f, dry_run = ser.validated_data["file"], ser.validated_data["dry_run"]
        if f.size > MAX_IMPORT_BYTES:
            raise ValidationError(
                {"file": [f"File is too large (max {MAX_IMPORT_BYTES // (1024 * 1024)} MB)."]}
            )
        try:
            text = f.read().decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ValidationError({"file": ["The file must be a UTF-8 encoded CSV."]})
        if not text.strip():
            raise ValidationError({"file": ["The file is empty."]})
        try:
            with transaction.atomic():
                result = importer.run_import(request.tenant, text, actor=request.user, dry_run=dry_run)
        except importer.CsvImportError as exc:
            raise ValidationError({"file": [str(exc)]})
        saved = result["summary"]["created"] + result["summary"]["updated"]
        if not dry_run and saved:
            audit(
                request,
                "create",
                "attendance.attendancerecord",
                changes={"import": {"file": f.name, "kind": result["kind"], **result["summary"]}},
                object_repr=f"Attendance import: {f.name} ({saved} rows)",
            )
        return Response(result)

    @action(detail=False, methods=["get"], permission_classes=[HasRole(Role.ADMIN, Role.HR, Role.MANAGER)])
    def summary(self, request):
        """Monthly per-employee counts (HR: everyone / filter by department; manager: team)."""
        y, m = _month_params(request)
        start, end = month_bounds(y, m)
        emps = Employee.objects.exclude(status=Employee.Status.EXITED).select_related(
            "department", "designation"
        )
        if request.membership.role == Role.MANAGER:
            me = current_employee(request)
            emps = emps.filter(pk__in=me.team_ids()) if me else emps.none()
        dept = request.query_params.get("department")
        if dept:
            emps = emps.filter(department_id=dept)
        agg = (
            AttendanceRecord.objects.filter(date__range=(start, end), employee__in=emps)
            .values("employee_id")
            .annotate(
                present=Count("id", filter=Q(status="present")),
                half_day=Count("id", filter=Q(status="half_day")),
                absent=Count("id", filter=Q(status="absent")),
                on_leave=Count("id", filter=Q(status="on_leave")),
                holiday=Count("id", filter=Q(status="holiday")),
                weekend=Count("id", filter=Q(status="weekend")),
                missing_checkout=Count("id", filter=Q(status="missing_checkout")),
                late=Count("id", filter=Q(is_late=True)),
                # aliases must not reuse a model field name, or later Sums see the aggregate
                total_worked=Sum("worked_minutes"),
                ot_approved=Sum("overtime_minutes", filter=Q(overtime_status="approved")),
                ot_pending=Sum("overtime_minutes", filter=Q(overtime_status="pending")),
            )
        )
        by_emp = {a["employee_id"]: a for a in agg}
        rows = []
        for e in emps:
            a = by_emp.get(e.id, {})
            rows.append(
                {
                    "employee": EmployeeLiteSerializer(e, context={"request": request}).data,
                    **{key: a.get(src, 0) or 0 for key, src in SUMMARY_FIELDS},
                }
            )
        return Response({"year": y, "month": m, "results": rows})

    # ------------------------------------------------------------ overtime
    @action(detail=False, methods=["get"], url_path="overtime")
    def overtime(self, request):
        """Overtime in my approval scope. ?status=pending (default) | approved | rejected | all."""
        role = request.membership.role
        if role not in Role.APPROVERS:
            return Response([])
        qs = self.get_queryset().filter(overtime_minutes__gt=0).order_by("-date")
        status = request.query_params.get("status", "pending")
        if status != "all":
            qs = qs.filter(overtime_status=status)
        me = current_employee(request)
        if role == Role.MANAGER:
            qs = qs.filter(employee_id__in=me.team_ids()) if me else qs.none()
        elif me:
            qs = qs.exclude(employee=me)
        return Response(AttendanceRecordSerializer(qs[:500], many=True, context={"request": request}).data)

    def _decide_overtime(self, request, approve: bool):
        rec = self.get_object()
        if not can_decide_for(request, rec.employee):
            raise PermissionDenied("Only the employee's manager or HR can decide overtime.")
        ser = DecisionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        rec = services.decide_overtime(rec, request.user, approve, ser.validated_data["note"])
        audit(request, "approve" if approve else "reject", rec, changes={"overtime": rec.overtime_status})
        if rec.employee.user_id:
            notify(
                rec.employee.user,
                kind=Notification.Kind.ATTENDANCE,
                link="/attendance",
                title=f"Overtime on {rec.date} {'approved' if approve else 'rejected'}",
                body=f"{rec.overtime_minutes} min. {rec.overtime_note}".strip(),
            )
        return Response(AttendanceRecordSerializer(rec, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="overtime-approve")
    def overtime_approve(self, request, pk=None):
        return self._decide_overtime(request, True)

    @action(detail=True, methods=["post"], url_path="overtime-reject")
    def overtime_reject(self, request, pk=None):
        return self._decide_overtime(request, False)


def can_decide_for(request, employee) -> bool:
    """Manager (anywhere up the chain) or HR/admin, never for yourself."""
    role = request.membership.role
    me = current_employee(request)
    if me and employee.pk == me.pk:
        return False
    if role in Role.STAFF:
        return True
    return bool(role == Role.MANAGER and me and employee.is_managed_by(me))


def summarize(qs):
    agg = qs.aggregate(
        present=Count("id", filter=Q(status="present")),
        half_day=Count("id", filter=Q(status="half_day")),
        absent=Count("id", filter=Q(status="absent")),
        on_leave=Count("id", filter=Q(status="on_leave")),
        holiday=Count("id", filter=Q(status="holiday")),
        weekend=Count("id", filter=Q(status="weekend")),
        missing_checkout=Count("id", filter=Q(status="missing_checkout")),
        late=Count("id", filter=Q(is_late=True)),
        worked_minutes=Sum("worked_minutes"),
        overtime_minutes=Sum("overtime_minutes", filter=Q(overtime_status="approved")),
    )
    agg["worked_minutes"] = agg["worked_minutes"] or 0
    agg["overtime_minutes"] = agg["overtime_minutes"] or 0
    return agg


class RegularizationViewSet(viewsets.ModelViewSet):
    serializer_class = RegularizationSerializer
    permission_classes = [IsTenantMember]
    http_method_names = ["get", "post", "head", "options"]
    filterset_fields = ("status", "employee", "date")
    ordering = ("-created_at",)

    def get_queryset(self):
        qs = RegularizationRequest.objects.select_related(
            "employee__designation", "employee__department", "approver"
        )
        role = self.request.membership.role
        if role in Role.STAFF:
            return qs
        me = current_employee(self.request)
        if not me:
            return qs.none()
        if role == Role.MANAGER:
            return qs.filter(Q(employee=me) | Q(employee_id__in=me.team_ids()))
        return qs.filter(employee=me)

    def perform_create(self, serializer):
        me = current_employee(self.request)
        if not me:
            raise ValidationError({"detail": ["Your account is not linked to an employee profile."]})
        d = serializer.validated_data
        if d["date"] > services.local_today(self.request.tenant):
            raise ValidationError({"date": ["Cannot regularize a future date."]})
        if RegularizationRequest.objects.filter(employee=me, date=d["date"], status="pending").exists():
            raise ValidationError({"date": ["A pending request already exists for this date."]})
        req = serializer.save(employee=me, tenant=get_current_tenant(), created_by=self.request.user)
        for u in approvers_for(me, self.request.tenant):
            notify(
                u,
                title=f"Attendance regularization from {me.full_name}",
                body=f"{req.date}: {req.reason[:140]}",
                kind=Notification.Kind.ATTENDANCE,
                link="/attendance/regularizations",
            )

    def _decide(self, request, pk, approve: bool):
        req = self.get_object()
        if req.status != RegularizationRequest.Status.PENDING:
            raise ValidationError({"detail": ["This request has already been decided."]})
        role = request.membership.role
        me = current_employee(request)
        if role not in Role.STAFF and not (role == Role.MANAGER and me and req.employee.is_managed_by(me)):
            raise PermissionDenied("Only the manager or HR can decide this request.")
        if me and req.employee_id == me.pk and role not in Role.STAFF:
            raise PermissionDenied("You cannot approve your own request.")
        ser = DecisionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        with transaction.atomic():
            req.status = (
                RegularizationRequest.Status.APPROVED if approve else RegularizationRequest.Status.REJECTED
            )
            req.approver, req.decided_at, req.decision_note = (
                request.user,
                timezone.now(),
                ser.validated_data["note"],
            )
            req.save()
            if approve:
                services.upsert_manual(
                    req.employee,
                    request.tenant,
                    req.date,
                    req.requested_check_in,
                    req.requested_check_out,
                    source=AttendanceRecord.Source.REGULARIZED,
                    note=f"Regularized: {req.reason[:200]}",
                    actor=request.user,
                )
        audit(request, "approve" if approve else "reject", req)
        if req.employee.user_id:
            notify(
                req.employee.user,
                kind=Notification.Kind.ATTENDANCE,
                link="/attendance",
                title=f"Regularization for {req.date} {'approved' if approve else 'rejected'}",
                body=req.decision_note,
            )
        return Response(RegularizationSerializer(req, context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        return self._decide(request, pk, True)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        return self._decide(request, pk, False)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        req = self.get_object()
        me = current_employee(request)
        if not me or req.employee_id != me.pk:
            raise PermissionDenied()
        if req.status != RegularizationRequest.Status.PENDING:
            raise ValidationError({"detail": ["Only pending requests can be cancelled."]})
        req.status = RegularizationRequest.Status.CANCELLED
        req.save(update_fields=["status", "updated_at"])
        return Response(RegularizationSerializer(req, context={"request": request}).data)

    @action(detail=False, methods=["get"])
    def pending(self, request):
        """Requests awaiting my decision."""
        role = request.membership.role
        if role not in Role.APPROVERS:
            return Response([])
        qs = self.get_queryset().filter(status="pending")
        me = current_employee(request)
        if role == Role.MANAGER:
            qs = qs.filter(employee_id__in=me.team_ids()) if me else qs.none()
        return Response(RegularizationSerializer(qs, many=True, context={"request": request}).data)


# ---------------------------------------------------------------- shift roster
def _shift_brief(shift):
    if shift is None:
        return None
    return {
        "id": str(shift.pk),
        "name": shift.name,
        "start_time": shift.start_time,
        "end_time": shift.end_time,
        "is_night_shift": shift.is_night_shift,
    }


def _date_param(request, name, default=None):
    value = request.query_params.get(name)
    if not value:
        return default
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValidationError({name: ["Use YYYY-MM-DD."]})


def roster_scope(request, write: bool = False):
    """Employees whose roster the caller may see (or, with write=True, change).

    Same rule as the rest of attendance: HR/admin everyone; managers everyone below them
    in the reporting chain; employees only themselves (read-only).
    """
    role = request.membership.role
    emps = Employee.objects.exclude(status=Employee.Status.EXITED)
    if role in Role.STAFF:
        return emps
    me = current_employee(request)
    if not me:
        return emps.none()
    if role == Role.MANAGER:
        return emps.filter(pk__in=me.team_ids())
    if write:
        raise PermissionDenied("Only HR or your manager can change the shift roster.")
    return emps.filter(pk=me.pk)


def _roster_snapshot(emps, start, end) -> dict:
    """{(employee_id, date): shift_id} for the rostered days in range."""
    rows = ShiftAssignment.objects.filter(
        employee_id__in=[e.pk for e in emps], date__range=(start, end)
    ).values_list("employee_id", "date", "shift_id")
    return {(eid, d): sh for eid, d, sh in rows}


def _notify_roster_change(request, emps, before: dict, after: dict, max_lines: int = 7):
    """Tell each employee whose roster actually changed which days changed and to what.

    One notification per employee per action, never to the person who made the change.
    """
    names = dict(Shift.objects.values_list("id", "name"))
    keys = set(before) | set(after)
    for emp in emps:
        if not emp.user_id or emp.user_id == request.user.pk:
            continue
        days = sorted(d for (eid, d) in keys if eid == emp.pk and before.get((eid, d)) != after.get((eid, d)))
        if not days:
            continue
        lines = []
        for d in days[:max_lines]:
            sid = after.get((emp.pk, d))
            lines.append(f"{d:%a %d %b}: {names.get(sid, 'shift') if sid else 'back to your regular shift'}")
        if len(days) > max_lines:
            lines.append(f"...and {len(days) - max_lines} more day(s)")
        span = f"{days[0]:%d %b}" if len(days) == 1 else f"{days[0]:%d %b} to {days[-1]:%d %b}"
        notify(
            emp.user,
            kind=Notification.Kind.ATTENDANCE,
            link="/attendance",
            title=f"Your shift roster changed ({span})",
            body="\n".join(lines),
        )


class RosterViewSet(viewsets.ViewSet):
    """Shift roster: who works which shift on which day.

    GET  /attendance/roster/?start=&end=&department=&location=&search=&employee=
    POST /attendance/roster/assign/     {employees, start_date, end_date, shift|null, skip_weekly_off}
    POST /attendance/roster/clear/      {employees?, start_date, end_date?}
    POST /attendance/roster/copy-week/  {employees?, start_date}  (copies the 7 days before)
    GET  /attendance/roster/my-week/?start=
    """

    permission_classes = [IsTenantMember]

    # ------------------------------------------------------------ read
    def list(self, request):
        tenant = request.tenant
        today = services.local_today(tenant)
        start = _date_param(request, "start", services.week_start(tenant, today))
        end = _date_param(request, "end", start + timedelta(days=6))
        services._check_range(start, end)

        emps = roster_scope(request).select_related("shift", "department", "designation")
        dept = request.query_params.get("department")
        if dept:
            emps = emps.filter(department_id=dept)
        loc = request.query_params.get("location")
        if loc:
            emps = emps.filter(location_id=loc)
        employee = request.query_params.get("employee")
        if employee:
            emps = emps.filter(pk=employee)
        for term in (request.query_params.get("search") or "").split()[:4]:
            emps = emps.filter(
                Q(first_name__icontains=term)
                | Q(last_name__icontains=term)
                | Q(employee_code__icontains=term)
            )
        emps = list(emps.order_by("first_name", "last_name", "employee_code")[:1000])

        assigned = {
            (a.employee_id, a.date): a
            for a in ShiftAssignment.objects.filter(
                employee_id__in=[e.pk for e in emps], date__range=(start, end)
            ).select_related("shift")
        }
        holidays = list(Holiday.objects.filter(date__range=(start, end), is_optional=False))
        shifts = list(Shift.objects.filter(is_active=True).order_by("name"))
        fallback = next((s for s in shifts if s.is_default), shifts[0] if shifts else None)
        tenant_week = tenant.setting("work_week", [0, 1, 2, 3, 4])
        days = list(daterange(start, end))

        rows = []
        for emp in emps:
            regular = emp.shift if emp.shift_id else fallback
            working = regular.effective_working_days(tenant) if regular else tenant_week
            hols = {h.date: h for h in holidays if h.location_id is None}
            if emp.location_id:
                hols.update({h.date: h for h in holidays if h.location_id == emp.location_id})
            cells = []
            for d in days:
                a = assigned.get((emp.pk, d))
                if d in hols:
                    kind, shift = "holiday", None
                elif a is not None:
                    kind, shift = "rostered", a.shift
                elif d.weekday() in working:
                    kind, shift = "regular", regular
                else:
                    kind, shift = "weekly_off", None
                cells.append(
                    {
                        "date": str(d),
                        "kind": kind,
                        "shift": _shift_brief(shift),
                        "holiday": hols[d].name if d in hols else None,
                        "assignment": {
                            "id": str(a.pk),
                            "shift": str(a.shift_id),
                            "shift_name": a.shift.name,
                            "note": a.note,
                        }
                        if a
                        else None,
                    }
                )
            rows.append(
                {
                    "employee": EmployeeLiteSerializer(emp, context={"request": request}).data,
                    "location": str(emp.location_id) if emp.location_id else None,
                    "regular_shift": _shift_brief(regular),
                    "working_days": working,
                    "days": cells,
                }
            )
        role = request.membership.role
        return Response(
            {
                "start": str(start),
                "end": str(end),
                "today": str(today),
                "week_start": int(tenant.setting("week_start", 0) or 0) % 7,
                "dates": [str(d) for d in days],
                "can_edit": role in Role.APPROVERS,
                "shifts": [
                    {
                        **_shift_brief(s),
                        "is_default": s.is_default,
                        "working_days": s.effective_working_days(tenant),
                    }
                    for s in shifts
                ],
                "results": rows,
            }
        )

    @action(detail=False, methods=["get"], url_path="my-week")
    def my_week(self, request):
        """The caller's own schedule + attendance for the week containing ?start (default: this week)."""
        tenant = request.tenant
        start = services.week_start(tenant, _date_param(request, "start", services.local_today(tenant)))
        me = current_employee(request)
        days = services.my_week(me, tenant, start) if me else []
        return Response({"start": str(start), "end": str(start + timedelta(days=6)), "days": days})

    # ------------------------------------------------------------ write
    def _employees(self, request, ids, allow_all=False) -> list:
        scope = roster_scope(request, write=True)
        if not ids:
            if allow_all:
                return list(scope)
            raise ValidationError({"employees": ["Select at least one employee."]})
        wanted = set(ids)
        found = list(scope.filter(pk__in=wanted))
        missing = wanted - {e.pk for e in found}
        if missing:
            if Employee.objects.filter(pk__in=missing).exclude(status=Employee.Status.EXITED).exists():
                raise PermissionDenied("You can only change the roster of employees in your team.")
            raise ValidationError({"employees": [f"{len(missing)} employee(s) not found."]})
        return found

    def _audit(self, request, action_name, changes, summary):
        audit(request, action_name, "attendance.shiftassignment", changes=changes, object_repr=summary)

    @action(detail=False, methods=["post"])
    def assign(self, request):
        ser = RosterAssignSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        emps = self._employees(request, d["employees"])
        shift = None
        if d["shift"]:
            shift = Shift.objects.filter(pk=d["shift"], is_active=True).first()
            if shift is None:
                raise ValidationError({"shift": ["Shift not found or inactive."]})
        before = _roster_snapshot(emps, d["start_date"], d["end_date"])
        result = services.assign_shift(
            request.tenant,
            emps,
            d["start_date"],
            d["end_date"],
            shift,
            actor=request.user,
            skip_weekly_off=d["skip_weekly_off"],
        )
        self._audit(
            request,
            "update" if shift else "delete",
            {
                "roster": "assign" if shift else "clear",
                "shift": str(shift.pk) if shift else None,
                "start_date": str(d["start_date"]),
                "end_date": str(d["end_date"]),
                "skip_weekly_off": d["skip_weekly_off"],
                "employees": [str(e.pk) for e in emps],
                **result,
            },
            f"Roster: {shift.name if shift else 'cleared'} for {len(emps)} employee(s), "
            f"{d['start_date']} to {d['end_date']}",
        )
        _notify_roster_change(request, emps, before, _roster_snapshot(emps, d["start_date"], d["end_date"]))
        return Response(result)

    @action(detail=False, methods=["post"])
    def clear(self, request):
        ser = RosterRangeSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        start, end = d["start_date"], d.get("end_date") or d["start_date"]
        emps = self._employees(request, d.get("employees"), allow_all=True)
        before = _roster_snapshot(emps, start, end)
        cleared = services.clear_roster(request.tenant, emps, start, end)
        self._audit(
            request,
            "delete",
            {
                "roster": "clear",
                "start_date": str(start),
                "end_date": str(end),
                "employees": [str(e.pk) for e in emps],
                "cleared": cleared,
            },
            f"Roster cleared for {len(emps)} employee(s), {start} to {end}",
        )
        _notify_roster_change(request, emps, before, {})
        return Response({"assigned": 0, "cleared": cleared})

    @action(detail=False, methods=["post"], url_path="copy-week")
    def copy_week(self, request):
        ser = RosterRangeSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        target = d["start_date"]
        emps = self._employees(request, d.get("employees"), allow_all=True)
        target_end = target + timedelta(days=6)
        before = _roster_snapshot(emps, target, target_end)
        result = services.copy_week(request.tenant, emps, target, actor=request.user)
        self._audit(
            request,
            "update",
            {
                "roster": "copy_week",
                "target_start": str(target),
                "employees": [str(e.pk) for e in emps],
                **result,
            },
            f"Roster copied to week of {target} for {len(emps)} employee(s)",
        )
        _notify_roster_change(request, emps, before, _roster_snapshot(emps, target, target_end))
        return Response(result)
