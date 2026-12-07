"""Account security: TOTP 2FA, password policy, sessions/devices and login history."""

import time
from datetime import timedelta

import pytest
from django.utils import timezone

from apps.accounts import totp
from apps.accounts.models import LoginEvent, RecoveryCode, User, UserSession

from .conftest import add_member, login

pytestmark = pytest.mark.django_db

PW = "Passw0rd!xyz"


# ---------------------------------------------------------------- TOTP core
def test_hotp_matches_rfc4226_test_vectors():
    key = b"12345678901234567890"
    expected = ["755224", "287082", "359152", "969429", "338314", "254676", "287922", "162583", "399871", "520489"]
    assert [totp.hotp(key, i) for i in range(10)] == expected


def test_totp_matches_rfc6238_sha1_vector():
    import base64

    secret = base64.b32encode(b"12345678901234567890").decode()
    # RFC 6238 Appendix B (SHA-1, 8 digits: 94287082) -> last 6 digits at T=59
    assert totp.totp(secret, at=59) == "287082"
    assert totp.totp(secret, at=1111111109) == "081804"


def test_totp_verify_window_and_replay():
    secret = totp.generate_secret()
    now = 1_700_000_000
    code = totp.totp(secret, at=now)
    step = totp.verify(secret, code, at=now)
    assert step == totp.time_step(now)
    # previous / next step accepted, two steps away refused
    assert totp.verify(secret, totp.totp(secret, at=now - 30), at=now) is not None
    assert totp.verify(secret, totp.totp(secret, at=now + 30), at=now) is not None
    assert totp.verify(secret, totp.totp(secret, at=now - 90), at=now) is None
    # the same step cannot be used twice
    assert totp.verify(secret, code, at=now, last_step=step) is None
    assert totp.verify(secret, "12345", at=now) is None
    uri = totp.provisioning_uri(secret, "a@b.test", "HRMS (Acme)")
    assert uri.startswith("otpauth://totp/") and f"secret={secret}" in uri and "issuer=HRMS%20%28Acme%29" in uri


# ---------------------------------------------------------------- 2FA flows
def _enable_2fa(api, user):
    r = api.post("/api/v1/auth/2fa/setup/")
    assert r.status_code == 200, r.content
    secret = r.data["secret"]
    assert r.data["otpauth_uri"].startswith("otpauth://totp/") and "HRMS%20%28Acme%20Corp%29" in r.data["otpauth_uri"]
    user.refresh_from_db()
    assert not user.totp_enabled
    assert api.post("/api/v1/auth/2fa/enable/", {"code": "000000"}).status_code == 400
    r = api.post("/api/v1/auth/2fa/enable/", {"code": totp.totp(secret)})
    assert r.status_code == 200, r.content
    assert len(r.data["recovery_codes"]) == 10
    return secret, r.data["recovery_codes"]


def _reset_step(user):
    """Let the next test code be accepted again (we cannot wait 30 s for a new step)."""
    User.objects.filter(pk=user.pk).update(totp_last_step=None)


def test_enable_2fa_and_login_with_code(api, tenant_a):
    ta, admin = tenant_a
    login(api, admin.email)
    secret, codes = _enable_2fa(api, admin)
    me = api.get("/api/v1/auth/me/").data
    assert me["totp_enabled"] is True and "totp_secret" not in me
    # the secret is never returned again
    status = api.get("/api/v1/auth/2fa/").data
    assert status["enabled"] and status["recovery_codes_remaining"] == 10 and "secret" not in status
    assert api.post("/api/v1/auth/2fa/setup/").status_code == 400

    api.credentials()
    r = api.post("/api/v1/auth/login/", {"email": admin.email, "password": PW})
    assert r.status_code == 200 and r.data["mfa_required"] is True and "access" not in r.data
    token = r.data["mfa_token"]
    bad = api.post("/api/v1/auth/login/mfa/", {"mfa_token": token, "code": "123456"})
    assert bad.status_code == 400
    # the code used to enable 2FA is burnt: wait for the step to be reusable in the test
    _reset_step(admin)
    ok = api.post("/api/v1/auth/login/mfa/", {"mfa_token": token, "code": totp.totp(secret)})
    assert ok.status_code == 200, ok.content
    assert ok.data["access"] and ok.data["tenant"]["slug"] == "acme"
    # the same code cannot be replayed
    again = api.post("/api/v1/auth/login/mfa/", {"mfa_token": token, "code": totp.totp(secret)})
    assert again.status_code == 400
    assert api.post("/api/v1/auth/login/mfa/", {"mfa_token": "forged", "code": "123456"}).status_code == 400
    methods = list(LoginEvent.objects.filter(user=admin).values_list("method", "success", "reason"))
    assert ("totp", True, "") in methods and ("totp", False, "bad_code") in methods
    assert ("password", True, "2fa_required") in methods


def test_recovery_code_is_single_use_and_regenerate_disable(api, tenant_a):
    ta, admin = tenant_a
    login(api, admin.email)
    secret, codes = _enable_2fa(api, admin)
    api.credentials()
    token = api.post("/api/v1/auth/login/", {"email": admin.email, "password": PW}).data["mfa_token"]
    r = api.post("/api/v1/auth/login/mfa/", {"mfa_token": token, "recovery_code": codes[0].upper()})
    assert r.status_code == 200, r.content
    token = api.post("/api/v1/auth/login/", {"email": admin.email, "password": PW}).data["mfa_token"]
    r2 = api.post("/api/v1/auth/login/mfa/", {"mfa_token": token, "recovery_code": codes[0]})
    assert r2.status_code == 400
    assert RecoveryCode.objects.filter(user=admin, used_at__isnull=True).count() == 9

    api.credentials(HTTP_AUTHORIZATION=f"Bearer {r.data['access']}")
    # regenerate needs the password and a code
    assert api.post("/api/v1/auth/2fa/recovery-codes/", {"password": "wrong", "recovery_code": codes[1]}).status_code == 400
    r = api.post("/api/v1/auth/2fa/recovery-codes/", {"password": PW, "recovery_code": codes[1]})
    assert r.status_code == 200 and len(r.data["recovery_codes"]) == 10
    assert not set(r.data["recovery_codes"]) & set(codes)
    _reset_step(admin)
    r = api.post("/api/v1/auth/2fa/disable/", {"password": PW, "code": totp.totp(secret)})
    assert r.status_code == 200, r.content
    admin.refresh_from_db()
    assert not admin.totp_enabled and admin.totp_secret == "" and not admin.recovery_codes.exists()
    api.credentials()
    assert "access" in api.post("/api/v1/auth/login/", {"email": admin.email, "password": PW}).data


def test_mfa_token_expires(api, tenant_a, monkeypatch):
    ta, admin = tenant_a
    login(api, admin.email)
    secret, _ = _enable_2fa(api, admin)
    api.credentials()
    token = api.post("/api/v1/auth/login/", {"email": admin.email, "password": PW}).data["mfa_token"]
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 301)
    _reset_step(admin)
    r = api.post("/api/v1/auth/login/mfa/", {"mfa_token": token, "code": totp.totp(secret)})
    assert r.status_code == 400 and r.data["code"] == "mfa_expired"


def test_required_2fa_flag_for_roles(api, tenant_a):
    ta, admin = tenant_a
    user, _ = add_member(ta, "emp@acme.test", "employee")
    login(api, admin.email)
    r = api.patch("/api/v1/tenants/me/", {"settings": {"require_2fa_roles": ["admin", "hr"]}}, format="json")
    assert r.status_code == 200, r.content
    assert api.patch("/api/v1/tenants/me/", {"settings": {"require_2fa_roles": ["boss"]}}, format="json").status_code == 400
    assert api.get("/api/v1/auth/me/").data["mfa_setup_required"] is True
    _enable_2fa(api, admin)
    assert api.get("/api/v1/auth/me/").data["mfa_setup_required"] is False
    login(api, user.email)
    assert api.get("/api/v1/auth/me/").data["mfa_setup_required"] is False


# ---------------------------------------------------------------- password policy
def test_password_policy_enforced(api, tenant_a):
    ta, admin = tenant_a
    ta.settings = {**ta.settings, "password_min_length": 12, "password_require_mixed": True}
    ta.save()
    login(api, admin.email)
    r = api.post("/api/v1/auth/change-password/", {"current_password": PW, "new_password": "longbutsimple1"})
    assert r.status_code == 400 and "new_password" in r.data["errors"]
    r = api.post("/api/v1/auth/change-password/", {"current_password": PW, "new_password": "Sh0rt!pw"})
    assert r.status_code == 400
    assert api.get("/api/v1/auth/password-policy/").data["min_length"] == 12
    before = User.objects.get(pk=admin.pk).password_changed_at
    r = api.post("/api/v1/auth/change-password/", {"current_password": PW, "new_password": "Very-Strong-Pass-9"})
    assert r.status_code == 200, r.content
    assert User.objects.get(pk=admin.pk).password_changed_at > before
    # tenant settings are validated
    bad = api.patch("/api/v1/tenants/me/", {"settings": {"password_min_length": 4}}, format="json")
    assert bad.status_code == 400


def test_password_policy_on_reset_and_invite(api, tenant_a):
    from apps.accounts.models import Invitation, PasswordResetToken

    ta, admin = tenant_a
    ta.settings = {**ta.settings, "password_require_mixed": True}
    ta.save()
    prt = PasswordResetToken.objects.create(user=admin)
    r = api.post("/api/v1/auth/reset-password/", {"token": prt.token, "new_password": "alllowercase123"})
    assert r.status_code == 400
    r = api.post("/api/v1/auth/reset-password/", {"token": prt.token, "new_password": "Mixed-Case-123"})
    assert r.status_code == 200, r.content

    inv = Invitation.objects.create(tenant=ta, email="newbie@acme.test", role="employee")
    r = api.post("/api/v1/auth/accept-invite/", {"token": inv.token, "password": "alllowercase123"})
    assert r.status_code == 400 and "password" in r.data["errors"]
    r = api.post("/api/v1/auth/accept-invite/", {"token": inv.token, "password": "Mixed-Case-123"})
    assert r.status_code == 200 and r.data["access"]


def test_password_expiry_forces_change(api, tenant_a):
    ta, admin = tenant_a
    ta.settings = {**ta.settings, "password_expiry_days": 30}
    ta.save()
    User.objects.filter(pk=admin.pk).update(password_changed_at=timezone.now() - timedelta(days=31))
    data = login(api, admin.email)
    assert data["user"]["must_change_password"] is True
    assert LoginEvent.objects.filter(user=admin, reason="password_expired").exists()
    r = api.post("/api/v1/auth/change-password/", {"current_password": PW, "new_password": "Brand-New-Pass-77"})
    assert r.status_code == 200
    assert api.get("/api/v1/auth/me/").data["must_change_password"] is False
    data = login(api, admin.email, "Brand-New-Pass-77")
    assert data["user"]["must_change_password"] is False


# ---------------------------------------------------------------- sessions and devices
def test_sessions_list_revoke_and_revoked_token_rejected(api, tenant_a):
    from rest_framework.test import APIClient

    ta, admin = tenant_a
    other = APIClient()
    first = login(other, admin.email)
    data = login(api, admin.email)
    sessions = api.get("/api/v1/auth/sessions/").data
    assert len(sessions) == 2 and sum(s["current"] for s in sessions) == 1
    other_sid = next(s["id"] for s in sessions if not s["current"])
    assert other.get("/api/v1/auth/me/").status_code == 200
    r = api.post(f"/api/v1/auth/sessions/{other_sid}/revoke/")
    assert r.status_code == 200
    r = other.get("/api/v1/auth/me/")
    assert r.status_code == 401 and r.data["code"] == "session_revoked"
    # its refresh token is blacklisted too
    other.credentials()
    assert other.post("/api/v1/auth/refresh/", {"refresh": first["refresh"]}).status_code == 401
    # refresh keeps the same session and rotates the jti
    sid = UserSession.objects.get(pk=next(s["id"] for s in sessions if s["current"]))
    r = api.post("/api/v1/auth/refresh/", {"refresh": data["refresh"]})
    assert r.status_code == 200
    sid.refresh_from_db()
    assert sid.revoked_at is None and UserSession.objects.filter(user=admin, revoked_at__isnull=True).count() == 1
    api.credentials(HTTP_AUTHORIZATION=f"Bearer {r.data['access']}")
    assert api.get("/api/v1/auth/me/").status_code == 200
    # logout ends the session
    assert api.post("/api/v1/auth/logout/", {"refresh": r.data["refresh"]}).status_code == 204
    assert api.get("/api/v1/auth/me/").status_code == 401


def test_revoke_others_and_admin_sign_out_everywhere(api, tenant_a):
    from rest_framework.test import APIClient

    ta, admin = tenant_a
    user, _ = add_member(ta, "emp@acme.test", "employee")
    a, b = APIClient(), APIClient()
    login(a, user.email)
    login(b, user.email)
    login(api, user.email)
    assert api.post("/api/v1/auth/sessions/revoke-others/").data["revoked"] == 2
    assert a.get("/api/v1/auth/me/").status_code == 401 and api.get("/api/v1/auth/me/").status_code == 200
    login(a, user.email)
    adm = APIClient()
    login(adm, admin.email)
    member = user.memberships.get(tenant=ta)
    # employees cannot do it, admins can
    assert api.post(f"/api/v1/auth/members/{member.pk}/sign-out-everywhere/").status_code == 403
    r = adm.post(f"/api/v1/auth/members/{member.pk}/sign-out-everywhere/")
    assert r.status_code == 200 and r.data["revoked"] == 2
    assert a.get("/api/v1/auth/me/").status_code == 401 and api.get("/api/v1/auth/me/").status_code == 401
    assert adm.get("/api/v1/auth/me/").status_code == 200


def test_tokens_without_sid_still_work(api, tenant_a):
    from rest_framework_simplejwt.tokens import RefreshToken

    ta, admin = tenant_a
    refresh = RefreshToken.for_user(admin)
    refresh["tenant_id"] = str(ta.id)
    refresh["role"] = "admin"
    api.credentials(HTTP_AUTHORIZATION=f"Bearer {refresh.access_token}")
    assert api.get("/api/v1/auth/me/").status_code == 200


# ---------------------------------------------------------------- login history
def test_login_events_for_user_and_admin(api, tenant_a, tenant_b):
    ta, admin = tenant_a
    tb, admin_b = tenant_b
    user, _ = add_member(ta, "emp@acme.test", "employee")
    api.post("/api/v1/auth/login/", {"email": user.email, "password": "wrong"})
    api.post("/api/v1/auth/login/", {"email": "ghost@nowhere.test", "password": "wrong"})
    api.post("/api/v1/auth/login/", {"email": admin_b.email, "password": "wrong"})
    login(api, user.email)
    mine = api.get("/api/v1/auth/login-events/").data
    assert [e["success"] for e in mine[:2]] == [True, False] and mine[1]["reason"] == "bad_credentials"
    assert LoginEvent.objects.filter(email="ghost@nowhere.test", user__isnull=True).exists()
    assert api.get("/api/v1/auth/security/login-events/").status_code == 403
    login(api, admin.email)
    events = api.get("/api/v1/auth/security/login-events/").data["results"]
    emails = {e["email"] for e in events}
    assert user.email in emails and admin.email in emails
    assert admin_b.email not in emails and "ghost@nowhere.test" not in emails
