from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from apps.core.models import TenantModel


class ReviewCycle(TenantModel):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ACTIVE = "active", "Active"
        CLOSED = "closed", "Closed"

    name = models.CharField(max_length=120)
    description = models.TextField(blank=True)
    period_start = models.DateField()
    period_end = models.DateField()
    self_review_due = models.DateField(null=True, blank=True)
    manager_review_due = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    questions = models.JSONField(default=list, blank=True, help_text="List of prompts (strings)")
    rating_scale = models.PositiveSmallIntegerField(
        default=5, validators=[MinValueValidator(3), MaxValueValidator(10)], help_text="Ratings run 1..scale"
    )
    departments = models.ManyToManyField(
        "organization.Department", blank=True, related_name="+", help_text="Empty = every department"
    )
    launched_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-period_start", "name")
        constraints = [models.UniqueConstraint(fields=("tenant", "name"), name="uniq_review_cycle_name")]

    def __str__(self):
        return self.name


class Goal(TenantModel):
    class Status(models.TextChoices):
        NOT_STARTED = "not_started", "Not started"
        ON_TRACK = "on_track", "On track"
        AT_RISK = "at_risk", "At risk"
        BEHIND = "behind", "Behind"
        COMPLETED = "completed", "Completed"

    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="goals")
    cycle = models.ForeignKey(
        ReviewCycle, null=True, blank=True, on_delete=models.SET_NULL, related_name="goals"
    )
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    key_result = models.TextField(blank=True, help_text="Key result / measurable target")
    weight = models.PositiveSmallIntegerField(default=0, validators=[MaxValueValidator(100)])
    progress = models.PositiveSmallIntegerField(default=0, validators=[MaxValueValidator(100)])
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.NOT_STARTED)
    due_date = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ("due_date", "-created_at")
        indexes = [models.Index(fields=("tenant", "employee")), models.Index(fields=("tenant", "cycle"))]

    def __str__(self):
        return self.title


class GoalCheckIn(TenantModel):
    goal = models.ForeignKey(Goal, on_delete=models.CASCADE, related_name="check_ins")
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    progress = models.PositiveSmallIntegerField(validators=[MaxValueValidator(100)])
    status = models.CharField(max_length=12, choices=Goal.Status.choices, blank=True)
    note = models.TextField(blank=True)

    class Meta:
        ordering = ("-created_at",)


class Review(TenantModel):
    class Status(models.TextChoices):
        PENDING_SELF = "pending_self", "Awaiting self-review"
        PENDING_MANAGER = "pending_manager", "Awaiting manager review"
        COMPLETED = "completed", "Completed"

    cycle = models.ForeignKey(ReviewCycle, on_delete=models.CASCADE, related_name="reviews")
    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="reviews")
    reviewer = models.ForeignKey(
        "employees.Employee",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="reviews_to_give",
        help_text="Reporting manager; empty = HR/admin complete the manager review",
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING_SELF)
    self_answers = models.JSONField(default=list, blank=True)
    self_rating = models.PositiveSmallIntegerField(null=True, blank=True)
    self_submitted_at = models.DateTimeField(null=True, blank=True)
    manager_answers = models.JSONField(default=list, blank=True)
    manager_rating = models.PositiveSmallIntegerField(null=True, blank=True)
    manager_comments = models.TextField(blank=True)
    manager_submitted_at = models.DateTimeField(null=True, blank=True)
    final_rating = models.PositiveSmallIntegerField(null=True, blank=True)
    hr_comments = models.TextField(blank=True)
    calibrated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    calibrated_at = models.DateTimeField(null=True, blank=True)
    shared_with_employee = models.BooleanField(default=False)
    shared_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("employee__first_name", "employee__last_name")
        constraints = [
            models.UniqueConstraint(fields=("tenant", "cycle", "employee"), name="uniq_review_cycle_employee")
        ]
        indexes = [models.Index(fields=("tenant", "cycle", "status"))]

    def __str__(self):
        return f"{self.cycle_id}:{self.employee_id} ({self.status})"

    @property
    def results_visible_to_employee(self) -> bool:
        return self.shared_with_employee or self.cycle.status == ReviewCycle.Status.CLOSED


class Feedback(TenantModel):
    class Kind(models.TextChoices):
        PRAISE = "praise", "Praise"
        SUGGESTION = "suggestion", "Suggestion"

    class Visibility(models.TextChoices):
        RECIPIENT_AND_MANAGER = "recipient_and_manager", "Recipient and their manager"
        MANAGER_ONLY = "manager_only", "Private to their manager"

    giver = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="feedback_given")
    recipient = models.ForeignKey(
        "employees.Employee", on_delete=models.CASCADE, related_name="feedback_received"
    )
    kind = models.CharField(max_length=12, choices=Kind.choices, default=Kind.PRAISE)
    visibility = models.CharField(
        max_length=24, choices=Visibility.choices, default=Visibility.RECIPIENT_AND_MANAGER
    )
    message = models.TextField()

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=("tenant", "recipient")), models.Index(fields=("tenant", "giver"))]
