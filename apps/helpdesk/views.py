from django.db.models import Count, Q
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
from apps.core.permissions import HasRole, IsTenantMember, ReadAnyWriteStaff, Role
from apps.employees.models import Employee
from apps.employees.views import current_employee
from apps.notifications.models import Notification
from apps.notifications.services import notify, notify_many

from . import services
from .models import Letter, LetterKind, LetterRequest, LetterTemplate, Ticket, TicketCategory, TicketComment
from .serializers import (
    IssueLetterSerializer,
    LetterRequestSerializer,
    LetterSerializer,
    LetterTemplateSerializer,
    PreviewSerializer,
    RatingSerializer,
    RejectSerializer,
    TicketCategorySerializer,
    TicketCommentSerializer,
    TicketSerializer,
)

STAFF_ONLY = [HasRole(Role.ADMIN, Role.HR)]
TS = Ticket.Status


def is_staff(request):
    return request.membership.role in Role.STAFF


def require_employee(request):
    me = current_employee(request)
    if not me:
        raise ValidationError({"detail": ["Your account is not linked to an employee profile."]})
    return me


# ====================================================================== tickets
class TicketCategoryViewSet(AuditMixin, TenantCreateMixin, viewsets.ModelViewSet):
    serializer_class = TicketCategorySerializer
    permission_classes = [ReadAnyWriteStaff]
    filterset_fields = ("is_active",)
    search_fields = ("name",)
    pagination_class = None

    def get_queryset(self):
        services.ensure_default_categories(self.request.tenant)
        return TicketCategory.objects.select_related("default_assignee")

    def perform_destroy(self, instance):
        if instance.tickets.exists():
            instance.is_active = False
            instance.save(update_fields=["is_active", "updated_at"])
            audit(self.request, "update", instance, changes={"is_active": False})
        else:
            super().perform_destroy(instance)


class TicketViewSet(viewsets.ModelViewSet):
    serializer_class = TicketSerializer
    permission_classes = [IsTenantMember]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    http_method_names = ["get", "post", "patch", "head", "options"]
    filterset_fields = {
        "status": ["exact", "in"],
        "priority": ["exact", "in"],
        "category": ["exact"],
        "assignee": ["exact", "isnull"],
        "employee": ["exact"],
    }
    search_fields = ("subject", "description", "employee__first_name", "employee__last_name")
    ordering_fields = ("created_at", "last_activity_at", "priority", "status", "number")
    ordering = ("-created_at",)

    def get_queryset(self):
        staff = is_staff(self.request)
        comment_filter = Q() if staff else Q(comments__is_internal=False)
        qs = Ticket.objects.select_related(
            "employee__designation", "employee__department", "category", "assignee"
        ).annotate(comment_count=Count("comments", filter=comment_filter))
        me = current_employee(self.request)
        if not staff or self.request.query_params.get("mine") in ("1", "true"):
            qs = qs.filter(employee=me) if me else qs.none()
        return qs

    def perform_create(self, serializer):
        me = require_employee(self.request)
        d = dict(serializer.validated_data)
        d.pop("assignee", None)
        d.pop("status", None)
        ticket = services.create_ticket(self.request.tenant, me, self.request.user, **d)
        serializer.instance = ticket
        audit(self.request, "create", ticket, object_repr=str(ticket))

    def partial_update(self, request, *args, **kwargs):
        if not is_staff(request):
            raise PermissionDenied("Only HR or an admin can change a ticket.")
        ticket = self.get_object()
        ser = self.get_serializer(ticket, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        allowed = {"status", "priority", "category", "assignee"}
        changes = {}
        old_status, old_assignee = ticket.status, ticket.assignee_id
        for key, value in d.items():
            if key not in allowed:
                continue
            if key == "status":
                services.set_status(ticket, value)
            else:
                setattr(ticket, key, value)
            changes[key] = str(getattr(value, "pk", value))
        ticket.last_activity_at = timezone.now()
        ticket.save()
        audit(request, "update", ticket, changes=changes)
        if (
            ticket.assignee_id
            and ticket.assignee_id != old_assignee
            and ticket.assignee_id != request.user.pk
        ):
            notify(
                ticket.assignee,
                kind=Notification.Kind.HELPDESK,
                link=services.LINK,
                title=f"Ticket {ticket.code} assigned to you",
                body=ticket.subject,
            )
        if ticket.status != old_status:
            services.notify_ticket_owner(
                ticket,
                f"Ticket {ticket.code} is now {ticket.get_status_display().lower()}",
                ticket.subject,
            )
        return Response(self.get_serializer(self.get_queryset().get(pk=ticket.pk)).data)

    def update(self, request, *args, **kwargs):
        raise PermissionDenied("Use PATCH to change a ticket.")

    @action(detail=True, methods=["get", "post"])
    def comments(self, request, pk=None):
        ticket = self.get_object()
        staff = is_staff(request)
        if request.method == "GET":
            qs = ticket.comments.select_related("author", "ticket__employee")
            if not staff:
                qs = qs.filter(is_internal=False)
            return Response(TicketCommentSerializer(qs, many=True).data)

        ser = TicketCommentSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        is_owner = ticket.employee.user_id == request.user.pk
        internal = bool(ser.validated_data.get("is_internal")) and staff
        if not staff and ticket.status == TS.CLOSED:
            raise ValidationError({"detail": ["This ticket is closed. Raise a new ticket instead."]})
        comment = TicketComment.objects.create(
            tenant=request.tenant,
            created_by=request.user,
            ticket=ticket,
            author=request.user,
            body=ser.validated_data["body"],
            is_internal=internal,
        )
        if is_owner and not internal:
            if ticket.status == TS.RESOLVED:
                services.set_status(ticket, TS.OPEN)  # employee reply reopens a resolved ticket
            elif ticket.status == TS.WAITING:
                services.set_status(ticket, TS.IN_PROGRESS if ticket.assignee_id else TS.OPEN)
        ticket.last_activity_at = timezone.now()
        ticket.save()
        if not internal:
            title = f"New reply on {ticket.code}"
            if is_owner:
                targets = (
                    [ticket.assignee]
                    if ticket.assignee_id
                    else services.staff_users(request.tenant, exclude_user_id=request.user.pk)
                )
                notify_many(
                    [u for u in targets if u.pk != request.user.pk],
                    kind=Notification.Kind.HELPDESK,
                    link=services.LINK,
                    title=title,
                    body=comment.body[:200],
                )
            else:
                services.notify_ticket_owner(ticket, title, comment.body[:200])
        return Response(TicketCommentSerializer(comment).data, status=201)

    @action(detail=True, methods=["get"])
    def attachment(self, request, pk=None):
        """The file attached when the ticket was raised, for anyone who may see the ticket."""
        return file_response(self.get_object().attachment)

    @action(detail=True, methods=["post"])
    def rate(self, request, pk=None):
        ticket = self.get_object()
        if ticket.employee.user_id != request.user.pk:
            raise PermissionDenied("Only the employee who raised the ticket can rate it.")
        if ticket.status not in (TS.RESOLVED, TS.CLOSED):
            raise ValidationError({"detail": ["You can rate a ticket once it is resolved."]})
        ser = RatingSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        ticket.rating = ser.validated_data["rating"]
        ticket.rating_comment = ser.validated_data["comment"]
        ticket.save(update_fields=["rating", "rating_comment", "updated_at"])
        return Response(self.get_serializer(self.get_queryset().get(pk=ticket.pk)).data)

    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        ticket = self.get_object()
        if ticket.employee.user_id != request.user.pk and not is_staff(request):
            raise PermissionDenied()
        if ticket.status == TS.CLOSED:
            raise ValidationError({"detail": ["This ticket is already closed."]})
        services.set_status(ticket, TS.CLOSED)
        ticket.last_activity_at = timezone.now()
        ticket.save()
        audit(request, "update", ticket, changes={"status": "closed"})
        return Response(self.get_serializer(self.get_queryset().get(pk=ticket.pk)).data)

    @action(detail=False, methods=["get"], permission_classes=STAFF_ONLY)
    def assignees(self, request):
        users = services.staff_users(request.tenant)
        return Response([{"id": str(u.pk), "full_name": u.full_name, "email": u.email} for u in users])

    @action(detail=False, methods=["get"], permission_classes=STAFF_ONLY)
    def stats(self, request):
        qs = Ticket.objects.all()
        by_status = dict(qs.values_list("status").annotate(c=Count("id")).values_list("status", "c"))
        return Response(
            {
                "by_status": by_status,
                "unassigned": qs.filter(assignee__isnull=True)
                .exclude(status__in=[TS.RESOLVED, TS.CLOSED])
                .count(),
                "mine": qs.filter(assignee=request.user).exclude(status__in=[TS.RESOLVED, TS.CLOSED]).count(),
            }
        )


# ====================================================================== letters
class LetterTemplateViewSet(AuditMixin, TenantCreateMixin, viewsets.ModelViewSet):
    serializer_class = LetterTemplateSerializer
    permission_classes = STAFF_ONLY
    filterset_fields = ("kind", "is_active")
    search_fields = ("name",)
    pagination_class = None

    def get_queryset(self):
        services.ensure_default_templates(self.request.tenant)
        return LetterTemplate.objects.all()

    def perform_destroy(self, instance):
        if instance.letters.exists():
            instance.is_active = False
            instance.save(update_fields=["is_active", "updated_at"])
        else:
            super().perform_destroy(instance)

    @action(detail=False, methods=["get"])
    def placeholders(self, request):
        return Response(["{{" + p + "}}" for p in services.PLACEHOLDERS])

    @action(detail=False, methods=["post"])
    def preview(self, request):
        ser = PreviewSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        employee = (
            Employee.objects.select_related("designation", "department", "location")
            .filter(pk=d["employee"])
            .first()
        )
        if not employee:
            raise ValidationError({"employee": ["Employee not found."]})
        body = d.get("body")
        if not body:
            tpl = LetterTemplate.objects.filter(pk=d.get("template")).first() if d.get("template") else None
            if not tpl:
                raise ValidationError({"template": ["Choose a template or write the letter."]})
            body = tpl.body
        return Response({"body": services.render_letter(body, employee, request.tenant)})


def issue_letter(request, employee, *, kind=None, template_id=None, title="", body=""):
    template = None
    if template_id:
        template = LetterTemplate.objects.filter(pk=template_id).first()
        if not template:
            raise ValidationError({"template": ["Template not found."]})
    elif kind and not body:
        template = LetterTemplate.objects.filter(kind=kind, is_active=True).first()
    if not body:
        if not template:
            raise ValidationError({"body": ["Choose a template or write the letter text."]})
        body = template.body
    kind = kind or (template.kind if template else LetterKind.CUSTOM)
    title = (title or "").strip() or (template.name if template else LetterKind(kind).label)
    letter = Letter.objects.create(
        tenant=request.tenant,
        created_by=request.user,
        employee=employee,
        template=template,
        kind=kind,
        title=title,
        body=services.render_letter(body, employee, request.tenant),
        issued_by=request.user,
        issued_at=timezone.now(),
    )
    audit(request, "create", letter, object_repr=f"{title} for {employee.full_name}")
    if employee.user_id and employee.user_id != request.user.pk:
        notify(
            employee.user,
            kind=Notification.Kind.HELPDESK,
            link=f"{services.LINK}/letters",
            title=f"Your {title.lower()} is ready",
            body="You can view and download it under Helpdesk > Letters.",
        )
    return letter


class LetterViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = LetterSerializer
    permission_classes = [IsTenantMember]
    filterset_fields = ("employee", "kind")
    search_fields = ("title", "employee__first_name", "employee__last_name", "employee__employee_code")
    ordering = ("-issued_at",)

    def get_queryset(self):
        qs = Letter.objects.select_related("employee__designation", "employee__department", "issued_by")
        me = current_employee(self.request)
        if not is_staff(self.request) or self.request.query_params.get("mine") in ("1", "true"):
            qs = qs.filter(employee=me) if me else qs.none()
        return qs

    def create(self, request, *args, **kwargs):
        if not is_staff(request):
            raise PermissionDenied("Only HR or an admin can issue letters.")
        ser = IssueLetterSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        employee = (
            Employee.objects.select_related("designation", "department", "location")
            .filter(pk=d.get("employee"))
            .first()
            if d.get("employee")
            else None
        )
        if not employee:
            raise ValidationError({"employee": ["Choose an employee."]})
        letter = issue_letter(
            request,
            employee,
            kind=d.get("kind"),
            template_id=d.get("template"),
            title=d.get("title", ""),
            body=d.get("body", ""),
        )
        return Response(LetterSerializer(letter, context={"request": request}).data, status=201)

    def perform_destroy(self, instance):
        if not is_staff(self.request):
            raise PermissionDenied("Only HR or an admin can revoke letters.")
        audit(self.request, "delete", instance, object_repr=str(instance))
        LetterRequest.objects.filter(letter=instance).update(status=LetterRequest.Status.PENDING, letter=None)
        instance.delete()


class LetterRequestViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin, viewsets.GenericViewSet
):
    serializer_class = LetterRequestSerializer
    permission_classes = [IsTenantMember]
    filterset_fields = {"status": ["exact", "in"], "kind": ["exact"], "employee": ["exact"]}
    ordering = ("-created_at",)

    def get_queryset(self):
        qs = LetterRequest.objects.select_related(
            "employee__designation", "employee__department", "decided_by"
        )
        me = current_employee(self.request)
        if not is_staff(self.request) or self.request.query_params.get("mine") in ("1", "true"):
            qs = qs.filter(employee=me) if me else qs.none()
        return qs

    def perform_create(self, serializer):
        me = require_employee(self.request)
        kind = serializer.validated_data["kind"]
        if LetterRequest.objects.filter(employee=me, kind=kind, status=LetterRequest.Status.PENDING).exists():
            raise ValidationError({"kind": ["You already have a pending request for this letter."]})
        req = serializer.save(tenant=self.request.tenant, created_by=self.request.user, employee=me)
        audit(self.request, "create", req, object_repr=f"Letter request {req.get_kind_display()}")
        notify_many(
            services.staff_users(self.request.tenant, exclude_user_id=self.request.user.pk),
            kind=Notification.Kind.HELPDESK,
            link=f"{services.LINK}/letters",
            title=f"{me.full_name} requested a {req.get_kind_display().lower()}",
            body=req.purpose[:200],
        )

    def _pending(self, req):
        if req.status != LetterRequest.Status.PENDING:
            raise ValidationError({"detail": ["This request has already been decided."]})

    @action(detail=True, methods=["get"], permission_classes=STAFF_ONLY)
    def preview(self, request, pk=None):
        """Rendered letter text for HR to review and edit before issuing."""
        req = self.get_object()
        tpl_id = request.query_params.get("template")
        tpl = LetterTemplate.objects.filter(pk=tpl_id).first() if tpl_id else None
        tpl = tpl or LetterTemplate.objects.filter(kind=req.kind, is_active=True).first()
        if not tpl:
            return Response({"template": None, "title": req.get_kind_display(), "body": ""})
        emp = Employee.objects.select_related("designation", "department", "location").get(pk=req.employee_id)
        return Response(
            {
                "template": str(tpl.pk),
                "title": tpl.name,
                "body": services.render_letter(tpl.body, emp, request.tenant),
            }
        )

    @action(detail=True, methods=["post"], permission_classes=STAFF_ONLY)
    def issue(self, request, pk=None):
        req = self.get_object()
        self._pending(req)
        ser = IssueLetterSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        employee = Employee.objects.select_related("designation", "department", "location").get(
            pk=req.employee_id
        )
        letter = issue_letter(
            request,
            employee,
            kind=req.kind,
            template_id=d.get("template"),
            title=d.get("title", ""),
            body=d.get("body", ""),
        )
        req.status = LetterRequest.Status.ISSUED
        req.decided_by, req.decided_at, req.letter = request.user, timezone.now(), letter
        req.save()
        return Response(LetterRequestSerializer(req, context={"request": request}).data)

    @action(detail=True, methods=["post"], permission_classes=STAFF_ONLY)
    def reject(self, request, pk=None):
        req = self.get_object()
        self._pending(req)
        ser = RejectSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        req.status = LetterRequest.Status.REJECTED
        req.decided_by, req.decided_at = request.user, timezone.now()
        req.rejection_reason = ser.validated_data["reason"].strip()
        req.save()
        audit(request, "reject", req, object_repr=f"Letter request {req.get_kind_display()}")
        if req.employee.user_id:
            notify(
                req.employee.user,
                kind=Notification.Kind.HELPDESK,
                link=f"{services.LINK}/letters",
                title=f"Your {req.get_kind_display().lower()} request was declined",
                body=req.rejection_reason,
            )
        return Response(LetterRequestSerializer(req, context={"request": request}).data)
