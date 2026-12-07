from rest_framework import serializers

from apps.core.files import FileNameField, PrivateFileField
from apps.employees.serializers import EmployeeLiteSerializer

from .models import ExpenseCategory, ExpenseClaim, ExpenseEvent, ExpenseItem
from .services import validate_upload


def _user_name(user):
    if user is None:
        return None
    return user.full_name or user.email


class ExpenseCategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = ExpenseCategory
        fields = ("id", "name", "description", "max_per_claim", "receipt_required", "is_active", "created_at")
        read_only_fields = ("id", "created_at")

    def validate_name(self, v):
        v = v.strip()
        qs = ExpenseCategory.objects.filter(name__iexact=v)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A category with this name already exists.")
        return v

    def validate_max_per_claim(self, v):
        if v is not None and v <= 0:
            raise serializers.ValidationError("The limit must be greater than zero.")
        return v


class ExpenseItemSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source="category.name", read_only=True)
    receipt = PrivateFileField(download_view="expense-item-receipt", required=False, allow_null=True)
    receipt_name = FileNameField(source="receipt")

    class Meta:
        model = ExpenseItem
        fields = (
            "id",
            "claim",
            "category",
            "category_name",
            "date",
            "amount",
            "description",
            "receipt",
            "receipt_name",
            "created_at",
        )
        read_only_fields = ("id", "created_at", "category_name")

    def validate_receipt(self, f):
        return validate_upload(f, field=None)  # a field validator: plain message, no nesting

    def validate_category(self, cat):
        if not cat.is_active:
            raise serializers.ValidationError("This category is inactive.")
        return cat


class ExpenseEventSerializer(serializers.ModelSerializer):
    actor_name = serializers.SerializerMethodField()

    class Meta:
        model = ExpenseEvent
        fields = ("id", "action", "actor_name", "note", "created_at")

    def get_actor_name(self, obj):
        return _user_name(obj.actor)


class ExpenseClaimSerializer(serializers.ModelSerializer):
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)
    item_count = serializers.SerializerMethodField()
    manager_name = serializers.SerializerMethodField()
    manager_approved_by_name = serializers.SerializerMethodField()
    approved_by_name = serializers.SerializerMethodField()
    rejected_by_name = serializers.SerializerMethodField()
    reimbursed_by_name = serializers.SerializerMethodField()

    class Meta:
        model = ExpenseClaim
        fields = (
            "id",
            "employee",
            "employee_detail",
            "title",
            "description",
            "currency",
            "total",
            "status",
            "item_count",
            "submitted_at",
            "manager_user",
            "manager_name",
            "manager_approved_by_name",
            "manager_approved_at",
            "approved_by_name",
            "approved_at",
            "rejected_by_name",
            "rejected_at",
            "rejection_reason",
            "reimbursed_by_name",
            "reimbursed_at",
            "reimbursed_on",
            "payment_reference",
            "created_at",
            "updated_at",
        )
        read_only_fields = tuple(f for f in fields if f not in ("title", "description"))

    def get_item_count(self, obj):
        cached = getattr(obj, "_prefetched_objects_cache", {}).get("items")
        return len(cached) if cached is not None else obj.items.count()

    def get_manager_name(self, obj):
        return _user_name(obj.manager_user)

    def get_manager_approved_by_name(self, obj):
        return _user_name(obj.manager_approved_by)

    def get_approved_by_name(self, obj):
        return _user_name(obj.approved_by)

    def get_rejected_by_name(self, obj):
        return _user_name(obj.rejected_by)

    def get_reimbursed_by_name(self, obj):
        return _user_name(obj.reimbursed_by)


class ExpenseClaimDetailSerializer(ExpenseClaimSerializer):
    items = ExpenseItemSerializer(many=True, read_only=True)
    events = ExpenseEventSerializer(many=True, read_only=True)

    class Meta(ExpenseClaimSerializer.Meta):
        fields = ExpenseClaimSerializer.Meta.fields + ("items", "events")
        read_only_fields = ExpenseClaimSerializer.Meta.read_only_fields + ("items", "events")


class DecisionSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, default="")
    reason = serializers.CharField(required=False, allow_blank=True, default="")


class ReimburseSerializer(serializers.Serializer):
    payment_reference = serializers.CharField(max_length=120)
    reimbursed_on = serializers.DateField(required=False, allow_null=True)
