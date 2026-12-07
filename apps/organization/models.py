from datetime import time

from django.db import models

from apps.core.models import TenantModel


class Location(TenantModel):
    name = models.CharField(max_length=120)
    code = models.CharField(max_length=20, blank=True)
    address = models.TextField(blank=True)
    city = models.CharField(max_length=80, blank=True)
    state = models.CharField(max_length=80, blank=True)
    country = models.CharField(max_length=2, default="IN")
    timezone = models.CharField(max_length=64, default="UTC")
    is_head_office = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    # geofenced web check-in: office coordinates and the allowed radius around them
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    geofence_radius_m = models.PositiveIntegerField(default=200, help_text="Allowed check-in distance")

    class Meta:
        ordering = ("name",)
        constraints = [models.UniqueConstraint(fields=("tenant", "name"), name="uniq_location_name")]

    def __str__(self):
        return self.name

    @property
    def has_coordinates(self) -> bool:
        return self.latitude is not None and self.longitude is not None


class Department(TenantModel):
    name = models.CharField(max_length=120)
    code = models.CharField(max_length=20, blank=True)
    description = models.TextField(blank=True)
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="children"
    )
    head = models.ForeignKey(
        "employees.Employee",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="headed_departments",
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ("name",)
        constraints = [models.UniqueConstraint(fields=("tenant", "name"), name="uniq_department_name")]

    def __str__(self):
        return self.name


class Designation(TenantModel):
    title = models.CharField(max_length=120)
    code = models.CharField(max_length=20, blank=True)
    level = models.PositiveSmallIntegerField(default=1, help_text="1 = junior, higher = senior")
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ("level", "title")
        constraints = [models.UniqueConstraint(fields=("tenant", "title"), name="uniq_designation_title")]

    def __str__(self):
        return self.title


class Shift(TenantModel):
    """Working-time template. Thresholds drive attendance status computation."""

    name = models.CharField(max_length=80)
    start_time = models.TimeField(default=time(9, 0))
    end_time = models.TimeField(default=time(18, 0))
    is_night_shift = models.BooleanField(default=False, help_text="End time is on the next calendar day")
    break_minutes = models.PositiveSmallIntegerField(default=60)
    grace_minutes = models.PositiveSmallIntegerField(
        default=15, help_text="Late if check-in after start+grace"
    )
    half_day_minutes = models.PositiveSmallIntegerField(default=240, help_text="Below this = absent")
    full_day_minutes = models.PositiveSmallIntegerField(
        default=480, help_text="Below this (>= half) = half day"
    )
    working_days = models.JSONField(
        default=list, blank=True, help_text="0=Mon..6=Sun; empty = tenant work week"
    )
    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    overtime_enabled = models.BooleanField(default=False, help_text="Track time beyond full_day_minutes")
    min_overtime_minutes = models.PositiveSmallIntegerField(
        default=30, help_text="Overtime shorter than this is ignored"
    )

    class Meta:
        ordering = ("name",)
        constraints = [models.UniqueConstraint(fields=("tenant", "name"), name="uniq_shift_name")]

    def __str__(self):
        return self.name

    def effective_working_days(self, tenant):
        return self.working_days or tenant.setting("work_week", [0, 1, 2, 3, 4])

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.is_default:
            Shift.unscoped.filter(tenant_id=self.tenant_id, is_default=True).exclude(pk=self.pk).update(
                is_default=False
            )


class Holiday(TenantModel):
    name = models.CharField(max_length=120)
    date = models.DateField()
    location = models.ForeignKey(
        Location,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="holidays",
        help_text="Empty = applies to all locations",
    )
    is_optional = models.BooleanField(default=False)
    description = models.TextField(blank=True)

    class Meta:
        ordering = ("date",)
        indexes = [models.Index(fields=("tenant", "date"))]
        constraints = [
            models.UniqueConstraint(fields=("tenant", "date", "location"), name="uniq_holiday_date_location")
        ]

    def __str__(self):
        return f"{self.name} ({self.date})"
