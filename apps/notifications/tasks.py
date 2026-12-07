from celery import shared_task


@shared_task(ignore_result=True)
def send_notification_email(notification_id: str):
    from .models import Notification
    from .services import send_email_for

    n = Notification.unscoped.select_related("user", "tenant").filter(pk=notification_id).first()
    if n:
        send_email_for(n)


@shared_task(ignore_result=True)
def send_notification_text(notification_id: str, channel: str):
    """SMS or WhatsApp copy of a notification (never raises)."""
    from .models import Notification
    from .services import send_text_for

    n = Notification.unscoped.select_related("user", "tenant").filter(pk=notification_id).first()
    if n:
        send_text_for(n, channel)
