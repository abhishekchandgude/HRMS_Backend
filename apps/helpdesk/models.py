from django.conf import settings
from django.db import models

from apps.core.files import private_storage
from apps.core.models import TenantModel


def ticket_attachment_path(instance, filename):
    return f"tenants/{instance.tenant_id}/helpdesk/{instance.id}/{filename}"


class TicketCategory(TenantModel):
    name = models.CharField(max_length=80)
    description = models.CharField(max_length=255, blank=True)
    default_assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ("name",)
        constraints = [models.UniqueConstraint(fields=("tenant", "name"), name="uniq_ticket_category_name")]

    def __str__(self):
        return self.name


class Ticket(TenantModel):
    class Priority(models.TextChoices):
        LOW = "low", "Low"
        NORMAL = "normal", "Normal"
        HIGH = "high", "High"
        URGENT = "urgent", "Urgent"

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        IN_PROGRESS = "in_progress", "In progress"
        WAITING = "waiting_on_employee", "Waiting on employee"
        RESOLVED = "resolved", "Resolved"
        CLOSED = "closed", "Closed"

    number = models.PositiveIntegerField(editable=False)
    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="tickets")
    category = models.ForeignKey(
        TicketCategory, null=True, blank=True, on_delete=models.SET_NULL, related_name="tickets"
    )
    subject = models.CharField(max_length=200)
    description = models.TextField()
    priority = models.CharField(max_length=10, choices=Priority.choices, default=Priority.NORMAL)
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.OPEN)
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    attachment = models.FileField(
        upload_to=ticket_attachment_path, max_length=255, storage=private_storage, blank=True, null=True
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    last_activity_at = models.DateTimeField(null=True, blank=True)
    rating = models.PositiveSmallIntegerField(null=True, blank=True)
    rating_comment = models.TextField(blank=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = [models.UniqueConstraint(fields=("tenant", "number"), name="uniq_ticket_number")]
        indexes = [
            models.Index(fields=("tenant", "status")),
            models.Index(fields=("tenant", "employee")),
            models.Index(fields=("tenant", "assignee")),
        ]

    def __str__(self):
        return f"{self.code} {self.subject}"

    @property
    def code(self):
        return f"HR-{self.number:04d}"


class TicketComment(TenantModel):
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="comments")
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    body = models.TextField()
    is_internal = models.BooleanField(default=False)

    class Meta:
        ordering = ("created_at",)


class LetterKind(models.TextChoices):
    EXPERIENCE = "experience", "Experience letter"
    SALARY_CERTIFICATE = "salary_certificate", "Salary certificate"
    ADDRESS_PROOF = "address_proof", "Address proof"
    EMPLOYMENT_VERIFICATION = "employment_verification", "Employment verification"
    RELIEVING = "relieving", "Relieving letter"
    CUSTOM = "custom", "Custom"


class LetterTemplate(TenantModel):
    name = models.CharField(max_length=120)
    kind = models.CharField(max_length=32, choices=LetterKind.choices, default=LetterKind.CUSTOM)
    body = models.TextField(help_text="Plain text with {{placeholders}}")
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ("kind", "name")
        constraints = [models.UniqueConstraint(fields=("tenant", "name"), name="uniq_letter_template_name")]

    def __str__(self):
        return self.name


class Letter(TenantModel):
    """An issued letter: the rendered text is frozen at issue time."""

    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="letters")
    template = models.ForeignKey(
        LetterTemplate, null=True, blank=True, on_delete=models.SET_NULL, related_name="letters"
    )
    kind = models.CharField(max_length=32, choices=LetterKind.choices, default=LetterKind.CUSTOM)
    title = models.CharField(max_length=160)
    body = models.TextField()
    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    issued_at = models.DateTimeField()

    class Meta:
        ordering = ("-issued_at",)

    def __str__(self):
        return self.title


class LetterRequest(TenantModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        ISSUED = "issued", "Issued"
        REJECTED = "rejected", "Rejected"

    employee = models.ForeignKey(
        "employees.Employee", on_delete=models.CASCADE, related_name="letter_requests"
    )
    kind = models.CharField(max_length=32, choices=LetterKind.choices)
    purpose = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True)
    letter = models.OneToOneField(
        Letter, null=True, blank=True, on_delete=models.SET_NULL, related_name="request"
    )

    class Meta:
        ordering = ("-created_at",)
