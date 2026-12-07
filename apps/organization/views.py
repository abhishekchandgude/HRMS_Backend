from django.db.models import Count, Q
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.audit.mixins import AuditMixin
from apps.core.mixins import TenantCreateMixin
from apps.core.permissions import ReadAnyWriteAdmin

from .models import Department, Designation, Holiday, Location, Shift
from .serializers import (
    DepartmentSerializer,
    DesignationSerializer,
    HolidaySerializer,
    LocationSerializer,
    ShiftSerializer,
)

ACTIVE_EMPLOYEES = Q(employees__status__in=("active", "probation", "notice"))


class OrgViewSet(AuditMixin, TenantCreateMixin, viewsets.ModelViewSet):
    permission_classes = [ReadAnyWriteAdmin]
    filterset_fields = ("is_active",)


class LocationViewSet(OrgViewSet):
    serializer_class = LocationSerializer
    ordering = ("name",)
    search_fields = ("name", "code", "city")
    ordering_fields = ("name", "city", "created_at")

    def get_queryset(self):
        return Location.objects.annotate(employee_count=Count("employees", filter=ACTIVE_EMPLOYEES))


class DepartmentViewSet(OrgViewSet):
    serializer_class = DepartmentSerializer
    ordering = ("name",)
    search_fields = ("name", "code")
    ordering_fields = ("name", "created_at")
    filterset_fields = ("is_active", "parent")

    def get_queryset(self):
        return Department.objects.select_related("parent", "head").annotate(
            employee_count=Count("employees", filter=ACTIVE_EMPLOYEES)
        )

    @action(detail=False, methods=["get"])
    def tree(self, request):
        depts = list(self.get_queryset())
        by_parent: dict = {}
        for d in depts:
            by_parent.setdefault(d.parent_id, []).append(d)

        def build(parent_id):
            return [
                {**DepartmentSerializer(d).data, "children": build(d.id)}
                for d in by_parent.get(parent_id, [])
            ]

        return Response(build(None))


class DesignationViewSet(OrgViewSet):
    serializer_class = DesignationSerializer
    ordering = ("level", "title")
    search_fields = ("title", "code")
    ordering_fields = ("level", "title")

    def get_queryset(self):
        return Designation.objects.annotate(employee_count=Count("employees", filter=ACTIVE_EMPLOYEES))


class ShiftViewSet(OrgViewSet):
    serializer_class = ShiftSerializer
    search_fields = ("name",)
    ordering = ("name",)

    def get_queryset(self):
        return Shift.objects.all()


class HolidayViewSet(OrgViewSet):
    serializer_class = HolidaySerializer
    ordering = ("date",)
    search_fields = ("name",)
    filterset_fields = ("location", "is_optional")
    ordering_fields = ("date",)

    def get_queryset(self):
        qs = Holiday.objects.select_related("location")
        year = self.request.query_params.get("year")
        if year and year.isdigit():
            qs = qs.filter(date__year=int(year))
        return qs
