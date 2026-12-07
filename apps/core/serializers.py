from rest_framework import serializers


class TenantModelSerializer(serializers.ModelSerializer):
    """ModelSerializer that hides tenant/created_by (they are set server-side)."""

    class Meta:
        read_only_fields = ("id", "created_at", "updated_at")
