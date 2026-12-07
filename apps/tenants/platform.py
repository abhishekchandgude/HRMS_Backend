"""Platform super-admin API: every company, its members and employees, and all users.

Only `is_superuser` accounts may call it. These views deliberately work across
tenants, so they drop whatever tenant the caller's token activated: with no
active tenant the ORM must use `unscoped` managers and PostgreSQL row-level
security lets the query see every company. Per-company changes are written to
that company's own audit log, so its admins can see what the platform did.
"""

from datetime import timedelta

from django.db import transaction
from django.db.models import Count, IntegerField, OuterRef, Prefetch, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework import generics, mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.emails import send_invitation_email
from apps.accounts.models import Invitation, Membership, User
from apps.audit.mixins import record
from apps.core.permissions import IsPlatformAdmin, Role
from apps.core.tenancy import _current_tenant, activate_db_tenant, tenant_context

from .models import Tenant
from .serializers import TenantSerializer, TenantSignupSerializer
from .services import ReviewError, create_tenant_with_admin, review


# ------------------------------------------------------------------ base
class PlatformMixin:
    permission_classes = [IsPlatformAdmin]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)  # authenticates (may activate a tenant) + permissions
        # Platform views span tenants: clear the tenant so RLS does not narrow them to one company.
        # TenantContextMiddleware restores a clean context after the request.
        _current_tenant.set(None)
        activate_db_tenant(None)


def audit(request, tenant, action, changes=None, note=""):
    """Record a platform action in the company's own audit log."""
    with tenant_context(tenant):
        record(
            request,
            action,
            tenant,
            changes={"by": "platform admin", **({"note": note} if note else {}), **(changes or {})},
            object_repr=f"{tenant.name} (platform)",
        )


def employee_count_subquery(**filters):
    from apps.employees.models import Employee

    qs = (
        Employee.unscoped.filter(tenant=OuterRef("pk"), **filters)
        .exclude(status="exited")
        .order_by()
        .values("tenant")
        .annotate(c=Count("id"))
        .values("c")
    )
    return Coalesce(Subquery(qs, output_field=IntegerField()), 0)


# ------------------------------------------------------------------ serializers
class AdminLiteSerializer(serializers.Serializer):
    id = serializers.UUIDField(source="user.id")
    full_name = serializers.CharField(source="user.full_name")
    email = serializers.EmailField(source="user.email")


class PlatformTenantSerializer(TenantSerializer):
    employee_count = serializers.IntegerField(read_only=True, default=0)
    member_count = serializers.IntegerField(read_only=True, default=0)
    admins = serializers.SerializerMethodField()
    reviewed_by_name = serializers.CharField(source="reviewed_by.full_name", read_only=True, default=None)

    class Meta(TenantSerializer.Meta):
        fields = TenantSerializer.Meta.fields + (
            "employee_count",
            "member_count",
            "admins",
            "reviewed_at",
            "reviewed_by_name",
            "review_note",
            "updated_at",
        )
        # status changes only through the approve / reject / suspend / activate actions
        read_only_fields = ("id", "slug", "status", "created_at", "updated_at", "reviewed_at", "review_note")

    def get_admins(self, obj):
        rows = getattr(obj, "admin_memberships", None)
        if rows is None:
            rows = obj.memberships.filter(role=Role.ADMIN, is_active=True).select_related("user")
        return AdminLiteSerializer(rows, many=True).data


class CreateCompanySerializer(TenantSignupSerializer):
    plan = serializers.ChoiceField(choices=Tenant.Plan.choices, default=Tenant.Plan.FREE)
    max_employees = serializers.IntegerField(min_value=1, required=False)
    status = serializers.ChoiceField(
        choices=[(Tenant.Status.ACTIVE, "Active"), (Tenant.Status.TRIAL, "Trial")],
        default=Tenant.Status.ACTIVE,
    )


class ReviewSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, max_length=1000)
    status = serializers.ChoiceField(
        choices=[(Tenant.Status.ACTIVE, "Active"), (Tenant.Status.TRIAL, "Trial")], required=False
    )


class PlatformMemberSerializer(serializers.ModelSerializer):
    user_id = serializers.UUIDField(source="user.id", read_only=True)
    email = serializers.EmailField(source="user.email", read_only=True)
    full_name = serializers.CharField(source="user.full_name", read_only=True)
    user_active = serializers.BooleanField(source="user.is_active", read_only=True)
    last_login = serializers.DateTimeField(source="user.last_login", read_only=True)

    class Meta:
        model = Membership
        fields = (
            "id",
            "user_id",
            "email",
            "full_name",
            "role",
            "is_active",
            "user_active",
            "last_used_at",
            "last_login",
            "created_at",
        )
        read_only_fields = ("id", "last_used_at", "created_at")


class InviteAdminSerializer(serializers.Serializer):
    email = serializers.EmailField()
    role = serializers.ChoiceField(choices=Role.CHOICES, default=Role.ADMIN)


class PlatformEmployeeSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    employee_code = serializers.CharField()
    full_name = serializers.SerializerMethodField()
    work_email = serializers.EmailField()
    department = serializers.CharField(source="department.name", default=None)
    designation = serializers.CharField(source="designation.title", default=None)
    status = serializers.CharField()
    employment_type = serializers.CharField()
    date_joined = serializers.DateField()
    has_login = serializers.SerializerMethodField()

    def get_full_name(self, obj):
        return f"{obj.first_name} {obj.last_name}".strip()

    def get_has_login(self, obj):
        return obj.user_id is not None


class CompanyLiteSerializer(serializers.Serializer):
    tenant_id = serializers.UUIDField(source="tenant.id")
    name = serializers.CharField(source="tenant.name")
    status = serializers.CharField(source="tenant.status")
    role = serializers.CharField()
    is_active = serializers.BooleanField()


class PlatformUserSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(read_only=True)
    companies = CompanyLiteSerializer(source="memberships", many=True, read_only=True)

    class Meta:
        model = User
        fields = (
            "id",
            "email",
            "full_name",
            "first_name",
            "last_name",
            "is_active",
            "is_superuser",
            "last_login",
            "date_joined",
            "companies",
        )
        read_only_fields = (
            "id",
            "email",
            "full_name",
            "is_superuser",
            "last_login",
            "date_joined",
            "companies",
        )


# ------------------------------------------------------------------ views
class PlatformStatsView(PlatformMixin, APIView):
    """Numbers for the platform overview page."""

    def get(self, request):
        from apps.employees.models import Employee

        by_status = dict(Tenant.objects.values_list("status").annotate(c=Count("id")).order_by())
        since = timezone.now() - timedelta(days=30)
        companies = annotated_companies()
        pending = companies.filter(status=Tenant.Status.PENDING).order_by("created_at")[:10]
        recent = companies.order_by("-created_at")[:8]
        return Response(
            {
                "companies": {
                    "total": sum(by_status.values()),
                    **{s: by_status.get(s, 0) for s in Tenant.Status.values},
                },
                "users": {
                    "total": User.objects.count(),
                    "active": User.objects.filter(is_active=True).count(),
                    "super_admins": User.objects.filter(is_superuser=True, is_active=True).count(),
                },
                "employees": Employee.unscoped.exclude(status="exited").count(),
                "signups_30d": Tenant.objects.filter(created_at__gte=since).count(),
                "pending": PlatformTenantSerializer(pending, many=True).data,
                "recent": PlatformTenantSerializer(recent, many=True).data,
            }
        )


def annotated_companies():
    return (
        Tenant.objects.select_related("reviewed_by")
        .annotate(
            employee_count=employee_count_subquery(),
            member_count=Count("memberships", filter=Q(memberships__is_active=True), distinct=True),
        )
        .prefetch_related(
            Prefetch(
                "memberships",
                queryset=Membership.objects.filter(role=Role.ADMIN, is_active=True).select_related("user"),
                to_attr="admin_memberships",
            )
        )
    )


class PlatformCompanyViewSet(
    PlatformMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = PlatformTenantSerializer
    search_fields = ("name", "slug", "contact_email")
    filterset_fields = ("status", "plan")
    ordering_fields = ("name", "created_at", "employee_count", "status")
    ordering = ("-created_at",)

    def get_queryset(self):
        return annotated_companies()

    # --- create a company directly (already approved)
    def create(self, request):
        ser = CreateCompanySerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        tenant, _, _ = create_tenant_with_admin(
            **ser.validated_data, reviewed_by=request.user, must_change_password=True
        )
        audit(request, tenant, "create", {"status": tenant.status})
        return Response(self.get_serializer(self.get_queryset().get(pk=tenant.pk)).data, status=201)

    def perform_update(self, serializer):
        before = {f: getattr(serializer.instance, f) for f in serializer.validated_data}
        tenant = serializer.save()
        changes = {
            f: [str(before[f]), str(getattr(tenant, f))] for f in before if before[f] != getattr(tenant, f)
        }
        if changes:
            audit(self.request, tenant, "update", changes)

    def retrieve(self, request, *args, **kwargs):
        tenant = self.get_object()
        data = self.get_serializer(tenant).data
        data["overview"] = company_overview(tenant)
        return Response(data)

    # --- review actions
    def _review(self, request, verb, audit_action):
        tenant = self.get_object()
        ser = ReviewSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            tenant = review(
                tenant,
                verb,
                request.user,
                ser.validated_data.get("note", ""),
                ser.validated_data.get("status"),
            )
        except ReviewError as exc:
            raise ValidationError({"detail": [str(exc)]}) from exc
        audit(request, tenant, audit_action, {"status": tenant.status}, ser.validated_data.get("note", ""))
        return Response(self.get_serializer(self.get_queryset().get(pk=tenant.pk)).data)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        return self._review(request, "approve", "approve")

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        return self._review(request, "reject", "reject")

    @action(detail=True, methods=["post"])
    def suspend(self, request, pk=None):
        return self._review(request, "suspend", "update")

    @action(detail=True, methods=["post"])
    def activate(self, request, pk=None):
        return self._review(request, "activate", "update")

    # --- people in the company
    @action(detail=True, methods=["get"])
    def members(self, request, pk=None):
        tenant = self.get_object()
        qs = Membership.objects.filter(tenant=tenant).select_related("user").order_by("role", "user__email")
        role = request.query_params.get("role")
        if role:
            qs = qs.filter(role=role)
        return Response(PlatformMemberSerializer(qs, many=True).data)

    @action(detail=True, methods=["post"], url_path="invite")
    def invite(self, request, pk=None):
        """Invite a person (by default a new admin) into the company."""
        tenant = self.get_object()
        if not tenant.is_active:
            raise ValidationError({"detail": ["Approve or reactivate the company before inviting people."]})
        ser = InviteAdminSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        email = ser.validated_data["email"].lower()
        if Membership.objects.filter(tenant=tenant, user__email__iexact=email).exists():
            raise ValidationError({"email": ["This person is already a member of the company."]})
        inv = Invitation.objects.create(
            tenant=tenant, email=email, role=ser.validated_data["role"], invited_by=request.user
        )
        transaction.on_commit(lambda: send_invitation_email(inv))
        audit(request, tenant, "create", {"invited": email, "role": inv.role})
        return Response(
            {"id": str(inv.id), "email": inv.email, "role": inv.role, "expires_at": inv.expires_at},
            status=201,
        )

    @action(detail=True, methods=["get"])
    def employees(self, request, pk=None):
        """Read-only employee directory of one company."""
        from apps.employees.models import Employee

        tenant = self.get_object()
        qs = (
            Employee.unscoped.filter(tenant=tenant)
            .select_related("department", "designation")
            .order_by("employee_code")
        )
        q = request.query_params.get("search")
        if q:
            qs = qs.filter(
                Q(first_name__icontains=q)
                | Q(last_name__icontains=q)
                | Q(work_email__icontains=q)
                | Q(employee_code__icontains=q)
            )
        st = request.query_params.get("status")
        if st:
            qs = qs.filter(status=st)
        page = self.paginate_queryset(qs)
        return self.get_paginated_response(PlatformEmployeeSerializer(page, many=True).data)


def company_overview(tenant) -> dict:
    from apps.attendance.models import AttendanceRecord
    from apps.attendance.services import local_today
    from apps.employees.models import Employee
    from apps.leave.models import LeaveRequest
    from apps.organization.models import Department, Location

    emp = Employee.unscoped.filter(tenant=tenant)
    by_status = dict(emp.values_list("status").annotate(c=Count("id")).order_by())
    today = local_today(tenant)
    return {
        "employees": {s: by_status.get(s, 0) for s in ("probation", "active", "notice", "exited")},
        "departments": Department.unscoped.filter(tenant=tenant).count(),
        "locations": Location.unscoped.filter(tenant=tenant).count(),
        "pending_leave": LeaveRequest.unscoped.filter(tenant=tenant, status="pending").count(),
        "present_today": AttendanceRecord.unscoped.filter(
            tenant=tenant, date=today, check_in__isnull=False
        ).count(),
        "admins": Membership.objects.filter(tenant=tenant, role=Role.ADMIN, is_active=True).count(),
    }


class PlatformMemberView(PlatformMixin, generics.UpdateAPIView):
    """Change one person's role or access in a company."""

    serializer_class = PlatformMemberSerializer
    queryset = Membership.objects.select_related("user", "tenant")
    http_method_names = ["patch"]

    def perform_update(self, serializer):
        m = serializer.instance
        new_role = serializer.validated_data.get("role", m.role)
        new_active = serializer.validated_data.get("is_active", m.is_active)
        losing_admin = m.role == Role.ADMIN and m.is_active and (new_role != Role.ADMIN or not new_active)
        if losing_admin:
            others = Membership.objects.filter(tenant=m.tenant, role=Role.ADMIN, is_active=True).exclude(
                pk=m.pk
            )
            if not others.exists():
                raise ValidationError(
                    {"detail": ["This is the company's only admin. Make someone else admin first."]}
                )
        before = {"role": m.role, "is_active": m.is_active}
        m = serializer.save()
        changes = {k: [before[k], getattr(m, k)] for k in before if before[k] != getattr(m, k)}
        if changes:
            audit(self.request, m.tenant, "update", {"member": m.user.email, **changes})


class PlatformUserViewSet(
    PlatformMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """Every login on the platform, with the companies it belongs to."""

    serializer_class = PlatformUserSerializer
    search_fields = ("email", "first_name", "last_name")
    filterset_fields = ("is_active", "is_superuser")
    ordering_fields = ("email", "date_joined", "last_login")
    ordering = ("-date_joined",)
    http_method_names = ["get", "patch"]

    def get_queryset(self):
        return User.objects.prefetch_related(
            Prefetch(
                "memberships", queryset=Membership.objects.select_related("tenant").order_by("tenant__name")
            )
        )

    def perform_update(self, serializer):
        if serializer.instance == self.request.user and serializer.validated_data.get("is_active") is False:
            raise ValidationError({"detail": ["You cannot deactivate your own account."]})
        serializer.save()
