from django.db.models import Prefetch, Q
from django.utils import timezone
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response

from apps.audit.mixins import AuditMixin
from apps.audit.mixins import record as audit
from apps.core.mixins import TenantCreateMixin
from apps.core.permissions import HasRole, IsTenantMember, Role
from apps.employees.models import Employee
from apps.employees.views import current_employee
from apps.notifications.models import Notification
from apps.notifications.services import notify

from . import services
from .models import Checklist, ChecklistTask, ChecklistTemplate, ExitInterview, Resignation, Settlement
from .serializers import (
    AcceptSerializer,
    ChecklistDetailSerializer,
    ChecklistSerializer,
    ChecklistTaskSerializer,
    ChecklistTemplateSerializer,
    CompleteExitSerializer,
    DecisionSerializer,
    ExitInterviewSerializer,
    ResignationSerializer,
    SettlementSerializer,
    StartChecklistSerializer,
    TaskDoneSerializer,
)

STAFF_ONLY = HasRole(Role.ADMIN, Role.HR)


def visible_employee_q(request, field="employee"):
    """Q limiting rows to what the caller may see; None means everything (staff)."""
    role = request.membership.role
    if role in Role.STAFF:
        return None
    me = current_employee(request)
    if not me:
        return Q(pk__in=[])
    ids = {me.pk}
    if role == Role.MANAGER:
        ids |= services.team_ids(me)
    return Q(**{f"{field}_id__in": ids})


# ------------------------------------------------------------------ templates
class ChecklistTemplateViewSet(AuditMixin, TenantCreateMixin, viewsets.ModelViewSet):
    serializer_class = ChecklistTemplateSerializer
    permission_classes = [STAFF_ONLY]
    pagination_class = None
    filterset_fields = ("kind", "is_active", "is_default")
    search_fields = ("name",)

    def get_permissions(self):
        if self.action in ("list", "retrieve"):
            return [HasRole(*Role.APPROVERS)()]
        return super().get_permissions()

    def get_queryset(self):
        return ChecklistTemplate.objects.prefetch_related("tasks")

    def list(self, request, *args, **kwargs):
        services.ensure_default_templates(request.user)
        return super().list(request, *args, **kwargs)

    def perform_destroy(self, instance):
        if instance.checklists.exists():
            instance.is_active = False
            instance.is_default = False
            instance.save(update_fields=["is_active", "is_default", "updated_at"])
            return
        super().perform_destroy(instance)


# ------------------------------------------------------------------ checklists
class ChecklistViewSet(viewsets.ReadOnlyModelViewSet):
    """Progress views. HR: everyone; managers: themselves + their team; employees: their own."""

    permission_classes = [IsTenantMember]
    filterset_fields = ("kind", "status", "employee")
    search_fields = ("employee__first_name", "employee__last_name", "employee__employee_code", "name")
    ordering_fields = ("created_at", "anchor_date")
    ordering = ("-created_at",)

    def get_serializer_class(self):
        return ChecklistDetailSerializer if self.action == "retrieve" else ChecklistSerializer

    def get_queryset(self):
        qs = Checklist.objects.select_related(
            "employee__designation", "employee__department", "template", "created_by"
        ).prefetch_related(
            Prefetch("tasks", queryset=ChecklistTask.objects.select_related("assignee", "done_by"))
        )
        q = visible_employee_q(self.request)
        return qs if q is None else qs.filter(q)

    def create(self, request):
        if request.membership.role not in Role.STAFF:
            raise PermissionDenied("Only HR can start a checklist.")
        ser = StartChecklistSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        emp = Employee.objects.select_related("manager__user", "user").filter(pk=d["employee"]).first()
        if not emp:
            raise ValidationError({"employee": ["Employee not found."]})
        tpl = ChecklistTemplate.objects.filter(pk=d["template"], is_active=True).first()
        if not tpl:
            raise ValidationError({"template": ["Template not found."]})
        resignation = None
        if tpl.kind == "offboarding":
            resignation = services.open_resignation(emp)
        checklist = services.start_checklist(
            emp, tpl, actor=request.user, anchor_date=d.get("anchor_date"), resignation=resignation
        )
        audit(request, "create", checklist)
        checklist = self.get_queryset().get(pk=checklist.pk)
        return Response(ChecklistDetailSerializer(checklist, context={"request": request}).data, status=201)

    @action(detail=True, methods=["post"], permission_classes=[STAFF_ONLY])
    def cancel(self, request, pk=None):
        checklist = self.get_object()
        if checklist.status != Checklist.Status.IN_PROGRESS:
            raise ValidationError({"detail": ["Only an in-progress checklist can be cancelled."]})
        checklist.status = Checklist.Status.CANCELLED
        checklist.save(update_fields=["status", "updated_at"])
        audit(request, "update", checklist, changes={"status": "cancelled"})
        return Response(ChecklistSerializer(checklist, context={"request": request}).data)


class ChecklistTaskViewSet(viewsets.ReadOnlyModelViewSet):
    """Tasks. `GET /tasks/mine/` lists what the caller can act on."""

    serializer_class = ChecklistTaskSerializer
    permission_classes = [IsTenantMember]
    filterset_fields = ("checklist", "is_done", "assignee_role")
    ordering = ("due_date", "order")

    def get_queryset(self):
        qs = ChecklistTask.objects.select_related(
            "checklist__employee__designation",
            "checklist__employee__department",
            "assignee",
            "done_by",
        )
        role = self.request.membership.role
        if role in Role.STAFF:
            return qs
        q = visible_employee_q(self.request, "checklist__employee")
        return qs.filter(q | Q(assignee=self.request.user))

    @action(detail=False, methods=["get"])
    def mine(self, request):
        qs = self.get_queryset().filter(checklist__status=Checklist.Status.IN_PROGRESS)
        if request.membership.role in Role.STAFF:
            qs = qs.filter(Q(assignee=request.user) | Q(assignee__isnull=True))
        else:
            qs = qs.filter(assignee=request.user)
        state = request.query_params.get("status", "open")
        if state == "open":
            qs = qs.filter(is_done=False)
        elif state == "done":
            qs = qs.filter(is_done=True)
        qs = qs.order_by("is_done", "due_date", "order")[:300]
        return Response(ChecklistTaskSerializer(qs, many=True, context={"request": request}).data)

    def _toggle(self, request, done):
        task = self.get_object()
        if task.checklist.status != Checklist.Status.IN_PROGRESS and done:
            raise ValidationError({"detail": ["This checklist is no longer in progress."]})
        if not services.can_act(request.user, request.membership.role, task):
            raise PermissionDenied("This task is assigned to someone else.")
        ser = TaskDoneSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        task = services.set_task_done(task, actor=request.user, done=done, note=ser.validated_data["note"])
        audit(request, "update", task, changes={"is_done": done})
        task = self.get_queryset().get(pk=task.pk)
        return Response(ChecklistTaskSerializer(task, context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def complete(self, request, pk=None):
        return self._toggle(request, True)

    @action(detail=True, methods=["post"])
    def reopen(self, request, pk=None):
        return self._toggle(request, False)


# ------------------------------------------------------------------ resignations
class ResignationViewSet(viewsets.ModelViewSet):
    serializer_class = ResignationSerializer
    permission_classes = [IsTenantMember]
    http_method_names = ["get", "post", "head", "options"]
    filterset_fields = ("status", "employee")
    search_fields = ("employee__first_name", "employee__last_name", "employee__employee_code")
    ordering = ("-created_at",)

    def get_queryset(self):
        qs = Resignation.objects.select_related(
            "employee__designation",
            "employee__department",
            "employee__manager__user",
            "employee__user",
            "approved_by",
            "accepted_by",
        )
        q = visible_employee_q(self.request)
        return qs if q is None else qs.filter(q)

    def perform_create(self, serializer):
        me = current_employee(self.request)
        if not me:
            raise ValidationError({"detail": ["Your account is not linked to an employee profile."]})
        d = serializer.validated_data
        res = services.submit_resignation(
            me, reason=d["reason"], requested_last_day=d["requested_last_day"], actor=self.request.user
        )
        serializer.instance = res
        audit(self.request, "create", res)

    @action(detail=False, methods=["get"])
    def mine(self, request):
        me = current_employee(request)
        if not me:
            return Response([])
        qs = self.get_queryset().filter(employee=me)
        return Response(ResignationSerializer(qs, many=True, context={"request": request}).data)

    @action(detail=False, methods=["get"])
    def pending(self, request):
        """Resignations waiting for the caller: managers decide pending ones of their team;
        HR also accepts the approved ones."""
        role = request.membership.role
        me = current_employee(request)
        qs = self.get_queryset()
        if role in Role.STAFF:
            qs = qs.filter(status__in=(Resignation.Status.PENDING, Resignation.Status.APPROVED))
            if me:
                qs = qs.exclude(employee=me)
        elif role == Role.MANAGER and me:
            qs = qs.filter(status=Resignation.Status.PENDING, employee_id__in=services.team_ids(me))
        else:
            return Response([])
        return Response(ResignationSerializer(qs, many=True, context={"request": request}).data)

    def _check_decider(self, request, res, staff_only=False):
        role = request.membership.role
        me = current_employee(request)
        if me and me.pk == res.employee_id:
            raise PermissionDenied("You cannot decide your own resignation.")
        if role in Role.STAFF:
            return
        if not staff_only and role == Role.MANAGER and me and res.employee.is_managed_by(me):
            return
        raise PermissionDenied("Only the reporting manager or HR can decide this resignation.")

    @action(detail=True, methods=["post"])
    def withdraw(self, request, pk=None):
        res = self.get_object()
        me = current_employee(request)
        if not (me and me.pk == res.employee_id):
            raise PermissionDenied("Only the employee can withdraw their resignation.")
        res = services.withdraw(res, actor=request.user)
        audit(request, "update", res, changes={"status": "withdrawn"})
        return Response(ResignationSerializer(res, context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        res = self.get_object()
        self._check_decider(request, res)
        ser = DecisionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        res = services.approve(res, actor=request.user, note=ser.validated_data["note"])
        audit(request, "approve", res)
        return Response(ResignationSerializer(res, context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        res = self.get_object()
        self._check_decider(request, res, staff_only=res.status != Resignation.Status.PENDING)
        ser = DecisionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        res = services.reject(res, actor=request.user, note=ser.validated_data["note"])
        audit(request, "reject", res)
        return Response(ResignationSerializer(res, context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def accept(self, request, pk=None):
        res = self.get_object()
        self._check_decider(request, res, staff_only=True)
        ser = AcceptSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        res = services.accept(res, actor=request.user, last_working_day=d.get("last_working_day"), note=d["note"])
        audit(request, "approve", res, changes={"last_working_day": str(res.last_working_day)})
        return Response(ResignationSerializer(res, context={"request": request}).data)

    @action(detail=True, methods=["get"], url_path="exit-check", permission_classes=[STAFF_ONLY])
    def exit_check(self, request, pk=None):
        res = self.get_object()
        return Response({"blockers": services.exit_blockers(res)})

    @action(detail=True, methods=["post"], permission_classes=[STAFF_ONLY])
    def complete(self, request, pk=None):
        res = self.get_object()
        self._check_decider(request, res, staff_only=True)
        ser = CompleteExitSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        res = services.complete_exit(res, actor=request.user, force=d["force"], exit_reason=d["exit_reason"])
        audit(request, "update", res.employee, changes={"status": "exited", "forced": d["force"]})
        return Response(ResignationSerializer(res, context={"request": request}).data)

    @action(detail=True, methods=["get", "post"], url_path="exit-interview")
    def exit_interview(self, request, pk=None):
        res = self.get_object()
        me = current_employee(request)
        is_owner = bool(me and me.pk == res.employee_id)
        existing = ExitInterview.objects.filter(resignation=res).first()
        if request.method == "GET":
            if request.membership.role not in Role.STAFF:
                raise PermissionDenied("Exit interviews are visible to HR only.")
            if not existing:
                raise NotFound("No exit interview submitted yet.")
            return Response(ExitInterviewSerializer(existing).data)
        if not is_owner:
            raise PermissionDenied("Only the leaving employee can fill the exit interview.")
        if res.status != Resignation.Status.ACCEPTED:
            raise ValidationError({"detail": ["The exit interview opens once your resignation is accepted."]})
        ser = ExitInterviewSerializer(existing, data=request.data)
        ser.is_valid(raise_exception=True)
        ser.save(resignation=res, employee=res.employee, **({} if existing else {"created_by": request.user}))
        audit(request, "update" if existing else "create", ser.instance)
        if not existing:
            services.notify_many(
                services.staff_users(exclude_user_id=request.user.pk),
                kind=Notification.Kind.LIFECYCLE,
                link="/lifecycle/exits",
                title=f"Exit interview submitted by {res.employee.full_name}",
            )
        return Response({"submitted": True}, status=200 if existing else 201)


# ------------------------------------------------------------------ settlements
class SettlementViewSet(AuditMixin, viewsets.ModelViewSet):
    serializer_class = SettlementSerializer
    permission_classes = [STAFF_ONLY]
    http_method_names = ["get", "post", "patch", "head", "options"]
    filterset_fields = ("status", "employee", "resignation")
    ordering = ("-created_at",)

    def get_queryset(self):
        return Settlement.objects.select_related(
            "employee__designation", "employee__department", "resignation", "approved_by"
        )

    def perform_create(self, serializer):
        d = dict(serializer.validated_data)
        res = d.pop("resignation")
        d.pop("employee", None)
        serializer.instance = services.create_settlement(res, actor=self.request.user, **d)
        # this override replaces AuditMixin.perform_create, so log the creation here
        audit(self.request, "create", serializer.instance)

    def perform_update(self, serializer):
        if serializer.instance.status != Settlement.Status.DRAFT:
            raise ValidationError({"detail": ["Only a draft settlement can be edited."]})
        super().perform_update(serializer)

    @action(detail=False, methods=["get"], url_path="prefill/(?P<resignation_pk>[^/.]+)")
    def prefill(self, request, resignation_pk=None):
        res = Resignation.objects.filter(pk=resignation_pk).first()
        if not res:
            raise NotFound()
        data = services.settlement_prefill(res)
        return Response({k: str(v) for k, v in data.items()})

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        s = self.get_object()
        if s.status != Settlement.Status.DRAFT:
            raise ValidationError({"detail": ["Only a draft settlement can be approved."]})
        s.status = Settlement.Status.APPROVED
        s.approved_by = request.user
        s.approved_at = timezone.now()
        s.save()
        audit(request, "approve", s)
        return Response(SettlementSerializer(s, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="mark-paid")
    def mark_paid(self, request, pk=None):
        s = self.get_object()
        if s.status != Settlement.Status.APPROVED:
            raise ValidationError({"detail": ["Approve the settlement before marking it paid."]})
        s.status = Settlement.Status.PAID
        s.paid_at = timezone.now()
        s.save()
        audit(request, "update", s, changes={"status": "paid"})
        if s.employee.user_id:
            notify(
                s.employee.user,
                kind=Notification.Kind.LIFECYCLE,
                link="/lifecycle/resignation",
                title="Your full and final settlement has been paid",
                email=True,
            )
        return Response(SettlementSerializer(s, context={"request": request}).data)
