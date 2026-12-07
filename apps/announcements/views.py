from django.db.models import Count, Exists, F, OuterRef, Q
from django.utils import timezone
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from apps.audit.mixins import AuditMixin, snapshot
from apps.audit.mixins import record as audit
from apps.core.files import file_response
from apps.core.mixins import TenantCreateMixin
from apps.core.permissions import HasRole, IsTenantMember, ReadAnyWriteStaff, Role
from apps.employees.serializers import EmployeeLiteSerializer
from apps.employees.views import current_employee

from . import services
from .models import Announcement, AnnouncementRead, Policy, PolicyAcknowledgement
from .serializers import AnnouncementSerializer, CelebrationSerializer, NewVersionSerializer, PolicySerializer

UUID_RE = r"[0-9a-fA-F-]{36}"
STAFF_ONLY = [HasRole(*Role.STAFF)]


def is_staff(request):
    return request.membership.role in Role.STAFF


class AnnouncementViewSet(AuditMixin, viewsets.ModelViewSet):
    """Feed (everyone: published, unexpired, targeted at me) + management (admin/HR).

    Staff pass `?scope=all` on the list to also see scheduled and expired posts.
    """

    serializer_class = AnnouncementSerializer
    permission_classes = [ReadAnyWriteStaff]
    lookup_value_regex = UUID_RE
    filterset_fields = ("category", "pinned", "important")
    search_fields = ("title", "body")
    ordering_fields = ("publish_at", "created_at", "title")

    def get_queryset(self):
        reads = AnnouncementRead.objects.filter(announcement_id=OuterRef("pk"), user=self.request.user)
        qs = (
            Announcement.objects.select_related("author")
            .prefetch_related("departments", "locations")
            .annotate(is_read=Exists(reads))
            .order_by("-pinned", "-publish_at")
        )
        if is_staff(self.request) and (
            self.action != "list" or self.request.query_params.get("scope") == "all"
        ):
            return qs
        qs = qs.filter(services.live_filter()).filter(services.visible_filter(current_employee(self.request)))
        unread = self.request.query_params.get("unread")
        if unread in ("1", "true", "True"):
            qs = qs.filter(is_read=False)
        return qs

    def list(self, request, *args, **kwargs):
        services.dispatch_due(request.tenant)
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        obj = self.get_object()
        if not obj.is_read:
            self._mark_read(obj)
            obj.is_read = True
        return Response(self.get_serializer(obj).data)

    def perform_create(self, serializer):
        obj = serializer.save(created_by=self.request.user, author=self.request.user)
        audit(self.request, "create", obj, changes={"after": snapshot(obj)})
        if obj.is_published and not obj.is_expired:
            services.dispatch(obj, self.request.tenant)

    def perform_update(self, serializer):
        super().perform_update(serializer)
        obj = serializer.instance
        if obj.notified_at is None and obj.is_published and not obj.is_expired:
            services.dispatch(obj, self.request.tenant)

    def _mark_read(self, obj):
        AnnouncementRead.objects.get_or_create(announcement=obj, user=self.request.user)

    @action(detail=True, methods=["post"], permission_classes=[IsTenantMember])
    def read(self, request, pk=None):
        obj = self.get_object()
        self._mark_read(obj)
        return Response({"id": str(obj.pk), "is_read": True})

    @action(detail=False, methods=["post"], url_path="mark-all-read", permission_classes=[IsTenantMember])
    def mark_all_read(self, request):
        feed = services.feed_for(current_employee(request)).exclude(reads__user=request.user)
        rows = [AnnouncementRead(announcement=a, user=request.user, tenant=request.tenant) for a in feed]
        AnnouncementRead.objects.bulk_create(rows, ignore_conflicts=True)
        return Response({"marked": len(rows)})

    @action(detail=False, methods=["get"], url_path="unread-count", permission_classes=[IsTenantMember])
    def unread_count(self, request):
        services.dispatch_due(request.tenant)
        count = services.feed_for(current_employee(request)).exclude(reads__user=request.user).count()
        return Response({"count": count})

    @action(detail=True, methods=["get"], permission_classes=STAFF_ONLY)
    def stats(self, request, pk=None):
        obj = self.get_object()
        reads = dict(AnnouncementRead.objects.filter(announcement=obj).values_list("user_id", "read_at"))
        emps = (
            services.audience_employees(obj)
            .exclude(user__isnull=True)
            .select_related("department", "designation")
        )
        read_rows, unread_rows = [], []
        for e in emps:
            data = EmployeeLiteSerializer(e, context={"request": request}).data
            if e.user_id in reads:
                read_rows.append({"employee": data, "read_at": reads[e.user_id]})
            else:
                unread_rows.append({"employee": data, "read_at": None})
        read_rows.sort(key=lambda r: r["read_at"], reverse=True)
        total = len(read_rows) + len(unread_rows)
        return Response(
            {
                "audience": total,
                "read": len(read_rows),
                "unread": len(unread_rows),
                "read_pct": round(100 * len(read_rows) / total) if total else 0,
                "read_by": read_rows,
                "not_read_by": unread_rows,
            }
        )

    @action(detail=False, methods=["get"], permission_classes=[IsTenantMember])
    def celebrations(self, request):
        try:
            days = max(1, min(90, int(request.query_params.get("days", 30))))
        except (TypeError, ValueError):
            raise ValidationError({"days": ["Must be a number."]})
        rows = services.celebrations(request.tenant, days)
        return Response(CelebrationSerializer(rows, many=True, context={"request": request}).data)


class PolicyViewSet(AuditMixin, TenantCreateMixin, viewsets.ModelViewSet):
    serializer_class = PolicySerializer
    permission_classes = [ReadAnyWriteStaff]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    lookup_value_regex = UUID_RE
    filterset_fields = ("category", "is_published", "requires_acknowledgement")
    search_fields = ("title", "summary")
    ordering_fields = ("title", "effective_date", "published_at", "created_at")

    def get_queryset(self):
        qs = Policy.objects.all()
        if is_staff(self.request):
            return qs.annotate(
                ack_count=Count(
                    "acknowledgements", filter=Q(acknowledgements__version=F("version")), distinct=True
                )
            ).order_by("title")  # Meta.ordering is dropped in GROUP BY queries
        return qs.filter(is_published=True)

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        me = current_employee(self.request) if getattr(self.request, "membership", None) else None
        if me is not None:
            ctx["my_acks"] = {
                (a.policy_id, a.version): a for a in PolicyAcknowledgement.objects.filter(employee=me)
            }
        return ctx

    def _working_users(self):
        return services.users_for_employees(services.working_employees(), self.request.tenant)

    def _ser(self, obj):
        return self.get_serializer(self.get_queryset().get(pk=obj.pk)).data

    @action(detail=True, methods=["post"], permission_classes=STAFF_ONLY)
    def publish(self, request, pk=None):
        policy = self.get_object()
        if policy.is_published:
            raise ValidationError({"detail": ["This policy is already published."]})
        policy.is_published = True
        policy.published_at = timezone.now()
        policy.save(update_fields=["is_published", "published_at", "updated_at"])
        audit(request, "update", policy, changes={"is_published": True, "version": policy.version})
        title = (
            f"Please read and acknowledge: {policy.title}"
            if policy.requires_acknowledgement
            else f"New policy published: {policy.title}"
        )
        services.notify_policy(
            policy, request.tenant, self._working_users().exclude(pk=request.user.pk), title=title
        )
        return Response(self._ser(policy))

    @action(detail=True, methods=["post"], permission_classes=STAFF_ONLY)
    def unpublish(self, request, pk=None):
        policy = self.get_object()
        policy.is_published = False
        policy.save(update_fields=["is_published", "updated_at"])
        audit(request, "update", policy, changes={"is_published": False})
        return Response(self._ser(policy))

    @action(detail=True, methods=["post"], url_path="new-version", permission_classes=STAFF_ONLY)
    def new_version(self, request, pk=None):
        policy = self.get_object()
        ser = NewVersionSerializer(data=request.data, context={"policy": policy})
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        before = policy.version
        policy.version = d["version"]
        for field in ("summary", "body", "effective_date"):
            if field in d:
                setattr(policy, field, d[field])
        if d.get("file"):
            policy.file = d["file"]
        if not (policy.body or "").strip() and not policy.file:
            raise ValidationError({"body": ["Add the policy text or attach a file."]})
        if policy.is_published:
            policy.published_at = timezone.now()
        policy.save()
        audit(request, "update", policy, changes={"version": {"from": before, "to": policy.version}})
        if policy.is_published:
            title = f"Policy updated to v{policy.version}: {policy.title}"
            if policy.requires_acknowledgement:
                title += " (please acknowledge again)"
            services.notify_policy(
                policy, request.tenant, self._working_users().exclude(pk=request.user.pk), title=title
            )
        return Response(self._ser(policy))

    @action(detail=True, methods=["get"], permission_classes=[IsTenantMember])
    def file(self, request, pk=None):
        """The attached document, for anyone who may see the policy (drafts: HR only)."""
        return file_response(self.get_object().file)

    @action(detail=True, methods=["post"], permission_classes=[IsTenantMember])
    def acknowledge(self, request, pk=None):
        policy = self.get_object()
        if not policy.is_published or not policy.requires_acknowledgement:
            raise ValidationError({"detail": ["This policy does not need an acknowledgement."]})
        me = current_employee(request)
        if me is None:
            raise ValidationError({"detail": ["Your account is not linked to an employee profile."]})
        ack, created = PolicyAcknowledgement.objects.get_or_create(
            policy=policy, employee=me, version=policy.version
        )
        if created:
            audit(request, "acknowledge", policy, changes={"version": policy.version})
        return Response(self._ser(policy))

    @action(detail=False, methods=["get"], url_path="pending-count", permission_classes=[IsTenantMember])
    def pending_count(self, request):
        return Response({"count": services.pending_policies_for(current_employee(request)).count()})

    @action(detail=True, methods=["get"], permission_classes=STAFF_ONLY)
    def status(self, request, pk=None):
        policy = self.get_object()
        acked, pending = [], []
        for emp, ack in services.acknowledgement_rows(policy):
            row = {
                "employee": EmployeeLiteSerializer(emp, context={"request": request}).data,
                "acknowledged_at": ack.acknowledged_at if ack else None,
            }
            (acked if ack else pending).append(row)
        total = len(acked) + len(pending)
        return Response(
            {
                "version": policy.version,
                "total": total,
                "acknowledged": len(acked),
                "pending": len(pending),
                "acknowledged_pct": round(100 * len(acked) / total) if total else 0,
                "acknowledged_by": acked,
                "pending_by": pending,
            }
        )

    @action(detail=True, methods=["post"], permission_classes=STAFF_ONLY)
    def remind(self, request, pk=None):
        policy = self.get_object()
        if not policy.is_published or not policy.requires_acknowledgement:
            raise ValidationError(
                {"detail": ["Only published policies that need acknowledgement can be reminded."]}
            )
        pending_ids = [e.pk for e, ack in services.acknowledgement_rows(policy) if ack is None]
        users = services.users_for_employees(
            services.working_employees().filter(pk__in=pending_ids), request.tenant
        )
        users = list(users)
        services.notify_policy(
            policy, request.tenant, users, title=f"Reminder: please acknowledge {policy.title}", email=True
        )
        audit(request, "remind", policy, changes={"reminded": len(users)})
        return Response({"reminded": len(users)})
