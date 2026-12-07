import logging

from django.conf import settings

from apps.core.tenancy import get_current_tenant

from . import channels
from .models import Notification, NotificationPreference

log = logging.getLogger(__name__)


def notify(
    user,
    *,
    title,
    body="",
    kind=Notification.Kind.SYSTEM,
    link="",
    email=True,
    tenant=None,
    urgent=False,
):
    """Create an in-app notification and fan it out to the user's other channels.

    * in-app: always.
    * email: when the caller allows it (`email=True`), the user has email turned on
      and has not muted this kind.
    * SMS / WhatsApp: when the user turned the channel on, has a phone number, and the
      kind is in NOTIFICATION_CHANNELS["IMPORTANT_KINDS"] (or the caller passes `urgent=True`).
      Muted kinds are skipped unless urgent.

    Delivery goes through Celery when a broker is configured; otherwise it runs inline.
    It never fails the business action.
    """
    if user is None:
        return None
    tenant = tenant or get_current_tenant()
    n = Notification.objects.create(tenant=tenant, user=user, kind=kind, title=title, body=body, link=link)
    try:
        pref = NotificationPreference.for_user(user, tenant)
    except Exception:  # preferences must never break a notification
        log.exception("could not load notification preferences")
        pref = NotificationPreference()
    kind_value = str(getattr(kind, "value", kind))
    muted = kind_value in (pref.muted_kinds or [])
    if email and user.email and pref.email_enabled and not muted:
        from .tasks import send_notification_email

        try:
            send_notification_email.delay(str(n.pk))
        except Exception:  # broker down: never fail the business action
            log.exception("could not enqueue notification email")
    if user.phone and (urgent or (kind_value in channels.important_kinds() and not muted)):
        from .tasks import send_notification_text

        for channel, enabled in ((channels.SMS, pref.sms_enabled), (channels.WHATSAPP, pref.whatsapp_enabled)):
            if not enabled:
                continue
            try:
                send_notification_text.delay(str(n.pk), channel)
            except Exception:
                log.exception("could not enqueue %s notification", channel)
    return n


def approvers_for(employee, tenant=None):
    """Who should be told about a request from `employee`.

    The reporting manager when there is one with an active login; otherwise every
    active HR / admin member of the tenant. The employee is never their own approver.
    """
    from apps.accounts.models import Membership
    from apps.core.permissions import Role

    tenant = tenant or get_current_tenant()
    manager = employee.manager
    if manager is not None and manager.user_id and manager.pk != employee.pk:
        if Membership.objects.filter(tenant=tenant, user_id=manager.user_id, is_active=True).exists():
            return [manager.user]
    staff = (
        Membership.objects.filter(tenant=tenant, is_active=True, role__in=Role.STAFF, user__is_active=True)
        .exclude(user_id=employee.user_id)
        .select_related("user")
    )
    return [m.user for m in staff]


def notify_many(users, **kwargs):
    return [notify(u, **kwargs) for u in {u.pk: u for u in users if u}.values()]


def send_email_for(notification):
    from .emailing import send_email

    user = notification.user
    org = notification.tenant.name
    link = f"{settings.FRONTEND_URL}{notification.link}" if notification.link else settings.FRONTEND_URL
    send_email(
        user.email,
        f"[{org}] {notification.title}",
        heading=notification.title,
        greeting=f"Hello {user.first_name or 'there'},",
        paragraphs=[notification.body],
        button=("View in HRMS", link),
        footer="You are receiving this because of your notification settings in HRMS Portal.",
        org=org,
    )


def text_for(notification) -> str:
    """Short text for SMS / WhatsApp."""
    parts = [f"[{notification.tenant.name}] {notification.title}"]
    if notification.body:
        parts.append(notification.body)
    if notification.link:
        parts.append(f"{settings.FRONTEND_URL}{notification.link}")
    return "\n".join(parts)[: channels.MAX_BODY]


def send_text_for(notification, channel) -> bool:
    return channels.send(channel, notification.user.phone, text_for(notification))
