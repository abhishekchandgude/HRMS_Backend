"""SMS and WhatsApp delivery.

Providers are chosen with SMS_PROVIDER / WHATSAPP_PROVIDER (settings.NOTIFICATION_CHANNELS):

* ``console`` (default): the message is only written to the server log. Nothing leaves the machine.
* ``twilio``: sent through the Twilio REST API with urllib (no extra dependency).

Sending never raises into business code: failures are logged and reported as False.
Under Django's test environment (``django.core.mail.outbox`` exists) the console
provider is always used, whatever the environment says.
"""

from __future__ import annotations

import base64
import collections
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings

log = logging.getLogger(__name__)

SMS = "sms"
WHATSAPP = "whatsapp"
CHANNELS = (SMS, WHATSAPP)
MAX_BODY = 640

# messages "sent" by the console provider in this process (handy in tests and the shell)
console_outbox: collections.deque = collections.deque(maxlen=200)


def config() -> dict:
    return getattr(settings, "NOTIFICATION_CHANNELS", {}) or {}


def _testing() -> bool:
    from django.core import mail

    return hasattr(mail, "outbox")


def provider_name(channel: str) -> str:
    if _testing():
        return "console"
    key = "SMS_PROVIDER" if channel == SMS else "WHATSAPP_PROVIDER"
    name = str(config().get(key) or "console").lower()
    return name if name in ("console", "twilio") else "console"


def normalize_phone(raw: str) -> str | None:
    """E.164-ish number (+ and digits), or None when it cannot be used."""
    if not raw:
        return None
    raw = raw.strip()
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+"):
        number = "+" + digits
    elif raw.startswith("00"):
        number = "+" + digits[2:]
    else:
        cc = re.sub(r"\D", "", str(config().get("DEFAULT_COUNTRY_CODE") or ""))
        if cc:
            number = "+" + cc + digits.lstrip("0")
        elif len(digits) > 10:  # looks like it already starts with a country code
            number = "+" + digits
        else:
            return None
    return number if 8 <= len(number) <= 16 else None


class ConsoleProvider:
    name = "console"

    def __init__(self, channel: str):
        self.channel = channel

    def send(self, to: str, body: str) -> bool:
        console_outbox.append({"channel": self.channel, "to": to, "body": body})
        log.info("[%s:console] to=%s %s", self.channel, to, body)
        return True


class TwilioProvider:
    name = "twilio"
    API = "https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"

    def __init__(self, channel: str):
        cfg = config()
        self.channel = channel
        self.sid = cfg.get("TWILIO_ACCOUNT_SID") or ""
        self.token = cfg.get("TWILIO_AUTH_TOKEN") or ""
        self.sender = cfg.get("TWILIO_SMS_FROM" if channel == SMS else "TWILIO_WHATSAPP_FROM") or ""
        self.timeout = cfg.get("TIMEOUT_SECONDS", 10)

    @property
    def configured(self) -> bool:
        return bool(self.sid and self.token and self.sender)

    def _address(self, number: str) -> str:
        if self.channel == WHATSAPP and not number.startswith("whatsapp:"):
            return f"whatsapp:{number}"
        return number

    def send(self, to: str, body: str) -> bool:
        if not self.configured:
            log.warning("[%s:twilio] not configured (account SID, auth token and sender are required)", self.channel)
            return False
        data = urllib.parse.urlencode(
            {"From": self._address(self.sender), "To": self._address(to), "Body": body}
        ).encode()
        auth = base64.b64encode(f"{self.sid}:{self.token}".encode()).decode()
        request = urllib.request.Request(
            self.API.format(sid=urllib.parse.quote(self.sid)),
            data=data,
            method="POST",
            headers={"Authorization": f"Basic {auth}", "Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:  # noqa: S310 (fixed https URL)
                ok = 200 <= resp.status < 300
                if not ok:
                    log.warning("[%s:twilio] HTTP %s", self.channel, resp.status)
                return ok
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = json.loads(exc.read().decode() or "{}").get("message", "")
            except Exception:
                pass
            log.warning("[%s:twilio] HTTP %s %s", self.channel, exc.code, detail)
        except Exception as exc:
            log.warning("[%s:twilio] send failed: %s", self.channel, exc)
        return False


def get_provider(channel: str):
    return TwilioProvider(channel) if provider_name(channel) == "twilio" else ConsoleProvider(channel)


def send(channel: str, to: str, body: str) -> bool:
    """Send one text message. Never raises."""
    try:
        number = normalize_phone(to)
        if channel not in CHANNELS or not number:
            log.info("[%s] skipped: no usable phone number", channel)
            return False
        return get_provider(channel).send(number, (body or "")[:MAX_BODY])
    except Exception:
        log.exception("[%s] unexpected error while sending", channel)
        return False


def send_sms(to: str, body: str) -> bool:
    return send(SMS, to, body)


def send_whatsapp(to: str, body: str) -> bool:
    return send(WHATSAPP, to, body)


def important_kinds() -> set[str]:
    return {str(k).strip() for k in (config().get("IMPORTANT_KINDS") or []) if str(k).strip()}


def describe() -> dict:
    """Which providers are active (for the admin UI). Never includes secrets."""
    out = {}
    for channel in CHANNELS:
        name = provider_name(channel)
        info = {"provider": name, "configured": True, "sender": ""}
        if name == "twilio":
            p = TwilioProvider(channel)
            info["configured"] = p.configured
            info["sender"] = p.sender
        out[channel] = info
    out["important_kinds"] = sorted(important_kinds())
    return out
