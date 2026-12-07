"""Expense claim workflow: draft -> submitted -> (manager_approved) -> approved -> reimbursed."""

import os
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.accounts.models import Membership
from apps.core.permissions import Role
from apps.notifications.models import Notification
from apps.notifications.services import notify, notify_many

from .models import ExpenseCategory, ExpenseClaim, ExpenseEvent

DEFAULT_CATEGORIES = [
    ("Travel", "Cabs, trains, flights and fuel for work trips", None, True),
    ("Food", "Meals during travel or client meetings", Decimal("5000.00"), True),
    ("Internet & phone", "Monthly broadband and mobile bills", Decimal("2000.00"), True),
    ("Office supplies", "Stationery and small equipment", Decimal("10000.00"), True),
    ("Other", "Anything that does not fit the other categories", None, False),
]

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
ALLOWED_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png"}
LINK = "/expenses"
Status = ExpenseClaim.Status


def _upload_error(field, message):
    """Keyed by `field` when called directly; a plain message from a serializer's
    validate_<field> (field=None), which DRF already files under the field name."""
    raise ValidationError({field: [message]} if field else [message])


def validate_upload(f, field="receipt"):
    if not f:
        return f
    ext = os.path.splitext(f.name or "")[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        _upload_error(field, "Only PDF, JPG and PNG files are allowed.")
    if f.size > MAX_UPLOAD_BYTES:
        _upload_error(field, "The file must be 5 MB or smaller.")
    return f


def ensure_default_categories(tenant):
    """Create the default categories the first time a tenant uses expenses."""
    if ExpenseCategory.unscoped.filter(tenant=tenant).exists():
        return
    for name, desc, limit, receipt in DEFAULT_CATEGORIES:
        ExpenseCategory.unscoped.get_or_create(
            tenant=tenant,
            name=name,
            defaults={"description": desc, "max_per_claim": limit, "receipt_required": receipt},
        )


def staff_users(tenant, exclude_user_id=None):
    qs = Membership.objects.filter(
        tenant=tenant, is_active=True, role__in=Role.STAFF, user__is_active=True
    ).select_related("user")
    if exclude_user_id:
        qs = qs.exclude(user_id=exclude_user_id)
    return [m.user for m in qs]


def manager_user_for(employee, tenant):
    """The reporting manager's user when they have an active login in this tenant with an
    approver role. A reporting manager whose login is a plain employee could neither see
    nor decide the claim, and it would wait for them forever; such claims go to HR."""
    manager = employee.manager
    if manager is None or not manager.user_id or manager.pk == employee.pk:
        return None
    if manager.user_id == employee.user_id:
        return None
    if not Membership.objects.filter(
        tenant=tenant, user_id=manager.user_id, is_active=True, role__in=Role.APPROVERS
    ).exists():
        return None
    return manager.user


def log(claim, action, actor=None, note=""):
    return ExpenseEvent.objects.create(
        tenant=claim.tenant, claim=claim, action=action, actor=actor, note=note
    )


def validate_item(claim, category, date, amount, receipt, exclude_item=None, has_existing_receipt=False):
    """Field-level checks for one item (also re-run for every item on submit)."""
    errors = {}
    if amount is None or amount <= 0:
        errors["amount"] = ["Amount must be greater than zero."]
    if date and date > timezone.localdate():
        errors["date"] = ["Expense date cannot be in the future."]
    if category is not None:
        if category.receipt_required and not (receipt or has_existing_receipt):
            errors["receipt"] = [f"A receipt is required for {category.name}."]
        if category.max_per_claim is not None and amount is not None and amount > 0:
            others = claim.items.filter(category=category)
            if exclude_item is not None:
                others = others.exclude(pk=exclude_item.pk)
            used = others.aggregate(s=Sum("amount"))["s"] or Decimal("0")
            if used + amount > category.max_per_claim:
                errors["amount"] = [
                    f"{category.name} is limited to {category.max_per_claim} per claim "
                    f"({used} already claimed)."
                ]
    if errors:
        raise ValidationError(errors)


def submit(claim, actor):
    if claim.status not in ExpenseClaim.EDITABLE:
        raise ValidationError({"detail": ["Only draft or rejected claims can be submitted."]})
    items = list(claim.items.select_related("category"))
    if not items:
        raise ValidationError({"detail": ["Add at least one expense item before submitting."]})
    totals: dict = {}
    for it in items:
        cat = it.category
        if not cat.is_active:
            raise ValidationError({"detail": [f"Category {cat.name} is no longer available."]})
        if cat.receipt_required and not it.receipt:
            raise ValidationError({"detail": [f"A receipt is required for {cat.name} ({it.date})."]})
        if it.date > timezone.localdate():
            raise ValidationError({"detail": ["Expense dates cannot be in the future."]})
        totals[cat] = totals.get(cat, Decimal("0")) + it.amount
    for cat, amount in totals.items():
        if cat.max_per_claim is not None and amount > cat.max_per_claim:
            raise ValidationError({"detail": [f"{cat.name} is limited to {cat.max_per_claim} per claim."]})
    tenant = claim.tenant
    with transaction.atomic():
        claim.recalc_total()
        claim.manager_user = manager_user_for(claim.employee, tenant)
        claim.status = Status.SUBMITTED
        claim.submitted_at = timezone.now()
        for f in ("manager_approved_by", "manager_approved_at", "approved_by", "approved_at"):
            setattr(claim, f, None)
        claim.rejected_by, claim.rejected_at, claim.rejection_reason = None, None, ""
        claim.save()
        log(claim, "submitted", actor)
    who = claim.employee.full_name
    body = f"{claim.title}: {claim.currency} {claim.total}"
    if claim.manager_user:
        notify(
            claim.manager_user,
            kind=Notification.Kind.EXPENSE,
            link=LINK,
            title=f"Expense claim from {who}",
            body=body,
        )
    else:
        notify_many(
            staff_users(tenant, exclude_user_id=claim.employee.user_id),
            kind=Notification.Kind.EXPENSE,
            link=LINK,
            title=f"Expense claim from {who}",
            body=body,
        )
    return claim


def decision_stage(claim, user, role):
    """Return 'manager' or 'hr' if `user` may decide `claim` now, else raise."""
    if claim.employee.user_id and claim.employee.user_id == user.pk:
        raise PermissionDenied("You cannot approve or reject your own claim.")
    if claim.status == Status.SUBMITTED and claim.manager_user_id:
        if claim.manager_user_id == user.pk:
            return "manager"
        raise PermissionDenied("This claim is waiting for the reporting manager.")
    if claim.status in (Status.SUBMITTED, Status.MANAGER_APPROVED):
        if role in Role.STAFF:
            return "hr"
        raise PermissionDenied("Only HR or an admin can approve this claim.")
    raise ValidationError({"detail": [f"A {claim.get_status_display().lower()} claim cannot be decided."]})


def approve(claim, user, role, note=""):
    stage = decision_stage(claim, user, role)
    now = timezone.now()
    if stage == "manager":
        claim.status = Status.MANAGER_APPROVED
        claim.manager_approved_by, claim.manager_approved_at = user, now
        claim.save()
        log(claim, "manager_approved", user, note)
        notify_many(
            staff_users(claim.tenant, exclude_user_id=claim.employee.user_id),
            kind=Notification.Kind.EXPENSE,
            link=LINK,
            title=f"Expense claim from {claim.employee.full_name} needs HR approval",
            body=f"{claim.title}: {claim.currency} {claim.total}",
        )
        _notify_employee(claim, "approved by your manager", note)
    else:
        claim.status = Status.APPROVED
        claim.approved_by, claim.approved_at = user, now
        claim.save()
        log(claim, "approved", user, note)
        _notify_employee(claim, "approved", note)
    return claim


def reject(claim, user, role, reason):
    decision_stage(claim, user, role)
    if not (reason or "").strip():
        raise ValidationError({"reason": ["Give a reason for rejecting this claim."]})
    claim.status = Status.REJECTED
    claim.rejected_by, claim.rejected_at, claim.rejection_reason = user, timezone.now(), reason.strip()
    claim.save()
    log(claim, "rejected", user, reason.strip())
    _notify_employee(claim, "rejected", reason)
    return claim


def reimburse(claim, user, payment_reference, reimbursed_on):
    if claim.status != Status.APPROVED:
        raise ValidationError({"detail": ["Only approved claims can be marked as reimbursed."]})
    if claim.employee.user_id and claim.employee.user_id == user.pk:
        raise PermissionDenied("You cannot reimburse your own claim.")
    claim.status = Status.REIMBURSED
    claim.reimbursed_by, claim.reimbursed_at = user, timezone.now()
    claim.reimbursed_on = reimbursed_on or timezone.localdate()
    claim.payment_reference = payment_reference.strip()
    claim.save()
    log(claim, "reimbursed", user, f"Ref {claim.payment_reference} on {claim.reimbursed_on}")
    _notify_employee(claim, "reimbursed", f"Payment reference {claim.payment_reference}")
    return claim


def _notify_employee(claim, verb, note=""):
    if claim.employee.user_id:
        notify(
            claim.employee.user,
            kind=Notification.Kind.EXPENSE,
            link=LINK,
            title=f"Your expense claim was {verb}",
            body=f"{claim.title}: {claim.currency} {claim.total}. {note or ''}".strip(),
        )
