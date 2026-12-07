"""Employee business rules shared by the API, CSV import and invitations."""

from apps.accounts.models import Membership
from apps.core.permissions import Role


def ensure_manager_role(manager, tenant, *, request=None) -> bool:
    """Give a reporting manager the Manager login role so they can approve their team.

    Leave, attendance, expense and exit approvals all require the `manager` role. Without this,
    someone picked as a reporting manager while their login is still "Employee" would be emailed
    about a request and then refused when they try to approve it.

    Only `employee` is raised to `manager`: admin and HR already approve everything, and nobody
    is ever demoted here. Returns True when a role was changed.
    """
    if manager is None or not manager.user_id:
        return False
    membership = Membership.objects.filter(
        tenant=tenant, user_id=manager.user_id, is_active=True, role=Role.EMPLOYEE
    ).first()
    if membership is None:
        return False
    membership.role = Role.MANAGER
    membership.save(update_fields=["role"])

    from apps.audit.mixins import record
    from apps.notifications.models import Notification
    from apps.notifications.services import notify

    if request is not None:
        record(
            request,
            "update",
            membership,
            changes={"role": {"from": Role.EMPLOYEE, "to": Role.MANAGER}},
            object_repr=f"{manager.full_name}: role set to Manager (assigned as reporting manager)",
        )
    notify(
        membership.user,
        tenant=tenant,
        kind=Notification.Kind.EMPLOYEE,
        link="/approvals",
        title="You are now a reporting manager",
        body=(
            "People now report to you. Their leave, attendance and expense requests "
            "come to you for approval."
        ),
    )
    return True
