from rest_framework import serializers

from .models import Department, Designation, Holiday, Location, Shift

RO = ("id", "created_at", "updated_at")


class LocationSerializer(serializers.ModelSerializer):
    employee_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Location
        fields = (
            "id",
            "name",
            "code",
            "address",
            "city",
            "state",
            "country",
            "timezone",
            "is_head_office",
            "is_active",
            "latitude",
            "longitude",
            "geofence_radius_m",
            "employee_count",
            "created_at",
            "updated_at",
        )
        read_only_fields = RO
        extra_kwargs = {
            "latitude": {"min_value": -90, "max_value": 90, "coerce_to_string": False},
            "longitude": {"min_value": -180, "max_value": 180, "coerce_to_string": False},
        }

    def validate_geofence_radius_m(self, value):
        if not 10 <= value <= 100_000:
            raise serializers.ValidationError("Radius must be between 10 m and 100 km.")
        return value

    def validate(self, attrs):
        lat = attrs.get("latitude", getattr(self.instance, "latitude", None))
        lng = attrs.get("longitude", getattr(self.instance, "longitude", None))
        if (lat is None) != (lng is None):
            raise serializers.ValidationError({"latitude": ["Provide both latitude and longitude, or neither."]})
        return attrs


class DepartmentSerializer(serializers.ModelSerializer):
    parent_name = serializers.CharField(source="parent.name", read_only=True, default=None)
    head_name = serializers.SerializerMethodField()
    employee_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Department
        fields = (
            "id",
            "name",
            "code",
            "description",
            "parent",
            "parent_name",
            "head",
            "head_name",
            "is_active",
            "employee_count",
            "created_at",
            "updated_at",
        )
        read_only_fields = RO

    def get_head_name(self, obj):
        return obj.head.full_name if obj.head_id and obj.head else None

    def validate_parent(self, value):
        if value and self.instance and value.pk == self.instance.pk:
            raise serializers.ValidationError("A department cannot be its own parent.")
        return value


class DesignationSerializer(serializers.ModelSerializer):
    employee_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Designation
        fields = (
            "id",
            "title",
            "code",
            "level",
            "description",
            "is_active",
            "employee_count",
            "created_at",
            "updated_at",
        )
        read_only_fields = RO


class ShiftSerializer(serializers.ModelSerializer):
    class Meta:
        model = Shift
        fields = (
            "id",
            "name",
            "start_time",
            "end_time",
            "is_night_shift",
            "break_minutes",
            "grace_minutes",
            "half_day_minutes",
            "full_day_minutes",
            "working_days",
            "is_default",
            "is_active",
            "overtime_enabled",
            "min_overtime_minutes",
            "created_at",
            "updated_at",
        )
        read_only_fields = RO

    def validate_working_days(self, value):
        if any(d not in range(7) for d in value):
            raise serializers.ValidationError("Working days must be integers 0 (Mon) to 6 (Sun).")
        return sorted(set(value))

    def validate(self, attrs):
        half = attrs.get("half_day_minutes", getattr(self.instance, "half_day_minutes", 240))
        full = attrs.get("full_day_minutes", getattr(self.instance, "full_day_minutes", 480))
        if half > full:
            raise serializers.ValidationError({"half_day_minutes": ["Must be <= full_day_minutes."]})
        return attrs


class HolidaySerializer(serializers.ModelSerializer):
    location_name = serializers.CharField(source="location.name", read_only=True, default=None)

    class Meta:
        model = Holiday
        fields = (
            "id",
            "name",
            "date",
            "location",
            "location_name",
            "is_optional",
            "description",
            "created_at",
        )
        read_only_fields = ("id", "created_at")
