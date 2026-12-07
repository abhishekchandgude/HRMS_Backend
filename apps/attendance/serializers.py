from rest_framework import serializers

from apps.employees.serializers import EmployeeLiteSerializer

from .models import AttendanceRecord, RegularizationRequest, ShiftAssignment


class AttendanceRecordSerializer(serializers.ModelSerializer):
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)
    shift_name = serializers.CharField(source="shift.name", read_only=True, default=None)
    worked_hours = serializers.SerializerMethodField()
    overtime_hours = serializers.SerializerMethodField()
    overtime_approver_name = serializers.CharField(
        source="overtime_approver.full_name", read_only=True, default=None
    )

    class Meta:
        model = AttendanceRecord
        fields = (
            "id",
            "employee",
            "employee_detail",
            "date",
            "check_in",
            "check_out",
            "status",
            "source",
            "worked_minutes",
            "worked_hours",
            "late_minutes",
            "early_leave_minutes",
            "is_late",
            "shift",
            "shift_name",
            "leave_request",
            "note",
            "check_in_latitude",
            "check_in_longitude",
            "check_in_accuracy_m",
            "check_in_distance_m",
            "check_out_latitude",
            "check_out_longitude",
            "check_out_accuracy_m",
            "check_out_distance_m",
            "outside_geofence",
            "overtime_minutes",
            "overtime_hours",
            "overtime_status",
            "overtime_approver_name",
            "overtime_decided_at",
            "overtime_note",
            "updated_at",
        )
        read_only_fields = fields

    def get_worked_hours(self, obj):
        return round(obj.worked_minutes / 60, 2)

    def get_overtime_hours(self, obj):
        return round((obj.overtime_minutes or 0) / 60, 2)


class ManualAttendanceSerializer(serializers.Serializer):
    """HR: create/override a day's record."""

    employee = serializers.UUIDField()
    date = serializers.DateField()
    check_in = serializers.DateTimeField(required=False, allow_null=True)
    check_out = serializers.DateTimeField(required=False, allow_null=True)
    status = serializers.ChoiceField(choices=AttendanceRecord.Status.choices, required=False, allow_null=True)
    note = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs):
        ci, co = attrs.get("check_in"), attrs.get("check_out")
        if ci and co and co <= ci:
            raise serializers.ValidationError({"check_out": ["Check-out must be after check-in."]})
        if not (ci or co or attrs.get("status")):
            raise serializers.ValidationError({"detail": ["Provide times or a status."]})
        return attrs


class CheckSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, default="")
    latitude = serializers.FloatField(required=False, allow_null=True, min_value=-90, max_value=90)
    longitude = serializers.FloatField(required=False, allow_null=True, min_value=-180, max_value=180)
    accuracy = serializers.FloatField(required=False, allow_null=True, min_value=0)

    def validate(self, attrs):
        if (attrs.get("latitude") is None) != (attrs.get("longitude") is None):
            raise serializers.ValidationError({"latitude": ["Send both latitude and longitude."]})
        return attrs


class AttendanceImportSerializer(serializers.Serializer):
    file = serializers.FileField()
    dry_run = serializers.BooleanField(required=False, default=False)


class ShiftAssignmentSerializer(serializers.ModelSerializer):
    shift_name = serializers.CharField(source="shift.name", read_only=True)

    class Meta:
        model = ShiftAssignment
        fields = ("id", "employee", "date", "shift", "shift_name", "note", "created_at")
        read_only_fields = fields


class RosterAssignSerializer(serializers.Serializer):
    employees = serializers.ListField(child=serializers.UUIDField(), min_length=1, max_length=500)
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    shift = serializers.UUIDField(allow_null=True)
    skip_weekly_off = serializers.BooleanField(required=False, default=False)


class RosterRangeSerializer(serializers.Serializer):
    employees = serializers.ListField(
        child=serializers.UUIDField(), required=False, max_length=500, allow_empty=True
    )
    start_date = serializers.DateField()
    end_date = serializers.DateField(required=False)


class RegularizationSerializer(serializers.ModelSerializer):
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)
    approver_name = serializers.CharField(source="approver.full_name", read_only=True, default=None)

    class Meta:
        model = RegularizationRequest
        fields = (
            "id",
            "employee",
            "employee_detail",
            "date",
            "requested_check_in",
            "requested_check_out",
            "reason",
            "status",
            "approver",
            "approver_name",
            "decided_at",
            "decision_note",
            "created_at",
        )
        read_only_fields = (
            "id",
            "employee",
            "employee_detail",
            "status",
            "approver",
            "approver_name",
            "decided_at",
            "decision_note",
            "created_at",
        )

    def validate(self, attrs):
        ci, co = attrs.get("requested_check_in"), attrs.get("requested_check_out")
        if not (ci or co):
            raise serializers.ValidationError({"requested_check_in": ["Provide at least one time."]})
        if ci and co and co <= ci:
            raise serializers.ValidationError({"requested_check_out": ["Must be after check-in."]})
        day = attrs.get("date")
        if day and ci and ci.date() not in (day, day):
            pass  # night shifts may cross midnight; keep lenient
        return attrs


class DecisionSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, default="")
