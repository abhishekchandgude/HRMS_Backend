import io
from decimal import Decimal

from django.db.models import OuterRef, Q, Subquery
from django.http import HttpResponse
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.audit.mixins import AuditMixin, diff, snapshot
from apps.audit.mixins import record as audit
from apps.core.mixins import TenantCreateMixin
from apps.core.permissions import HasRole, IsTenantMember, Role
from apps.core.utils import month_bounds
from apps.employees.models import BankDetail, Employee
from apps.employees.serializers import EmployeeLiteSerializer
from apps.employees.views import current_employee

from . import services
from .models import PayRun, Payslip, SalaryComponent, SalaryStructure
from .serializers import (
    MONTHS,
    AdjustmentsSerializer,
    MarkPaidSerializer,
    PayrollConfigSerializer,
    PayRunSerializer,
    PayslipListSerializer,
    PayslipSerializer,
    SalaryComponentSerializer,
    SalaryStructureSerializer,
    SuggestSerializer,
)

STAFF = HasRole(Role.ADMIN, Role.HR)
VISIBLE_RUN_STATUSES = (PayRun.Status.PROCESSED, PayRun.Status.PAID)


def is_staff(request) -> bool:
    return request.membership.role in Role.STAFF


def current_structure_ids(tenant, employee_ids=None) -> set[str]:
    """Ids of the structure in force today for each employee (latest effective_from <= today)."""
    today = services.local_today(tenant)
    latest = (
        SalaryStructure.objects.filter(employee=OuterRef("pk"), effective_from__lte=today)
        .order_by("-effective_from", "-created_at")
        .values("pk")[:1]
    )
    qs = Employee.objects.all()
    if employee_ids is not None:
        qs = qs.filter(pk__in=employee_ids)
    return {str(x) for x in qs.annotate(cur=Subquery(latest)).values_list("cur", flat=True) if x}


# ------------------------------------------------------------------ settings
class PayrollSettingsView(APIView):
    permission_classes = [STAFF]

    def get(self, request):
        cfg = services.get_config(request.tenant)
        services.ensure_components(request.tenant)
        return Response(PayrollConfigSerializer(cfg, context={"request": request}).data)

    def patch(self, request):
        cfg = services.get_config(request.tenant)
        before = snapshot(cfg)
        ser = PayrollConfigSerializer(cfg, data=request.data, partial=True, context={"request": request})
        ser.is_valid(raise_exception=True)
        cfg = ser.save()
        audit(request, "update", cfg, changes=diff(before, snapshot(cfg)), object_repr="Payroll settings")
        return Response(PayrollConfigSerializer(cfg, context={"request": request}).data)

    put = patch


# ------------------------------------------------------------------ components
class SalaryComponentViewSet(AuditMixin, TenantCreateMixin, viewsets.ModelViewSet):
    serializer_class = SalaryComponentSerializer
    permission_classes = [STAFF]
    filterset_fields = ("kind", "is_active")
    pagination_class = None

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)  # authentication and permissions first
        # Seed Basic / HRA / Special before any action, so a custom component created
        # first does not stop the statutory defaults from ever being seeded.
        services.ensure_components(request.tenant)

    def get_queryset(self):
        return SalaryComponent.objects.all()

    def perform_destroy(self, instance):
        if instance.code == services.BASIC:
            raise ValidationError(
                {"detail": ["Basic is required by statutory rules; deactivate it instead."]}
            )
        used = SalaryStructure.objects.filter(lines__contains=[{"component": str(instance.pk)}]).exists()
        if used:
            instance.is_active = False
            instance.save(update_fields=["is_active", "updated_at"])
        else:
            super().perform_destroy(instance)


# ------------------------------------------------------------------ structures
class SalaryStructureViewSet(AuditMixin, TenantCreateMixin, viewsets.ModelViewSet):
    """Admin/HR manage every structure. Everyone else (managers included) sees only their own."""

    serializer_class = SalaryStructureSerializer
    permission_classes = [IsTenantMember]
    filterset_fields = ("employee",)
    ordering = ("-effective_from",)

    def get_permissions(self):
        if self.action in ("create", "update", "partial_update", "destroy", "suggest", "employees"):
            return [STAFF()]
        return super().get_permissions()

    def get_queryset(self):
        qs = SalaryStructure.objects.select_related("employee__designation", "employee__department")
        if is_staff(self.request):
            return qs
        me = current_employee(self.request)
        return qs.filter(employee=me) if me else qs.none()

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        if getattr(self.request, "tenant", None) is not None and self.action in ("list", "retrieve", "me"):
            ctx["current_ids"] = current_structure_ids(self.request.tenant)
        return ctx

    @action(detail=False, methods=["get"])
    def me(self, request):
        me = current_employee(request)
        if not me:
            return Response({"current": None, "history": [], "currency": request.tenant.currency})
        history = list(SalaryStructure.objects.filter(employee=me).order_by("-effective_from"))
        ctx = self.get_serializer_context()
        data = SalaryStructureSerializer(history, many=True, context=ctx).data
        current = next((d for d in data if d["is_current"]), None)
        return Response({"current": current, "history": data, "currency": request.tenant.currency})

    @action(detail=False, methods=["post"])
    def suggest(self, request):
        ser = SuggestSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        return Response(services.suggest_structure(request.tenant, ser.validated_data["annual_ctc"]))

    @action(detail=False, methods=["get"])
    def employees(self, request):
        """Employees with their current CTC, for the HR 'Salary structures' list."""
        today = services.local_today(request.tenant)
        cur = SalaryStructure.objects.filter(employee=OuterRef("pk"), effective_from__lte=today).order_by(
            "-effective_from", "-created_at"
        )
        qs = (
            Employee.objects.exclude(status=Employee.Status.EXITED)
            .select_related("designation", "department")
            .annotate(
                ctc=Subquery(cur.values("annual_ctc")[:1]),
                ctc_from=Subquery(cur.values("effective_from")[:1]),
                structure_id=Subquery(cur.values("pk")[:1]),
            )
            .order_by("first_name", "last_name")
        )
        search = request.query_params.get("search", "").strip()
        if search:
            qs = qs.filter(
                Q(first_name__icontains=search)
                | Q(last_name__icontains=search)
                | Q(employee_code__icontains=search)
            )
        missing = request.query_params.get("missing")
        if missing == "1":
            qs = qs.filter(structure_id__isnull=True)
        page = self.paginate_queryset(qs)
        rows = [
            {
                "employee": EmployeeLiteSerializer(e, context={"request": request}).data,
                "annual_ctc": e.ctc,
                "effective_from": e.ctc_from,
                "structure_id": str(e.structure_id) if e.structure_id else None,
            }
            for e in page
        ]
        return self.get_paginated_response(rows)


# ------------------------------------------------------------------ pay runs
class PayRunViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = PayRunSerializer
    permission_classes = [STAFF]
    filterset_fields = ("status", "year")

    def get_queryset(self):
        return PayRun.objects.all()

    def create(self, request, *args, **kwargs):
        ser = PayRunSerializer(data=request.data, context={"request": request})
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        run, summary = services.create_run(
            request.tenant, d["year"], d["month"], actor=request.user, notes=d.get("notes", "")
        )
        audit(request, "create", run, changes={"computed": summary["computed"]})
        data = PayRunSerializer(run, context={"request": request}).data
        data["summary"] = summary
        return Response(data, status=201)

    def perform_destroy(self, instance):
        if instance.status != PayRun.Status.DRAFT:
            raise ValidationError({"detail": ["Only draft pay runs can be deleted."]})
        repr_ = str(instance)
        instance.delete()
        audit(self.request, "delete", instance, object_repr=repr_)

    def _respond(self, run, extra=None):
        data = PayRunSerializer(run, context={"request": self.request}).data
        if extra:
            data.update(extra)
        return Response(data)

    @action(detail=True, methods=["post"])
    def recalculate(self, request, pk=None):
        run = self.get_object()
        summary = services.compute_run(run, request.tenant, request.user)
        audit(request, "update", run, changes={"recalculated": summary["computed"]})
        run.refresh_from_db()
        return self._respond(run, {"summary": summary})

    @action(detail=True, methods=["post"])
    def process(self, request, pk=None):
        run = services.process_run(self.get_object())
        audit(request, "update", run, changes={"status": {"from": "draft", "to": "processed"}})
        return self._respond(run)

    @action(detail=True, methods=["post"], url_path="mark-paid")
    def mark_paid(self, request, pk=None):
        ser = MarkPaidSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        run = services.mark_paid(self.get_object(), ser.validated_data["payment_date"])
        audit(
            request,
            "update",
            run,
            changes={"status": {"from": "processed", "to": "paid"}, "payment_date": str(run.payment_date)},
        )
        return self._respond(run)

    @action(detail=True, methods=["get"])
    def payslips(self, request, pk=None):
        run = self.get_object()
        qs = run.payslips.select_related("employee__designation", "employee__department", "run")
        search = request.query_params.get("search", "").strip()
        if search:
            qs = qs.filter(
                Q(employee__first_name__icontains=search)
                | Q(employee__last_name__icontains=search)
                | Q(employee__employee_code__icontains=search)
            )
        return Response(PayslipListSerializer(qs, many=True, context={"request": request}).data)

    @action(detail=True, methods=["get"], url_path="bank-export")
    def bank_export(self, request, pk=None):
        run = self.get_object()
        slips = list(run.payslips.select_related("employee").order_by("employee__first_name"))
        banks = {
            b.employee_id: b
            for b in BankDetail.objects.filter(employee_id__in=[s.employee_id for s in slips])
        }
        headers = [
            "Employee code",
            "Employee",
            "Account holder",
            "Bank",
            "Account number",
            "IFSC / SWIFT",
            f"Net pay ({request.tenant.currency})",
            "Remarks",
        ]
        rows = []
        for s in slips:
            b = banks.get(s.employee_id)
            rows.append(
                [
                    s.employee.employee_code,
                    s.employee.full_name,
                    b.account_holder if b else "",
                    b.bank_name if b else "",
                    b.account_number if b else "",
                    b.ifsc_or_swift if b else "",
                    s.net_pay,
                    "" if b else "Bank details missing",
                ]
            )
        rows.append(["", "Total", "", "", "", "", sum((s.net_pay for s in slips), Decimal("0")), ""])
        audit(request, "other", run, changes={"export": True}, object_repr=f"Bank transfer sheet {run}")
        return xlsx(
            f"bank-transfer-{run.year}-{run.month:02d}", "Bank transfer", headers, rows, money_cols={6}
        )

    @action(detail=True, methods=["get"], url_path="register-export")
    def register_export(self, request, pk=None):
        run = self.get_object()
        slips = list(run.payslips.select_related("employee").order_by("employee__first_name"))
        earn_cols, ded_cols, er_cols = {}, {}, {}
        for s in slips:
            for x in s.lines:
                (earn_cols if x["kind"] == "earning" else ded_cols).setdefault(_col_key(x), x["name"])
            for x in s.employer_lines:
                er_cols.setdefault(x["code"], x["name"])
        headers = [
            "Employee code",
            "Employee",
            "Department",
            "Designation",
            "Days in month",
            "Days employed",
            "LOP days",
            "Paid days",
        ]
        headers += list(earn_cols.values()) + ["Gross earnings"]
        headers += list(ded_cols.values()) + ["Total deductions", "Net pay"]
        headers += list(er_cols.values()) + ["Employer contributions"]
        money_start = 8
        rows = []
        for s in slips:
            info = s.employee_info or {}
            amounts: dict[str, Decimal] = {}
            for x in s.lines:
                k = _col_key(x)
                amounts[k] = amounts.get(k, Decimal("0")) + Decimal(str(x["amount"]))
            er = {x["code"]: Decimal(str(x["amount"])) for x in s.employer_lines}
            row = [
                s.employee.employee_code,
                s.employee.full_name,
                info.get("department", ""),
                info.get("designation", ""),
                s.days_in_month,
                s.working_days,
                s.lop_days,
                s.paid_days,
            ]
            row += [amounts.get(k, Decimal("0")) for k in earn_cols] + [s.gross_earnings]
            row += [amounts.get(k, Decimal("0")) for k in ded_cols] + [s.total_deductions, s.net_pay]
            row += [er.get(k, Decimal("0")) for k in er_cols] + [s.employer_contributions]
            rows.append(row)
        if rows:
            total = ["", "Total", "", "", "", "", "", ""]
            for i in range(money_start, len(headers)):
                total.append(sum((r[i] for r in rows), Decimal("0")))
            rows.append(total)
        audit(request, "other", run, changes={"export": True}, object_repr=f"Payroll register {run}")
        return xlsx(
            f"payroll-register-{run.year}-{run.month:02d}",
            f"{MONTHS[run.month - 1]} {run.year}",
            headers,
            rows,
            money_cols=set(range(money_start, len(headers))),
        )


def _col_key(line) -> str:
    """Adjustments are grouped by name (Bonus, Recovery...) rather than their per-slip ADJn code."""
    if line.get("adjustment"):
        return f"ADJ:{line['kind']}:{line['name'].split(' - ')[0]}"
    return line["code"]


def xlsx(
    filename: str, sheet: str, headers: list[str], rows: list[list], money_cols=frozenset()
) -> HttpResponse:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = sheet[:30]
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True)
    for r in rows:
        ws.append([float(v) if isinstance(v, Decimal) else v for v in r])
    for col in money_cols:
        for cell in ws.iter_cols(min_col=col + 1, max_col=col + 1, min_row=2):
            for c in cell:
                c.number_format = "#,##0.00"
    if rows:
        for c in ws[ws.max_row]:
            c.font = Font(bold=True)
    for i, h in enumerate(headers, start=1):
        ws.column_dimensions[get_column_letter(i)].width = max(12, min(36, len(str(h)) + 4))
    ws.freeze_panes = "C2"
    buf = io.BytesIO()
    wb.save(buf)
    resp = HttpResponse(
        buf.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    resp["Content-Disposition"] = f'attachment; filename="{filename}.xlsx"'
    return resp


# ------------------------------------------------------------------ payslips
class PayslipViewSet(viewsets.ReadOnlyModelViewSet):
    """HR see every payslip. Everyone else sees only their own, once the run is processed."""

    permission_classes = [IsTenantMember]
    filterset_fields = ("run", "employee")

    def get_serializer_class(self):
        return PayslipListSerializer if self.action == "list" else PayslipSerializer

    def get_queryset(self):
        qs = Payslip.objects.select_related("run", "employee__designation", "employee__department").order_by(
            "-run__year", "-run__month", "employee__first_name"
        )
        if is_staff(self.request):
            return qs
        me = current_employee(self.request)
        if not me:
            return qs.none()
        return qs.filter(employee=me, run__status__in=VISIBLE_RUN_STATUSES)

    @action(detail=False, methods=["get"])
    def me(self, request):
        me = current_employee(request)
        tenant = request.tenant
        if not me:
            return Response({"results": [], "ytd": None, "currency": tenant.currency})
        qs = (
            Payslip.objects.filter(employee=me, run__status__in=VISIBLE_RUN_STATUSES)
            .select_related("run", "employee__designation", "employee__department")
            .order_by("-run__year", "-run__month")
        )
        slips = list(qs)
        fy = request.query_params.get("fy")
        try:
            anchor_year = int(fy) if fy else None
        except ValueError:
            raise ValidationError({"fy": ["Invalid year."]})
        if anchor_year:
            anchor = month_bounds(anchor_year, services.fy_start_month(tenant))[0]
        elif slips:
            anchor = month_bounds(slips[0].run.year, slips[0].run.month)[0]
        else:
            anchor = services.local_today(tenant)
        start, end, label = services.fy_bounds(tenant, anchor)
        in_fy = [s for s in slips if start <= month_bounds(s.run.year, s.run.month)[0] <= end]
        ytd = {
            "label": label,
            "from": start,
            "to": end,
            "count": len(in_fy),
            "gross": sum((s.gross_earnings for s in in_fy), Decimal("0")),
            "deductions": sum((s.total_deductions for s in in_fy), Decimal("0")),
            "net": sum((s.net_pay for s in in_fy), Decimal("0")),
            "tds": sum((s.line_amount("TDS") for s in in_fy), Decimal("0")),
            "pf": sum((s.line_amount("PF") for s in in_fy), Decimal("0")),
        }
        data = PayslipListSerializer(slips, many=True, context={"request": request}).data
        return Response({"results": data, "ytd": ytd, "currency": tenant.currency})

    @action(detail=True, methods=["post"], permission_classes=[STAFF])
    def adjustments(self, request, pk=None):
        slip = self.get_object()
        if slip.run.is_locked:
            raise ValidationError({"detail": ["This pay run is paid and locked."]})
        ser = AdjustmentsSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        before = {"adjustments": slip.adjustments, "lop_override": str(slip.lop_override)}
        slip.adjustments = services.clean_adjustments(ser.validated_data["adjustments"])
        if "lop_override" in ser.validated_data:
            slip.lop_override = ser.validated_data["lop_override"]
        slip = services.recompute_payslip(slip, request.tenant)
        audit(
            request,
            "update",
            slip,
            changes={
                "before": before,
                "after": {"adjustments": slip.adjustments, "lop_override": str(slip.lop_override)},
            },
            object_repr=f"Payslip {slip.employee.full_name} {slip.run}",
        )
        return Response(PayslipSerializer(slip, context={"request": request}).data)

    def retrieve(self, request, *args, **kwargs):
        obj = self.get_object()
        if not is_staff(request):
            me = current_employee(request)
            if not me or obj.employee_id != me.pk:
                raise PermissionDenied()
        return Response(PayslipSerializer(obj, context={"request": request}).data)
