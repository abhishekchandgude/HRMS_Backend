"""Applicant tracking: job openings, candidates, applications, interviews and offers."""

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

from apps.core.files import private_storage
from apps.core.models import TenantModel
from apps.core.tenancy import require_current_tenant
from apps.employees.models import Employee


def resume_path(instance, filename):
    return f"tenants/{instance.tenant_id}/recruitment/resumes/{instance.id}/{filename}"


RATING_VALIDATORS = [MinValueValidator(1), MaxValueValidator(5)]


class JobOpening(TenantModel):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        OPEN = "open", "Open"
        ON_HOLD = "on_hold", "On hold"
        CLOSED = "closed", "Closed"

    title = models.CharField(max_length=160)
    code = models.CharField(max_length=30, blank=True)
    department = models.ForeignKey(
        "organization.Department", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    designation = models.ForeignKey(
        "organization.Designation", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    location = models.ForeignKey(
        "organization.Location", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    employment_type = models.CharField(
        max_length=16, choices=Employee.EmploymentType.choices, default=Employee.EmploymentType.FULL_TIME
    )
    openings = models.PositiveSmallIntegerField(default=1, validators=[MinValueValidator(1)])
    description = models.TextField(blank=True)
    requirements = models.TextField(blank=True)
    experience_min = models.PositiveSmallIntegerField(null=True, blank=True, help_text="Years")
    experience_max = models.PositiveSmallIntegerField(null=True, blank=True, help_text="Years")
    salary_range = models.CharField(max_length=120, blank=True)
    show_salary = models.BooleanField(default=False, help_text="Show the salary range on the careers page")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    hiring_manager = models.ForeignKey(
        Employee, null=True, blank=True, on_delete=models.SET_NULL, related_name="hiring_jobs"
    )
    is_public = models.BooleanField(default=True, help_text="List on the public careers page while open")
    posted_on = models.DateField(null=True, blank=True)
    closed_on = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=("tenant", "status"))]

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        if self.tenant_id is None:
            self.tenant = require_current_tenant()
        if not self.code:
            n = JobOpening.unscoped.filter(tenant_id=self.tenant_id).count() + 1
            while JobOpening.unscoped.filter(tenant_id=self.tenant_id, code=f"JOB-{n:03d}").exists():
                n += 1
            self.code = f"JOB-{n:03d}"
        today = timezone.localdate()
        if self.status == self.Status.OPEN and not self.posted_on:
            self.posted_on = today
        if self.status == self.Status.CLOSED and not self.closed_on:
            self.closed_on = today
        if self.status != self.Status.CLOSED:
            self.closed_on = None
        super().save(*args, **kwargs)


class Candidate(TenantModel):
    class Source(models.TextChoices):
        CAREERS_PAGE = "careers_page", "Careers page"
        REFERRAL = "referral", "Referral"
        JOB_BOARD = "job_board", "Job board"
        AGENCY = "agency", "Agency"
        LINKEDIN = "linkedin", "LinkedIn"
        OTHER = "other", "Other"

    full_name = models.CharField(max_length=160)
    email = models.EmailField()
    phone = models.CharField(max_length=32, blank=True)
    current_company = models.CharField(max_length=160, blank=True)
    current_title = models.CharField(max_length=160, blank=True)
    total_experience = models.DecimalField(
        max_digits=4, decimal_places=1, null=True, blank=True, help_text="Years"
    )
    resume = models.FileField(
        upload_to=resume_path, max_length=255, storage=private_storage, blank=True, null=True
    )
    linkedin_url = models.URLField(blank=True)
    source = models.CharField(max_length=16, choices=Source.choices, default=Source.OTHER)
    referred_by = models.ForeignKey(
        Employee, null=True, blank=True, on_delete=models.SET_NULL, related_name="referred_candidates"
    )
    tags = models.JSONField(default=list, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            # emails are stored lower-cased (see save), so this is case-insensitive
            models.UniqueConstraint(fields=("tenant", "email"), name="uniq_candidate_email")
        ]

    def __str__(self):
        return self.full_name

    def save(self, *args, **kwargs):
        self.email = (self.email or "").strip().lower()
        super().save(*args, **kwargs)


class Application(TenantModel):
    class Stage(models.TextChoices):
        APPLIED = "applied", "Applied"
        SCREENING = "screening", "Screening"
        INTERVIEW = "interview", "Interview"
        OFFER = "offer", "Offer"
        HIRED = "hired", "Hired"
        REJECTED = "rejected", "Rejected"
        WITHDRAWN = "withdrawn", "Withdrawn"

    ACTIVE_STAGES = (Stage.APPLIED, Stage.SCREENING, Stage.INTERVIEW, Stage.OFFER)
    CLOSED_STAGES = (Stage.HIRED, Stage.REJECTED, Stage.WITHDRAWN)

    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name="applications")
    job = models.ForeignKey(JobOpening, on_delete=models.CASCADE, related_name="applications")
    stage = models.CharField(max_length=12, choices=Stage.choices, default=Stage.APPLIED)
    rating = models.PositiveSmallIntegerField(null=True, blank=True, validators=RATING_VALIDATORS)
    rejection_reason = models.TextField(blank=True)
    cover_letter = models.TextField(blank=True)
    applied_at = models.DateTimeField(default=timezone.now)
    stage_changed_at = models.DateTimeField(default=timezone.now)
    hired_employee = models.ForeignKey(
        Employee, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ("-applied_at",)
        constraints = [
            models.UniqueConstraint(
                fields=("tenant", "candidate", "job"), name="uniq_application_candidate_job"
            )
        ]
        indexes = [models.Index(fields=("tenant", "job", "stage"))]

    def __str__(self):
        return f"{self.candidate} -> {self.job}"


class StageEvent(TenantModel):
    """One row per stage change of an application (the timeline)."""

    application = models.ForeignKey(Application, on_delete=models.CASCADE, related_name="history")
    from_stage = models.CharField(max_length=12, blank=True)
    to_stage = models.CharField(max_length=12)
    by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    note = models.TextField(blank=True)

    class Meta:
        ordering = ("created_at",)


class Interview(TenantModel):
    class Mode(models.TextChoices):
        ONSITE = "onsite", "On-site"
        VIDEO = "video", "Video"
        PHONE = "phone", "Phone"

    class Status(models.TextChoices):
        SCHEDULED = "scheduled", "Scheduled"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"
        NO_SHOW = "no_show", "No show"

    application = models.ForeignKey(Application, on_delete=models.CASCADE, related_name="interviews")
    round_name = models.CharField(max_length=120)
    scheduled_at = models.DateTimeField()
    duration_minutes = models.PositiveSmallIntegerField(default=60, validators=[MinValueValidator(5)])
    mode = models.CharField(max_length=10, choices=Mode.choices, default=Mode.VIDEO)
    location = models.CharField(max_length=255, blank=True, help_text="Room / address for on-site")
    meeting_link = models.URLField(blank=True)
    interviewers = models.ManyToManyField(settings.AUTH_USER_MODEL, related_name="recruitment_interviews")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.SCHEDULED)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ("scheduled_at",)
        indexes = [models.Index(fields=("tenant", "scheduled_at"))]

    def __str__(self):
        return f"{self.round_name} ({self.application})"


class InterviewFeedback(TenantModel):
    class Recommendation(models.TextChoices):
        STRONG_YES = "strong_yes", "Strong yes"
        YES = "yes", "Yes"
        NO = "no", "No"
        STRONG_NO = "strong_no", "Strong no"

    interview = models.ForeignKey(Interview, on_delete=models.CASCADE, related_name="feedback")
    interviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    rating = models.PositiveSmallIntegerField(validators=RATING_VALIDATORS)
    recommendation = models.CharField(max_length=12, choices=Recommendation.choices)
    strengths = models.TextField(blank=True)
    concerns = models.TextField(blank=True)

    class Meta:
        ordering = ("created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=("tenant", "interview", "interviewer"), name="uniq_feedback_interviewer"
            )
        ]


class Offer(TenantModel):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SENT = "sent", "Sent"
        ACCEPTED = "accepted", "Accepted"
        DECLINED = "declined", "Declined"
        WITHDRAWN = "withdrawn", "Withdrawn"

    application = models.OneToOneField(Application, on_delete=models.CASCADE, related_name="offer")
    offered_ctc = models.DecimalField(max_digits=14, decimal_places=2)
    joining_date = models.DateField()
    expiry_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    offer_letter = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    responded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self):
        return f"Offer for {self.application}"
