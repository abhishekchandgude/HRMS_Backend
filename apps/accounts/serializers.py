from django.contrib.auth import authenticate
from django.utils import timezone
from rest_framework import serializers
from rest_framework_simplejwt.tokens import RefreshToken

from apps.core.permissions import Role

from . import passwords
from .models import Invitation, JoinRequest, LoginEvent, Membership, PasswordResetToken, User, UserSession


def tokens_for(user, membership, *, request=None, session=None):
    """Issue an access/refresh pair bound to a tenant (membership) and a device session.

    Every pair carries `sid`, the UserSession id. A new session is started unless
    `session` is given (token refresh), in which case its refresh jti is rotated.
    """
    from . import security

    tenant = membership.tenant if membership else None
    if session is None:
        session = security.start_session(user, tenant, request)
    refresh = RefreshToken.for_user(user)
    refresh["tenant_id"] = str(membership.tenant_id) if membership else None
    refresh["role"] = membership.role if membership else None
    refresh["sid"] = str(session.pk)
    session.refresh_jti = refresh["jti"]
    session.last_seen_at = timezone.now()
    session.save(update_fields=["refresh_jti", "last_seen_at"])
    return {
        "access": str(refresh.access_token),
        "refresh": str(refresh),
        "user": UserSerializer(user).data,
        "tenant": MembershipTenantSerializer(membership).data if membership else None,
        "memberships": MembershipTenantSerializer(
            user.memberships.filter(is_active=True).select_related("tenant"), many=True
        ).data,
    }


class UserSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(read_only=True)

    class Meta:
        model = User
        fields = (
            "id",
            "email",
            "first_name",
            "last_name",
            "full_name",
            "phone",
            "avatar",
            "is_superuser",
            "must_change_password",
            "totp_enabled",
            "date_joined",
        )
        read_only_fields = ("id", "email", "is_superuser", "must_change_password", "totp_enabled", "date_joined")


class MembershipTenantSerializer(serializers.ModelSerializer):
    tenant_id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(source="tenant.name", read_only=True)
    slug = serializers.CharField(source="tenant.slug", read_only=True)
    logo = serializers.ImageField(source="tenant.logo", read_only=True)
    timezone = serializers.CharField(source="tenant.timezone", read_only=True)
    settings = serializers.JSONField(source="tenant.settings", read_only=True)

    class Meta:
        model = Membership
        fields = ("tenant_id", "name", "slug", "logo", "timezone", "settings", "role", "is_default")


def resolve_membership(user, tenant_id=None):
    """The membership a sign-in lands on, or a ValidationError explaining why there is none."""
    membership = None
    if tenant_id:
        membership = user.memberships.filter(tenant_id=tenant_id, is_active=True).select_related("tenant").first()
        if not membership:
            raise serializers.ValidationError({"tenant_id": ["You do not belong to that organisation."]})
    else:
        membership = user.default_membership()
    if membership is None and not user.is_superuser:
        # explain *why* (pending approval, rejected, suspended) when the only organisations are inactive
        blocked = user.memberships.filter(is_active=True).select_related("tenant").order_by("-created_at").first()
        if blocked:
            message = blocked.tenant.inactive_reason
        else:
            from .join_requests import login_block_reason

            message = login_block_reason(user) or "Your account is not linked to any organisation."
        raise serializers.ValidationError({"non_field_errors": [message]})
    if membership and not membership.tenant.is_active:
        raise serializers.ValidationError({"non_field_errors": [membership.tenant.inactive_reason]})
    return membership


class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)
    tenant_id = serializers.UUIDField(required=False)

    def validate(self, attrs):
        user = authenticate(username=attrs["email"].lower(), password=attrs["password"])
        if not user or not user.is_active:
            raise serializers.ValidationError({"non_field_errors": ["Invalid email or password."]})
        attrs["user"] = user  # set before membership checks so the view can log who failed
        attrs["membership"] = resolve_membership(user, attrs.get("tenant_id"))
        return attrs


class MfaLoginSerializer(serializers.Serializer):
    mfa_token = serializers.CharField()
    code = serializers.CharField(required=False, allow_blank=True, max_length=16)
    recovery_code = serializers.CharField(required=False, allow_blank=True, max_length=32)

    def validate(self, attrs):
        if not attrs.get("code") and not attrs.get("recovery_code"):
            raise serializers.ValidationError({"code": ["Enter the 6-digit code from your authenticator app."]})
        return attrs


class SwitchTenantSerializer(serializers.Serializer):
    tenant_id = serializers.UUIDField()


class ChangePasswordSerializer(serializers.Serializer):
    current_password = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True)

    def validate_current_password(self, value):
        if not self.context["request"].user.check_password(value):
            raise serializers.ValidationError("Current password is incorrect.")
        return value

    def validate_new_password(self, value):
        user = self.context["request"].user
        return passwords.check_password(value, user=user, policy=passwords.policy_for_user(user))


class ForgotPasswordSerializer(serializers.Serializer):
    email = serializers.EmailField()


class ResetPasswordSerializer(serializers.Serializer):
    token = serializers.CharField()
    new_password = serializers.CharField()

    def validate(self, attrs):
        prt = PasswordResetToken.objects.select_related("user").filter(token=attrs["token"]).first()
        if not prt or not prt.is_valid:
            raise serializers.ValidationError({"detail": "This reset link is invalid or has expired."})
        try:
            passwords.check_password(
                attrs["new_password"], user=prt.user, policy=passwords.policy_for_user(prt.user)
            )
        except serializers.ValidationError as exc:
            raise serializers.ValidationError({"new_password": exc.detail}) from exc
        attrs["reset_token"] = prt
        return attrs


class InvitationSerializer(serializers.ModelSerializer):
    invited_by_name = serializers.CharField(source="invited_by.full_name", read_only=True)
    status = serializers.SerializerMethodField()

    class Meta:
        model = Invitation
        fields = (
            "id",
            "email",
            "role",
            "employee",
            "invited_by_name",
            "expires_at",
            "accepted_at",
            "status",
            "created_at",
        )
        read_only_fields = ("id", "invited_by_name", "expires_at", "accepted_at", "status", "created_at")

    def get_status(self, obj):
        if obj.accepted_at:
            return "accepted"
        return "pending" if obj.expires_at > timezone.now() else "expired"

    def validate_role(self, value):
        if value not in Role.ALL:
            raise serializers.ValidationError("Invalid role.")
        return value

    def validate(self, attrs):
        tenant = self.context["request"].tenant
        email = attrs["email"].lower()
        attrs["email"] = email
        if Membership.objects.filter(tenant=tenant, user__email__iexact=email, is_active=True).exists():
            raise serializers.ValidationError({"email": ["This person is already a member."]})
        return attrs


class AcceptInvitationSerializer(serializers.Serializer):
    token = serializers.CharField()
    first_name = serializers.CharField(max_length=60, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=60, required=False, allow_blank=True)
    password = serializers.CharField(write_only=True, required=False)


class JoinRequestSerializer(serializers.ModelSerializer):
    """Admin / HR: someone who signed up and asked to join this organisation."""

    email = serializers.EmailField(source="user.email", read_only=True)
    full_name = serializers.CharField(source="user.full_name", read_only=True)
    decided_by_name = serializers.CharField(source="decided_by.full_name", read_only=True, default=None)

    class Meta:
        model = JoinRequest
        fields = (
            "id",
            "email",
            "full_name",
            "status",
            "role",
            "note",
            "decided_by_name",
            "decided_at",
            "created_at",
        )
        read_only_fields = fields


class JoinDecisionSerializer(serializers.Serializer):
    role = serializers.ChoiceField(choices=Role.CHOICES, default=Role.EMPLOYEE)
    note = serializers.CharField(required=False, allow_blank=True, max_length=1000, default="")


class MemberSerializer(serializers.ModelSerializer):
    """Tenant user management (Admin)."""

    email = serializers.EmailField(source="user.email", read_only=True)
    full_name = serializers.CharField(source="user.full_name", read_only=True)
    user_id = serializers.UUIDField(source="user.id", read_only=True)
    employee_id = serializers.UUIDField(read_only=True, default=None)

    class Meta:
        model = Membership
        fields = (
            "id",
            "user_id",
            "email",
            "full_name",
            "role",
            "is_active",
            "last_used_at",
            "created_at",
            "employee_id",
        )
        read_only_fields = (
            "id",
            "user_id",
            "email",
            "full_name",
            "last_used_at",
            "created_at",
            "employee_id",
        )


class TwoFactorCodeSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=16)


class TwoFactorConfirmSerializer(serializers.Serializer):
    """Sensitive 2FA changes: the account password plus a current code (or a recovery code)."""

    password = serializers.CharField(write_only=True)
    code = serializers.CharField(required=False, allow_blank=True, max_length=16)
    recovery_code = serializers.CharField(required=False, allow_blank=True, max_length=32)

    def validate_password(self, value):
        if not self.context["request"].user.check_password(value):
            raise serializers.ValidationError("Password is incorrect.")
        return value

    def validate(self, attrs):
        if not attrs.get("code") and not attrs.get("recovery_code"):
            raise serializers.ValidationError({"code": ["Enter the 6-digit code from your authenticator app."]})
        return attrs


class UserSessionSerializer(serializers.ModelSerializer):
    tenant_name = serializers.CharField(source="tenant.name", read_only=True, default=None)
    current = serializers.SerializerMethodField()

    class Meta:
        model = UserSession
        fields = (
            "id",
            "tenant_name",
            "user_agent",
            "ip_address",
            "created_at",
            "last_seen_at",
            "revoked_at",
            "current",
        )
        read_only_fields = fields

    def get_current(self, obj):
        return str(obj.pk) == str(self.context.get("current_sid") or "")


class LoginEventSerializer(serializers.ModelSerializer):
    user_name = serializers.SerializerMethodField()

    class Meta:
        model = LoginEvent
        fields = ("id", "email", "user_name", "method", "success", "reason", "ip_address", "user_agent", "at")
        read_only_fields = fields

    def get_user_name(self, obj):
        return obj.user.full_name if obj.user_id and obj.user else None
