import uuid

from django.conf import settings as dj_settings
from django.db import models

from apps.core.models import TimeStampedModel


def default_settings():
    return {
        "work_week": [0, 1, 2, 3, 4],  # Monday=0 .. Sunday=6
        "week_start": 0,
        "date_format": "DD/MM/YYYY",
        "leave_year_start_month": 1,
        "allow_web_checkin": True,
        # check-in location rule (apps.attendance): off | warn (flag outside the office) | enforce (refuse)
        "attendance_geofence": "off",
        "employee_code_prefix": "EMP",
        "employee_code_next": 1,
        # security (apps.accounts): roles that must use 2FA, password policy (expiry 0 = never)
        "require_2fa_roles": [],
        "password_min_length": 8,
        "password_require_mixed": False,
        "password_expiry_days": 0,
    }


class Tenant(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending approval"
        ACTIVE = "active", "Active"
        TRIAL = "trial", "Trial"
        SUSPENDED = "suspended", "Suspended"
        REJECTED = "rejected", "Rejected"

    class Plan(models.TextChoices):
        FREE = "free", "Free"
        PRO = "pro", "Pro"
        ENTERPRISE = "enterprise", "Enterprise"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=160)
    slug = models.SlugField(max_length=80, unique=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    plan = models.CharField(max_length=16, choices=Plan.choices, default=Plan.FREE)
    max_employees = models.PositiveIntegerField(default=50)
    timezone = models.CharField(max_length=64, default="UTC")
    country = models.CharField(max_length=2, default="IN")
    currency = models.CharField(max_length=3, default="INR")
    industry = models.CharField(max_length=120, blank=True)
    website = models.URLField(blank=True)
    contact_email = models.EmailField(blank=True)
    contact_phone = models.CharField(max_length=32, blank=True)
    address = models.TextField(blank=True)
    logo = models.ImageField(upload_to="tenants/logos/", blank=True, null=True)
    settings = models.JSONField(default=default_settings, blank=True)
    # platform review: self-service signups wait in PENDING until a super-admin decides
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    review_note = models.TextField(blank=True)

    class Meta:
        ordering = ("name",)

    def __str__(self):
        return self.name

    @property
    def is_active(self):
        return self.status in (self.Status.ACTIVE, self.Status.TRIAL)

    @property
    def inactive_reason(self) -> str:
        """Message shown to a member who cannot sign in because of the company's status."""
        if self.status == self.Status.PENDING:
            return (
                "Your organisation is waiting for approval by the platform administrator. "
                "You will get an email as soon as it is approved."
            )
        if self.status == self.Status.REJECTED:
            return "Your organisation's registration was not approved. Contact the platform administrator."
        return "This organisation is suspended. Contact the platform administrator."

    def setting(self, key, default=None):
        return (self.settings or {}).get(key, default_settings().get(key, default))

    def next_employee_code(self):
        """Atomically allocate the next employee code (e.g. EMP0007)."""
        from django.db import transaction

        with transaction.atomic():
            fresh = Tenant.objects.select_for_update().get(pk=self.pk)
            s = dict(default_settings(), **(fresh.settings or {}))
            n = int(s.get("employee_code_next", 1))
            s["employee_code_next"] = n + 1
            fresh.settings = s
            fresh.save(update_fields=["settings", "updated_at"])
            self.settings = s
        return f"{s.get('employee_code_prefix', 'EMP')}{n:04d}"
