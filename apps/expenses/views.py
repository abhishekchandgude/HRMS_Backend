from datetime import date

from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncMonth
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from apps.audit.mixins import AuditMixin
from apps.audit.mixins import record as audit
from apps.core.files import file_response
from apps.core.mixins import TenantCreateMixin
from apps.core.permissions import HasRole, IsTenantMember, ReadAnyWriteStaff, Role
from apps.employees.views import current_employee

from . import services
from .models import ExpenseCategory, ExpenseClaim, ExpenseItem
from .serializers import (
    DecisionSerializer,
    ExpenseCategorySerializer,
    ExpenseClaimDetailSerializer,
    ExpenseClaimSerializer,
    ExpenseItemSerializer,
    ReimburseSerializer,
)

Status = ExpenseClaim.Status
STAFF_ONLY = [HasRole(Role.ADMIN, Role.HR)]


def visible_claims(request):
    """Claims the caller may see. Other people's drafts are always private."""
    qs = ExpenseClaim.objects.all()
    role = request.membership.role
    me = current_employee(request)
    own = Q(employee=me) if me else Q(pk__in=[])
    if role in Role.STAFF:
        return qs.filter(own | ~Q(status=Status.DRAFT))
    if role == Role.MANAGER:
        team = (Q(employee__manager=me) if me else Q(pk__in=[])) | Q(manager_user=request.user)
        return qs.filter(own | (team & ~Q(status=Status.DRAFT)))
    return qs.filter(own)


def _date_param(request, name, default=None):
    raw = request.query_params.get(name)
    if not raw:
        return default
    d = parse_date(raw)
    if d is None:
        raise ValidationError({name: ["Use YYYY-MM-DD."]})
    return d


class ExpenseCategoryViewSet(AuditMixin, TenantCreateMixin, viewsets.ModelViewSet):
    serializer_class = ExpenseCategorySerializer
    permission_classes = [ReadAnyWriteStaff]
    filterset_fields = ("is_active", "receipt_required")
    search_fields = ("name",)

    def get_queryset(self):
        services.ensure_default_categories(self.request.tenant)
        return ExpenseCategory.objects.all()

    def perform_destroy(self, instance):
        if instance.items.exists():
            instance.is_active = False
            instance.save(update_fields=["is_active", "updated_at"])
            audit(self.request, "update", instance, changes={"is_active": False})
        else:
            super().perform_destroy(instance)


class ExpenseClaimViewSet(viewsets.ModelViewSet):
    permission_classes = [IsTenantMember]
    filterset_fields = {"status": ["exact", "in"], "employee": ["exact"], "employee__department": ["exact"]}
    search_fields = ("title", "employee__first_name", "employee__last_name", "employee__employee_code")
    ordering_fields = ("created_at", "submitted_at", "total", "status")
    ordering = ("-created_at",)

    def get_serializer_class(self):
        return ExpenseClaimDetailSerializer if self.action == "retrieve" else ExpenseClaimSerializer

    def get_queryset(self):
        qs = visible_claims(self.request).select_related(
            "employee__designation",
            "employee__department",
            "manager_user",
            "manager_approved_by",
            "approved_by",
            "rejected_by",
            "reimbursed_by",
        )
        if self.action == "retrieve":
            qs = qs.prefetch_related("items__category", "events__actor")
        else:
            qs = qs.prefetch_related("items")
        if self.request.query_params.get("mine") in ("1", "true"):
            me = current_employee(self.request)
            qs = qs.filter(employee=me) if me else qs.none()
        start = _date_param(self.request, "from")
        end = _date_param(self.request, "to")
        if start:
            qs = qs.filter(submitted_at__date__gte=start)
        if end:
            qs = qs.filter(submitted_at__date__lte=end)
        return qs

    def _own_editable(self, claim):
        me = current_employee(self.request)
        if not me or claim.employee_id != me.pk:
            raise PermissionDenied("Only the employee who raised this claim can change it.")
        if not claim.is_editable:
            raise ValidationError({"detail": ["Only draft or rejected claims can be changed."]})

    def perform_create(self, serializer):
        me = current_employee(self.request)
        if not me:
            raise ValidationError({"detail": ["Your account is not linked to an employee profile."]})
        claim = serializer.save(
            employee=me,
            currency=self.request.tenant.currency,
            created_by=self.request.user,
        )
        services.log(claim, "created", self.request.user)
        audit(self.request, "create", claim)

    def perform_update(self, serializer):
        self._own_editable(serializer.instance)
        serializer.save()
        audit(self.request, "update", serializer.instance)

    def perform_destroy(self, instance):
        me = current_employee(self.request)
        if not me or instance.employee_id != me.pk:
            raise PermissionDenied("Only the employee who raised this claim can delete it.")
        if instance.status != Status.DRAFT:
            raise ValidationError({"detail": ["Only draft claims can be deleted."]})
        audit(self.request, "delete", instance, object_repr=instance.title)
        instance.delete()

    def _detail(self, claim):
        claim = self.get_queryset().prefetch_related("items__category", "events__actor").get(pk=claim.pk)
        return Response(ExpenseClaimDetailSerializer(claim, context={"request": self.request}).data)

    @action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        claim = self.get_object()
        self._own_editable(claim)
        services.submit(claim, request.user)
        audit(request, "update", claim, changes={"status": "submitted"})
        return self._detail(claim)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        claim = self.get_object()
        ser = DecisionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        services.approve(claim, request.user, request.membership.role, ser.validated_data["note"])
        audit(request, "approve", claim, changes={"status": claim.status})
        return self._detail(claim)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        claim = self.get_object()
        ser = DecisionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        reason = ser.validated_data["reason"] or ser.validated_data["note"]
        services.reject(claim, request.user, request.membership.role, reason)
        audit(request, "reject", claim, changes={"reason": reason})
        return self._detail(claim)

    @action(detail=True, methods=["post"], permission_classes=STAFF_ONLY)
    def reimburse(self, request, pk=None):
        claim = self.get_object()
        ser = ReimburseSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        if d.get("reimbursed_on") and d["reimbursed_on"] > timezone.localdate():
            raise ValidationError({"reimbursed_on": ["The payment date cannot be in the future."]})
        services.reimburse(claim, request.user, d["payment_reference"], d.get("reimbursed_on"))
        audit(request, "update", claim, changes={"status": "reimbursed", "ref": claim.payment_reference})
        return self._detail(claim)

    @action(detail=False, methods=["get"])
    def pending(self, request):
        """Claims waiting for a decision by the caller (manager stage or HR stage)."""
        mine = Q(status=Status.SUBMITTED, manager_user=request.user)
        if request.membership.role in Role.STAFF:
            mine |= Q(status=Status.MANAGER_APPROVED) | Q(status=Status.SUBMITTED, manager_user__isnull=True)
        qs = self.get_queryset().filter(mine).exclude(employee__user=request.user).order_by("submitted_at")
        return Response(ExpenseClaimSerializer(qs, many=True, context={"request": request}).data)

    @action(detail=False, methods=["get"], permission_classes=STAFF_ONLY)
    def summary(self, request):
        today = timezone.localdate()
        start = _date_param(request, "from", date(today.year, 1, 1))
        end = _date_param(request, "to", today)
        if start > end:
            raise ValidationError({"from": ["Start date must be before the end date."]})
        statuses = [Status.APPROVED, Status.REIMBURSED]
        if request.query_params.get("include_pending") in ("1", "true"):
            statuses += [Status.SUBMITTED, Status.MANAGER_APPROVED]
        items = ExpenseItem.objects.filter(claim__status__in=statuses, date__gte=start, date__lte=end)
        by_category = [
            {"category": r["category__name"], "total": r["total"], "count": r["count"]}
            for r in items.values("category__name")
            .annotate(total=Sum("amount"), count=Count("id"))
            .order_by("-total")
        ]
        by_month = [
            {"month": r["month"].strftime("%Y-%m"), "total": r["total"], "count": r["count"]}
            for r in items.annotate(month=TruncMonth("date"))
            .values("month")
            .annotate(total=Sum("amount"), count=Count("id"))
            .order_by("month")
        ]
        claims = ExpenseClaim.objects.exclude(status=Status.DRAFT)
        by_status = {
            r["status"]: {"count": r["count"], "total": r["total"]}
            for r in claims.filter(submitted_at__date__gte=start, submitted_at__date__lte=end)
            .values("status")
            .annotate(count=Count("id"), total=Sum("total"))
        }
        return Response(
            {
                "from": start,
                "to": end,
                "currency": request.tenant.currency,
                "total": items.aggregate(s=Sum("amount"))["s"] or 0,
                "by_category": by_category,
                "by_month": by_month,
                "by_status": by_status,
                "awaiting_reimbursement": claims.filter(status=Status.APPROVED).aggregate(s=Sum("total"))["s"]
                or 0,
                "awaiting_approval": claims.filter(
                    status__in=[Status.SUBMITTED, Status.MANAGER_APPROVED]
                ).count(),
            }
        )

    @action(detail=False, methods=["get"], permission_classes=STAFF_ONLY)
    def export(self, request):
        from apps.reports.views import xlsx_response

        qs = self.filter_queryset(self.get_queryset()).exclude(status=Status.DRAFT)
        headers = [
            "Title",
            "Employee code",
            "Employee",
            "Department",
            "Status",
            "Currency",
            "Total",
            "Items",
            "Submitted",
            "Approved",
            "Reimbursed on",
            "Payment reference",
            "Rejection reason",
        ]
        rows = [
            [
                c.title,
                c.employee.employee_code,
                c.employee.full_name,
                c.employee.department.name if c.employee.department else "",
                c.get_status_display(),
                c.currency,
                float(c.total),
                len(c.items.all()),
                timezone.localtime(c.submitted_at).strftime("%Y-%m-%d %H:%M") if c.submitted_at else "",
                timezone.localtime(c.approved_at).strftime("%Y-%m-%d") if c.approved_at else "",
                c.reimbursed_on.isoformat() if c.reimbursed_on else "",
                c.payment_reference,
                c.rejection_reason,
            ]
            for c in qs
        ]
        return xlsx_response("expense-claims", headers, rows)


class ExpenseItemViewSet(viewsets.ModelViewSet):
    serializer_class = ExpenseItemSerializer
    permission_classes = [IsTenantMember]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    filterset_fields = ("claim", "category")
    pagination_class = None

    def get_queryset(self):
        return ExpenseItem.objects.filter(claim__in=visible_claims(self.request)).select_related("category")

    @action(detail=True, methods=["get"])
    def receipt(self, request, pk=None):
        """The receipt, for anyone who may see the claim."""
        return file_response(self.get_object().receipt)

    def _check_claim(self, claim):
        me = current_employee(self.request)
        if not me or claim.employee_id != me.pk:
            raise PermissionDenied("You can only change items on your own claims.")
        if not claim.is_editable:
            raise ValidationError(
                {"detail": ["Items can only be changed while the claim is a draft or rejected."]}
            )

    def perform_create(self, serializer):
        d = serializer.validated_data
        claim = d["claim"]
        self._check_claim(claim)
        services.validate_item(claim, d["category"], d["date"], d["amount"], d.get("receipt"))
        item = serializer.save(tenant=self.request.tenant, created_by=self.request.user)
        claim.recalc_total()
        audit(self.request, "create", item, object_repr=f"Expense item {item.amount} on {claim.title}")

    def perform_update(self, serializer):
        item = serializer.instance
        d = serializer.validated_data
        if "claim" in d and d["claim"].pk != item.claim_id:
            raise ValidationError({"claim": ["An item cannot be moved to another claim."]})
        self._check_claim(item.claim)
        services.validate_item(
            item.claim,
            d.get("category", item.category),
            d.get("date", item.date),
            d.get("amount", item.amount),
            d.get("receipt"),
            exclude_item=item,
            has_existing_receipt=bool(item.receipt) and d.get("receipt", "keep") is not None,
        )
        serializer.save()
        item.claim.recalc_total()

    def perform_destroy(self, instance):
        self._check_claim(instance.claim)
        claim = instance.claim
        instance.delete()
        claim.recalc_total()
