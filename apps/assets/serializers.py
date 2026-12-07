from rest_framework import serializers

from apps.employees.serializers import EmployeeLiteSerializer

from .models import Asset, AssetAssignment, AssetCategory, AssetRequest, Condition

RO = ("id", "created_at", "updated_at")


class AssetCategorySerializer(serializers.ModelSerializer):
    asset_count = serializers.IntegerField(read_only=True, default=0)
    in_stock_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = AssetCategory
        fields = ("id", "name", "description", "is_active", "asset_count", "in_stock_count", "created_at")
        read_only_fields = ("id", "created_at")

    def validate_name(self, v):
        v = v.strip()
        qs = AssetCategory.objects.filter(name__iexact=v)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A category with this name already exists.")
        return v


class AssetLiteSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source="category.name", read_only=True)

    class Meta:
        model = Asset
        fields = ("id", "asset_tag", "name", "category", "category_name", "brand", "model", "serial_number", "status")


class AssignmentSerializer(serializers.ModelSerializer):
    asset_detail = AssetLiteSerializer(source="asset", read_only=True)
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)
    assigned_by_name = serializers.CharField(source="assigned_by.full_name", read_only=True, default=None)
    returned_by_name = serializers.CharField(source="returned_by.full_name", read_only=True, default=None)
    is_open = serializers.BooleanField(read_only=True)

    class Meta:
        model = AssetAssignment
        fields = (
            "id",
            "asset",
            "asset_detail",
            "employee",
            "employee_detail",
            "assigned_at",
            "expected_return",
            "returned_at",
            "condition_out",
            "condition_in",
            "notes",
            "return_notes",
            "assigned_by_name",
            "returned_by_name",
            "is_open",
            "created_at",
        )
        read_only_fields = fields


class CurrentAssignmentSerializer(serializers.ModelSerializer):
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)

    class Meta:
        model = AssetAssignment
        fields = ("id", "employee", "employee_detail", "assigned_at", "expected_return", "condition_out")


class AssetSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source="category.name", read_only=True)
    current_assignment = serializers.SerializerMethodField()

    class Meta:
        model = Asset
        fields = (
            "id",
            "asset_tag",
            "name",
            "category",
            "category_name",
            "brand",
            "model",
            "serial_number",
            "purchase_date",
            "cost",
            "warranty_end",
            "status",
            "location",
            "notes",
            "current_assignment",
            *RO,
        )
        read_only_fields = RO

    def get_current_assignment(self, obj):
        open_ = getattr(obj, "open_assignments", None)
        if open_ is None:
            open_ = [a for a in obj.assignments.all() if a.returned_at is None]
        return CurrentAssignmentSerializer(open_[0]).data if open_ else None

    def validate_asset_tag(self, v):
        v = v.strip().upper()
        qs = Asset.objects.filter(asset_tag__iexact=v)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("An asset with this tag already exists.")
        return v

    def validate(self, attrs):
        status = attrs.get("status")
        current = self.instance.status if self.instance else Asset.Status.IN_STOCK
        if status is not None and status != current:
            if status == Asset.Status.ASSIGNED:
                raise serializers.ValidationError({"status": ["Use the assign action to assign an asset."]})
            if current == Asset.Status.ASSIGNED:
                raise serializers.ValidationError({"status": ["Return the asset before changing its status."]})
        pd, we = attrs.get("purchase_date"), attrs.get("warranty_end")
        if self.instance:
            pd = pd if "purchase_date" in attrs else self.instance.purchase_date
            we = we if "warranty_end" in attrs else self.instance.warranty_end
        if pd and we and we < pd:
            raise serializers.ValidationError({"warranty_end": ["Cannot be before the purchase date."]})
        if attrs.get("cost") is not None and attrs["cost"] < 0:
            raise serializers.ValidationError({"cost": ["Cannot be negative."]})
        return attrs


class AssignInputSerializer(serializers.Serializer):
    employee = serializers.UUIDField()
    assigned_at = serializers.DateField(required=False)
    expected_return = serializers.DateField(required=False, allow_null=True)
    condition_out = serializers.ChoiceField(choices=Condition.choices, required=False, default=Condition.GOOD)
    notes = serializers.CharField(required=False, allow_blank=True, default="")


class ReturnInputSerializer(serializers.Serializer):
    returned_at = serializers.DateField(required=False)
    condition_in = serializers.ChoiceField(choices=Condition.choices, required=False, default=Condition.GOOD)
    notes = serializers.CharField(required=False, allow_blank=True, default="")
    status = serializers.ChoiceField(
        choices=[
            (Asset.Status.IN_STOCK, "In stock"),
            (Asset.Status.IN_REPAIR, "In repair"),
            (Asset.Status.RETIRED, "Retired"),
            (Asset.Status.LOST, "Lost"),
        ],
        required=False,
        default=Asset.Status.IN_STOCK,
    )


class AssetRequestSerializer(serializers.ModelSerializer):
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)
    category_name = serializers.CharField(source="category.name", read_only=True)
    decided_by_name = serializers.CharField(source="decided_by.full_name", read_only=True, default=None)
    assignment_detail = AssignmentSerializer(source="assignment", read_only=True)

    class Meta:
        model = AssetRequest
        fields = (
            "id",
            "employee",
            "employee_detail",
            "category",
            "category_name",
            "reason",
            "status",
            "decided_by_name",
            "decided_at",
            "decision_note",
            "assignment_detail",
            "created_at",
        )
        read_only_fields = (
            "id",
            "employee",
            "status",
            "decided_by_name",
            "decided_at",
            "decision_note",
            "created_at",
        )

    def validate_category(self, v):
        if not v.is_active:
            raise serializers.ValidationError("This category is not available.")
        return v

    def validate_reason(self, v):
        if not v.strip():
            raise serializers.ValidationError("Tell HR why you need it.")
        return v.strip()


class FulfilInputSerializer(serializers.Serializer):
    asset = serializers.UUIDField()
    expected_return = serializers.DateField(required=False, allow_null=True)
    condition_out = serializers.ChoiceField(choices=Condition.choices, required=False, default=Condition.GOOD)
    note = serializers.CharField(required=False, allow_blank=True, default="", max_length=255)


class NoteSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, default="", max_length=255)
