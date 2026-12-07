"""Find the company a person signing up belongs to, without listing every company.

The signup page used to fetch the full list of approved companies, which let anyone see
who uses the platform. Instead the person gives either their company's code (the tenant
slug, shown to admins in Settings > Company) or the domain of their work email, and only
the companies that match are returned.
"""

import re

from django.db.models import Q

from .models import Tenant

# Shared mailbox providers: their domain says nothing about the employer, and matching on it
# would reveal every company that has a member with e.g. a gmail address.
PERSONAL_EMAIL_DOMAINS = frozenset(
    """
    gmail.com googlemail.com yahoo.com yahoo.co.in yahoo.co.uk ymail.com rocketmail.com
    outlook.com hotmail.com hotmail.co.uk live.com live.in msn.com icloud.com me.com mac.com
    aol.com proton.me protonmail.com pm.me zoho.com zohomail.com mail.com gmx.com gmx.de gmx.net
    web.de yandex.com yandex.ru rediffmail.com fastmail.com tutanota.com hey.com qq.com 163.com
    """.split()
)

MAX_MATCHES = 5


def _approved():
    return Tenant.objects.filter(status__in=(Tenant.Status.ACTIVE, Tenant.Status.TRIAL))


def by_code(code: str):
    return list(_approved().filter(slug__iexact=code.strip())[:1])


def is_personal(domain: str) -> bool:
    return domain.lower() in PERSONAL_EMAIL_DOMAINS


def by_domain(domain: str):
    """Approved companies whose website, contact email or active members use this email domain."""
    domain = domain.strip().lower()
    if not domain or domain in PERSONAL_EMAIL_DOMAINS:
        return []
    at = "@" + domain
    website = r"^(https?://)?(www\.)?" + re.escape(domain) + r"(:[0-9]+)?(/.*)?$"
    q = (
        Q(contact_email__iendswith=at)
        | Q(website__iregex=website)
        | Q(memberships__is_active=True, memberships__user__email__iendswith=at)
    )
    return list(_approved().filter(q).distinct().order_by("name")[:MAX_MATCHES])
