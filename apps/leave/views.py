from django.db.models import F, Q
from django.utils import timezone
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from apps.audit.mixins import AuditMixin
from apps.audit.mixins import record as audit
from apps.core.files import file_response
from apps.core.mixins import TenantCreateMixin
from apps.core.permissions import HasRole, IsTenantMember, ReadAnyWriteAdmin, Role
from apps.core.utils import month_bounds
from apps.employees.models import Employee
from apps.employees.views import can_view_employee, current_employee
from apps.notifications.models import Notification
from apps.notifications.services import approvers_for, notify

from . import services
from .models import CompOffClaim, LeaveBalance, LeaveEncashment, LeaveRequest, LeaveType
from .serializers import (
    BalanceAdjustSerializer,
    CompOffClaimSerializer,
    DecisionSerializer,
    EncashmentDecisionSerializer,
    LeaveEncashmentSerializer,
    LeaveBalanceSerializer,
    LeaveRequestSerializer,
    LeaveTypeSerializer,
    PreviewSerializer,
)


def staff_users(tenant, exclude_user_id=None):
    from apps.accounts.models import Membership

    qs = Membership.objects.filter(
        tenant=tenant, is_active=True, role__in=Role.STAFF, user__is_active=True
    ).select_related("user")
    if exclude_user_id:
        qs = qs.exclude(user_id=exclude_user_id)
    return [m.user for m in qs]


def check_decider(request, employee, what="request"):
    """HR/admin decide anyone's (but a non-staff never their own); managers decide their reporting chain."""
    role = request.membership.role
    me = current_employee(request)
    if me and employee.pk == me.pk and role not in Role.STAFF:
        raise PermissionDenied(f"You cannot decide your own {what}.")
    if role in Role.STAFF:
        return
    if role == Role.MANAGER and me and employee.is_managed_by(me):
        return
    raise PermissionDenied(f"Only the reporting manager or HR can decide this {what}.")


def scoped_to_viewer(request, qs):
    """HR: all; managers: themselves + their reporting chain; employees: their own."""
    role = request.membership.role
    if role in Role.STAFF:
        return qs
    me = current_employee(request)
    if not me:
        return qs.none()
    if role == Role.MANAGER:
        return qs.filter(Q(employee=me) | Q(employee_id__in=me.team_ids()))
    return qs.filter(employee=me)


class LeaveTypeViewSet(AuditMixin, TenantCreateMixin, viewsets.ModelViewSet):
    serializer_class = LeaveTypeSerializer
    permission_classes = [ReadAnyWriteAdmin]
    filterset_fields = ("is_active", "is_paid")
    search_fields = ("name", "code")

    def get_queryset(self):
        return LeaveType.objects.select_related("policy")

    def perform_destroy(self, instance):
        if instance.requests.exists():
            instance.is_active = False
            instance.save(update_fields=["is_active", "updated_at"])
        else:
            instance.delete()


class LeaveBalanceViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = LeaveBalanceSerializer
    permission_classes = [IsTenantMember]
    filterset_fields = ("employee", "leave_type", "year")

    def get_queryset(self):
        qs = LeaveBalance.objects.select_related(
            "leave_type__policy", "employee__designation", "employee__department"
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

    @action(detail=False, methods=["get"])
    def me(self, request):
        me = current_employee(request)
        if not me:
            return Response([])
        year = request.query_params.get("year")
        bals = services.balances_for(me, request.tenant, int(year) if year else None)
        return Response(LeaveBalanceSerializer(bals, many=True, context={"request": request}).data)

    @action(detail=False, methods=["get"], url_path="employee/(?P<employee_pk>[^/.]+)")
    def for_employee(self, request, employee_pk=None):
        emp = Employee.objects.filter(pk=employee_pk).first()
        if not emp or not can_view_employee(request, emp):
            raise PermissionDenied()
        year = request.query_params.get("year")
        bals = services.balances_for(emp, request.tenant, int(year) if year else None)
        return Response(LeaveBalanceSerializer(bals, many=True, context={"request": request}).data)

    @action(detail=False, methods=["post"], permission_classes=[HasRole(Role.ADMIN, Role.HR)])
    def adjust(self, request):
        ser = BalanceAdjustSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        emp = Employee.objects.filter(pk=d["employee"]).first()
        lt = LeaveType.objects.filter(pk=d["leave_type"]).first()
        if not emp or not lt:
            raise ValidationError({"detail": ["Employee or leave type not found."]})
        year = d.get("year") or services.leave_year_for(request.tenant, services.local_today(request.tenant))
        bal = services.get_or_create_balance(emp, lt, year, request.tenant)
        LeaveBalance.objects.filter(pk=bal.pk).update(adjusted=F("adjusted") + d["delta"])
        bal.refresh_from_db()
        audit(
            request,
            "update",
            bal,
            changes={"adjusted_by": str(d["delta"]), "note": d["note"]},
            object_repr=f"Balance {emp.full_name} / {lt.name} / {year}",
        )
        if emp.user_id:
            notify(
                emp.user,
                kind=Notification.Kind.LEAVE,
                link="/leave",
                title=f"{lt.name} balance adjusted by {d['delta']:+}",
                body=d["note"],
            )
        return Response(LeaveBalanceSerializer(bal, context={"request": request}).data)


class LeaveRequestViewSet(viewsets.ModelViewSet):
    serializer_class = LeaveRequestSerializer
    permission_classes = [IsTenantMember]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    http_method_names = ["get", "post", "head", "options"]
    filterset_fields = {
        "status": ["exact", "in"],
        "employee": ["exact"],
        "leave_type": ["exact"],
        "start_date": ["gte", "lte"],
        "end_date": ["gte", "lte"],
        "employee__department": ["exact"],
    }
    search_fields = ("employee__first_name", "employee__last_name", "employee__employee_code", "reason")
    ordering_fields = ("start_date", "created_at", "status")
    ordering = ("-created_at",)

    def get_queryset(self):
        qs = LeaveRequest.objects.select_related(
            "employee__designation", "employee__department", "leave_type", "approver"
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

    def create(self, request, *args, **kwargs):
        ser = LeaveRequestSerializer(data=request.data, context={"request": request})
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        me = current_employee(request)
        target = d.get("employee")
        if target and (not me or target.pk != me.pk):
            if request.membership.role not in Role.STAFF:
                raise PermissionDenied("Only HR can apply leave on behalf of someone else.")
            employee = target
        else:
            if not me:
                raise ValidationError({"detail": ["Your account is not linked to an employee profile."]})
            employee = me
        req = services.apply(
            employee,
            request.tenant,
            leave_type=d["leave_type"],
            start_date=d["start_date"],
            end_date=d["end_date"],
            start_half=d.get("start_half", "full"),
            end_half=d.get("end_half", "full"),
            reason=d.get("reason", ""),
            contact_during_leave=d.get("contact_during_leave", ""),
            attachment=d.get("attachment"),
            actor=request.user,
        )
        audit(request, "create", req)
        if req.status == LeaveRequest.Status.PENDING:
            for u in approvers_for(employee, request.tenant):
                notify(
                    u,
                    kind=Notification.Kind.LEAVE,
                    link="/leave/approvals",
                    title=f"Leave request from {employee.full_name}",
                    body=(
                        f"{req.leave_type.name}: {req.start_date} to {req.end_date} "
                        f"({req.days} day(s)). {req.reason[:140]}"
                    ),
                )
        return Response(LeaveRequestSerializer(req, context={"request": request}).data, status=201)

    def _check_approver(self, request, req):
        check_decider(request, req.employee, "leave request")
        if req.approval_stage >= 2 and request.membership.role not in Role.STAFF:
            raise PermissionDenied("You have already approved this; it is waiting for HR.")

    @action(detail=True, methods=["get"])
    def attachment(self, request, pk=None):
        """The supporting document, for anyone who may see this request."""
        return file_response(self.get_object().attachment)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        req = self.get_object()
        self._check_approver(request, req)
        ser = DecisionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        by_staff = request.membership.role in Role.STAFF
        req = services.approve(
            req, request.tenant, actor=request.user, note=ser.validated_data["note"], by_staff=by_staff
        )
        audit(request, "approve", req, changes={"stage": req.approval_stage, "final": req.status == "approved"})
        if req.status == LeaveRequest.Status.APPROVED:
            self._notify_employee(req, "approved")
        else:  # manager stage done, HR decides next
            self._notify_employee(req, "approved by your manager and sent to HR")
            for u in staff_users(request.tenant, exclude_user_id=req.employee.user_id):
                if u.pk != request.user.pk:
                    notify(
                        u,
                        kind=Notification.Kind.LEAVE,
                        link="/leave/approvals",
                        title=f"Leave for {req.employee.full_name} needs HR approval",
                        body=f"{req.leave_type.name}: {req.start_date} to {req.end_date} ({req.days} day(s)). "
                        f"Approved by {request.user.full_name}.",
                    )
        return Response(LeaveRequestSerializer(req, context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        req = self.get_object()
        self._check_approver(request, req)
        ser = DecisionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        req = services.reject(req, request.tenant, actor=request.user, note=ser.validated_data["note"])
        audit(request, "reject", req)
        self._notify_employee(req, "rejected")
        return Response(LeaveRequestSerializer(req, context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        req = self.get_object()
        me = current_employee(request)
        if not ((me and req.employee_id == me.pk) or request.membership.role in Role.STAFF):
            raise PermissionDenied()
        ser = DecisionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        req = services.cancel(req, request.tenant, actor=request.user, note=ser.validated_data["note"])
        audit(request, "update", req, changes={"status": "cancelled"})
        if me and req.employee_id != me.pk:
            self._notify_employee(req, "cancelled by HR")
        return Response(LeaveRequestSerializer(req, context={"request": request}).data)

    def _notify_employee(self, req, verb):
        if req.employee.user_id:
            notify(
                req.employee.user,
                kind=Notification.Kind.LEAVE,
                link="/leave",
                title=f"Your {req.leave_type.name} request was {verb}",
                body=f"{req.start_date} to {req.end_date} ({req.days} day(s)). {req.decision_note}",
            )

    @action(detail=False, methods=["get"])
    def pending(self, request):
        """Requests awaiting my decision (manager: everyone below them; HR: all)."""
        role = request.membership.role
        if role not in Role.APPROVERS:
            return Response([])
        qs = self.get_queryset().filter(status="pending")
        me = current_employee(request)
        if role == Role.MANAGER:
            qs = qs.filter(employee_id__in=me.team_ids(), approval_stage=1) if me else qs.none()
        elif me:
            qs = qs.exclude(employee=me)
        return Response(
            LeaveRequestSerializer(qs.order_by("start_date"), many=True, context={"request": request}).data
        )

    @action(detail=False, methods=["post"])
    def preview(self, request):
        """Compute the day count for a date range before applying."""
        ser = PreviewSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        me = current_employee(request)
        emp = me
        if d.get("employee") and request.membership.role in Role.STAFF:
            emp = Employee.objects.filter(pk=d["employee"]).first()
        if not emp:
            raise ValidationError({"detail": ["No employee profile."]})
        lt = LeaveType.objects.filter(pk=d["leave_type"]).first()
        if not lt:
            raise ValidationError({"leave_type": ["Not found."]})
        days = services.count_leave_days(
            emp, request.tenant, d["start_date"], d["end_date"], d["start_half"], d["end_half"]
        )
        year = services.leave_year_for(request.tenant, d["start_date"])
        bal = services.get_or_create_balance(emp, lt, year, request.tenant)
        return Response({"days": days, "available": bal.available, "year": year})

    @action(detail=False, methods=["get"])
    def calendar(self, request):
        """Approved + pending leave for a month, for the team calendar."""
        today = timezone.localdate()
        try:
            y, m = (
                int(request.query_params.get("year", today.year)),
                int(request.query_params.get("month", today.month)),
            )
            start, end = month_bounds(y, m)
        except (TypeError, ValueError):
            raise ValidationError({"detail": ["Invalid year/month."]})
        qs = self.get_queryset().filter(
            status__in=("approved", "pending"), start_date__lte=end, end_date__gte=start
        )
        role = request.membership.role
        if role in Role.STAFF and request.query_params.get("scope") == "team":
            me = current_employee(request)
            qs = qs.filter(Q(employee=me) | Q(employee_id__in=me.team_ids())) if me else qs
        dept = request.query_params.get("department")
        if dept:
            qs = qs.filter(employee__department_id=dept)
        return Response(
            LeaveRequestSerializer(qs.order_by("start_date"), many=True, context={"request": request}).data
        )


class _OwnRequestsViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin, viewsets.GenericViewSet
):
    permission_classes = [IsTenantMember]
    ordering = ("-created_at",)

    def _me_or_400(self, request):
        me = current_employee(request)
        if not me:
            raise ValidationError({"detail": ["Your account is not linked to an employee profile."]})
        return me

    def _notify(self, user, title, body="", link="/leave"):
        if user is not None:
            notify(user, kind=Notification.Kind.LEAVE, link=link, title=title, body=body)


class CompOffClaimViewSet(_OwnRequestsViewSet):
    """Claim comp-off for a weekly off / holiday worked. `GET pending/` = claims awaiting me."""

    serializer_class = CompOffClaimSerializer
    filterset_fields = ("status", "employee")
    ordering_fields = ("work_date", "created_at")

    def get_queryset(self):
        qs = CompOffClaim.objects.select_related(
            "employee__designation", "employee__department", "employee__user", "leave_type", "approver"
        )
        return scoped_to_viewer(self.request, qs)

    def create(self, request, *args, **kwargs):
        ser = self.get_serializer(data=request.data)
        ser.is_valid(raise_exception=True)
        me = self._me_or_400(request)
        d = ser.validated_data
        claim = services.claim_comp_off(
            me, request.tenant, work_date=d["work_date"], days=d["days"], reason=d.get("reason", ""),
            actor=request.user,
        )
        audit(request, "create", claim)
        for u in approvers_for(me, request.tenant):
            self._notify(
                u, f"Comp-off claim from {me.full_name}",
                f"{claim.days} day(s) for working on {claim.work_date}. {claim.reason[:140]}", "/leave/approvals",
            )
        return Response(self.get_serializer(claim).data, status=201)

    @action(detail=False, methods=["get"])
    def pending(self, request):
        role = request.membership.role
        if role not in Role.APPROVERS:
            return Response([])
        qs = self.get_queryset().filter(status=CompOffClaim.Status.PENDING)
        me = current_employee(request)
        if role == Role.MANAGER:
            qs = qs.filter(employee_id__in=me.team_ids()) if me else qs.none()
        elif me:
            qs = qs.exclude(employee=me)
        return Response(self.get_serializer(qs.order_by("work_date"), many=True).data)

    def _decide(self, request, approve):
        claim = self.get_object()
        check_decider(request, claim.employee, "comp-off claim")
        ser = DecisionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        claim = services.decide_comp_off(claim, request.tenant, request.user, approve, ser.validated_data["note"])
        audit(request, "approve" if approve else "reject", claim)
        verb = "approved" if approve else "rejected"
        extra = f" Use it by {claim.expires_on}." if approve else f" {claim.decision_note}"
        self._notify(claim.employee.user, f"Your comp-off for {claim.work_date} was {verb}", extra.strip())
        return Response(self.get_serializer(claim).data)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        return self._decide(request, True)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        return self._decide(request, False)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        claim = self.get_object()
        me = current_employee(request)
        if not (me and claim.employee_id == me.pk):
            raise PermissionDenied("Only the employee can cancel their claim.")
        claim = services.cancel_comp_off(claim)
        audit(request, "update", claim, changes={"status": "cancelled"})
        return Response(self.get_serializer(claim).data)


class LeaveEncashmentViewSet(_OwnRequestsViewSet):
    """Request payout of unused leave; HR approves (amount defaults to Basic / 30 per day) and payroll pays it."""

    serializer_class = LeaveEncashmentSerializer
    filterset_fields = ("status", "employee", "leave_type", "year")

    def get_queryset(self):
        qs = LeaveEncashment.objects.select_related(
            "employee__designation", "employee__department", "employee__user", "leave_type", "approver", "pay_run"
        )
        return scoped_to_viewer(self.request, qs)

    def create(self, request, *args, **kwargs):
        ser = self.get_serializer(data=request.data)
        ser.is_valid(raise_exception=True)
        me = self._me_or_400(request)
        d = ser.validated_data
        enc = services.request_encashment(
            me, request.tenant, leave_type=d["leave_type"], days=d["days"], reason=d.get("reason", ""),
            actor=request.user,
        )
        audit(request, "create", enc)
        for u in staff_users(request.tenant, exclude_user_id=request.user.pk):
            self._notify(
                u, f"Leave encashment request from {me.full_name}",
                f"{enc.days} day(s) of {enc.leave_type.name}. {enc.reason[:140]}", "/leave/approvals",
            )
        return Response(self.get_serializer(enc).data, status=201)

    @action(detail=False, methods=["get"])
    def pending(self, request):
        if request.membership.role not in Role.STAFF:
            return Response([])
        qs = self.get_queryset().filter(status=LeaveEncashment.Status.PENDING)
        me = current_employee(request)
        if me:
            qs = qs.exclude(employee=me)
        return Response(self.get_serializer(qs.order_by("created_at"), many=True).data)

    @action(detail=True, methods=["get"])
    def quote(self, request, pk=None):
        """Suggested amount for HR before approving."""
        enc = self.get_object()
        rate = services.encashment_rate(enc.employee, request.tenant)
        return Response({"per_day_rate": rate, "amount": (rate * enc.days) if rate is not None else None})

    def _decide(self, request, approve):
        enc = self.get_object()
        if request.membership.role not in Role.STAFF:
            raise PermissionDenied("Only HR can decide leave encashment.")
        me = current_employee(request)
        if me and enc.employee_id == me.pk:
            raise PermissionDenied("You cannot decide your own encashment.")
        ser = EncashmentDecisionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        enc = services.decide_encashment(
            enc, request.tenant, request.user, approve, d["note"], amount=d.get("amount") if approve else None
        )
        audit(request, "approve" if approve else "reject", enc, changes={"amount": str(enc.amount or "")})
        if approve:
            self._notify(
                enc.employee.user, f"Leave encashment approved: {enc.days} day(s)",
                f"{enc.amount} will be paid with your next salary.",
            )
        else:
            self._notify(enc.employee.user, "Leave encashment rejected", enc.decision_note)
        return Response(self.get_serializer(enc).data)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        return self._decide(request, True)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        return self._decide(request, False)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        enc = self.get_object()
        me = current_employee(request)
        if not (me and enc.employee_id == me.pk):
            raise PermissionDenied("Only the employee can cancel their request.")
        enc = services.cancel_encashment(enc, request.tenant)
        audit(request, "update", enc, changes={"status": "cancelled"})
        return Response(self.get_serializer(enc).data)
