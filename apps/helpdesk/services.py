"""Helpdesk tickets and HR letters: numbering, seeding, notifications and letter rendering."""

import os
import re
from datetime import date

from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.accounts.models import Membership
from apps.core.permissions import Role
from apps.notifications.models import Notification
from apps.notifications.services import notify, notify_many

from .models import LetterKind, LetterTemplate, Ticket, TicketCategory

LINK = "/helpdesk"
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
ALLOWED_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png"}

DEFAULT_CATEGORIES = [
    ("Payroll", "Salary, payslips, deductions and tax questions"),
    ("Leave & attendance", "Leave balances, attendance corrections and holidays"),
    ("IT access", "Accounts, email, laptops and system access"),
    ("Documents", "Letters, certificates and records"),
    ("Other", "Anything else for HR"),
]

_SIGNATURE = "\n\nFor {{company.name}}\n\n\nAuthorised Signatory\nHuman Resources"

DEFAULT_TEMPLATES = [
    (
        "Experience letter",
        LetterKind.EXPERIENCE,
        "Date: {{today}}\n\nTO WHOMSOEVER IT MAY CONCERN\n\n"
        "This is to certify that {{employee.full_name}} (Employee code {{employee.employee_code}}) "
        "worked with {{company.name}} from {{employee.date_joined}} to {{employee.date_exited}}. "
        "At the time of leaving, {{employee.first_name}} held the position of {{employee.designation}} "
        "in the {{employee.department}} department.\n\n"
        "During this period we found {{employee.first_name}} sincere, hardworking and professional. "
        "We wish {{employee.first_name}} every success in the future." + _SIGNATURE,
    ),
    (
        "Salary certificate",
        LetterKind.SALARY_CERTIFICATE,
        "Date: {{today}}\n\nTO WHOMSOEVER IT MAY CONCERN\n\n"
        "This is to certify that {{employee.full_name}} (Employee code {{employee.employee_code}}) "
        "has been employed with {{company.name}} since {{employee.date_joined}} and currently holds "
        "the position of {{employee.designation}}.\n\n"
        "{{employee.first_name}}'s current annual cost to company is {{ctc}}.\n\n"
        "This certificate is issued on the employee's request." + _SIGNATURE,
    ),
    (
        "Address proof letter",
        LetterKind.ADDRESS_PROOF,
        "Date: {{today}}\n\nTO WHOMSOEVER IT MAY CONCERN\n\n"
        "This is to certify that {{employee.full_name}} (Employee code {{employee.employee_code}}) "
        "is an employee of {{company.name}}, working as {{employee.designation}} at our "
        "{{employee.location}} office since {{employee.date_joined}}.\n\n"
        "As per our records, the employee's residential address is: {{employee.address}}.\n\n"
        "This letter is issued on the employee's request for address verification." + _SIGNATURE,
    ),
    (
        "Employment verification",
        LetterKind.EMPLOYMENT_VERIFICATION,
        "Date: {{today}}\n\nTO WHOMSOEVER IT MAY CONCERN\n\n"
        "We confirm that {{employee.full_name}} (Employee code {{employee.employee_code}}) is "
        "employed with {{company.name}} as {{employee.designation}} in the {{employee.department}} "
        "department since {{employee.date_joined}}.\n\n"
        "This letter is issued on the employee's request and does not constitute a guarantee of any "
        "kind." + _SIGNATURE,
    ),
    (
        "Relieving letter",
        LetterKind.RELIEVING,
        "Date: {{today}}\n\nDear {{employee.full_name}},\n\n"
        "This is to confirm that your resignation has been accepted and you are relieved from the "
        "services of {{company.name}} with effect from the close of business on "
        "{{employee.date_exited}}.\n\n"
        "We confirm that you have handed over your responsibilities and have no dues pending with "
        "the company. We thank you for your contributions and wish you all the best." + _SIGNATURE,
    ),
]

PLACEHOLDERS = [
    "employee.full_name",
    "employee.first_name",
    "employee.employee_code",
    "employee.designation",
    "employee.department",
    "employee.location",
    "employee.date_joined",
    "employee.date_exited",
    "employee.address",
    "company.name",
    "company.address",
    "today",
    "ctc",
]

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_.]*)\s*\}\}")


def _upload_error(field, message):
    """Keyed by `field` when called directly; a plain message from a serializer's
    validate_<field> (field=None), which DRF already files under the field name."""
    raise ValidationError({field: [message]} if field else [message])


def validate_upload(f, field="attachment"):
    if not f:
        return f
    ext = os.path.splitext(f.name or "")[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        _upload_error(field, "Only PDF, JPG and PNG files are allowed.")
    if f.size > MAX_UPLOAD_BYTES:
        _upload_error(field, "The file must be 5 MB or smaller.")
    return f


# ------------------------------------------------------------------ seeding
def ensure_default_categories(tenant):
    if TicketCategory.unscoped.filter(tenant=tenant).exists():
        return
    for name, desc in DEFAULT_CATEGORIES:
        TicketCategory.unscoped.get_or_create(tenant=tenant, name=name, defaults={"description": desc})


def ensure_default_templates(tenant):
    if LetterTemplate.unscoped.filter(tenant=tenant).exists():
        return
    for name, kind, body in DEFAULT_TEMPLATES:
        LetterTemplate.unscoped.get_or_create(tenant=tenant, name=name, defaults={"kind": kind, "body": body})


# ------------------------------------------------------------------ people
def staff_users(tenant, exclude_user_id=None):
    qs = Membership.objects.filter(
        tenant=tenant, is_active=True, role__in=Role.STAFF, user__is_active=True
    ).select_related("user")
    if exclude_user_id:
        qs = qs.exclude(user_id=exclude_user_id)
    return [m.user for m in qs.order_by("user__first_name", "user__email")]


def is_staff_user(tenant, user) -> bool:
    return (
        user is not None
        and Membership.objects.filter(tenant=tenant, user=user, is_active=True, role__in=Role.STAFF).exists()
    )


# ------------------------------------------------------------------ tickets
def allocate_number(tenant) -> int:
    """Next ticket number for the tenant. Call inside transaction.atomic().

    The tenant row is locked so concurrent requests are serialised; the unique
    (tenant, number) constraint is the backstop.
    """
    from apps.tenants.models import Tenant

    Tenant.objects.select_for_update().filter(pk=tenant.pk).first()
    last = Ticket.unscoped.filter(tenant=tenant).aggregate(m=Max("number"))["m"] or 0
    return last + 1


def create_ticket(tenant, employee, actor, **fields):
    with transaction.atomic():
        number = allocate_number(tenant)
        category = fields.get("category")
        assignee = category.default_assignee if category and category.default_assignee_id else None
        if assignee is not None and not is_staff_user(tenant, assignee):
            assignee = None
        ticket = Ticket.objects.create(
            tenant=tenant,
            created_by=actor,
            number=number,
            employee=employee,
            assignee=assignee,
            last_activity_at=timezone.now(),
            **fields,
        )
    title = f"New ticket {ticket.code}: {ticket.subject[:80]}"
    body = f"{employee.full_name} raised a {ticket.get_priority_display().lower()} priority ticket."
    if assignee is not None:
        notify(assignee, kind=Notification.Kind.HELPDESK, link=LINK, title=title, body=body)
    else:
        notify_many(
            staff_users(tenant, exclude_user_id=employee.user_id),
            kind=Notification.Kind.HELPDESK,
            link=LINK,
            title=title,
            body=body,
        )
    return ticket


def notify_ticket_owner(ticket, title, body=""):
    if ticket.employee.user_id:
        notify(ticket.employee.user, kind=Notification.Kind.HELPDESK, link=LINK, title=title, body=body)


def set_status(ticket, status):
    now = timezone.now()
    ticket.status = status
    if status == Ticket.Status.RESOLVED:
        ticket.resolved_at = ticket.resolved_at or now
    elif status == Ticket.Status.CLOSED:
        ticket.closed_at = now
        ticket.resolved_at = ticket.resolved_at or now
    else:
        ticket.resolved_at = None
        ticket.closed_at = None


# ------------------------------------------------------------------ letters
def _fmt_date(d):
    """Format a date for a letter. Accepts an ISO string too: a freshly built Employee holds
    whatever was assigned (e.g. "2024-01-15") until it is reloaded from the database."""
    if not d:
        return ""
    if isinstance(d, str):
        try:
            d = date.fromisoformat(d[:10])
        except ValueError:
            return d
    return d.strftime("%d %B %Y")


def _employee_address(employee):
    addr = employee.addresses.order_by("kind").first()
    if not addr:
        return ""
    parts = [addr.line1, addr.line2, addr.city, addr.state, addr.postal_code]
    return ", ".join(p for p in parts if p)


def _ctc(employee, tenant):
    try:
        from apps.payroll.services import current_ctc
    except Exception:  # payroll module not available
        return ""
    try:
        value = current_ctc(employee)
    except Exception:
        return ""
    if value is None:
        return ""
    return f"{tenant.currency} {value:,.2f}"


def placeholder_values(employee, tenant) -> dict:
    today = timezone.localdate()
    return {
        "employee.full_name": employee.full_name,
        "employee.first_name": employee.first_name,
        "employee.employee_code": employee.employee_code,
        "employee.designation": employee.designation.title if employee.designation_id else "",
        "employee.department": employee.department.name if employee.department_id else "",
        "employee.location": employee.location.name if employee.location_id else "",
        "employee.date_joined": _fmt_date(employee.date_joined),
        "employee.date_exited": _fmt_date(employee.date_exited),
        "employee.address": _employee_address(employee),
        "company.name": tenant.name,
        "company.address": tenant.address or "",
        "today": _fmt_date(today),
        "ctc": _ctc(employee, tenant),
    }


def render_letter(body: str, employee, tenant) -> str:
    """Plain string substitution of known {{placeholders}}; unknown ones stay as typed."""
    values = None

    def sub(match):
        nonlocal values
        key = match.group(1)
        if key not in PLACEHOLDERS:
            return match.group(0)
        if values is None:
            values = placeholder_values(employee, tenant)
        return str(values.get(key, ""))

    return _PLACEHOLDER_RE.sub(sub, body or "")
