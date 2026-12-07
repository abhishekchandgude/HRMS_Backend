from django.conf import settings
from django.db import models

from apps.core.models import TenantModel


class Notification(TenantModel):
    class Kind(models.TextChoices):
        LEAVE = "leave", "Leave"
        ATTENDANCE = "attendance", "Attendance"
        EMPLOYEE = "employee", "Employee"
        PAYROLL = "payroll", "Payroll"
        EXPENSE = "expense", "Expense"
        HELPDESK = "helpdesk", "Helpdesk"
        ANNOUNCEMENT = "announcement", "Announcement"
        PERFORMANCE = "performance", "Performance"
        RECRUITMENT = "recruitment", "Recruitment"
        LIFECYCLE = "lifecycle", "Onboarding and exit"
        ASSET = "asset", "Asset"
        SECURITY = "security", "Security"
        SYSTEM = "system", "System"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notifications")
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.SYSTEM)
    title = models.CharField(max_length=160)
    body = models.TextField(blank=True)
    link = models.CharField(max_length=255, blank=True, help_text="Frontend route, e.g. /leave/requests/<id>")
    is_read = models.BooleanField(default=False)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=("tenant", "user", "is_read", "-created_at"))]


class NotificationPreference(models.Model):
    """How one user wants to hear about things in one organisation (in-app is always on)."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notification_preferences"
    )
    tenant = models.ForeignKey("tenants.Tenant", on_delete=models.CASCADE, related_name="+")
    email_enabled = models.BooleanField(default=True)
    sms_enabled = models.BooleanField(default=False)
    whatsapp_enabled = models.BooleanField(default=False)
    muted_kinds = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("user", "tenant"), name="uniq_notification_pref_user_tenant")]

    def __str__(self):
        return f"{self.user_id}@{self.tenant_id}"

    @classmethod
    def for_user(cls, user, tenant):
        """The saved preference, or an unsaved one with the defaults."""
        if tenant is None or user is None:
            return cls(user=user, tenant=tenant)
        return cls.objects.filter(user=user, tenant=tenant).first() or cls(user=user, tenant=tenant)
