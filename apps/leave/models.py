from decimal import Decimal

from django.conf import settings
from django.db import models

from apps.core.files import private_storage
from apps.core.models import TenantModel

ZERO = Decimal("0.0")


class LeaveType(TenantModel):
    name = models.CharField(max_length=80)
    code = models.CharField(max_length=10)
    color = models.CharField(max_length=7, default="#2563eb")
    description = models.TextField(blank=True)
    is_paid = models.BooleanField(default=True)
    requires_approval = models.BooleanField(default=True)
    allow_half_day = models.BooleanField(default=True)
    allow_negative_balance = models.BooleanField(default=False)
    max_days_per_request = models.DecimalField(max_digits=5, decimal_places=1, null=True, blank=True)
    min_notice_days = models.PositiveSmallIntegerField(default=0)
    allow_past_dates = models.BooleanField(
        default=True, help_text="Can be applied retrospectively (e.g. sick leave)"
    )
    approval_levels = models.PositiveSmallIntegerField(
        choices=((1, "Manager or HR"), (2, "Manager, then HR")),
        default=1,
        help_text="2 = after the manager approves, HR must also approve",
    )
    is_comp_off = models.BooleanField(
        default=False, help_text="Balance is earned by working on weekly offs / holidays (no accrual)"
    )
    comp_off_validity_days = models.PositiveSmallIntegerField(
        default=60, help_text="Comp-off: days after the worked day before an unused credit lapses"
    )
    allow_encashment = models.BooleanField(default=False, help_text="Unused balance can be paid out")
    encashment_max_days = models.DecimalField(
        max_digits=5, decimal_places=1, null=True, blank=True, help_text="Per leave year; empty = no limit"
    )
    encashment_min_balance = models.DecimalField(
        max_digits=5, decimal_places=1, default=ZERO, help_text="Balance that must remain after encashing"
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ("name",)
        constraints = [
            models.UniqueConstraint(fields=("tenant", "name"), name="uniq_leave_type_name"),
            models.UniqueConstraint(fields=("tenant", "code"), name="uniq_leave_type_code"),
        ]

    def __str__(self):
        return self.name


class LeavePolicy(TenantModel):
    """How much of a leave type an employee earns and how it carries over."""

    class Accrual(models.TextChoices):
        YEARLY = "yearly", "Credited at start of leave year"
        MONTHLY = "monthly", "Credited monthly"
        NONE = "none", "No accrual (unpaid / ad-hoc)"

    leave_type = models.OneToOneField(LeaveType, on_delete=models.CASCADE, related_name="policy")
    accrual = models.CharField(max_length=10, choices=Accrual.choices, default=Accrual.YEARLY)
    days_per_year = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal("12.0"))
    carry_forward_max = models.DecimalField(max_digits=5, decimal_places=1, default=ZERO)
    applicable_after_days = models.PositiveSmallIntegerField(
        default=0, help_text="Days after joining before eligible"
    )
    prorate_on_joining = models.BooleanField(default=True)
    employment_types = models.JSONField(default=list, blank=True, help_text="Empty = all types")

    def __str__(self):
        return f"Policy for {self.leave_type}"


class LeaveBalance(TenantModel):
    employee = models.ForeignKey(
        "employees.Employee", on_delete=models.CASCADE, related_name="leave_balances"
    )
    leave_type = models.ForeignKey(LeaveType, on_delete=models.CASCADE, related_name="balances")
    year = models.PositiveSmallIntegerField(help_text="Leave year label (start year)")
    opening = models.DecimalField(max_digits=6, decimal_places=1, default=ZERO, help_text="Carried forward")
    accrued = models.DecimalField(max_digits=6, decimal_places=1, default=ZERO)
    adjusted = models.DecimalField(max_digits=6, decimal_places=1, default=ZERO, help_text="Manual +/- by HR")
    used = models.DecimalField(max_digits=6, decimal_places=1, default=ZERO)
    pending = models.DecimalField(max_digits=6, decimal_places=1, default=ZERO)
    encashed = models.DecimalField(max_digits=6, decimal_places=1, default=ZERO)
    last_accrued_month = models.PositiveSmallIntegerField(
        default=0, help_text="1-12, for monthly accrual idempotency"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("tenant", "employee", "leave_type", "year"), name="uniq_leave_balance"
            )
        ]
        indexes = [models.Index(fields=("tenant", "employee", "year"))]

    @property
    def entitled(self) -> Decimal:
        return self.opening + self.accrued + self.adjusted

    @property
    def available(self) -> Decimal:
        return self.entitled - self.used - self.pending - self.encashed


class LeaveRequest(TenantModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        CANCELLED = "cancelled", "Cancelled"

    class Half(models.TextChoices):
        FULL = "full", "Full day"
        FIRST = "first", "First half"
        SECOND = "second", "Second half"

    employee = models.ForeignKey(
        "employees.Employee", on_delete=models.CASCADE, related_name="leave_requests"
    )
    leave_type = models.ForeignKey(LeaveType, on_delete=models.PROTECT, related_name="requests")
    start_date = models.DateField()
    end_date = models.DateField()
    start_half = models.CharField(max_length=6, choices=Half.choices, default=Half.FULL)
    end_half = models.CharField(max_length=6, choices=Half.choices, default=Half.FULL)
    days = models.DecimalField(max_digits=5, decimal_places=1)
    reason = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    approver = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=255, blank=True)
    # two-level approval: stage 1 = manager, stage 2 = HR (status stays pending until the last stage)
    approval_stage = models.PositiveSmallIntegerField(default=1)
    manager_approver = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    manager_approved_at = models.DateTimeField(null=True, blank=True)
    manager_note = models.CharField(max_length=255, blank=True)
    contact_during_leave = models.CharField(max_length=120, blank=True)
    attachment = models.FileField(
        upload_to="leave/attachments/", storage=private_storage, blank=True, null=True
    )

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=("tenant", "employee", "status")),
            models.Index(fields=("tenant", "status", "start_date")),
            models.Index(fields=("tenant", "start_date", "end_date")),
        ]

    def __str__(self):
        return f"{self.employee_id} {self.leave_type_id} {self.start_date}..{self.end_date} ({self.status})"


class CompOffClaim(TenantModel):
    """A day (or half day) worked on a weekly off / holiday, claimed as comp-off credit."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        CANCELLED = "cancelled", "Cancelled"
        EXPIRED = "expired", "Expired"

    OPEN = (Status.PENDING, Status.APPROVED)

    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="comp_off_claims")
    leave_type = models.ForeignKey(LeaveType, on_delete=models.PROTECT, related_name="comp_off_claims")
    work_date = models.DateField()
    days = models.DecimalField(max_digits=3, decimal_places=1)
    reason = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    approver = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=255, blank=True)
    credit_year = models.PositiveSmallIntegerField(null=True, blank=True, help_text="Leave year credited")
    expires_on = models.DateField(null=True, blank=True)
    expired_days = models.DecimalField(max_digits=3, decimal_places=1, default=ZERO)

    class Meta:
        ordering = ("-work_date", "-created_at")
        constraints = [
            models.UniqueConstraint(
                fields=("tenant", "employee", "work_date"),
                condition=models.Q(status__in=("pending", "approved")),
                name="uniq_open_comp_off_per_day",
            )
        ]
        indexes = [models.Index(fields=("tenant", "status", "expires_on"))]

    def __str__(self):
        return f"Comp-off {self.employee_id} {self.work_date} ({self.status})"


class LeaveEncashment(TenantModel):
    """Payout of unused leave. Approved encashments are added to the next payslip."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved (to be paid)"
        REJECTED = "rejected", "Rejected"
        CANCELLED = "cancelled", "Cancelled"
        PAID = "paid", "Paid"

    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="leave_encashments")
    leave_type = models.ForeignKey(LeaveType, on_delete=models.PROTECT, related_name="encashments")
    year = models.PositiveSmallIntegerField(help_text="Leave year the days come from")
    days = models.DecimalField(max_digits=5, decimal_places=1)
    reason = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    per_day_rate = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    approver = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=255, blank=True)
    pay_run = models.ForeignKey(
        "payroll.PayRun", null=True, blank=True, on_delete=models.SET_NULL, related_name="leave_encashments"
    )
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=("tenant", "employee", "status"))]

    def __str__(self):
        return f"Encashment {self.employee_id} {self.days}d ({self.status})"
