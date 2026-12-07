from zoneinfo import available_timezones

from django.contrib.auth.password_validation import validate_password
from django.utils.text import slugify
from rest_framework import serializers

from apps.accounts.models import User

from .models import Tenant, default_settings


def _validate_security_settings(value):
    """2FA and password-policy keys (owned by apps.accounts); normalises them in place."""
    from apps.core.permissions import Role

    if "require_2fa_roles" in value:
        roles = value["require_2fa_roles"]
        if not isinstance(roles, list) or any(r not in Role.ALL for r in roles):
            raise serializers.ValidationError({"require_2fa_roles": "Choose from: " + ", ".join(Role.ALL) + "."})
        value["require_2fa_roles"] = sorted(set(roles), key=Role.ALL.index)
    if "password_min_length" in value:
        n = value["password_min_length"]
        if isinstance(n, bool) or not isinstance(n, int) or not 8 <= n <= 64:
            raise serializers.ValidationError({"password_min_length": "Must be a whole number from 8 to 64."})
    if "password_require_mixed" in value and not isinstance(value["password_require_mixed"], bool):
        raise serializers.ValidationError({"password_require_mixed": "Must be true or false."})
    if "password_expiry_days" in value:
        n = value["password_expiry_days"]
        if isinstance(n, bool) or not isinstance(n, int) or not 0 <= n <= 3650:
            raise serializers.ValidationError({"password_expiry_days": "Days from 0 (never) to 3650."})


def _validate_attendance_settings(value):
    """The check-in location rule needs at least one active office with coordinates to compare against."""
    if "attendance_geofence" not in value:
        return
    from apps.attendance.services import GEOFENCE_MODES
    from apps.organization.models import Location

    mode = value["attendance_geofence"]
    if mode not in GEOFENCE_MODES:
        raise serializers.ValidationError({"attendance_geofence": "Choose from: " + ", ".join(GEOFENCE_MODES) + "."})
    if mode != "off" and not Location.objects.filter(
        is_active=True, latitude__isnull=False, longitude__isnull=False
    ).exists():
        raise serializers.ValidationError(
            {
                "attendance_geofence": "Add the latitude and longitude of at least one active office "
                "(Organization → Locations) before turning on the check-in location rule."
            }
        )


class TenantSerializer(serializers.ModelSerializer):
    class Meta:
        model = Tenant
        fields = (
            "id",
            "name",
            "slug",
            "status",
            "plan",
            "max_employees",
            "timezone",
            "country",
            "currency",
            "industry",
            "website",
            "contact_email",
            "contact_phone",
            "address",
            "logo",
            "settings",
            "created_at",
        )
        read_only_fields = ("id", "slug", "status", "plan", "max_employees", "created_at")

    def validate_settings(self, value):
        _validate_security_settings(value or {})
        _validate_attendance_settings(value or {})
        merged = dict(default_settings(), **(self.instance.settings if self.instance else {}))
        merged.update(value or {})
        return merged


class TenantPublicSerializer(serializers.ModelSerializer):
    class Meta:
        model = Tenant
        fields = ("id", "name", "slug", "logo", "timezone")


class TenantMatchSerializer(serializers.ModelSerializer):
    """A company found by the signup lookup: only what is needed to confirm and join it."""

    class Meta:
        model = Tenant
        fields = ("id", "name")


class TenantLookupSerializer(serializers.Serializer):
    """Signup lookup: find a company by its code, or by the domain of a work email.

    Only the domain is sent, never the full address: nothing personal leaves the form before submit.
    """

    code = serializers.CharField(max_length=80, required=False, allow_blank=True)
    domain = serializers.RegexField(
        r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?)+$",
        max_length=253,
        required=False,
        allow_blank=True,
        error_messages={"invalid": "Enter a valid email domain."},
    )

    def validate(self, attrs):
        attrs["code"] = (attrs.get("code") or "").strip()
        attrs["domain"] = (attrs.get("domain") or "").strip().lower()
        if not attrs["code"] and not attrs["domain"]:
            raise serializers.ValidationError("Enter a company code or a work email.")
        return attrs


class JoinSignupSerializer(serializers.Serializer):
    """Signup for an existing, approved organisation: the account waits for its admins."""

    tenant_id = serializers.UUIDField()
    first_name = serializers.CharField(max_length=60)
    last_name = serializers.CharField(max_length=60, allow_blank=True, default="")
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)

    def validate_email(self, value):
        value = value.lower()
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError("An account with this email already exists. Please log in.")
        return value

    def validate(self, attrs):
        from apps.accounts import passwords

        tenant = Tenant.objects.filter(
            pk=attrs.pop("tenant_id"), status__in=(Tenant.Status.ACTIVE, Tenant.Status.TRIAL)
        ).first()
        if tenant is None:
            raise serializers.ValidationError({"tenant_id": ["Find your company by its code or your work email."]})
        try:
            passwords.check_password(attrs["password"], policy=passwords.tenant_policy(tenant))
        except serializers.ValidationError as exc:
            raise serializers.ValidationError({"password": exc.detail}) from exc
        attrs["tenant"] = tenant
        return attrs


class TenantSignupSerializer(serializers.Serializer):
    company_name = serializers.CharField(max_length=160)
    slug = serializers.SlugField(max_length=80, required=False, allow_blank=True)
    timezone = serializers.CharField(max_length=64, default="UTC")
    country = serializers.CharField(max_length=2, default="IN")
    first_name = serializers.CharField(max_length=60)
    last_name = serializers.CharField(max_length=60, allow_blank=True, default="")
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, min_length=8)

    def validate_email(self, value):
        value = value.lower()
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError("An account with this email already exists. Please log in.")
        return value

    def validate_password(self, value):
        validate_password(value)
        return value

    def validate_timezone(self, value):
        if value not in available_timezones():
            raise serializers.ValidationError("Choose a time zone from the list.")
        return value

    def validate_country(self, value):
        value = value.upper()
        if not (len(value) == 2 and value.isalpha()):
            raise serializers.ValidationError("Choose a country from the list.")
        return value

    def validate(self, attrs):
        slug = attrs.get("slug") or slugify(attrs["company_name"])[:70]
        base, n = slug, 1
        while Tenant.objects.filter(slug=slug).exists():
            n += 1
            slug = f"{base}-{n}"
        attrs["slug"] = slug
        return attrs
