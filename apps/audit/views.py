from rest_framework import serializers, viewsets

from apps.core.permissions import HasRole, Role

from .models import AuditLog


class AuditLogSerializer(serializers.ModelSerializer):
    actor = serializers.CharField(source="created_by.full_name", read_only=True, default=None)
    actor_email = serializers.CharField(source="created_by.email", read_only=True, default=None)

    class Meta:
        model = AuditLog
        fields = (
            "id",
            "action",
            "model",
            "object_id",
            "object_repr",
            "changes",
            "actor",
            "actor_email",
            "ip_address",
            "created_at",
        )


class AuditLogViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = AuditLogSerializer
    permission_classes = [HasRole(Role.ADMIN, Role.HR)]
    filterset_fields = ("action", "model", "object_id", "created_by")
    search_fields = ("object_repr", "model")
    ordering = ("-created_at",)

    def get_queryset(self):
        return AuditLog.objects.select_related("created_by")
