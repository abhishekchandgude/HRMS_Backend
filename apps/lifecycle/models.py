from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from apps.core.models import TenantModel

ZERO = Decimal("0")
RATING = [MinValueValidator(1), MaxValueValidator(5)]


class Kind(models.TextChoices):
    ONBOARDING = "onboarding", "Onboarding"
    OFFBOARDING = "offboarding", "Offboarding"


class AssigneeRole(models.TextChoices):
    HR = "hr", "HR"
    MANAGER = "manager", "Reporting manager"
    EMPLOYEE = "employee", "Employee"
    ADMIN = "admin", "Admin"


class ChecklistTemplate(TenantModel):
    kind = models.CharField(max_length=12, choices=Kind.choices)
    name = models.CharField(max_length=120)
    description = models.TextField(blank=True)
    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ("kind", "-is_default", "name")
        constraints = [
            models.UniqueConstraint(fields=("tenant", "kind", "name"), name="uniq_checklist_template_name")
        ]

    def __str__(self):
        return f"{self.get_kind_display()}: {self.name}"


class TemplateTask(TenantModel):
    template = models.ForeignKey(ChecklistTemplate, on_delete=models.CASCADE, related_name="tasks")
    order = models.PositiveSmallIntegerField(default=0)
    title = models.CharField(max_length=160)
    description = models.TextField(blank=True)
    assignee_role = models.CharField(max_length=10, choices=AssigneeRole.choices, default=AssigneeRole.HR)
    due_offset_days = models.SmallIntegerField(
        default=0, help_text="Days from the joining date / last working day (negative = before)"
    )

    class Meta:
        ordering = ("order", "created_at")

    def __str__(self):
        return self.title


class Checklist(TenantModel):
    class Status(models.TextChoices):
        IN_PROGRESS = "in_progress", "In progress"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"

    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="checklists")
    template = models.ForeignKey(
        ChecklistTemplate, null=True, blank=True, on_delete=models.SET_NULL, related_name="checklists"
    )
    resignation = models.ForeignKey(
        "lifecycle.Resignation", null=True, blank=True, on_delete=models.SET_NULL, related_name="checklists"
    )
    kind = models.CharField(max_length=12, choices=Kind.choices)
    name = models.CharField(max_length=120)
    anchor_date = models.DateField(help_text="Joining date (onboarding) or last working day (offboarding)")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.IN_PROGRESS)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=("tenant", "kind", "status")), models.Index(fields=("tenant", "employee"))]

    def __str__(self):
        return f"{self.name} for {self.employee_id}"


class ChecklistTask(TenantModel):
    checklist = models.ForeignKey(Checklist, on_delete=models.CASCADE, related_name="tasks")
    order = models.PositiveSmallIntegerField(default=0)
    title = models.CharField(max_length=160)
    description = models.TextField(blank=True)
    assignee_role = models.CharField(max_length=10, choices=AssigneeRole.choices, default=AssigneeRole.HR)
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Empty = any HR / admin can act",
    )
    due_date = models.DateField(null=True, blank=True)
    is_done = models.BooleanField(default=False)
    done_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    done_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ("order", "created_at")
        indexes = [models.Index(fields=("tenant", "assignee", "is_done"))]

    def __str__(self):
        return self.title


class Resignation(TenantModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending approval"
        APPROVED = "approved", "Approved by manager"
        REJECTED = "rejected", "Rejected"
        WITHDRAWN = "withdrawn", "Withdrawn"
        ACCEPTED = "accepted", "Accepted (serving notice)"
        COMPLETED = "completed", "Exit completed"

    OPEN = (Status.PENDING, Status.APPROVED, Status.ACCEPTED)

    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="resignations")
    reason = models.TextField()
    requested_last_day = models.DateField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    approval_note = models.CharField(max_length=255, blank=True)
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    accepted_at = models.DateTimeField(null=True, blank=True)
    last_working_day = models.DateField(null=True, blank=True)
    hr_note = models.CharField(max_length=255, blank=True)
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=("tenant", "status")), models.Index(fields=("tenant", "employee"))]

    def __str__(self):
        return f"Resignation {self.employee_id} ({self.status})"


class ExitInterview(TenantModel):
    class Reason(models.TextChoices):
        CAREER_GROWTH = "career_growth", "Better career opportunity"
        COMPENSATION = "compensation", "Compensation"
        MANAGER = "manager", "Relationship with manager"
        WORK_LIFE = "work_life", "Work-life balance"
        ROLE = "role", "Role / work content"
        CULTURE = "culture", "Company culture"
        RELOCATION = "relocation", "Relocation"
        HIGHER_STUDIES = "higher_studies", "Higher studies"
        PERSONAL = "personal", "Personal / family reasons"
        HEALTH = "health", "Health"
        OTHER = "other", "Other"

    resignation = models.OneToOneField(Resignation, on_delete=models.CASCADE, related_name="exit_interview")
    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="exit_interviews")
    primary_reason = models.CharField(max_length=20, choices=Reason.choices)
    rating_manager = models.PositiveSmallIntegerField(validators=RATING)
    rating_role = models.PositiveSmallIntegerField(validators=RATING)
    rating_culture = models.PositiveSmallIntegerField(validators=RATING)
    rating_pay = models.PositiveSmallIntegerField(validators=RATING)
    would_recommend = models.BooleanField(default=False)
    comments = models.TextField(blank=True)

    def __str__(self):
        return f"Exit interview {self.employee_id}"


class Settlement(TenantModel):
    """Full and final settlement for one exit. Amounts are in the tenant currency."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        APPROVED = "approved", "Approved"
        PAID = "paid", "Paid"

    resignation = models.OneToOneField(Resignation, on_delete=models.CASCADE, related_name="settlement")
    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="settlements")
    per_day_salary = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    pending_salary_days = models.DecimalField(max_digits=6, decimal_places=1, default=ZERO)
    leave_encashment_days = models.DecimalField(max_digits=6, decimal_places=1, default=ZERO)
    notice_recovery_days = models.DecimalField(max_digits=6, decimal_places=1, default=ZERO)
    other_earnings = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    other_deductions = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    final_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True)

    def __str__(self):
        return f"Settlement {self.employee_id} ({self.status})"

    def compute(self) -> Decimal:
        days = self.pending_salary_days + self.leave_encashment_days - self.notice_recovery_days
        amount = self.per_day_salary * days + self.other_earnings - self.other_deductions
        return amount.quantize(Decimal("0.01"))

    def save(self, *args, **kwargs):
        self.final_amount = self.compute()
        super().save(*args, **kwargs)
