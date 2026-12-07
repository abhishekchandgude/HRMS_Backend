from django.conf import settings
from django.db import models

from apps.core.models import TenantModel


class AttendanceRecord(TenantModel):
    class Status(models.TextChoices):
        PRESENT = "present", "Present"
        HALF_DAY = "half_day", "Half day"
        ABSENT = "absent", "Absent"
        ON_LEAVE = "on_leave", "On leave"
        HOLIDAY = "holiday", "Holiday"
        WEEKEND = "weekend", "Weekly off"
        MISSING_CHECKOUT = "missing_checkout", "Missing check-out"

    class Source(models.TextChoices):
        WEB = "web", "Web"
        MANUAL = "manual", "Manual (HR)"
        REGULARIZED = "regularized", "Regularized"
        SYSTEM = "system", "System"
        BIOMETRIC = "biometric", "Biometric / import"

    class OvertimeStatus(models.TextChoices):
        NONE = "none", "No overtime"
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="attendance")
    date = models.DateField()
    check_in = models.DateTimeField(null=True, blank=True)
    check_out = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PRESENT)
    source = models.CharField(max_length=12, choices=Source.choices, default=Source.WEB)
    worked_minutes = models.PositiveIntegerField(default=0)
    late_minutes = models.PositiveIntegerField(default=0)
    early_leave_minutes = models.PositiveIntegerField(default=0)
    is_late = models.BooleanField(default=False)
    shift = models.ForeignKey(
        "organization.Shift", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    leave_request = models.ForeignKey(
        "leave.LeaveRequest",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="attendance_records",
    )
    check_in_ip = models.GenericIPAddressField(null=True, blank=True)
    check_out_ip = models.GenericIPAddressField(null=True, blank=True)
    note = models.CharField(max_length=255, blank=True)
    # geolocation captured by the browser at web check-in / check-out
    check_in_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    check_in_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    check_in_accuracy_m = models.PositiveIntegerField(null=True, blank=True)
    check_in_distance_m = models.PositiveIntegerField(
        null=True, blank=True, help_text="Distance from the office at check-in"
    )
    check_out_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    check_out_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    check_out_accuracy_m = models.PositiveIntegerField(null=True, blank=True)
    check_out_distance_m = models.PositiveIntegerField(null=True, blank=True)
    outside_geofence = models.BooleanField(default=False)
    # overtime (only for shifts with overtime enabled)
    overtime_minutes = models.PositiveIntegerField(default=0)
    overtime_status = models.CharField(
        max_length=10, choices=OvertimeStatus.choices, default=OvertimeStatus.NONE
    )
    overtime_approver = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    overtime_decided_at = models.DateTimeField(null=True, blank=True)
    overtime_note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ("-date",)
        constraints = [
            models.UniqueConstraint(fields=("tenant", "employee", "date"), name="uniq_attendance_day")
        ]
        indexes = [
            models.Index(fields=("tenant", "date")),
            models.Index(fields=("tenant", "employee", "date")),
            models.Index(fields=("tenant", "status", "date")),
        ]

    def __str__(self):
        return f"{self.employee_id} {self.date} {self.status}"


class RegularizationRequest(TenantModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        CANCELLED = "cancelled", "Cancelled"

    employee = models.ForeignKey(
        "employees.Employee", on_delete=models.CASCADE, related_name="regularizations"
    )
    date = models.DateField()
    requested_check_in = models.DateTimeField(null=True, blank=True)
    requested_check_out = models.DateTimeField(null=True, blank=True)
    reason = models.TextField()
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    approver = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=("tenant", "status")),
            models.Index(fields=("tenant", "employee", "date")),
        ]


class ShiftAssignment(TenantModel):
    """Roster entry: overrides the employee's default shift for one day.

    A rostered day counts as a scheduled working day even if it falls on the
    shift's weekly off (holidays still apply).
    """

    employee = models.ForeignKey(
        "employees.Employee", on_delete=models.CASCADE, related_name="shift_assignments"
    )
    date = models.DateField()
    shift = models.ForeignKey("organization.Shift", on_delete=models.CASCADE, related_name="assignments")
    note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ("date",)
        constraints = [
            models.UniqueConstraint(fields=("tenant", "employee", "date"), name="uniq_shift_assignment_day")
        ]
        indexes = [models.Index(fields=("tenant", "date"))]

    def __str__(self):
        return f"{self.employee_id} {self.date} -> {self.shift_id}"
