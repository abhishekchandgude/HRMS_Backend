import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import Membership, User
from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.notifications.emailing import send_email

from .defaults import seed_tenant_defaults
from .models import Tenant

log = logging.getLogger(__name__)


@transaction.atomic
def create_tenant_with_admin(
    *,
    company_name,
    slug,
    timezone,
    country,
    first_name,
    last_name,
    email,
    password,
    status=Tenant.Status.PENDING,
    plan=Tenant.Plan.FREE,
    max_employees=None,
    reviewed_by=None,
    must_change_password=False,
):
    """Onboard a company: tenant + admin user + membership + first employee record.

    Self-service signups start PENDING and cannot sign in until a platform
    super-admin approves them. A super-admin creating a company passes an
    active status and is recorded as the reviewer.
    """
    extra = {"max_employees": max_employees} if max_employees else {}
    tenant = Tenant.objects.create(
        name=company_name,
        slug=slug,
        timezone=timezone,
        country=country,
        contact_email=email,
        status=status,
        plan=plan,
        reviewed_by=reviewed_by,
        reviewed_at=timezone_now() if reviewed_by else None,
        **extra,
    )
    user = User.objects.create_user(
        email=email,
        password=password,
        first_name=first_name,
        last_name=last_name,
        must_change_password=must_change_password,
    )
    membership = Membership.objects.create(user=user, tenant=tenant, role=Role.ADMIN, is_default=True)

    from apps.employees.models import Employee

    with tenant_context(tenant):
        Employee.objects.create(
            tenant=tenant,
            user=user,
            first_name=first_name,
            last_name=last_name,
            work_email=email,
            employee_code=tenant.next_employee_code(),
            created_by=user,
        )
    seed_tenant_defaults(tenant)  # leave types, a default shift, departments, designations
    return tenant, user, membership


def timezone_now():
    return timezone.now()


# ------------------------------------------------------------ platform review
class ReviewError(ValueError):
    """The requested status change is not allowed from the company's current status."""


ALLOWED = {
    "approve": (Tenant.Status.PENDING, Tenant.Status.REJECTED),
    "reject": (Tenant.Status.PENDING,),
    "suspend": (Tenant.Status.ACTIVE, Tenant.Status.TRIAL),
    "activate": (Tenant.Status.SUSPENDED,),
}


@transaction.atomic
def review(tenant: Tenant, action: str, actor, note: str = "", status: str | None = None) -> Tenant:
    """Apply a platform decision to a company: approve, reject, suspend or activate."""
    tenant = Tenant.objects.select_for_update().get(pk=tenant.pk)
    if tenant.status not in ALLOWED[action]:
        raise ReviewError(f"A company that is {tenant.get_status_display().lower()} cannot be {action}d.")
    if action in ("approve", "activate"):
        target = status if status in (Tenant.Status.ACTIVE, Tenant.Status.TRIAL) else Tenant.Status.ACTIVE
    else:
        target = Tenant.Status.REJECTED if action == "reject" else Tenant.Status.SUSPENDED
    tenant.status = target
    tenant.reviewed_by, tenant.reviewed_at = actor, timezone.now()
    tenant.review_note = note or ""
    tenant.save(update_fields=["status", "reviewed_by", "reviewed_at", "review_note", "updated_at"])
    transaction.on_commit(lambda: _email_admins(tenant, action, note))
    return tenant


def admin_emails(tenant) -> list[str]:
    return list(
        Membership.objects.filter(
            tenant=tenant, role=Role.ADMIN, is_active=True, user__is_active=True
        ).values_list("user__email", flat=True)
    )


def _email_admins(tenant, action, note):
    login = f"{settings.FRONTEND_URL}/login"
    sign_in = ("Sign in to HRMS", login)
    subject, heading, paragraphs, button = {
        "approve": (
            f"Your organisation {tenant.name} is approved on HRMS Portal",
            f"Welcome aboard, {tenant.name}!",
            [
                f"Good news! Your organisation {tenant.name} has been reviewed and approved.",
                "You can now sign in and start setting up departments, employees and policies for your team.",
                "Share the company code below with your employees: they enter it on the sign-up page to "
                "request to join, and you approve each request. You can find it any time under "
                "Settings → Company.",
            ],
            sign_in,
        ),
        "activate": (
            f"{tenant.name} is active again on HRMS Portal",
            "Your access has been restored",
            [f"Access to {tenant.name} has been restored. You and your team can sign in as usual."],
            sign_in,
        ),
        "reject": (
            f"Your HRMS Portal registration for {tenant.name}",
            "Update on your registration",
            [
                "Thank you for your interest in HRMS Portal. "
                f"After review, the registration for {tenant.name} "
                "could not be approved at this time.",
                "If you believe this is a mistake, please contact the platform administrator.",
            ],
            None,
        ),
        "suspend": (
            f"{tenant.name} has been suspended on HRMS Portal",
            "Your organisation has been suspended",
            [
                f"Access to {tenant.name} has been suspended. "
                "Members cannot sign in until it is restored.",
                "Please contact the platform administrator for more information.",
            ],
            None,
        ),
    }[action]
    send_email(
        admin_emails(tenant),
        subject,
        heading=heading,
        greeting="Hello,",
        paragraphs=paragraphs,
        details=[("Company code", tenant.slug)] if action == "approve" else (),
        note=note,
        note_label="Note from the platform administrator",
        button=button,
        org=tenant.name,
    )


def notify_platform_admins_of_signup(tenant, user):
    """Email every active super-admin that a company is waiting for approval."""
    recipients = list(User.objects.filter(is_superuser=True, is_active=True).values_list("email", flat=True))
    if not recipients:
        log.warning("Signup for %s is pending but there is no active super-admin to approve it", tenant.slug)
        return
    send_email(
        recipients,
        f"Action required: {tenant.name} is waiting for approval",
        heading="New organisation awaiting approval",
        greeting="Hello,",
        paragraphs=[
            f"A new organisation, {tenant.name}, has registered on HRMS Portal "
            "and is waiting for your review. "
            "Its members cannot sign in until you approve it."
        ],
        details=[
            ("Organisation", tenant.name),
            ("Admin name", user.full_name),
            ("Admin email", user.email),
            ("Registered on", timezone.localtime(tenant.created_at).strftime("%d %b %Y, %I:%M %p")),
        ],
        button=("Review request", f"{settings.FRONTEND_URL}/platform/approvals"),
    )
