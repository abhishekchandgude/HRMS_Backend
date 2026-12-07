from django.db.models import Count, Prefetch, Q
from django.utils import timezone
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from apps.audit.mixins import AuditMixin
from apps.audit.mixins import record as audit
from apps.core.mixins import TenantCreateMixin
from apps.core.permissions import HasRole, IsTenantMember, ReadAnyWriteStaff, Role
from apps.employees.models import Employee
from apps.employees.views import can_view_employee, current_employee
from apps.notifications.models import Notification
from apps.notifications.services import notify

from . import services
from .models import Asset, AssetAssignment, AssetCategory, AssetRequest
from .serializers import (
    AssetCategorySerializer,
    AssetRequestSerializer,
    AssetSerializer,
    AssignInputSerializer,
    AssignmentSerializer,
    FulfilInputSerializer,
    NoteSerializer,
    ReturnInputSerializer,
)

STAFF_ONLY = HasRole(Role.ADMIN, Role.HR)


def visible_employee_ids(request):
    """None = everything (staff); otherwise the set of employee ids the caller may see."""
    role = request.membership.role
    if role in Role.STAFF:
        return None
    me = current_employee(request)
    if not me:
        return set()
    ids = {me.pk}
    if role == Role.MANAGER:
        ids |= services.team_ids(me)
    return ids


class AssetCategoryViewSet(AuditMixin, TenantCreateMixin, viewsets.ModelViewSet):
    serializer_class = AssetCategorySerializer
    permission_classes = [ReadAnyWriteStaff]
    pagination_class = None
    search_fields = ("name",)
    filterset_fields = ("is_active",)

    def get_queryset(self):
        return AssetCategory.objects.annotate(
            asset_count=Count("assets", distinct=True),
            in_stock_count=Count("assets", filter=Q(assets__status=Asset.Status.IN_STOCK), distinct=True),
        )

    def perform_destroy(self, instance):
        if instance.assets.exists() or instance.requests.exists():
            raise ValidationError({"detail": ["This category is in use. Mark it inactive instead."]})
        super().perform_destroy(instance)


class AssetViewSet(AuditMixin, TenantCreateMixin, viewsets.ModelViewSet):
    """Inventory. HR/admin manage everything; others see assets currently with them (or their team)."""

    serializer_class = AssetSerializer
    permission_classes = [IsTenantMember]
    search_fields = ("asset_tag", "name", "serial_number", "brand", "model", "location")
    filterset_fields = ("status", "category")
    ordering_fields = ("asset_tag", "name", "purchase_date", "warranty_end", "created_at", "status")
    ordering = ("asset_tag",)

    def get_permissions(self):
        if self.action not in ("list", "retrieve", "history"):
            return [STAFF_ONLY()]
        return super().get_permissions()

    def get_queryset(self):
        open_qs = AssetAssignment.objects.filter(returned_at__isnull=True).select_related(
            "employee__designation", "employee__department"
        )
        qs = Asset.objects.select_related("category").prefetch_related(
            Prefetch("assignments", queryset=open_qs, to_attr="open_assignments")
        )
        ids = visible_employee_ids(self.request)
        if ids is None:
            employee = self.request.query_params.get("assigned_to")
            if employee:
                qs = qs.filter(assignments__employee_id=employee, assignments__returned_at__isnull=True)
            return qs
        return qs.filter(assignments__employee_id__in=ids, assignments__returned_at__isnull=True).distinct()

    def perform_create(self, serializer):
        status = serializer.validated_data.get("status")
        if status == Asset.Status.ASSIGNED:
            raise ValidationError({"status": ["Create the asset in stock, then assign it."]})
        super().perform_create(serializer)

    def perform_destroy(self, instance):
        if instance.assignments.exists():
            raise ValidationError(
                {"detail": ["This asset has assignment history. Retire it instead of deleting."]}
            )
        super().perform_destroy(instance)

    def _employee(self, pk):
        emp = Employee.objects.filter(pk=pk).first()
        if not emp:
            raise ValidationError({"employee": ["Employee not found."]})
        return emp

    @action(detail=True, methods=["post"])
    def assign(self, request, pk=None):
        asset = self.get_object()
        ser = AssignInputSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        assignment = services.assign(
            asset,
            self._employee(d["employee"]),
            actor=request.user,
            assigned_at=d.get("assigned_at"),
            expected_return=d.get("expected_return"),
            condition_out=d["condition_out"],
            notes=d["notes"],
        )
        audit(request, "assign", asset, changes={"employee": str(assignment.employee_id)})
        return Response(AssignmentSerializer(assignment, context={"request": request}).data, status=201)

    @action(detail=True, methods=["post"], url_path="return")
    def return_(self, request, pk=None):
        asset = self.get_object()
        current = AssetAssignment.objects.filter(asset=asset, returned_at__isnull=True).first()
        if not current:
            raise ValidationError({"detail": ["This asset is not assigned to anyone."]})
        ser = ReturnInputSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        assignment = services.return_asset(
            current,
            actor=request.user,
            returned_at=d.get("returned_at"),
            condition_in=d["condition_in"],
            notes=d["notes"],
            new_status=d["status"],
        )
        audit(request, "return", asset, changes={"employee": str(assignment.employee_id)})
        return Response(AssignmentSerializer(assignment, context={"request": request}).data)

    @action(detail=True, methods=["get"])
    def history(self, request, pk=None):
        asset = self.get_object()
        qs = asset.assignments.select_related(
            "employee__designation", "employee__department", "assigned_by", "returned_by", "asset__category"
        )
        ids = visible_employee_ids(request)
        if ids is not None:
            qs = qs.filter(employee_id__in=ids)
        return Response(AssignmentSerializer(qs, many=True, context={"request": request}).data)

    @action(detail=False, methods=["get"])
    def summary(self, request):
        rows = Asset.objects.values("status").annotate(n=Count("id"))
        out = {s: 0 for s, _ in Asset.Status.choices}
        for r in rows:
            out[r["status"]] = r["n"]
        today = timezone.localdate()
        out["overdue_returns"] = AssetAssignment.objects.filter(
            returned_at__isnull=True, expected_return__lt=today
        ).count()
        out["pending_requests"] = AssetRequest.objects.filter(status=AssetRequest.Status.PENDING).count()
        return Response(out)


class AssignmentViewSet(viewsets.ReadOnlyModelViewSet):
    """Assignment history. Filter with ?employee=&asset=&open=true."""

    serializer_class = AssignmentSerializer
    permission_classes = [IsTenantMember]
    filterset_fields = ("employee", "asset")
    ordering = ("-assigned_at", "-created_at")

    def get_queryset(self):
        qs = AssetAssignment.objects.select_related(
            "asset__category", "employee__designation", "employee__department", "assigned_by", "returned_by"
        )
        open_ = self.request.query_params.get("open")
        if open_ in ("true", "1"):
            qs = qs.filter(returned_at__isnull=True)
        elif open_ in ("false", "0"):
            qs = qs.filter(returned_at__isnull=False)
        ids = visible_employee_ids(self.request)
        if ids is None:
            return qs
        return qs.filter(employee_id__in=ids)

    @action(detail=False, methods=["get"])
    def mine(self, request):
        me = current_employee(request)
        if not me:
            return Response([])
        qs = self.get_queryset().filter(employee=me)
        return Response(AssignmentSerializer(qs, many=True, context={"request": request}).data)

    @action(detail=False, methods=["get"], url_path="unreturned/(?P<employee_pk>[^/.]+)")
    def unreturned(self, request, employee_pk=None):
        emp = Employee.objects.filter(pk=employee_pk).first()
        if not emp or not can_view_employee(request, emp):
            raise PermissionDenied()
        qs = services.unreturned_assets(emp).select_related("employee__designation", "employee__department")
        return Response(AssignmentSerializer(qs, many=True, context={"request": request}).data)


class AssetRequestViewSet(viewsets.ModelViewSet):
    serializer_class = AssetRequestSerializer
    permission_classes = [IsTenantMember]
    http_method_names = ["get", "post", "head", "options"]
    filterset_fields = ("status", "category", "employee")
    search_fields = ("employee__first_name", "employee__last_name", "reason")
    ordering = ("-created_at",)

    def get_queryset(self):
        qs = AssetRequest.objects.select_related(
            "employee__designation",
            "employee__department",
            "employee__user",
            "category",
            "decided_by",
            "assignment__asset__category",
            "assignment__employee",
        )
        if self.request.membership.role in Role.STAFF:
            return qs
        me = current_employee(self.request)
        return qs.filter(employee=me) if me else qs.none()

    def perform_create(self, serializer):
        me = current_employee(self.request)
        if not me:
            raise ValidationError({"detail": ["Your account is not linked to an employee profile."]})
        if me.status == Employee.Status.EXITED:
            raise PermissionDenied("Exited employees cannot request assets.")
        category = serializer.validated_data["category"]
        if AssetRequest.objects.filter(employee=me, category=category, status=AssetRequest.Status.PENDING).exists():
            raise ValidationError({"category": ["You already have a pending request for this category."]})
        req = serializer.save(employee=me, created_by=self.request.user)
        audit(self.request, "create", req)
        services.notify_staff(
            exclude_user_id=self.request.user.pk,
            link="/assets/requests",
            title=f"Asset request from {me.full_name}",
            body=f"{category.name}: {req.reason[:160]}",
        )

    def _pending(self, req):
        if req.status != AssetRequest.Status.PENDING:
            raise ValidationError({"detail": ["This request has already been decided."]})

    def _notify(self, req, title, body=""):
        if req.employee.user_id:
            notify(req.employee.user, kind=Notification.Kind.ASSET, link="/assets/my-requests", title=title, body=body)

    @action(detail=True, methods=["post"], permission_classes=[STAFF_ONLY])
    def fulfil(self, request, pk=None):
        req = self.get_object()
        self._pending(req)
        ser = FulfilInputSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        asset = Asset.objects.filter(pk=d["asset"]).first()
        if not asset:
            raise ValidationError({"asset": ["Asset not found."]})
        assignment = services.assign(
            asset,
            req.employee,
            actor=request.user,
            expected_return=d.get("expected_return"),
            condition_out=d["condition_out"],
            notes=d["note"],
        )
        req.status = AssetRequest.Status.FULFILLED
        req.assignment = assignment
        req.decided_by = request.user
        req.decided_at = timezone.now()
        req.decision_note = d["note"]
        req.save()
        audit(request, "approve", req)
        return Response(AssetRequestSerializer(req, context={"request": request}).data)

    @action(detail=True, methods=["post"], permission_classes=[STAFF_ONLY])
    def reject(self, request, pk=None):
        req = self.get_object()
        self._pending(req)
        ser = NoteSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        note = ser.validated_data["note"].strip()
        if not note:
            raise ValidationError({"note": ["Give a reason for rejecting."]})
        req.status = AssetRequest.Status.REJECTED
        req.decided_by = request.user
        req.decided_at = timezone.now()
        req.decision_note = note
        req.save()
        audit(request, "reject", req)
        self._notify(req, f"Your {req.category.name} request was rejected", note)
        return Response(AssetRequestSerializer(req, context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        req = self.get_object()
        me = current_employee(request)
        if not (me and req.employee_id == me.pk):
            raise PermissionDenied("Only the requester can cancel this request.")
        self._pending(req)
        req.status = AssetRequest.Status.CANCELLED
        req.decided_at = timezone.now()
        req.save()
        audit(request, "update", req, changes={"status": "cancelled"})
        return Response(AssetRequestSerializer(req, context={"request": request}).data)
