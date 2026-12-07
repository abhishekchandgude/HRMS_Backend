from rest_framework import serializers

from apps.accounts.models import User
from apps.core.files import FileNameField, PrivateFileField
from apps.employees.serializers import EmployeeLiteSerializer

from .models import Letter, LetterKind, LetterRequest, LetterTemplate, Ticket, TicketCategory, TicketComment
from .services import is_staff_user, validate_upload


def _name(user):
    return (user.full_name or user.email) if user else None


class StaffUserField(serializers.PrimaryKeyRelatedField):
    """A user id that must be an active HR/admin member of the current tenant."""

    def get_queryset(self):
        return User.objects.filter(is_active=True)

    def to_representation(self, value):
        return str(value.pk)  # a plain string id, not a UUID object

    def to_internal_value(self, data):
        user = super().to_internal_value(data)
        request = self.context.get("request")
        if request is None or not is_staff_user(request.tenant, user):
            raise serializers.ValidationError("Choose an active HR or admin user.")
        return user


class TicketCategorySerializer(serializers.ModelSerializer):
    default_assignee = StaffUserField(required=False, allow_null=True)
    default_assignee_name = serializers.SerializerMethodField()

    class Meta:
        model = TicketCategory
        fields = ("id", "name", "description", "default_assignee", "default_assignee_name", "is_active")
        read_only_fields = ("id",)

    def get_default_assignee_name(self, obj):
        return _name(obj.default_assignee)

    def validate_name(self, v):
        v = v.strip()
        qs = TicketCategory.objects.filter(name__iexact=v)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A category with this name already exists.")
        return v


class TicketSerializer(serializers.ModelSerializer):
    code = serializers.CharField(read_only=True)
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)
    category_name = serializers.CharField(source="category.name", read_only=True, default=None)
    assignee = StaffUserField(required=False, allow_null=True)
    assignee_name = serializers.SerializerMethodField()
    comment_count = serializers.IntegerField(read_only=True, default=None)
    attachment = PrivateFileField(download_view="ticket-attachment", required=False, allow_null=True)
    attachment_name = FileNameField(source="attachment")

    class Meta:
        model = Ticket
        fields = (
            "id",
            "code",
            "number",
            "employee",
            "employee_detail",
            "category",
            "category_name",
            "subject",
            "description",
            "priority",
            "status",
            "assignee",
            "assignee_name",
            "attachment",
            "attachment_name",
            "resolved_at",
            "closed_at",
            "last_activity_at",
            "rating",
            "rating_comment",
            "comment_count",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "id",
            "number",
            "employee",
            "resolved_at",
            "closed_at",
            "last_activity_at",
            "rating",
            "rating_comment",
            "created_at",
            "updated_at",
        )

    def get_assignee_name(self, obj):
        return _name(obj.assignee)

    def validate_attachment(self, f):
        return validate_upload(f, field=None)  # a field validator: plain message, no nesting

    def validate_category(self, cat):
        if (
            cat is not None
            and not cat.is_active
            and (self.instance is None or self.instance.category_id != cat.pk)
        ):
            raise serializers.ValidationError("This category is inactive.")
        return cat


class TicketCommentSerializer(serializers.ModelSerializer):
    author_name = serializers.SerializerMethodField()
    is_staff_reply = serializers.SerializerMethodField()

    class Meta:
        model = TicketComment
        fields = ("id", "body", "is_internal", "author", "author_name", "is_staff_reply", "created_at")
        read_only_fields = ("id", "author", "author_name", "is_staff_reply", "created_at")

    def get_author_name(self, obj):
        return _name(obj.author)

    def get_is_staff_reply(self, obj):
        ticket_user = obj.ticket.employee.user_id
        return obj.author_id is not None and obj.author_id != ticket_user

    def validate_body(self, v):
        if not v.strip():
            raise serializers.ValidationError("Write a message.")
        return v.strip()


class RatingSerializer(serializers.Serializer):
    rating = serializers.IntegerField(min_value=1, max_value=5)
    comment = serializers.CharField(required=False, allow_blank=True, default="")


class LetterTemplateSerializer(serializers.ModelSerializer):
    kind_display = serializers.CharField(source="get_kind_display", read_only=True)

    class Meta:
        model = LetterTemplate
        fields = ("id", "name", "kind", "kind_display", "body", "is_active", "created_at", "updated_at")
        read_only_fields = ("id", "created_at", "updated_at")

    def validate_name(self, v):
        v = v.strip()
        qs = LetterTemplate.objects.filter(name__iexact=v)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A template with this name already exists.")
        return v


class LetterSerializer(serializers.ModelSerializer):
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)
    kind_display = serializers.CharField(source="get_kind_display", read_only=True)
    issued_by_name = serializers.SerializerMethodField()
    letterhead = serializers.SerializerMethodField()

    class Meta:
        model = Letter
        fields = (
            "id",
            "employee",
            "employee_detail",
            "template",
            "kind",
            "kind_display",
            "title",
            "body",
            "issued_by_name",
            "issued_at",
            "letterhead",
        )
        read_only_fields = fields

    def get_issued_by_name(self, obj):
        return _name(obj.issued_by)

    def get_letterhead(self, obj):
        request = self.context.get("request")
        tenant = getattr(request, "tenant", None)
        if tenant is None:
            return None
        logo = None
        if tenant.logo:
            logo = request.build_absolute_uri(tenant.logo.url) if request else tenant.logo.url
        return {
            "name": tenant.name,
            "address": tenant.address,
            "email": tenant.contact_email,
            "phone": tenant.contact_phone,
            "website": tenant.website,
            "logo": logo,
        }


class IssueLetterSerializer(serializers.Serializer):
    """HR issuing a letter directly (employee given) or for a request (employee implied)."""

    employee = serializers.UUIDField(required=False)
    template = serializers.UUIDField(required=False, allow_null=True)
    kind = serializers.ChoiceField(choices=LetterKind.choices, required=False)
    title = serializers.CharField(max_length=160, required=False, allow_blank=True)
    body = serializers.CharField(required=False, allow_blank=True)


class PreviewSerializer(serializers.Serializer):
    employee = serializers.UUIDField()
    template = serializers.UUIDField(required=False, allow_null=True)
    body = serializers.CharField(required=False, allow_blank=True)


class LetterRequestSerializer(serializers.ModelSerializer):
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)
    kind_display = serializers.CharField(source="get_kind_display", read_only=True)
    decided_by_name = serializers.SerializerMethodField()

    class Meta:
        model = LetterRequest
        fields = (
            "id",
            "employee",
            "employee_detail",
            "kind",
            "kind_display",
            "purpose",
            "status",
            "decided_by_name",
            "decided_at",
            "rejection_reason",
            "letter",
            "created_at",
        )
        read_only_fields = (
            "id",
            "employee",
            "status",
            "decided_by_name",
            "decided_at",
            "rejection_reason",
            "letter",
            "created_at",
        )

    def get_decided_by_name(self, obj):
        return _name(obj.decided_by)


class RejectSerializer(serializers.Serializer):
    reason = serializers.CharField()
