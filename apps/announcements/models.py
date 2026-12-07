from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.core.files import private_storage
from apps.core.models import TenantModel


def policy_file_path(instance, filename):
    return f"tenants/{instance.tenant_id}/policies/{instance.id}/{filename}"


class Announcement(TenantModel):
    """A company-wide or targeted post.

    Audience: `audience_all` reaches every working employee. Otherwise the post
    targets the selected departments and/or locations: with only departments (or
    only locations) selected, matching any of them is enough; with both selected,
    an employee must match one of the departments AND one of the locations.
    """

    class Category(models.TextChoices):
        GENERAL = "general", "General"
        POLICY = "policy", "Policy"
        EVENT = "event", "Event"
        CELEBRATION = "celebration", "Celebration"
        URGENT = "urgent", "Urgent"

    title = models.CharField(max_length=200)
    body = models.TextField()
    category = models.CharField(max_length=16, choices=Category.choices, default=Category.GENERAL)
    audience_all = models.BooleanField(default=True)
    departments = models.ManyToManyField("organization.Department", blank=True, related_name="+")
    locations = models.ManyToManyField("organization.Location", blank=True, related_name="+")
    pinned = models.BooleanField(default=False)
    important = models.BooleanField(default=False, help_text="Also emails the audience")
    publish_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField(null=True, blank=True)
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    notified_at = models.DateTimeField(
        null=True, blank=True, help_text="When the audience was notified (set once)"
    )

    class Meta:
        ordering = ("-pinned", "-publish_at")
        indexes = [models.Index(fields=("tenant", "publish_at"))]

    def __str__(self):
        return self.title

    @property
    def is_published(self):
        return self.publish_at <= timezone.now()

    @property
    def is_expired(self):
        return self.expires_at is not None and self.expires_at <= timezone.now()


class AnnouncementRead(TenantModel):
    announcement = models.ForeignKey(Announcement, on_delete=models.CASCADE, related_name="reads")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    read_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("tenant", "announcement", "user"), name="uniq_announcement_read")
        ]


class Policy(TenantModel):
    class Category(models.TextChoices):
        GENERAL = "general", "General"
        CONDUCT = "conduct", "Code of conduct"
        HR = "hr", "HR"
        LEAVE = "leave", "Leave and attendance"
        IT = "it", "IT and security"
        BENEFITS = "benefits", "Benefits"
        HEALTH_SAFETY = "health_safety", "Health and safety"
        OTHER = "other", "Other"

    title = models.CharField(max_length=200)
    category = models.CharField(max_length=16, choices=Category.choices, default=Category.GENERAL)
    summary = models.CharField(max_length=500, blank=True)
    body = models.TextField(blank=True)
    file = models.FileField(
        upload_to=policy_file_path, max_length=255, storage=private_storage, blank=True, null=True
    )
    version = models.CharField(max_length=20, default="1.0")
    effective_date = models.DateField(null=True, blank=True)
    requires_acknowledgement = models.BooleanField(default=False)
    is_published = models.BooleanField(default=False)
    published_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("title",)
        verbose_name_plural = "policies"

    def __str__(self):
        return f"{self.title} v{self.version}"


class PolicyAcknowledgement(TenantModel):
    """One row per employee per policy version: a new version needs a fresh acknowledgement."""

    policy = models.ForeignKey(Policy, on_delete=models.CASCADE, related_name="acknowledgements")
    employee = models.ForeignKey(
        "employees.Employee", on_delete=models.CASCADE, related_name="policy_acknowledgements"
    )
    version = models.CharField(max_length=20)
    acknowledged_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("-acknowledged_at",)
        constraints = [
            models.UniqueConstraint(
                fields=("tenant", "policy", "employee", "version"), name="uniq_policy_ack_version"
            )
        ]
