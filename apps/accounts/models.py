import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.db import models
from django.utils import timezone

from apps.core.models import TimeStampedModel
from apps.core.permissions import Role
from apps.core.utils import generate_token


class UserManager(BaseUserManager):
    use_in_migrations = True

    def _create(self, email, password, **extra):
        if not email:
            raise ValueError("Email is required")
        email = self.normalize_email(email).lower()
        extra.setdefault("password_changed_at", timezone.now())
        user = self.model(email=email, **extra)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_user(self, email, password=None, **extra):
        extra.setdefault("is_staff", False)
        extra.setdefault("is_superuser", False)
        return self._create(email, password, **extra)

    def create_superuser(self, email, password=None, **extra):
        extra["is_staff"] = True
        extra["is_superuser"] = True
        return self._create(email, password, **extra)


class User(AbstractBaseUser, PermissionsMixin):
    """Global identity. Tenant access is granted through Membership rows."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(unique=True)
    first_name = models.CharField(max_length=60, blank=True)
    last_name = models.CharField(max_length=60, blank=True)
    phone = models.CharField(max_length=32, blank=True)
    avatar = models.ImageField(upload_to="avatars/", blank=True, null=True)
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    date_joined = models.DateTimeField(default=timezone.now)
    must_change_password = models.BooleanField(default=False)
    password_changed_at = models.DateTimeField(null=True, blank=True)
    # two-factor authentication (TOTP). The secret is written at setup and only becomes
    # active once a code from the authenticator app has been verified (totp_enabled).
    totp_secret = models.CharField(max_length=64, blank=True)
    totp_enabled = models.BooleanField(default=False)
    totp_enabled_at = models.DateTimeField(null=True, blank=True)
    totp_last_step = models.BigIntegerField(null=True, blank=True)  # last accepted step: no code replay

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []
    objects = UserManager()

    class Meta:
        ordering = ("email",)

    def __str__(self):
        return self.email

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip() or self.email

    def set_new_password(self, raw_password):
        """Set a password chosen by the user and stamp `password_changed_at` (caller saves)."""
        self.set_password(raw_password)
        self.password_changed_at = timezone.now()
        self.must_change_password = False

    PASSWORD_FIELDS = ("password", "password_changed_at", "must_change_password")

    def default_membership(self):
        qs = self.memberships.filter(is_active=True, tenant__status__in=("active", "trial")).select_related(
            "tenant"
        )
        return qs.filter(is_default=True).first() or qs.order_by("created_at").first()


class Membership(TimeStampedModel):
    """user <-> tenant with a role. A user may belong to several tenants."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="memberships")
    tenant = models.ForeignKey("tenants.Tenant", on_delete=models.CASCADE, related_name="memberships")
    role = models.CharField(max_length=16, choices=Role.CHOICES, default=Role.EMPLOYEE)
    is_active = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False)
    last_used_at = models.DateTimeField(null=True, blank=True)
    # set when the user finishes or skips the first-login product tour in this organisation
    guide_completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("user", "tenant"), name="uniq_membership_user_tenant")]
        indexes = [models.Index(fields=("tenant", "role"))]

    def __str__(self):
        return f"{self.user_id}@{self.tenant_id}:{self.role}"


def _invite_expiry():
    return timezone.now() + timedelta(days=settings.HRMS["INVITATION_EXPIRY_DAYS"])


class Invitation(TimeStampedModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey("tenants.Tenant", on_delete=models.CASCADE, related_name="invitations")
    email = models.EmailField()
    role = models.CharField(max_length=16, choices=Role.CHOICES, default=Role.EMPLOYEE)
    employee = models.ForeignKey(
        "employees.Employee", null=True, blank=True, on_delete=models.SET_NULL, related_name="invitations"
    )
    token = models.CharField(max_length=64, unique=True, default=generate_token)
    invited_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name="+")
    expires_at = models.DateTimeField(default=_invite_expiry)
    accepted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=("tenant", "email"))]

    @property
    def is_valid(self):
        return self.accepted_at is None and self.expires_at > timezone.now()


class JoinRequest(TimeStampedModel):
    """Someone signed up and asked to join an existing (approved) organisation.

    The account exists from signup, but it has no membership until an admin or HR
    member of that organisation approves the request and chooses a role.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey("tenants.Tenant", on_delete=models.CASCADE, related_name="join_requests")
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="join_requests")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    role = models.CharField(max_length=16, choices=Role.CHOICES, blank=True, help_text="Role granted on approval")
    decided_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    decided_at = models.DateTimeField(null=True, blank=True)
    note = models.TextField(blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=("tenant", "status"))]
        constraints = [
            models.UniqueConstraint(
                fields=("tenant", "user"),
                condition=models.Q(status="pending"),
                name="uniq_pending_join_request",
            )
        ]

    def __str__(self):
        return f"{self.user_id}->{self.tenant_id}:{self.status}"


def _reset_expiry():
    return timezone.now() + timedelta(hours=settings.HRMS["PASSWORD_RESET_EXPIRY_HOURS"])


class PasswordResetToken(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="reset_tokens")
    token = models.CharField(max_length=64, unique=True, default=generate_token)
    expires_at = models.DateTimeField(default=_reset_expiry)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def is_valid(self):
        return self.used_at is None and self.expires_at > timezone.now()


class RecoveryCode(models.Model):
    """One-time 2FA recovery code, stored as a SHA-256 hash."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="recovery_codes")
    code_hash = models.CharField(max_length=64)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=("user", "code_hash"))]


class UserSession(models.Model):
    """One signed-in device: a chain of rotated refresh tokens sharing a session id (`sid` claim)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="sessions")
    tenant = models.ForeignKey("tenants.Tenant", null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    refresh_jti = models.CharField(max_length=64, db_index=True)
    user_agent = models.CharField(max_length=255, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(default=timezone.now)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-last_seen_at",)
        indexes = [models.Index(fields=("user", "revoked_at")), models.Index(fields=("tenant", "user"))]

    @property
    def is_active(self):
        return self.revoked_at is None


class LoginEvent(models.Model):
    """Login history: every password and 2FA attempt, successful or not."""

    class Method(models.TextChoices):
        PASSWORD = "password", "Password"
        TOTP = "totp", "Authenticator code"
        RECOVERY = "recovery", "Recovery code"

    user = models.ForeignKey(User, null=True, blank=True, on_delete=models.CASCADE, related_name="login_events")
    tenant = models.ForeignKey("tenants.Tenant", null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    email = models.CharField(max_length=254, blank=True)
    method = models.CharField(max_length=12, choices=Method.choices, default=Method.PASSWORD)
    success = models.BooleanField(default=False)
    reason = models.CharField(max_length=64, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-at",)
        indexes = [models.Index(fields=("user", "-at")), models.Index(fields=("tenant", "-at"))]
