import os

from django.utils import timezone
from rest_framework import serializers

from apps.core.files import PrivateFileField
from apps.employees.serializers import EmployeeLiteSerializer
from apps.organization.models import Department, Location

from .models import Announcement, Policy, PolicyAcknowledgement

POLICY_FILE_EXTENSIONS = {".pdf", ".doc", ".docx"}
POLICY_FILE_MAX_BYTES = 10 * 1024 * 1024


class AnnouncementSerializer(serializers.ModelSerializer):
    # managers (not querysets) so the tenant filter is applied per request
    departments = serializers.PrimaryKeyRelatedField(queryset=Department.objects, many=True, required=False)
    locations = serializers.PrimaryKeyRelatedField(queryset=Location.objects, many=True, required=False)
    department_names = serializers.SerializerMethodField()
    location_names = serializers.SerializerMethodField()
    author_name = serializers.CharField(source="author.full_name", read_only=True, default=None)
    is_read = serializers.BooleanField(read_only=True, default=False)
    is_published = serializers.BooleanField(read_only=True)
    is_expired = serializers.BooleanField(read_only=True)

    class Meta:
        model = Announcement
        fields = (
            "id",
            "title",
            "body",
            "category",
            "audience_all",
            "departments",
            "department_names",
            "locations",
            "location_names",
            "pinned",
            "important",
            "publish_at",
            "expires_at",
            "author",
            "author_name",
            "is_read",
            "is_published",
            "is_expired",
            "notified_at",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "author", "notified_at", "created_at", "updated_at")

    def get_department_names(self, obj):
        return [d.name for d in obj.departments.all()]

    def get_location_names(self, obj):
        return [loc.name for loc in obj.locations.all()]

    def validate_title(self, v):
        v = v.strip()
        if not v:
            raise serializers.ValidationError("Title is required.")
        return v

    def validate(self, attrs):
        inst = self.instance
        get = lambda k, default=None: attrs.get(k, getattr(inst, k, default) if inst else default)  # noqa: E731
        publish_at = get("publish_at") or timezone.now()
        expires_at = get("expires_at")
        if expires_at and expires_at <= publish_at:
            raise serializers.ValidationError({"expires_at": ["Expiry must be after the publish time."]})
        audience_all = get("audience_all", True)
        if not audience_all:
            depts = (
                attrs["departments"]
                if "departments" in attrs
                else (list(inst.departments.all()) if inst else [])
            )
            locs = (
                attrs["locations"] if "locations" in attrs else (list(inst.locations.all()) if inst else [])
            )
            if not depts and not locs:
                raise serializers.ValidationError(
                    {"audience_all": ["Pick at least one department or location, or send to everyone."]}
                )
        return attrs

    def create(self, validated):
        depts = validated.pop("departments", [])
        locs = validated.pop("locations", [])
        obj = Announcement.objects.create(**validated)
        obj.departments.set(depts)
        obj.locations.set(locs)
        return obj

    def update(self, instance, validated):
        depts = validated.pop("departments", None)
        locs = validated.pop("locations", None)
        instance = super().update(instance, validated)
        if instance.audience_all:
            instance.departments.clear()
            instance.locations.clear()
        else:
            if depts is not None:
                instance.departments.set(depts)
            if locs is not None:
                instance.locations.set(locs)
        return instance


class CelebrationSerializer(serializers.Serializer):
    type = serializers.CharField()
    employee = EmployeeLiteSerializer()
    month = serializers.IntegerField()
    day = serializers.IntegerField()
    days_until = serializers.IntegerField()
    years = serializers.IntegerField(allow_null=True)


class PolicySerializer(serializers.ModelSerializer):
    acknowledged = serializers.SerializerMethodField()
    acknowledged_at = serializers.SerializerMethodField()
    ack_count = serializers.IntegerField(read_only=True, default=None)
    file = PrivateFileField(download_view="policy-file", required=False, allow_null=True)
    file_name = serializers.SerializerMethodField()

    class Meta:
        model = Policy
        fields = (
            "id",
            "title",
            "category",
            "summary",
            "body",
            "file",
            "file_name",
            "version",
            "effective_date",
            "requires_acknowledgement",
            "is_published",
            "published_at",
            "acknowledged",
            "acknowledged_at",
            "ack_count",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "is_published", "published_at", "created_at", "updated_at")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if (
            self.instance is not None
            and not isinstance(self.instance, (list, tuple))
            and hasattr(self.instance, "pk")
        ):
            # the version label only changes through the new-version action
            self.fields["version"].read_only = True

    def _my_ack(self, obj):
        acks = self.context.get("my_acks")
        if acks is None:
            return None
        return acks.get((obj.pk, obj.version))

    def get_acknowledged(self, obj):
        return self._my_ack(obj) is not None

    def get_acknowledged_at(self, obj):
        ack = self._my_ack(obj)
        return ack.acknowledged_at if ack else None

    def get_file_name(self, obj):
        return os.path.basename(obj.file.name) if obj.file else None

    def validate_title(self, v):
        v = v.strip()
        if not v:
            raise serializers.ValidationError("Title is required.")
        return v

    def validate_version(self, v):
        v = v.strip()
        if not v:
            raise serializers.ValidationError("Version is required.")
        return v

    def validate_file(self, f):
        return validate_policy_file(f)

    def validate(self, attrs):
        inst = self.instance
        body = attrs.get("body", inst.body if inst else "")
        file = attrs.get("file", inst.file if inst else None)
        if not (body or "").strip() and not file:
            raise serializers.ValidationError({"body": ["Add the policy text or attach a file."]})
        return attrs


def validate_policy_file(f):
    if not f:
        return f
    ext = os.path.splitext(f.name)[1].lower()
    if ext not in POLICY_FILE_EXTENSIONS:
        raise serializers.ValidationError("Only PDF or Word documents are allowed.")
    if f.size > POLICY_FILE_MAX_BYTES:
        raise serializers.ValidationError("File is larger than 10 MB.")
    return f


class NewVersionSerializer(serializers.Serializer):
    version = serializers.CharField(max_length=20)
    summary = serializers.CharField(max_length=500, required=False, allow_blank=True)
    body = serializers.CharField(required=False, allow_blank=True)
    file = serializers.FileField(required=False, allow_null=True)
    effective_date = serializers.DateField(required=False, allow_null=True)

    def validate_file(self, f):
        return validate_policy_file(f)

    def validate_version(self, v):
        v = v.strip()
        if not v:
            raise serializers.ValidationError("Version is required.")
        policy = self.context["policy"]
        if v == policy.version or PolicyAcknowledgement.objects.filter(policy=policy, version=v).exists():
            raise serializers.ValidationError("Use a new version label.")
        return v
