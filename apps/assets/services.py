"""Asset business rules shared by the API and other apps (lifecycle exit checks)."""

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.accounts.models import Membership
from apps.core.permissions import Role
from apps.core.tenancy import require_current_tenant
from apps.employees.models import Employee
from apps.notifications.models import Notification
from apps.notifications.services import notify, notify_many

from .models import Asset, AssetAssignment, Condition


def unreturned_assets(employee):
    """Open assignments (asset still with the employee). Used by lifecycle's complete-exit check."""
    return AssetAssignment.objects.filter(employee=employee, returned_at__isnull=True).select_related(
        "asset__category"
    )


def team_ids(me) -> set:
    """Ids of everyone below `me` in the reporting chain (max depth 10)."""
    return me.team_ids()


def staff_users(exclude_user_id=None):
    tenant = require_current_tenant()
    qs = Membership.objects.filter(
        tenant=tenant, is_active=True, role__in=Role.STAFF, user__is_active=True
    ).select_related("user")
    if exclude_user_id:
        qs = qs.exclude(user_id=exclude_user_id)
    return [m.user for m in qs]


@transaction.atomic
def assign(asset, employee, *, actor, assigned_at=None, expected_return=None, condition_out="", notes=""):
    asset = Asset.objects.select_for_update().get(pk=asset.pk)
    if asset.status != Asset.Status.IN_STOCK:
        raise ValidationError({"asset": [f"Asset is {asset.get_status_display().lower()}, not in stock."]})
    if AssetAssignment.objects.filter(asset=asset, returned_at__isnull=True).exists():
        raise ValidationError({"asset": ["Asset is already assigned."]})
    if employee.status == Employee.Status.EXITED:
        raise ValidationError({"employee": ["Cannot assign assets to an exited employee."]})
    assigned_at = assigned_at or timezone.localdate()
    if expected_return and expected_return < assigned_at:
        raise ValidationError({"expected_return": ["Must be on or after the assignment date."]})
    assignment = AssetAssignment.objects.create(
        asset=asset,
        employee=employee,
        assigned_at=assigned_at,
        expected_return=expected_return,
        condition_out=condition_out or Condition.GOOD,
        notes=notes,
        assigned_by=actor,
        created_by=actor,
    )
    asset.status = Asset.Status.ASSIGNED
    asset.save(update_fields=["status", "updated_at"])
    if employee.user_id:
        notify(
            employee.user,
            kind=Notification.Kind.ASSET,
            link="/assets",
            title=f"Asset assigned: {asset.name}",
            body=f"{asset.asset_tag} has been assigned to you from {assigned_at}.",
        )
    return assignment


@transaction.atomic
def return_asset(assignment, *, actor, returned_at=None, condition_in="", notes="", new_status=None):
    assignment = AssetAssignment.objects.select_for_update().select_related("asset").get(pk=assignment.pk)
    if assignment.returned_at is not None:
        raise ValidationError({"detail": ["This asset has already been returned."]})
    returned_at = returned_at or timezone.localdate()
    if returned_at < assignment.assigned_at:
        raise ValidationError({"returned_at": ["Cannot be before the assignment date."]})
    new_status = new_status or Asset.Status.IN_STOCK
    if new_status == Asset.Status.ASSIGNED:
        raise ValidationError({"status": ["Choose a status other than assigned."]})
    assignment.returned_at = returned_at
    assignment.condition_in = condition_in or Condition.GOOD
    assignment.return_notes = notes
    assignment.returned_by = actor
    assignment.save()
    asset = assignment.asset
    asset.status = new_status
    asset.save(update_fields=["status", "updated_at"])
    return assignment


def notify_staff(**kwargs):
    return notify_many(staff_users(kwargs.pop("exclude_user_id", None)), kind=Notification.Kind.ASSET, **kwargs)
