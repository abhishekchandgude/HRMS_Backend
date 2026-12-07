from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.models import TenantModel


class Condition(models.TextChoices):
    NEW = "new", "New"
    GOOD = "good", "Good"
    FAIR = "fair", "Fair"
    POOR = "poor", "Poor"
    DAMAGED = "damaged", "Damaged"


class AssetCategory(TenantModel):
    name = models.CharField(max_length=80)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ("name",)
        constraints = [models.UniqueConstraint(fields=("tenant", "name"), name="uniq_asset_category_name")]

    def __str__(self):
        return self.name


class Asset(TenantModel):
    class Status(models.TextChoices):
        IN_STOCK = "in_stock", "In stock"
        ASSIGNED = "assigned", "Assigned"
        IN_REPAIR = "in_repair", "In repair"
        RETIRED = "retired", "Retired"
        LOST = "lost", "Lost"

    asset_tag = models.CharField(max_length=40)
    name = models.CharField(max_length=120)
    category = models.ForeignKey(AssetCategory, on_delete=models.PROTECT, related_name="assets")
    brand = models.CharField(max_length=80, blank=True)
    model = models.CharField(max_length=80, blank=True)
    serial_number = models.CharField(max_length=80, blank=True)
    purchase_date = models.DateField(null=True, blank=True)
    cost = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    warranty_end = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.IN_STOCK)
    location = models.CharField(max_length=120, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ("asset_tag",)
        constraints = [models.UniqueConstraint(fields=("tenant", "asset_tag"), name="uniq_asset_tag")]
        indexes = [models.Index(fields=("tenant", "status")), models.Index(fields=("tenant", "category"))]

    def __str__(self):
        return f"{self.asset_tag} {self.name}"


class AssetAssignment(TenantModel):
    asset = models.ForeignKey(Asset, on_delete=models.CASCADE, related_name="assignments")
    employee = models.ForeignKey(
        "employees.Employee", on_delete=models.CASCADE, related_name="asset_assignments"
    )
    assigned_at = models.DateField()
    expected_return = models.DateField(null=True, blank=True)
    returned_at = models.DateField(null=True, blank=True)
    condition_out = models.CharField(max_length=10, choices=Condition.choices, default=Condition.GOOD)
    condition_in = models.CharField(max_length=10, choices=Condition.choices, blank=True)
    notes = models.TextField(blank=True)
    return_notes = models.TextField(blank=True)
    assigned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ("-assigned_at", "-created_at")
        constraints = [
            models.UniqueConstraint(
                fields=("asset",), condition=Q(returned_at__isnull=True), name="uniq_open_asset_assignment"
            )
        ]
        indexes = [models.Index(fields=("tenant", "employee", "returned_at"))]

    def __str__(self):
        return f"{self.asset_id} -> {self.employee_id}"

    @property
    def is_open(self):
        return self.returned_at is None


class AssetRequest(TenantModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        FULFILLED = "fulfilled", "Fulfilled"
        REJECTED = "rejected", "Rejected"
        CANCELLED = "cancelled", "Cancelled"

    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="asset_requests")
    category = models.ForeignKey(AssetCategory, on_delete=models.PROTECT, related_name="requests")
    reason = models.TextField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=255, blank=True)
    assignment = models.ForeignKey(
        AssetAssignment, null=True, blank=True, on_delete=models.SET_NULL, related_name="requests"
    )

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=("tenant", "status"))]

    def __str__(self):
        return f"{self.employee_id} wants {self.category_id} ({self.status})"
