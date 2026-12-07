from rest_framework import serializers

from apps.core.files import FileNameField, PrivateFileField
from apps.employees.serializers import EmployeeLiteSerializer

from .models import CompOffClaim, LeaveBalance, LeaveEncashment, LeavePolicy, LeaveRequest, LeaveType


class LeavePolicySerializer(serializers.ModelSerializer):
    class Meta:
        model = LeavePolicy
        fields = (
            "accrual",
            "days_per_year",
            "carry_forward_max",
            "applicable_after_days",
            "prorate_on_joining",
            "employment_types",
        )


class LeaveTypeSerializer(serializers.ModelSerializer):
    policy = LeavePolicySerializer(required=False)

    class Meta:
        model = LeaveType
        fields = (
            "id",
            "name",
            "code",
            "color",
            "description",
            "is_paid",
            "requires_approval",
            "allow_half_day",
            "allow_negative_balance",
            "max_days_per_request",
            "min_notice_days",
            "allow_past_dates",
            "approval_levels",
            "is_comp_off",
            "comp_off_validity_days",
            "allow_encashment",
            "encashment_max_days",
            "encashment_min_balance",
            "is_active",
            "policy",
            "created_at",
        )
        read_only_fields = ("id", "created_at")

    def validate_code(self, v):
        return v.upper().strip()

    def validate(self, attrs):
        inst = self.instance
        get = lambda k: attrs.get(k, getattr(inst, k, None) if inst else None)  # noqa: E731
        if get("is_comp_off"):
            others = LeaveType.objects.filter(is_comp_off=True, is_active=True)
            if inst:
                others = others.exclude(pk=inst.pk)
            if others.exists():
                raise serializers.ValidationError({"is_comp_off": ["Only one active leave type can be comp-off."]})
            if get("allow_encashment"):
                raise serializers.ValidationError({"allow_encashment": ["Comp-off cannot be encashed."]})
            # comp-off balance is only ever earned through approved claims
            attrs["policy"] = {**(attrs.get("policy") or {}), "accrual": LeavePolicy.Accrual.NONE,
                               "days_per_year": 0, "carry_forward_max": 0}
        validity = get("comp_off_validity_days")
        if validity is not None and not 1 <= validity <= 365:
            raise serializers.ValidationError({"comp_off_validity_days": ["Between 1 and 365 days."]})
        mx, mn = get("encashment_max_days"), get("encashment_min_balance")
        if (mx is not None and mx <= 0) or (mn is not None and mn < 0):
            raise serializers.ValidationError({"encashment_max_days": ["Limits cannot be negative or zero."]})
        return attrs

    def create(self, validated):
        policy_data = validated.pop("policy", None)
        lt = LeaveType.objects.create(**validated)
        LeavePolicy.objects.create(
            tenant=lt.tenant, leave_type=lt, created_by=lt.created_by, **(policy_data or {})
        )
        return lt

    def update(self, instance, validated):
        policy_data = validated.pop("policy", None)
        instance = super().update(instance, validated)
        if policy_data is not None:
            policy, _ = LeavePolicy.objects.get_or_create(tenant=instance.tenant, leave_type=instance)
            for k, v in policy_data.items():
                setattr(policy, k, v)
            policy.save()
        return instance


class LeaveBalanceSerializer(serializers.ModelSerializer):
    leave_type_detail = LeaveTypeSerializer(source="leave_type", read_only=True)
    entitled = serializers.DecimalField(max_digits=6, decimal_places=1, read_only=True)
    available = serializers.DecimalField(max_digits=6, decimal_places=1, read_only=True)
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)

    class Meta:
        model = LeaveBalance
        fields = (
            "id",
            "employee",
            "employee_detail",
            "leave_type",
            "leave_type_detail",
            "year",
            "opening",
            "accrued",
            "adjusted",
            "used",
            "pending",
            "encashed",
            "entitled",
            "available",
        )
        read_only_fields = fields


class BalanceAdjustSerializer(serializers.Serializer):
    employee = serializers.UUIDField()
    leave_type = serializers.UUIDField()
    year = serializers.IntegerField(required=False)
    delta = serializers.DecimalField(max_digits=6, decimal_places=1)
    note = serializers.CharField(required=False, allow_blank=True, default="")


class LeaveRequestSerializer(serializers.ModelSerializer):
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)
    leave_type_name = serializers.CharField(source="leave_type.name", read_only=True)
    leave_type_color = serializers.CharField(source="leave_type.color", read_only=True)
    approver_name = serializers.CharField(source="approver.full_name", read_only=True, default=None)
    manager_approver_name = serializers.CharField(source="manager_approver.full_name", read_only=True, default=None)
    approval_levels = serializers.IntegerField(source="leave_type.approval_levels", read_only=True)
    attachment = PrivateFileField(download_view="leave-request-attachment", required=False, allow_null=True)
    attachment_name = FileNameField(source="attachment")

    class Meta:
        model = LeaveRequest
        fields = (
            "id",
            "employee",
            "employee_detail",
            "leave_type",
            "leave_type_name",
            "leave_type_color",
            "start_date",
            "end_date",
            "start_half",
            "end_half",
            "days",
            "reason",
            "status",
            "approver",
            "approver_name",
            "decided_at",
            "decision_note",
            "approval_levels",
            "approval_stage",
            "manager_approver_name",
            "manager_approved_at",
            "manager_note",
            "contact_during_leave",
            "attachment",
            "attachment_name",
            "created_at",
        )
        read_only_fields = (
            "id",
            "employee_detail",
            "days",
            "status",
            "approver",
            "approver_name",
            "decided_at",
            "decision_note",
            "approval_stage",
            "manager_approved_at",
            "manager_note",
            "created_at",
        )
        extra_kwargs = {"employee": {"required": False}}


class DecisionSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, default="")


class PreviewSerializer(serializers.Serializer):
    leave_type = serializers.UUIDField()
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    start_half = serializers.ChoiceField(choices=LeaveRequest.Half.choices, default="full")
    end_half = serializers.ChoiceField(choices=LeaveRequest.Half.choices, default="full")
    employee = serializers.UUIDField(required=False)


class CompOffClaimSerializer(serializers.ModelSerializer):
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)
    leave_type_name = serializers.CharField(source="leave_type.name", read_only=True)
    approver_name = serializers.CharField(source="approver.full_name", read_only=True, default=None)
    days = serializers.DecimalField(max_digits=3, decimal_places=1, default="1.0")

    class Meta:
        model = CompOffClaim
        fields = (
            "id", "employee", "employee_detail", "leave_type", "leave_type_name", "work_date", "days", "reason",
            "status", "approver", "approver_name", "decided_at", "decision_note", "credit_year", "expires_on",
            "expired_days", "created_at",
        )
        read_only_fields = (
            "id", "employee", "employee_detail", "leave_type", "leave_type_name", "status", "approver",
            "approver_name", "decided_at", "decision_note", "credit_year", "expires_on", "expired_days", "created_at",
        )


class LeaveEncashmentSerializer(serializers.ModelSerializer):
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)
    leave_type_name = serializers.CharField(source="leave_type.name", read_only=True)
    approver_name = serializers.CharField(source="approver.full_name", read_only=True, default=None)
    pay_run_label = serializers.SerializerMethodField()

    class Meta:
        model = LeaveEncashment
        fields = (
            "id", "employee", "employee_detail", "leave_type", "leave_type_name", "year", "days", "reason",
            "status", "per_day_rate", "amount", "approver", "approver_name", "decided_at", "decision_note",
            "pay_run", "pay_run_label", "paid_at", "created_at",
        )
        read_only_fields = (
            "id", "employee", "employee_detail", "leave_type_name", "year", "status", "per_day_rate", "amount",
            "approver", "approver_name", "decided_at", "decision_note", "pay_run", "pay_run_label", "paid_at",
            "created_at",
        )

    def get_pay_run_label(self, obj):
        run = obj.pay_run
        return f"{run.year}-{run.month:02d}" if run else None


class EncashmentDecisionSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, default="", max_length=255)
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
