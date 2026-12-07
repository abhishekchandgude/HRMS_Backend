from rest_framework import serializers

from apps.core.files import FileNameField, PrivateFileField
from apps.core.permissions import Role

from .models import Address, BankDetail, Document, EmergencyContact, Employee, EmploymentHistory

RO = ("id", "created_at", "updated_at")


class EmployeeLiteSerializer(serializers.ModelSerializer):
    """Compact representation for dropdowns, manager fields and nested use."""

    full_name = serializers.CharField(read_only=True)
    designation_title = serializers.CharField(source="designation.title", read_only=True, default=None)
    department_name = serializers.CharField(source="department.name", read_only=True, default=None)

    class Meta:
        model = Employee
        fields = (
            "id",
            "employee_code",
            "full_name",
            "first_name",
            "last_name",
            "work_email",
            "avatar",
            "designation_title",
            "department_name",
            "status",
        )


class EmployeeListSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(read_only=True)
    department_name = serializers.CharField(source="department.name", read_only=True, default=None)
    designation_title = serializers.CharField(source="designation.title", read_only=True, default=None)
    location_name = serializers.CharField(source="location.name", read_only=True, default=None)
    manager_name = serializers.CharField(source="manager.full_name", read_only=True, default=None)
    has_login = serializers.SerializerMethodField()

    class Meta:
        model = Employee
        fields = (
            "id",
            "employee_code",
            "full_name",
            "first_name",
            "last_name",
            "work_email",
            "phone",
            "avatar",
            "department",
            "department_name",
            "designation",
            "designation_title",
            "location",
            "location_name",
            "manager",
            "manager_name",
            "employment_type",
            "status",
            "date_joined",
            "has_login",
        )

    def get_has_login(self, obj):
        return obj.user_id is not None


class EmployeeSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(read_only=True)
    department_name = serializers.CharField(source="department.name", read_only=True, default=None)
    designation_title = serializers.CharField(source="designation.title", read_only=True, default=None)
    location_name = serializers.CharField(source="location.name", read_only=True, default=None)
    shift_name = serializers.CharField(source="shift.name", read_only=True, default=None)
    manager_detail = EmployeeLiteSerializer(source="manager", read_only=True)
    user_email = serializers.EmailField(source="user.email", read_only=True, default=None)
    reports_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Employee
        fields = (
            "id",
            "employee_code",
            "user",
            "user_email",
            "first_name",
            "last_name",
            "full_name",
            "work_email",
            "personal_email",
            "phone",
            "date_of_birth",
            "gender",
            "marital_status",
            "blood_group",
            "nationality",
            "avatar",
            "department",
            "department_name",
            "designation",
            "designation_title",
            "location",
            "location_name",
            "shift",
            "shift_name",
            "manager",
            "manager_detail",
            "employment_type",
            "status",
            "date_joined",
            "probation_end_date",
            "date_exited",
            "exit_reason",
            "notes",
            "reports_count",
            "created_at",
            "updated_at",
        )
        read_only_fields = RO + ("user", "user_email", "reports_count")
        extra_kwargs = {"employee_code": {"required": False}}

    # ---- field-level permissions -------------------------------------
    SELF_EDITABLE = {
        "personal_email",
        "phone",
        "date_of_birth",
        "gender",
        "marital_status",
        "blood_group",
        "nationality",
        "avatar",
    }

    def validate(self, attrs):
        request = self.context.get("request")
        role = getattr(getattr(request, "membership", None), "role", None)
        if self.instance and role not in Role.STAFF:
            illegal = set(attrs) - self.SELF_EDITABLE
            if illegal:
                raise serializers.ValidationError(
                    {f: ["You may not change this field."] for f in sorted(illegal)}
                )
        manager = attrs.get("manager")
        if manager and self.instance:
            if manager.pk == self.instance.pk:
                raise serializers.ValidationError({"manager": ["An employee cannot be their own manager."]})
            if manager.is_managed_by(self.instance):
                raise serializers.ValidationError({"manager": ["This would create a reporting loop."]})
        status = attrs.get("status")
        if status == Employee.Status.EXITED and not (
            attrs.get("date_exited") or getattr(self.instance, "date_exited", None)
        ):
            raise serializers.ValidationError({"date_exited": ["Required when status is exited."]})
        return attrs


class AddressSerializer(serializers.ModelSerializer):
    class Meta:
        model = Address
        fields = ("id", "kind", "line1", "line2", "city", "state", "postal_code", "country")
        read_only_fields = ("id",)


class EmergencyContactSerializer(serializers.ModelSerializer):
    class Meta:
        model = EmergencyContact
        fields = ("id", "name", "relationship", "phone", "email", "is_primary")
        read_only_fields = ("id",)


class BankDetailSerializer(serializers.ModelSerializer):
    account_number_masked = serializers.SerializerMethodField()

    class Meta:
        model = BankDetail
        fields = (
            "id",
            "account_holder",
            "bank_name",
            "account_number",
            "account_number_masked",
            "ifsc_or_swift",
            "branch",
            "tax_id",
        )
        read_only_fields = ("id", "account_number_masked")
        extra_kwargs = {"account_number": {"write_only": True}, "tax_id": {"write_only": True}}

    def get_account_number_masked(self, obj):
        n = obj.account_number or ""
        return ("*" * max(len(n) - 4, 0)) + n[-4:]


class DocumentSerializer(serializers.ModelSerializer):
    uploaded_by = serializers.CharField(source="created_by.full_name", read_only=True, default=None)
    file = PrivateFileField(
        download_view="employee-document-download",
        url_kwargs=lambda d: {"employee_pk": d.employee_id, "pk": d.pk},
    )
    file_name = FileNameField(source="file")

    class Meta:
        model = Document
        fields = (
            "id",
            "title",
            "kind",
            "file",
            "file_name",
            "expires_at",
            "is_verified",
            "notes",
            "uploaded_by",
            "created_at",
        )
        read_only_fields = ("id", "uploaded_by", "created_at")


class EmploymentHistorySerializer(serializers.ModelSerializer):
    department_name = serializers.CharField(source="department.name", read_only=True, default=None)
    designation_title = serializers.CharField(source="designation.title", read_only=True, default=None)
    manager_name = serializers.CharField(source="manager.full_name", read_only=True, default=None)

    class Meta:
        model = EmploymentHistory
        fields = (
            "id",
            "effective_date",
            "department",
            "department_name",
            "designation",
            "designation_title",
            "manager",
            "manager_name",
            "status",
            "note",
            "created_at",
        )


class EmployeeImportRowSerializer(serializers.Serializer):
    employee_code = serializers.CharField(required=False, allow_blank=True)
    first_name = serializers.CharField(max_length=60)
    last_name = serializers.CharField(max_length=60, required=False, allow_blank=True, default="")
    work_email = serializers.EmailField(required=False, allow_blank=True, default="")
    phone = serializers.CharField(required=False, allow_blank=True, default="")
    department = serializers.CharField(required=False, allow_blank=True, default="")
    designation = serializers.CharField(required=False, allow_blank=True, default="")
    location = serializers.CharField(required=False, allow_blank=True, default="")
    manager_code = serializers.CharField(required=False, allow_blank=True, default="")
    date_joined = serializers.DateField(required=False, allow_null=True, default=None)
    employment_type = serializers.ChoiceField(choices=Employee.EmploymentType.choices, default="full_time")
