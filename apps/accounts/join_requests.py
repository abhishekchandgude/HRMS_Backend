"""Join requests: a person signs up for an existing organisation and waits for its admins.

Flow
* signup with `tenant_id` -> `create()` makes the account (no membership yet) and a
  PENDING request, then tells every active admin / HR member by email and in-app.
* admin or HR -> `approve()` grants a membership with the chosen role and links or
  creates the employee record; `reject()` records why. The person is emailed either way.
* until approved, signing in explains that the request is still waiting.
"""

import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.notifications.emailing import send_email

from .models import JoinRequest, Membership, User

log = logging.getLogger(__name__)

REVIEW_LINK = "/settings/join-requests"


def approvers(tenant):
    """Active admin and HR members: the people who may decide a join request."""
    return [
        m.user
        for m in Membership.objects.filter(
            tenant=tenant, is_active=True, role__in=(Role.ADMIN, Role.HR), user__is_active=True
        ).select_related("user")
    ]


@transaction.atomic
def create(*, tenant, first_name, last_name, email, password) -> JoinRequest:
    user = User.objects.create_user(email=email, password=password, first_name=first_name, last_name=last_name)
    jr = JoinRequest.objects.create(tenant=tenant, user=user)
    transaction.on_commit(lambda: _notify_approvers(jr))
    return jr


def _notify_approvers(jr):
    """Tell the company that someone is waiting to be let in.

    The email is essential: without it nobody knows to approve the account, so it goes out
    whatever the admins' notification settings say (mute/email off only affect the optional
    copies), to every active admin and HR member plus the company's contact address. With no
    admin at all, platform super-admins are told instead so the request is never stranded.
    """
    from apps.notifications.models import Notification
    from apps.notifications.services import notify_many

    tenant, person = jr.tenant, jr.user
    users = approvers(tenant)
    title = f"{person.full_name} wants to join {tenant.name}"
    with tenant_context(tenant):
        notify_many(
            users,
            title=title,
            body=f"{person.full_name} <{person.email}> signed up and asked to join. Approve or reject it.",
            kind=Notification.Kind.EMPLOYEE,
            link=REVIEW_LINK,
            tenant=tenant,
            email=False,  # the email below is sent regardless of preferences
        )

    recipients = {u.email.lower(): u.email for u in users if u.email}
    if tenant.contact_email:
        recipients.setdefault(tenant.contact_email.lower(), tenant.contact_email)
    if not recipients:
        supers = User.objects.filter(is_superuser=True, is_active=True).exclude(email="")
        recipients = {u.email.lower(): u.email for u in supers}
        log.warning("Join request %s for %s: no company admin, telling platform admins", jr.pk, tenant.slug)
    if not recipients:
        log.error("Join request %s for %s has nobody to approve it", jr.pk, tenant.slug)
        return
    for to in recipients.values():
        try:
            send_email(
                to,
                f"[{tenant.name}] {title}",
                heading="New account waiting for approval",
                greeting="Hello,",
                paragraphs=[
                    f"{person.full_name} signed up and asked to join {tenant.name}. "
                    "Their account stays inactive until an admin or HR approves it.",
                ],
                details=[
                    ("Name", person.full_name),
                    ("Email", person.email),
                    ("Requested", timezone.localtime(jr.created_at).strftime("%d %b %Y, %H:%M")),
                ],
                button=("Review request", f"{settings.FRONTEND_URL}{REVIEW_LINK}"),
                footer="You receive this because you manage this organisation in HRMS Portal.",
                org=tenant.name,
                fail_silently=False,
            )
        except Exception:
            log.exception("Join request %s: could not email %s", jr.pk, to)


def _locked_pending(jr) -> JoinRequest:
    jr = JoinRequest.objects.select_for_update(of=("self",)).select_related("tenant", "user").get(pk=jr.pk)
    if jr.status != JoinRequest.Status.PENDING:
        raise ValidationError({"detail": [f"This request was already {jr.get_status_display().lower()}."]})
    return jr


@transaction.atomic
def approve(jr, *, actor, role=Role.EMPLOYEE, note="") -> JoinRequest:
    from apps.employees.models import Employee

    jr = _locked_pending(jr)
    tenant, user = jr.tenant, jr.user
    if not user.is_active:
        raise ValidationError({"detail": ["This account has been disabled."]})
    with tenant_context(tenant):
        # an HR-created record for this email (no login yet) is linked instead of duplicated
        employee = Employee.objects.filter(work_email__iexact=user.email, user__isnull=True).first()
        if employee is None and not Employee.objects.filter(user=user).exists():
            active = Employee.objects.exclude(status=Employee.Status.EXITED).count()
            if active >= tenant.max_employees:
                raise ValidationError(
                    {"detail": [f"Your plan allows {tenant.max_employees} employees. Upgrade to add more."]}
                )
            Employee.objects.create(
                tenant=tenant,
                user=user,
                first_name=user.first_name or user.email.split("@")[0],
                last_name=user.last_name,
                work_email=user.email,
                employee_code=tenant.next_employee_code(),
                created_by=actor,
            )
        elif employee is not None:
            Employee.objects.filter(pk=employee.pk).update(user=user)

    membership, _ = Membership.objects.update_or_create(
        user=user, tenant=tenant, defaults={"role": role, "is_active": True}
    )
    if not user.memberships.filter(is_default=True).exists():
        Membership.objects.filter(pk=membership.pk).update(is_default=True)

    jr.status, jr.role, jr.note = JoinRequest.Status.APPROVED, role, note or ""
    jr.decided_by, jr.decided_at = actor, timezone.now()
    jr.save(update_fields=["status", "role", "note", "decided_by", "decided_at", "updated_at"])
    transaction.on_commit(lambda: _email_requester(jr))
    return jr


@transaction.atomic
def reject(jr, *, actor, note="") -> JoinRequest:
    jr = _locked_pending(jr)
    jr.status, jr.note = JoinRequest.Status.REJECTED, note or ""
    jr.decided_by, jr.decided_at = actor, timezone.now()
    jr.save(update_fields=["status", "note", "decided_by", "decided_at", "updated_at"])
    transaction.on_commit(lambda: _email_requester(jr))
    return jr


def _email_requester(jr):
    name = jr.tenant.name
    approved = jr.status == JoinRequest.Status.APPROVED
    if approved:
        subject = f"You can now sign in to {name} on HRMS Portal"
        heading = f"Welcome to {name}!"
        paragraphs = [
            f"Your request to join {name} on HRMS Portal has been approved. You can now sign in "
            "to view your profile, apply for leave, mark attendance and more."
        ]
        details = [("Organisation", name), ("Role", jr.get_role_display()), ("Sign-in email", jr.user.email)]
        button = ("Sign in to HRMS", f"{settings.FRONTEND_URL}/login")
    else:
        subject = f"Update on your request to join {name}"
        heading = "Update on your request"
        paragraphs = [
            f"Thank you for your interest. Your request to join {name} on HRMS Portal was not approved.",
            f"If you think this is a mistake, please contact the HR team at {name}.",
        ]
        details, button = [], None
    send_email(
        jr.user.email,
        subject,
        heading=heading,
        greeting=f"Hello {jr.user.first_name or 'there'},",
        paragraphs=paragraphs,
        details=details,
        note=jr.note,
        note_label=f"Note from {name}",
        button=button,
        org=name,
    )


def login_block_reason(user) -> str | None:
    """Why someone with no organisation cannot sign in yet, from their latest join request."""
    jr = user.join_requests.select_related("tenant").order_by("-created_at").first()
    if jr is None:
        return None
    if jr.status == JoinRequest.Status.PENDING:
        return (
            f"Your request to join {jr.tenant.name} is waiting for approval by its administrator. "
            "You will get an email as soon as it is approved."
        )
    if jr.status == JoinRequest.Status.REJECTED:
        return f"Your request to join {jr.tenant.name} was not approved. Contact the organisation's administrator."
    return None
