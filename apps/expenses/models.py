from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Sum

from apps.core.files import private_storage
from apps.core.models import TenantModel

ZERO = Decimal("0.00")


def receipt_path(instance, filename):
    return f"tenants/{instance.tenant_id}/expenses/{instance.claim_id}/{filename}"


class ExpenseCategory(TenantModel):
    name = models.CharField(max_length=80)
    description = models.CharField(max_length=255, blank=True)
    max_per_claim = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Maximum total for this category within one claim (empty = no limit)",
    )
    receipt_required = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ("name",)
        constraints = [models.UniqueConstraint(fields=("tenant", "name"), name="uniq_expense_category_name")]

    def __str__(self):
        return self.name


class ExpenseClaim(TenantModel):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SUBMITTED = "submitted", "Submitted"
        MANAGER_APPROVED = "manager_approved", "Manager approved"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        REIMBURSED = "reimbursed", "Reimbursed"

    EDITABLE = (Status.DRAFT, Status.REJECTED)

    employee = models.ForeignKey(
        "employees.Employee", on_delete=models.CASCADE, related_name="expense_claims"
    )
    title = models.CharField(max_length=160)
    description = models.TextField(blank=True)
    currency = models.CharField(max_length=3, default="INR")
    total = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)

    submitted_at = models.DateTimeField(null=True, blank=True)
    # reporting manager (with a login) who must decide first; null = goes straight to HR
    manager_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    manager_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    manager_approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    rejected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    rejected_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True)
    reimbursed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    reimbursed_at = models.DateTimeField(null=True, blank=True)
    reimbursed_on = models.DateField(null=True, blank=True)
    payment_reference = models.CharField(max_length=120, blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=("tenant", "status")),
            models.Index(fields=("tenant", "employee")),
        ]

    def __str__(self):
        return f"{self.title} ({self.employee_id})"

    @property
    def is_editable(self):
        return self.status in self.EDITABLE

    def recalc_total(self):
        total = self.items.aggregate(s=Sum("amount"))["s"] or ZERO
        type(self).objects.filter(pk=self.pk).update(total=total)
        self.total = total
        return total


class ExpenseItem(TenantModel):
    claim = models.ForeignKey(ExpenseClaim, on_delete=models.CASCADE, related_name="items")
    category = models.ForeignKey(ExpenseCategory, on_delete=models.PROTECT, related_name="items")
    date = models.DateField()
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    description = models.CharField(max_length=255, blank=True)
    receipt = models.FileField(
        upload_to=receipt_path, max_length=255, storage=private_storage, blank=True, null=True
    )

    class Meta:
        ordering = ("date", "created_at")


class ExpenseEvent(TenantModel):
    """Timeline entry for a claim (submitted, approved, rejected, ...)."""

    claim = models.ForeignKey(ExpenseClaim, on_delete=models.CASCADE, related_name="events")
    action = models.CharField(max_length=24)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    note = models.TextField(blank=True)

    class Meta:
        ordering = ("created_at",)
