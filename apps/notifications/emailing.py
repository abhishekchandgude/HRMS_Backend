"""Branded transactional email: one HTML layout plus a plain-text fallback for every email HRMS sends."""

import logging

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils import timezone

log = logging.getLogger(__name__)

BRAND = "HRMS Portal"


def send_email(
    to,
    subject,
    *,
    heading,
    greeting="",
    paragraphs=(),
    details=(),
    button=None,
    note="",
    note_label="Note",
    footer="",
    org="",
    fail_silently=True,
) -> int:
    """Send one email to `to` (an address or a list).

    heading:    large title at the top of the card
    paragraphs: body text, one item per paragraph
    details:    (label, value) rows shown in a table
    button:     (text, url) for the main call-to-action
    note:       a highlighted quote, e.g. a reviewer's comment
    org:        organisation name shown in the header next to the brand
    """
    recipients = [to] if isinstance(to, str) else [r for r in to if r]
    if not recipients:
        return 0
    paragraphs = [p for p in paragraphs if p]
    details = [(k, v) for k, v in details if v not in (None, "")]
    ctx = {
        "brand": BRAND,
        "org": org,
        "subject": subject,
        "heading": heading,
        "greeting": greeting,
        "paragraphs": paragraphs,
        "details": details,
        "button_text": button[0] if button else "",
        "button_url": button[1] if button else "",
        "note": note,
        "note_label": note_label,
        "footer": footer,
        "year": timezone.now().year,
        "support_email": _support_address(),
    }
    html = render_to_string("emails/base.html", ctx)
    text = _plain_text(ctx)
    msg = EmailMultiAlternatives(subject, text, settings.DEFAULT_FROM_EMAIL, recipients)
    msg.attach_alternative(html, "text/html")
    try:
        return msg.send(fail_silently=fail_silently)
    except Exception:
        if not fail_silently:
            raise
        log.exception("email %r to %s failed", subject, recipients)
        return 0


def _support_address() -> str:
    from email.utils import parseaddr

    return parseaddr(settings.DEFAULT_FROM_EMAIL)[1]


def _plain_text(ctx) -> str:
    lines = [ctx["heading"], ""]
    if ctx["greeting"]:
        lines += [ctx["greeting"], ""]
    for p in ctx["paragraphs"]:
        lines += [p, ""]
    if ctx["details"]:
        lines += [f"{k}: {v}" for k, v in ctx["details"]] + [""]
    if ctx["note"]:
        lines += [f"{ctx['note_label']}: {ctx['note']}", ""]
    if ctx["button_url"]:
        lines += [f"{ctx['button_text']}: {ctx['button_url']}", ""]
    if ctx["footer"]:
        lines += [ctx["footer"], ""]
    lines += ["Regards,", f"The {BRAND} team"]
    return "\n".join(lines)
