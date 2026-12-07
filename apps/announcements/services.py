"""Audience targeting, notification fan-out and celebrations for announcements and policies.

Notification timing: an announcement whose publish_at is already due when it is
created notifies its audience immediately. A scheduled one (publish_at in the
future) is notified lazily the first time anyone lists announcements or asks for
the unread count after its publish time (`dispatch_due`). `notified_at` is claimed
with a conditional UPDATE so concurrent requests never notify twice.
"""

import calendar
from datetime import date, datetime
from zoneinfo import ZoneInfo

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from apps.accounts.models import User
from apps.employees.models import Employee
from apps.notifications.models import Notification
from apps.notifications.services import notify

from .models import Announcement, Policy, PolicyAcknowledgement

DeptLink = Announcement.departments.through
LocLink = Announcement.locations.through


def local_today(tenant) -> date:
    try:
        tz = ZoneInfo(tenant.timezone or "UTC")
    except Exception:  # unknown zone name: fall back to UTC
        tz = ZoneInfo("UTC")
    return datetime.now(tz).date()


def working_employees():
    return Employee.objects.exclude(status=Employee.Status.EXITED)


# --------------------------------------------------------------------------- audience
def audience_employees(announcement):
    qs = working_employees()
    if announcement.audience_all:
        return qs
    dept_ids = list(announcement.departments.values_list("id", flat=True))
    loc_ids = list(announcement.locations.values_list("id", flat=True))
    if not dept_ids and not loc_ids:
        return qs.none()
    if dept_ids:
        qs = qs.filter(department_id__in=dept_ids)
    if loc_ids:
        qs = qs.filter(location_id__in=loc_ids)
    return qs


def visible_filter(employee):
    """Q-compatible expression: announcements targeted at `employee` (None = only 'everyone' posts)."""
    everyone = Q(audience_all=True)
    if employee is None:
        return everyone
    has_d = Exists(DeptLink.objects.filter(announcement_id=OuterRef("pk")))
    has_l = Exists(LocLink.objects.filter(announcement_id=OuterRef("pk")))
    match_d = Exists(
        DeptLink.objects.filter(announcement_id=OuterRef("pk"), department_id=employee.department_id)
    )
    match_l = Exists(LocLink.objects.filter(announcement_id=OuterRef("pk"), location_id=employee.location_id))
    targeted = (
        Q(audience_all=False) & (Q(has_d) | Q(has_l)) & (~Q(has_d) | Q(match_d)) & (~Q(has_l) | Q(match_l))
    )
    return everyone | targeted


def live_filter(now=None):
    now = now or timezone.now()
    return Q(publish_at__lte=now) & (Q(expires_at__isnull=True) | Q(expires_at__gt=now))


def feed_for(employee):
    return Announcement.objects.filter(live_filter()).filter(visible_filter(employee))


def users_for_employees(employees, tenant):
    user_ids = employees.exclude(user__isnull=True).values_list("user_id", flat=True)
    return User.objects.filter(
        pk__in=user_ids, is_active=True, memberships__tenant=tenant, memberships__is_active=True
    ).distinct()


def audience_users(announcement, tenant):
    return users_for_employees(audience_employees(announcement), tenant)


# --------------------------------------------------------------------------- notifications
def dispatch(announcement, tenant) -> int:
    """Notify the audience once. Returns the number of users notified (0 if already done)."""
    claimed = Announcement.objects.filter(pk=announcement.pk, notified_at__isnull=True).update(
        notified_at=timezone.now()
    )
    if not claimed:
        return 0
    body = announcement.body.strip().replace("\n", " ")
    body = body[:200] + ("…" if len(body) > 200 else "")
    count = 0
    for user in audience_users(announcement, tenant).exclude(pk=announcement.author_id):
        notify(
            user,
            kind=Notification.Kind.ANNOUNCEMENT,
            title=("Important: " if announcement.important else "") + announcement.title,
            body=body,
            link="/announcements",
            email=announcement.important,
            tenant=tenant,
        )
        count += 1
    return count


def dispatch_due(tenant) -> int:
    due = Announcement.objects.filter(live_filter(), notified_at__isnull=True)
    return sum(dispatch(a, tenant) for a in due)


# --------------------------------------------------------------------------- policies
def acknowledgement_rows(policy):
    """[(employee, ack or None)] for every working employee, for the policy's current version."""
    acks = {
        a.employee_id: a for a in PolicyAcknowledgement.objects.filter(policy=policy, version=policy.version)
    }
    emps = working_employees().select_related("department", "designation")
    return [(e, acks.get(e.pk)) for e in emps]


def pending_policies_for(employee):
    if employee is None:
        return Policy.objects.none()
    acked = PolicyAcknowledgement.objects.filter(
        policy_id=OuterRef("pk"), employee=employee, version=OuterRef("version")
    )
    return Policy.objects.filter(is_published=True, requires_acknowledgement=True).exclude(Exists(acked))


def notify_policy(policy, tenant, users, *, title, email=False):
    for user in users:
        notify(
            user,
            kind=Notification.Kind.ANNOUNCEMENT,
            title=title,
            body=policy.summary[:200],
            link="/policies",
            email=email,
            tenant=tenant,
        )


# --------------------------------------------------------------------------- celebrations
def _occurrence(month: int, day: int, year: int) -> date:
    if month == 2 and day == 29 and not calendar.isleap(year):
        return date(year, 2, 28)
    return date(year, month, day)


def _next_occurrence(d: date, today: date) -> date:
    nxt = _occurrence(d.month, d.day, today.year)
    if nxt < today:
        nxt = _occurrence(d.month, d.day, today.year + 1)
    return nxt


def celebrations(tenant, days: int = 30):
    """Upcoming birthdays (day + month only) and work anniversaries within `days`."""
    today = local_today(tenant)
    out = []
    emps = working_employees().select_related("department", "designation")
    for e in emps:
        if e.date_of_birth:
            nxt = _next_occurrence(e.date_of_birth, today)
            delta = (nxt - today).days
            if delta <= days:
                out.append(
                    {
                        "type": "birthday",
                        "employee": e,
                        "month": nxt.month,
                        "day": nxt.day,
                        "days_until": delta,
                        "years": None,
                    }
                )
        if e.date_joined:
            nxt = _next_occurrence(e.date_joined, today)
            years = nxt.year - e.date_joined.year
            delta = (nxt - today).days
            if years >= 1 and delta <= days:
                out.append(
                    {
                        "type": "anniversary",
                        "employee": e,
                        "month": nxt.month,
                        "day": nxt.day,
                        "days_until": delta,
                        "years": years,
                    }
                )
    out.sort(key=lambda r: (r["days_until"], r["type"], r["employee"].full_name))
    return out
