import csv
import io

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Count
from django.utils import timezone
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from apps.accounts import emails
from apps.accounts.models import Invitation, Membership
from apps.accounts.serializers import InvitationSerializer
from apps.audit.mixins import AuditMixin, diff, record, snapshot
from apps.core.files import file_response
from apps.core.permissions import HasRole, IsTenantMember, Role
from apps.core.tenancy import get_current_tenant
from apps.organization.models import Department, Designation, Location

from .models import Address, BankDetail, Document, EmergencyContact, Employee, EmploymentHistory
from .serializers import (
    AddressSerializer,
    BankDetailSerializer,
    DocumentSerializer,
    EmergencyContactSerializer,
    EmployeeImportRowSerializer,
    EmployeeListSerializer,
    EmployeeLiteSerializer,
    EmployeeSerializer,
    EmploymentHistorySerializer,
)
from .services import ensure_manager_role


def current_employee(request):
    """The caller's employee profile (cached per request), with hot relations preloaded."""
    cached = getattr(request, "_current_employee", None)
    if cached is not None:
        return cached or None
    emp = (
        Employee.objects.filter(user=request.user)
        .select_related("manager", "department", "designation", "location", "shift")
        .first()
    )
    request._current_employee = emp or False
    return emp


def can_view_employee(request, employee) -> bool:
    role = request.membership.role
    if role in Role.STAFF:
        return True
    me = current_employee(request)
    if me is None:
        return False
    if me.pk == employee.pk:
        return True
    return role == Role.MANAGER and employee.is_managed_by(me)


class EmployeeViewSet(AuditMixin, viewsets.ModelViewSet):
    """Directory + profile. Everyone can see the directory (lite fields);
    HR/Admin see & edit everything; employees edit a few personal fields on themselves."""

    permission_classes = [IsTenantMember]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    search_fields = ("first_name", "last_name", "employee_code", "work_email", "phone")
    ordering_fields = ("first_name", "last_name", "employee_code", "date_joined", "created_at")
    filterset_fields = {
        "status": ["exact", "in"],
        "department": ["exact"],
        "designation": ["exact"],
        "location": ["exact"],
        "manager": ["exact"],
        "employment_type": ["exact"],
    }

    def get_queryset(self):
        qs = Employee.objects.select_related(
            "department", "designation", "location", "shift", "manager", "user"
        )
        if self.action == "retrieve":
            qs = qs.annotate(reports_count=Count("reports"))
        if self.action == "list" and self.request.query_params.get("exclude_exited", "1") == "1":
            qs = qs.exclude(status=Employee.Status.EXITED)
        return qs

    def get_serializer_class(self):
        if self.action == "list":
            return EmployeeListSerializer
        return EmployeeSerializer

    def get_permissions(self):
        if self.action in ("create", "destroy", "invite", "import_csv", "import_template", "bulk_manager"):
            return [HasRole(Role.ADMIN, Role.HR)()]
        return super().get_permissions()

    def retrieve(self, request, *args, **kwargs):
        obj = self.get_object()
        if not can_view_employee(request, obj):
            raise PermissionDenied("You can only view your own profile or your team.")
        return Response(self.get_serializer(obj).data)

    def perform_create(self, serializer):
        tenant = get_current_tenant()
        active = Employee.objects.exclude(status=Employee.Status.EXITED).count()
        if active >= tenant.max_employees:
            raise ValidationError(
                {"detail": [f"Your plan allows {tenant.max_employees} employees. Upgrade to add more."]}
            )
        code = serializer.validated_data.get("employee_code") or tenant.next_employee_code()
        emp = serializer.save(tenant=tenant, created_by=self.request.user, employee_code=code)
        record(self.request, "create", emp, changes={"after": snapshot(emp)})
        EmploymentHistory.objects.create(
            tenant=tenant,
            employee=emp,
            effective_date=emp.date_joined or timezone.localdate(),
            department=emp.department,
            designation=emp.designation,
            manager=emp.manager,
            status=emp.status,
            note="Joined",
            created_by=self.request.user,
        )
        ensure_manager_role(emp.manager, tenant, request=self.request)

    def update(self, request, *args, **kwargs):
        obj = self.get_object()
        role = request.membership.role
        if role not in Role.STAFF:
            me = current_employee(request)
            if not me or me.pk != obj.pk:
                raise PermissionDenied("You can only edit your own profile.")
        return super().update(request, *args, **kwargs)

    def perform_update(self, serializer):
        before = serializer.instance
        before_snap = snapshot(before)
        org_before = (before.department_id, before.designation_id, before.manager_id, before.status)
        emp = serializer.save()
        record(self.request, "update", emp, changes=diff(before_snap, snapshot(emp)))
        after = (emp.department_id, emp.designation_id, emp.manager_id, emp.status)
        if org_before != after:
            EmploymentHistory.objects.create(
                tenant=emp.tenant,
                employee=emp,
                effective_date=timezone.localdate(),
                department=emp.department,
                designation=emp.designation,
                manager=emp.manager,
                status=emp.status,
                note="Updated",
                created_by=self.request.user,
            )
        if emp.manager_id and emp.manager_id != org_before[2]:
            ensure_manager_role(emp.manager, emp.tenant, request=self.request)
        if emp.status == Employee.Status.EXITED and emp.user_id:
            Membership.objects.filter(tenant=emp.tenant, user_id=emp.user_id).update(is_active=False)

    def perform_destroy(self, instance):
        # Soft exit instead of deleting history.
        instance.status = Employee.Status.EXITED
        instance.date_exited = instance.date_exited or timezone.localdate()
        instance.save(update_fields=["status", "date_exited", "updated_at"])
        record(self.request, "delete", instance, changes={"soft_exit": True})
        if instance.user_id:
            Membership.objects.filter(tenant=instance.tenant, user_id=instance.user_id).update(
                is_active=False
            )

    # ---- extra endpoints ---------------------------------------------
    @action(detail=False, methods=["get"], url_path="me")
    def me(self, request):
        emp = (
            Employee.objects.select_related(
                "department", "designation", "location", "shift", "manager", "user"
            )
            .annotate(reports_count=Count("reports"))
            .filter(user=request.user)
            .first()
        )
        if not emp:
            return Response({"detail": "No employee profile linked to your account."}, status=404)
        return Response(EmployeeSerializer(emp, context={"request": request}).data)

    @action(detail=False, methods=["get"], url_path="lite")
    def lite(self, request):
        """Unpaginated compact list for pickers (max 1000)."""
        qs = self.filter_queryset(
            Employee.objects.select_related("designation", "department").exclude(
                status=Employee.Status.EXITED
            )
        )[:1000]
        return Response(EmployeeLiteSerializer(qs, many=True, context={"request": request}).data)

    @action(detail=False, methods=["get"], url_path="team")
    def team(self, request):
        me = current_employee(request)
        if not me:
            return Response([])
        qs = (
            Employee.objects.select_related("department", "designation", "location", "manager", "user")
            .filter(manager=me)
            .exclude(status=Employee.Status.EXITED)
        )
        return Response(EmployeeListSerializer(qs, many=True, context={"request": request}).data)

    @action(detail=False, methods=["get"], url_path="tree")
    def tree(self, request):
        emps = list(
            Employee.objects.select_related("designation", "department").exclude(
                status=Employee.Status.EXITED
            )
        )
        by_manager: dict = {}
        ids = {e.id for e in emps}
        for e in emps:
            key = e.manager_id if e.manager_id in ids else None
            by_manager.setdefault(key, []).append(e)

        def build(mid, depth=0):
            if depth > 15:
                return []
            return [
                {
                    **EmployeeLiteSerializer(e, context={"request": request}).data,
                    "children": build(e.id, depth + 1),
                }
                for e in by_manager.get(mid, [])
            ]

        return Response(build(None))

    @action(detail=True, methods=["get"])
    def history(self, request, pk=None):
        emp = self.get_object()
        if not can_view_employee(request, emp):
            raise PermissionDenied()
        qs = EmploymentHistory.objects.filter(employee=emp).select_related(
            "department", "designation", "manager"
        )
        return Response(EmploymentHistorySerializer(qs, many=True).data)

    @action(detail=True, methods=["post"])
    def invite(self, request, pk=None):
        """Create a login invitation for an employee without a user account."""
        emp = self.get_object()
        if emp.user_id:
            return Response({"detail": "This employee already has a login."}, status=400)
        email = (request.data.get("email") or emp.work_email or "").lower()
        if not email:
            raise ValidationError({"email": ["Provide an email to send the invitation to."]})
        role = request.data.get("role", Role.EMPLOYEE)
        if role not in Role.ALL:
            raise ValidationError({"role": ["Invalid role."]})
        if Membership.objects.filter(
            tenant=request.tenant, user__email__iexact=email, is_active=True
        ).exists():
            raise ValidationError({"email": ["This email already belongs to a member of your organisation."]})
        Invitation.objects.filter(tenant=request.tenant, employee=emp, accepted_at__isnull=True).delete()
        inv = Invitation.objects.create(
            tenant=request.tenant, email=email, role=role, employee=emp, invited_by=request.user
        )
        if not emp.work_email:
            emp.work_email = email
            emp.save(update_fields=["work_email"])
        emails.send_invitation_email(inv)
        return Response(InvitationSerializer(inv).data, status=201)

    @action(detail=False, methods=["get"], url_path="import-template")
    def import_template(self, request):
        from django.http import HttpResponse

        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(
            [
                "employee_code",
                "first_name",
                "last_name",
                "work_email",
                "phone",
                "department",
                "designation",
                "location",
                "manager_code",
                "date_joined",
                "employment_type",
            ]
        )
        w.writerow(
            [
                "",
                "Asha",
                "Verma",
                "asha@example.com",
                "+91 90000 00000",
                "Engineering",
                "Software Engineer",
                "Bengaluru",
                "",
                "2025-01-15",
                "full_time",
            ]
        )
        resp = HttpResponse(buf.getvalue(), content_type="text/csv")
        resp["Content-Disposition"] = 'attachment; filename="employee_import_template.csv"'
        return resp

    @action(detail=False, methods=["post"], url_path="bulk-manager")
    @transaction.atomic
    def bulk_manager(self, request):
        """Set (or clear) the reporting manager of many employees at once. All or nothing."""
        ids = request.data.get("employee_ids")
        if not isinstance(ids, list) or not ids:
            raise ValidationError({"employee_ids": ["Choose at least one employee."]})
        if len(ids) > 500:
            raise ValidationError({"employee_ids": ["At most 500 employees at a time."]})
        manager = None
        manager_id = request.data.get("manager")
        if manager_id:
            manager = Employee.objects.filter(pk=manager_id).exclude(status=Employee.Status.EXITED).first()
            if manager is None:
                raise ValidationError({"manager": ["Manager not found."]})
        try:
            employees = list(Employee.objects.select_related("manager").filter(pk__in=ids))
        except (ValueError, DjangoValidationError) as exc:
            raise ValidationError({"employee_ids": ["Invalid employee id."]}) from exc
        if len(employees) != len(set(map(str, ids))):
            raise ValidationError({"employee_ids": ["Some employees were not found."]})
        errors = {}
        if manager is not None:
            for emp in employees:
                if emp.pk == manager.pk:
                    errors[str(emp.pk)] = f"{emp.full_name} cannot be their own manager."
                elif manager.is_managed_by(emp):
                    errors[str(emp.pk)] = (
                        f"{emp.full_name} manages {manager.full_name}, so this would create a reporting loop."
                    )
        if errors:
            raise ValidationError({"employee_ids": list(errors.values())})
        updated = 0
        today = timezone.localdate()
        for emp in employees:
            if emp.manager_id == (manager.pk if manager else None):
                continue
            before = snapshot(emp)
            emp.manager = manager
            emp.save(update_fields=["manager", "updated_at"])
            record(request, "update", emp, changes=diff(before, snapshot(emp)))
            EmploymentHistory.objects.create(
                tenant=emp.tenant,
                employee=emp,
                effective_date=today,
                department=emp.department,
                designation=emp.designation,
                manager=manager,
                status=emp.status,
                note="Manager changed",
                created_by=request.user,
            )
            updated += 1
        promoted = ensure_manager_role(manager, get_current_tenant(), request=request) if updated else False
        return Response({
            "updated": updated,
            "manager_promoted": promoted,
            "manager_name": manager.full_name if manager else None,
        })

    @action(detail=False, methods=["post"], url_path="import", parser_classes=[MultiPartParser, FormParser])
    @transaction.atomic
    def import_csv(self, request):
        f = request.FILES.get("file")
        if not f:
            raise ValidationError({"file": ["Upload a CSV file."]})
        tenant = get_current_tenant()
        text = f.read().decode("utf-8-sig", errors="replace")
        reader = csv.DictReader(io.StringIO(text))
        rows = list(reader)
        if len(rows) > 2000:
            raise ValidationError({"file": ["Maximum 2000 rows per import."]})
        errors, created = [], []
        depts = {d.name.lower(): d for d in Department.objects.all()}
        desigs = {d.title.lower(): d for d in Designation.objects.all()}
        locs = {loc.name.lower(): loc for loc in Location.objects.all()}
        existing_codes = set(Employee.objects.values_list("employee_code", flat=True))
        pending_managers = []
        for i, raw in enumerate(rows, start=2):
            ser = EmployeeImportRowSerializer(
                data={k: (v or "").strip() if isinstance(v, str) else v for k, v in raw.items()}
            )
            if not ser.is_valid():
                errors.append({"row": i, "errors": ser.errors})
                continue
            d = ser.validated_data
            code = d.get("employee_code") or tenant.next_employee_code()
            if code in existing_codes:
                errors.append({"row": i, "errors": {"employee_code": ["Already exists."]}})
                continue
            existing_codes.add(code)
            emp = Employee(
                tenant=tenant,
                created_by=request.user,
                employee_code=code,
                first_name=d["first_name"],
                last_name=d["last_name"],
                work_email=d["work_email"],
                phone=d["phone"],
                department=depts.get(d["department"].lower()) if d["department"] else None,
                designation=desigs.get(d["designation"].lower()) if d["designation"] else None,
                location=locs.get(d["location"].lower()) if d["location"] else None,
                date_joined=d["date_joined"],
                employment_type=d["employment_type"],
            )
            emp.save()
            created.append(emp)
            if d["manager_code"]:
                pending_managers.append((emp, d["manager_code"]))
        codes = {e.employee_code: e for e in Employee.objects.all()}
        new_managers = {}
        for emp, mcode in pending_managers:
            if mcode in codes and codes[mcode].pk != emp.pk:
                emp.manager = codes[mcode]
                emp.save(update_fields=["manager"])
                new_managers[emp.manager.pk] = emp.manager
        for mgr in new_managers.values():
            ensure_manager_role(mgr, tenant, request=request)
        if errors and not created:
            transaction.set_rollback(True)
        return Response(
            {"created": len(created), "errors": errors}, status=status.HTTP_200_OK if created else 400
        )


class EmployeeSubResourceViewSet(AuditMixin, viewsets.ModelViewSet):
    """Nested under /employees/{employee_pk}/... with the same visibility rules."""

    permission_classes = [IsTenantMember]
    pagination_class = None
    model = None
    owner_editable = True  # may the employee edit their own sub-resources?

    def get_employee(self):
        emp = Employee.objects.filter(pk=self.kwargs["employee_pk"]).first()
        if not emp:
            from django.http import Http404

            raise Http404
        if not can_view_employee(self.request, emp):
            raise PermissionDenied()
        if (
            self.request.method not in permissions.SAFE_METHODS
            and self.request.membership.role not in Role.STAFF
        ):
            me = current_employee(self.request)
            if not (self.owner_editable and me and me.pk == emp.pk):
                raise PermissionDenied("Only HR can modify this.")
        return emp

    def get_queryset(self):
        return self.model.objects.filter(employee=self.get_employee())

    def perform_create(self, serializer):
        serializer.save(
            employee=self.get_employee(), tenant=get_current_tenant(), created_by=self.request.user
        )


class AddressViewSet(EmployeeSubResourceViewSet):
    model = Address
    serializer_class = AddressSerializer


class EmergencyContactViewSet(EmployeeSubResourceViewSet):
    model = EmergencyContact
    serializer_class = EmergencyContactSerializer


class BankDetailViewSet(EmployeeSubResourceViewSet):
    model = BankDetail
    serializer_class = BankDetailSerializer

    def perform_create(self, serializer):
        emp = self.get_employee()
        BankDetail.objects.filter(employee=emp).delete()
        serializer.save(employee=emp, tenant=get_current_tenant(), created_by=self.request.user)


class DocumentViewSet(EmployeeSubResourceViewSet):
    model = Document
    serializer_class = DocumentSerializer
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_queryset(self):
        return super().get_queryset().select_related("created_by")

    @action(detail=True, methods=["get"])
    def download(self, request, pk=None, employee_pk=None):
        """The document file, for anyone who may view this employee."""
        return file_response(self.get_object().file)

    def perform_update(self, serializer):
        if "is_verified" in serializer.validated_data and self.request.membership.role not in Role.STAFF:
            raise PermissionDenied("Only HR can verify documents.")
        serializer.save()
