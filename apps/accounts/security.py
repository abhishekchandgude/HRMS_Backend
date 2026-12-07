"""Sessions, login history, 2FA helpers and the short-lived MFA login token."""

from __future__ import annotations

import hashlib
import logging

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from . import totp
from .models import LoginEvent, RecoveryCode, User, UserSession

log = logging.getLogger(__name__)

_SEC = getattr(settings, "HRMS_SECURITY", {})
MFA_TOKEN_MAX_AGE = _SEC.get("MFA_TOKEN_MAX_AGE", 300)
MFA_TOKEN_MAX_FAILURES = _SEC.get("MFA_TOKEN_MAX_FAILURES", 5)
REVOKED_CACHE_SECONDS = _SEC.get("SESSION_REVOKED_CACHE_SECONDS", 30)
LAST_SEEN_RESOLUTION = 300  # touch last_seen_at at most every 5 minutes
_MFA_SALT = "hrms.accounts.mfa-login"


# ---------------------------------------------------------------- request meta
def client_ip(request):
    if request is None:
        return None
    ip = request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")[0].strip() or request.META.get("REMOTE_ADDR")
    return ip or None


def user_agent(request) -> str:
    return (request.META.get("HTTP_USER_AGENT", "") if request is not None else "")[:255]


# ---------------------------------------------------------------- login events
def record_login(request, *, user=None, email="", tenant=None, success, reason="", method="password"):
    try:
        return LoginEvent.objects.create(
            user=user,
            tenant=tenant,
            email=(email or (user.email if user else ""))[:254],
            method=method,
            success=success,
            reason=reason[:64],
            ip_address=client_ip(request),
            user_agent=user_agent(request),
        )
    except Exception:  # history must never break signing in
        log.exception("could not record login event")
        return None


# ---------------------------------------------------------------- sessions
def _revoked_key(sid) -> str:
    return f"accounts:session-revoked:{sid}"


def start_session(user, tenant, request=None) -> UserSession:
    return UserSession.objects.create(
        user=user,
        tenant=tenant,
        refresh_jti="",
        user_agent=user_agent(request),
        ip_address=client_ip(request),
    )


def is_session_revoked(sid) -> bool:
    """Cached check used on every authenticated request (short TTL)."""
    key = _revoked_key(sid)
    cached = cache.get(key)
    if cached is not None:
        return cached
    row = UserSession.objects.filter(pk=sid).values("revoked_at", "last_seen_at").first()
    revoked = row is None or row["revoked_at"] is not None
    if not revoked and (timezone.now() - row["last_seen_at"]).total_seconds() > LAST_SEEN_RESOLUTION:
        UserSession.objects.filter(pk=sid).update(last_seen_at=timezone.now())
    cache.set(key, revoked, REVOKED_CACHE_SECONDS)
    return revoked


def blacklist_jti(jti):
    if not jti:
        return
    try:
        from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

        for ot in OutstandingToken.objects.filter(jti=jti):
            BlacklistedToken.objects.get_or_create(token=ot)
    except Exception:
        log.exception("could not blacklist refresh token %s", jti)


def revoke_sessions(sessions) -> int:
    """Revoke a queryset of sessions: mark them, blacklist their refresh tokens, flag the cache."""
    rows = list(sessions.filter(revoked_at__isnull=True).values_list("pk", "refresh_jti"))
    if not rows:
        return 0
    UserSession.objects.filter(pk__in=[pk for pk, _ in rows]).update(revoked_at=timezone.now())
    for pk, jti in rows:
        blacklist_jti(jti)
        cache.set(_revoked_key(pk), True, REVOKED_CACHE_SECONDS)
    return len(rows)


def revoke_session(session_id) -> int:
    return revoke_sessions(UserSession.objects.filter(pk=session_id))


# ---------------------------------------------------------------- MFA login token
def make_mfa_token(user, tenant_id=None) -> str:
    payload = {"uid": str(user.pk), "tid": str(tenant_id) if tenant_id else None}
    return signing.TimestampSigner(salt=_MFA_SALT).sign_object(payload)


def read_mfa_token(token: str):
    """Return the payload, or None when the token is forged, expired or used up by failures."""
    try:
        payload = signing.TimestampSigner(salt=_MFA_SALT).unsign_object(token or "", max_age=MFA_TOKEN_MAX_AGE)
    except signing.BadSignature:  # includes SignatureExpired
        return None
    if mfa_failures(token) >= MFA_TOKEN_MAX_FAILURES:
        return None
    return payload


def _failures_key(token: str) -> str:
    return "accounts:mfa-fail:" + hashlib.sha256(token.encode()).hexdigest()


def mfa_failures(token: str) -> int:
    return cache.get(_failures_key(token), 0)


def add_mfa_failure(token: str):
    key = _failures_key(token)
    cache.set(key, cache.get(key, 0) + 1, MFA_TOKEN_MAX_AGE)


# ---------------------------------------------------------------- 2FA verification
def consume_totp(user: User, code) -> bool:
    """Verify a TOTP code for an enabled user and burn its time step (no replay)."""
    if not user.totp_secret:
        return False
    step = totp.verify(user.totp_secret, code, last_step=user.totp_last_step)
    if step is None:
        return False
    updated = (
        User.objects.filter(pk=user.pk)
        .filter(Q(totp_last_step__isnull=True) | Q(totp_last_step__lt=step))
        .update(totp_last_step=step)
    )
    if updated:
        user.totp_last_step = step
    return bool(updated)


def consume_recovery_code(user: User, code) -> bool:
    if not totp.normalize_recovery_code(code):
        return False
    now = timezone.now()
    hashed = totp.hash_recovery_code(code)
    return bool(RecoveryCode.objects.filter(user=user, code_hash=hashed, used_at__isnull=True).update(used_at=now))


def replace_recovery_codes(user: User) -> list[str]:
    codes = totp.generate_recovery_codes()
    RecoveryCode.objects.filter(user=user).delete()
    RecoveryCode.objects.bulk_create(RecoveryCode(user=user, code_hash=totp.hash_recovery_code(c)) for c in codes)
    return codes


def required_roles(tenant) -> list[str]:
    if tenant is None:
        return []
    roles = tenant.setting("require_2fa_roles", []) or []
    return [r for r in roles if isinstance(r, str)]


def mfa_setup_required(user, membership) -> bool:
    if membership is None or user.totp_enabled:
        return False
    return membership.role in required_roles(membership.tenant)
