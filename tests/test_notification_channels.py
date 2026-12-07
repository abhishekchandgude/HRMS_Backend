"""Notification channels: preferences gating email / SMS / WhatsApp, providers, test email."""

import pytest
from django.core import mail

from apps.core.tenancy import tenant_context
from apps.notifications import channels
from apps.notifications.models import Notification, NotificationPreference
from apps.notifications.services import notify

from .conftest import add_member, login

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clear_console():
    channels.console_outbox.clear()
    yield
    channels.console_outbox.clear()


def test_notify_old_call_style_still_works(tenant_a):
    ta, admin = tenant_a
    with tenant_context(ta):
        n = notify(admin, title="Hello", body="World", kind=Notification.Kind.LEAVE, link="/leave")
        notify(admin, title="Quiet", email=False)
        notify(None, title="nobody")
    assert n.pk and Notification.unscoped.filter(user=admin).count() == 2
    assert len(mail.outbox) == 1 and "Hello" in mail.outbox[0].subject
    assert not channels.console_outbox  # SMS is off by default


def test_preferences_gate_email_and_texts(api, tenant_a, settings):
    settings.NOTIFICATION_CHANNELS = {**settings.NOTIFICATION_CHANNELS, "IMPORTANT_KINDS": ["security"]}
    ta, admin = tenant_a
    user, _ = add_member(ta, "emp@acme.test", "employee")
    user.phone = "+91 98765 43210"
    user.save()
    login(api, user.email)
    r = api.get("/api/v1/notifications/preferences/")
    assert r.status_code == 200 and r.data["email_enabled"] is True and r.data["sms_enabled"] is False
    assert r.data["has_phone"] is True and r.data["providers"] == {"sms": "console", "whatsapp": "console"}
    r = api.patch(
        "/api/v1/notifications/preferences/",
        {"sms_enabled": True, "whatsapp_enabled": True, "muted_kinds": ["leave"]},
        format="json",
    )
    assert r.status_code == 200 and r.data["muted_kinds"] == ["leave"]
    assert api.patch("/api/v1/notifications/preferences/", {"muted_kinds": ["nope"]}, format="json").status_code == 400

    with tenant_context(ta):
        notify(user, title="Leave approved", kind=Notification.Kind.LEAVE)  # muted: no email
        notify(user, title="Payslip", kind=Notification.Kind.PAYROLL)  # email, not important
        notify(user, title="New sign-in", kind=Notification.Kind.SECURITY)  # email + sms + whatsapp
        notify(user, title="Leave urgent", kind=Notification.Kind.LEAVE, urgent=True)  # muted, but urgent texts
    assert [m.subject for m in mail.outbox] == ["[Acme Corp] Payslip", "[Acme Corp] New sign-in"]
    sent = [(m["channel"], m["to"], m["body"].split("\n")[0]) for m in channels.console_outbox]
    assert sent == [
        ("sms", "+919876543210", "[Acme Corp] New sign-in"),
        ("whatsapp", "+919876543210", "[Acme Corp] New sign-in"),
        ("sms", "+919876543210", "[Acme Corp] Leave urgent"),
        ("whatsapp", "+919876543210", "[Acme Corp] Leave urgent"),
    ]
    assert Notification.unscoped.filter(user=user).count() == 4  # in-app always

    # email off entirely
    NotificationPreference.objects.filter(user=user).update(email_enabled=False, sms_enabled=False)
    mail.outbox.clear()
    channels.console_outbox.clear()
    with tenant_context(ta):
        notify(user, title="Security again", kind=Notification.Kind.SECURITY)
    assert not mail.outbox and [m["channel"] for m in channels.console_outbox] == ["whatsapp"]


def test_no_text_without_phone(tenant_a):
    ta, admin = tenant_a
    NotificationPreference.objects.create(user=admin, tenant=ta, sms_enabled=True)
    with tenant_context(ta):
        notify(admin, title="x", kind=Notification.Kind.SECURITY, urgent=True)
    assert not channels.console_outbox


def test_twilio_is_never_used_under_tests(settings):
    settings.NOTIFICATION_CHANNELS = {
        **settings.NOTIFICATION_CHANNELS,
        "SMS_PROVIDER": "twilio",
        "TWILIO_ACCOUNT_SID": "AC123",
        "TWILIO_AUTH_TOKEN": "secret-token",
        "TWILIO_SMS_FROM": "+15550001111",
    }
    assert channels.provider_name("sms") == "console"
    assert channels.send_sms("+15551234567", "hi") is True
    assert channels.console_outbox[-1]["to"] == "+15551234567"
    # an unconfigured / failing twilio provider reports False instead of raising
    provider = channels.TwilioProvider("sms")
    provider.sid = ""
    assert provider.send("+15551234567", "hi") is False
    assert "secret-token" not in str(channels.describe())


def test_phone_normalisation(settings):
    assert channels.normalize_phone("+1 (555) 123-4567") == "+15551234567"
    assert channels.normalize_phone("0044 20 7946 0958") == "+442079460958"
    assert channels.normalize_phone("12345") is None
    settings.NOTIFICATION_CHANNELS = {**settings.NOTIFICATION_CHANNELS, "DEFAULT_COUNTRY_CODE": "+91"}
    assert channels.normalize_phone("09876543210") == "+919876543210"


def test_test_email_endpoint_and_channels(api, tenant_a):
    ta, admin = tenant_a
    user, _ = add_member(ta, "hr@acme.test", "hr")
    login(api, user.email)
    assert api.post("/api/v1/notifications/test-email/").status_code == 403
    assert api.get("/api/v1/notifications/channels/").status_code == 403
    login(api, admin.email)
    r = api.post("/api/v1/notifications/test-email/")
    assert r.status_code == 200 and r.data["sent"] is True and r.data["to"] == admin.email
    assert r.data["kind"] == "memory" and r.data["delivers"] is False
    assert len(mail.outbox) == 1 and mail.outbox[0].to == [admin.email]
    r = api.get("/api/v1/notifications/channels/")
    assert r.status_code == 200 and r.data["sms"]["provider"] == "console" and "email" in r.data
    # the notification list still routes normally next to the new paths
    assert api.get("/api/v1/notifications/").status_code == 200
    assert api.get("/api/v1/notifications/unread-count/").status_code == 200
