"""Per-tenant password policy: minimum length, character mix and expiry."""

from __future__ import annotations

import string
from datetime import timedelta

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from rest_framework import serializers

DEFAULT_POLICY = {"min_length": 8, "require_mixed": False, "expiry_days": 0}
MIN_LENGTH_RANGE = (8, 64)


def tenant_policy(tenant) -> dict:
    if tenant is None:
        return dict(DEFAULT_POLICY)
    try:
        min_length = int(tenant.setting("password_min_length", 8) or 8)
    except (TypeError, ValueError):
        min_length = 8
    try:
        expiry = int(tenant.setting("password_expiry_days", 0) or 0)
    except (TypeError, ValueError):
        expiry = 0
    return {
        "min_length": max(MIN_LENGTH_RANGE[0], min(MIN_LENGTH_RANGE[1], min_length)),
        "require_mixed": bool(tenant.setting("password_require_mixed", False)),
        "expiry_days": max(0, expiry),
    }


def strictest_policy(tenants) -> dict:
    """Combine the policies of several organisations: the longest minimum, any mix rule."""
    policy = dict(DEFAULT_POLICY)
    expiries = []
    for tenant in tenants:
        p = tenant_policy(tenant)
        policy["min_length"] = max(policy["min_length"], p["min_length"])
        policy["require_mixed"] = policy["require_mixed"] or p["require_mixed"]
        if p["expiry_days"]:
            expiries.append(p["expiry_days"])
    policy["expiry_days"] = min(expiries) if expiries else 0
    return policy


def policy_for_user(user, extra_tenants=()) -> dict:
    tenants = []
    if user is not None and getattr(user, "pk", None):
        tenants = [
            m.tenant
            for m in user.memberships.filter(is_active=True).select_related("tenant")
            if m.tenant.is_active
        ]
    return strictest_policy([*tenants, *[t for t in extra_tenants if t is not None]])


def policy_errors(password: str, policy: dict) -> list[str]:
    errors = []
    if len(password) < policy["min_length"]:
        errors.append(f"Use at least {policy['min_length']} characters.")
    if policy["require_mixed"]:
        missing = []
        if not any(c.islower() for c in password):
            missing.append("a lowercase letter")
        if not any(c.isupper() for c in password):
            missing.append("an uppercase letter")
        if not any(c.isdigit() for c in password):
            missing.append("a digit")
        if not any(c in string.punctuation or (not c.isalnum() and not c.isspace()) for c in password):
            missing.append("a symbol")
        if missing:
            errors.append("Include " + ", ".join(missing) + ".")
    return errors


def check_password(password: str, *, user=None, policy: dict | None = None) -> str:
    """Run the organisation policy and Django's validators; raise a DRF ValidationError (list)."""
    policy = policy or DEFAULT_POLICY
    errors = policy_errors(password, policy)
    try:
        validate_password(password, user)
    except DjangoValidationError as exc:
        too_short = bool(errors) and len(password) < policy["min_length"]
        errors.extend(m for m in exc.messages if m not in errors and not (too_short and "too short" in m))
    if errors:
        raise serializers.ValidationError(errors)
    return password


def is_expired(user, tenant, now=None) -> bool:
    days = tenant_policy(tenant)["expiry_days"]
    if not days:
        return False
    changed = user.password_changed_at or user.date_joined
    return changed + timedelta(days=days) <= (now or timezone.now())
