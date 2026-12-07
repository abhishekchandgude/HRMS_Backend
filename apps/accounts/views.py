from django.db import transaction
from django.utils import timezone
from rest_framework import generics, mixins, permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import RefreshToken

from apps.audit.mixins import record
from apps.core.permissions import HasRole, Role
from apps.core.tenancy import tenant_context

from . import emails, join_requests, passwords, security, totp
from .models import (
    Invitation,
    JoinRequest,
    LoginEvent,
    Membership,
    PasswordResetToken,
    User,
    UserSession,
    _invite_expiry,
)
from .serializers import (
    AcceptInvitationSerializer,
    ChangePasswordSerializer,
    ForgotPasswordSerializer,
    InvitationSerializer,
    JoinDecisionSerializer,
    JoinRequestSerializer,
    LoginEventSerializer,
    LoginSerializer,
    MemberSerializer,
    MembershipTenantSerializer,
    MfaLoginSerializer,
    ResetPasswordSerializer,
    SwitchTenantSerializer,
    TwoFactorCodeSerializer,
    TwoFactorConfirmSerializer,
    UserSerializer,
    UserSessionSerializer,
    resolve_membership,
    tokens_for,
)


class LoginThrottle(AnonRateThrottle):
    scope = "login"


def _validation_response(errors):
    """400 in the API's error envelope, *without* raising.

    Raising would roll back the request transaction (ATOMIC_REQUESTS) and with it
    the LoginEvent that records the failed attempt.
    """
    return Response({"detail": "Validation failed.", "errors": errors, "code": "invalid"}, status=400)


def _first_error(errors) -> str:
    for value in errors.values():
        if isinstance(value, (list, tuple)) and value:
            return str(value[0])
        return str(value)
    return "invalid"


def _reason_for(message: str) -> str:
    text = message.lower()
    if "invalid email or password" in text:
        return "bad_credentials"
    if "belong" in text:
        return "not_a_member"
    if "approval" in text or "approved" in text:
        return "organisation_pending"
    if "suspended" in text:
        return "organisation_suspended"
    return "refused"


def _complete_login(request, user, membership, *, method):
    """Final step of every sign-in: password expiry, last_login, session + tokens, history."""
    tenant = membership.tenant if membership else None
    update = ["last_login"]
    reason = ""
    if tenant is not None and not user.must_change_password and passwords.is_expired(user, tenant):
        user.must_change_password = True
        update.append("must_change_password")
        reason = "password_expired"
    user.last_login = timezone.now()
    user.save(update_fields=update)
    security.record_login(request, user=user, tenant=tenant, success=True, reason=reason, method=method)
    return Response(tokens_for(user, membership, request=request))


class LoginView(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = [LoginThrottle]
    serializer_class = LoginSerializer

    def post(self, request):
        ser = LoginSerializer(data=request.data)
        if not ser.is_valid():
            email = str(request.data.get("email") or "")[:254].lower()
            user = User.objects.filter(email__iexact=email).first() if email else None
            default = user.default_membership() if user else None
            security.record_login(
                request,
                user=user,
                email=email,
                tenant=default.tenant if default else None,
                success=False,
                reason=_reason_for(_first_error(ser.errors)),
            )
            return _validation_response(ser.errors)
        user, membership = ser.validated_data["user"], ser.validated_data["membership"]
        if user.totp_enabled:
            tenant = membership.tenant if membership else None
            security.record_login(request, user=user, tenant=tenant, success=True, reason="2fa_required")
            token = security.make_mfa_token(user, ser.validated_data.get("tenant_id"))
            return Response({"mfa_required": True, "mfa_token": token})
        return _complete_login(request, user, membership, method=LoginEvent.Method.PASSWORD)


class MfaLoginView(APIView):
    """Second sign-in step for accounts with 2FA: exchange the mfa_token and a code for tokens."""

    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = [LoginThrottle]
    serializer_class = MfaLoginSerializer

    def post(self, request):
        ser = MfaLoginSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        payload = security.read_mfa_token(d["mfa_token"])
        user = None
        if payload:
            user = User.objects.filter(pk=payload.get("uid"), is_active=True, totp_enabled=True).first()
        if user is None:
            return Response(
                {"detail": "Your sign-in has expired. Enter your email and password again.", "code": "mfa_expired"},
                status=400,
            )
        method = LoginEvent.Method.RECOVERY if d.get("recovery_code") else LoginEvent.Method.TOTP
        try:
            membership = resolve_membership(user, payload.get("tid"))
        except ValidationError as exc:
            security.record_login(request, user=user, success=False, reason="refused", method=method)
            return _validation_response(exc.detail)
        tenant = membership.tenant if membership else None
        if method == LoginEvent.Method.RECOVERY:
            ok = security.consume_recovery_code(user, d["recovery_code"])
            field, message = "recovery_code", "That recovery code is not valid or was already used."
        else:
            ok = security.consume_totp(user, d["code"])
            field, message = "code", "That code is not valid. Wait for a new code and try again."
        if not ok:
            security.add_mfa_failure(d["mfa_token"])
            security.record_login(request, user=user, tenant=tenant, success=False, reason="bad_code", method=method)
            return _validation_response({field: [message]})
        return _complete_login(request, user, membership, method=method)


class RefreshView(APIView):
    """Rotate the refresh token, preserving the tenant claim and the device session."""

    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def post(self, request):
        raw = request.data.get("refresh")
        if not raw:
            return Response({"detail": "refresh is required."}, status=400)
        try:
            old = RefreshToken(raw)
        except TokenError as exc:
            return Response({"detail": str(exc), "code": "token_not_valid"}, status=401)
        user = User.objects.filter(pk=old["user_id"], is_active=True).first()
        if not user:
            return Response({"detail": "User inactive.", "code": "token_not_valid"}, status=401)
        session = None
        sid = old.get("sid")
        if sid:
            session = UserSession.objects.filter(pk=sid, user=user, revoked_at__isnull=True).first()
            if session is None:
                return Response({"detail": "This session was signed out.", "code": "session_revoked"}, status=401)
        tenant_id = old.get("tenant_id")
        membership = None
        if tenant_id:
            membership = (
                user.memberships.filter(tenant_id=tenant_id, is_active=True).select_related("tenant").first()
            )
            if not membership or not membership.tenant.is_active:
                return Response({"detail": "Access revoked.", "code": "tenant_revoked"}, status=401)
        try:
            old.blacklist()
        except Exception:
            pass
        data = tokens_for(user, membership, request=request, session=session)
        return Response({"access": data["access"], "refresh": data["refresh"]})


class LogoutView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        raw = request.data.get("refresh")
        sid = request.auth.get("sid") if request.auth is not None else None
        if raw:
            try:
                token = RefreshToken(raw)
                sid = sid or token.get("sid")
                token.blacklist()
            except TokenError:
                pass
        if sid:
            security.revoke_sessions(UserSession.objects.filter(pk=sid, user=request.user))
        return Response(status=status.HTTP_204_NO_CONTENT)


class SwitchTenantView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = SwitchTenantSerializer

    def post(self, request):
        ser = SwitchTenantSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        membership = (
            request.user.memberships.filter(tenant_id=ser.validated_data["tenant_id"], is_active=True)
            .select_related("tenant")
            .first()
        )
        if not membership or not membership.tenant.is_active:
            return Response({"detail": "You do not belong to that organisation."}, status=403)
        request.user.memberships.update(is_default=False)
        Membership.objects.filter(pk=membership.pk).update(is_default=True)
        data = tokens_for(request.user, membership, request=request)
        old_sid = request.auth.get("sid") if request.auth is not None else None
        if old_sid:  # the device moves to the new organisation: end its old session
            security.revoke_sessions(UserSession.objects.filter(pk=old_sid, user=request.user))
        return Response(data)


class MeView(generics.RetrieveUpdateAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = UserSerializer

    def get_object(self):
        return self.request.user

    def retrieve(self, request, *args, **kwargs):
        data = UserSerializer(request.user, context={"request": request}).data
        membership = getattr(request, "membership", None)
        data["role"] = membership.role if membership else None
        data["tenant"] = None
        data["employee_id"] = None
        data["mfa_setup_required"] = security.mfa_setup_required(request.user, membership)
        data["show_guide"] = bool(membership and membership.guide_completed_at is None)
        if membership:
            from apps.employees.models import Employee

            data["tenant"] = MembershipTenantSerializer(membership, context={"request": request}).data
            emp = Employee.objects.filter(user=request.user).only("id").first()
            data["employee_id"] = str(emp.id) if emp else None
        data["memberships"] = [
            {"tenant_id": str(m.tenant_id), "name": m.tenant.name, "slug": m.tenant.slug, "role": m.role}
            for m in request.user.memberships.filter(is_active=True).select_related("tenant")
        ]
        return Response(data)


class GuideCompleteView(APIView):
    """Mark the first-login product tour as done (finished or skipped) for this organisation."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        membership = getattr(request, "membership", None)
        if membership is None:
            return Response({"detail": "No organisation selected."}, status=400)
        if membership.guide_completed_at is None:
            membership.guide_completed_at = timezone.now()
            membership.save(update_fields=["guide_completed_at"])
        return Response({"show_guide": False})


class ChangePasswordView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = ChangePasswordSerializer

    def post(self, request):
        ser = ChangePasswordSerializer(data=request.data, context={"request": request})
        ser.is_valid(raise_exception=True)
        request.user.set_new_password(ser.validated_data["new_password"])
        request.user.save(update_fields=User.PASSWORD_FIELDS)
        return Response({"detail": "Password updated."})


class PasswordPolicyView(APIView):
    """The policy that applies to the signed-in user (strictest of their organisations)."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response(passwords.policy_for_user(request.user))


class ForgotPasswordView(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = [LoginThrottle]
    serializer_class = ForgotPasswordSerializer

    def post(self, request):
        ser = ForgotPasswordSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        user = User.objects.filter(email__iexact=ser.validated_data["email"], is_active=True).first()
        if user:
            prt = PasswordResetToken.objects.create(user=user)
            emails.send_password_reset_email(user, prt.token)
        return Response({"detail": "If that email exists, a reset link has been sent."})


class ResetPasswordView(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    serializer_class = ResetPasswordSerializer

    def post(self, request):
        ser = ResetPasswordSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        prt = ser.validated_data["reset_token"]
        prt.user.set_new_password(ser.validated_data["new_password"])
        prt.user.save(update_fields=User.PASSWORD_FIELDS)
        prt.used_at = timezone.now()
        prt.save(update_fields=["used_at"])
        # a reset means the old password may be known to someone else: sign out every device
        security.revoke_sessions(UserSession.objects.filter(user=prt.user))
        return Response({"detail": "Password reset. You can now log in."})


# ---------------------------------------------------------------- two-factor authentication
class TwoFactorStatusView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        return Response(
            {
                "enabled": user.totp_enabled,
                "enabled_at": user.totp_enabled_at,
                "recovery_codes_remaining": user.recovery_codes.filter(used_at__isnull=True).count()
                if user.totp_enabled
                else 0,
                "required": security.mfa_setup_required(user, getattr(request, "membership", None))
                or (
                    user.totp_enabled
                    and getattr(request, "membership", None) is not None
                    and request.membership.role in security.required_roles(request.tenant)
                ),
            }
        )


class TwoFactorSetupView(APIView):
    """Start (or restart) setup: a fresh secret that is inactive until a code is verified."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        user = request.user
        if user.totp_enabled:
            return Response({"detail": "Two-factor authentication is already on.", "code": "already_enabled"}, 400)
        user.totp_secret = totp.generate_secret()
        user.totp_last_step = None
        user.save(update_fields=["totp_secret", "totp_last_step"])
        tenant = getattr(request, "tenant", None)
        issuer = f"HRMS ({tenant.name})" if tenant else "HRMS"
        return Response(
            {
                "secret": user.totp_secret,
                "otpauth_uri": totp.provisioning_uri(user.totp_secret, user.email, issuer),
                "issuer": issuer,
                "account": user.email,
            }
        )


class TwoFactorEnableView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = TwoFactorCodeSerializer

    def post(self, request):
        ser = TwoFactorCodeSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        user = request.user
        if user.totp_enabled:
            return Response({"detail": "Two-factor authentication is already on.", "code": "already_enabled"}, 400)
        if not user.totp_secret:
            return Response({"detail": "Start the setup first.", "code": "no_setup"}, 400)
        if not security.consume_totp(user, ser.validated_data["code"]):
            raise ValidationError({"code": ["That code is not valid. Check the time on your phone and try again."]})
        user.totp_enabled = True
        user.totp_enabled_at = timezone.now()
        user.save(update_fields=["totp_enabled", "totp_enabled_at"])
        codes = security.replace_recovery_codes(user)
        _security_alert(request, "Two-factor authentication turned on", "Your account now asks for a code at sign-in.")
        return Response({"enabled": True, "recovery_codes": codes})


def _confirm_second_factor(request, ser):
    d = ser.validated_data
    user = request.user
    if not user.totp_enabled:
        raise ValidationError({"detail": ["Two-factor authentication is not on."]})
    ok = (
        security.consume_recovery_code(user, d["recovery_code"])
        if d.get("recovery_code")
        else security.consume_totp(user, d.get("code"))
    )
    if not ok:
        raise ValidationError({"code": ["That code is not valid."]})


class TwoFactorDisableView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = TwoFactorConfirmSerializer

    def post(self, request):
        ser = TwoFactorConfirmSerializer(data=request.data, context={"request": request})
        ser.is_valid(raise_exception=True)
        _confirm_second_factor(request, ser)
        user = request.user
        user.totp_enabled = False
        user.totp_enabled_at = None
        user.totp_secret = ""
        user.totp_last_step = None
        user.save(update_fields=["totp_enabled", "totp_enabled_at", "totp_secret", "totp_last_step"])
        user.recovery_codes.all().delete()
        _security_alert(
            request,
            "Two-factor authentication turned off",
            "If this was not you, change your password and turn it back on.",
        )
        return Response({"enabled": False})


class RecoveryCodesView(APIView):
    """Regenerate the 10 recovery codes (old ones stop working)."""

    permission_classes = [permissions.IsAuthenticated]
    serializer_class = TwoFactorConfirmSerializer

    def post(self, request):
        ser = TwoFactorConfirmSerializer(data=request.data, context={"request": request})
        ser.is_valid(raise_exception=True)
        _confirm_second_factor(request, ser)
        return Response({"recovery_codes": security.replace_recovery_codes(request.user)})


def _security_alert(request, title, body):
    tenant = getattr(request, "tenant", None)
    if tenant is None:
        return
    try:
        from apps.notifications.models import Notification
        from apps.notifications.services import notify

        notify(request.user, title=title, body=body, kind=Notification.Kind.SECURITY, link="/profile", tenant=tenant)
    except Exception:
        pass


# ---------------------------------------------------------------- sessions and login history
class SessionListView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        qs = (
            UserSession.objects.filter(user=request.user, revoked_at__isnull=True)
            .select_related("tenant")
            .order_by("-last_seen_at")[:50]
        )
        sid = request.auth.get("sid") if request.auth is not None else None
        return Response(UserSessionSerializer(qs, many=True, context={"current_sid": sid}).data)


class SessionRevokeView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        n = security.revoke_sessions(UserSession.objects.filter(pk=pk, user=request.user))
        if not n:
            return Response({"detail": "Session not found.", "code": "not_found"}, status=404)
        return Response({"revoked": n})


class SessionRevokeOthersView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        sid = request.auth.get("sid") if request.auth is not None else None
        qs = UserSession.objects.filter(user=request.user)
        if sid:
            qs = qs.exclude(pk=sid)
        return Response({"revoked": security.revoke_sessions(qs)})


class MyLoginEventsView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        qs = LoginEvent.objects.filter(user=request.user).order_by("-at")[:20]
        return Response(LoginEventSerializer(qs, many=True).data)


class TenantLoginEventsView(generics.ListAPIView):
    """Admin: sign-in history of this organisation's members."""

    serializer_class = LoginEventSerializer
    permission_classes = [HasRole(Role.ADMIN)]
    filterset_fields = ("success", "method")
    search_fields = ("email", "user__first_name", "user__last_name")
    ordering = ("-at",)

    def get_queryset(self):
        members = Membership.objects.filter(tenant=self.request.tenant).values("user_id")
        return LoginEvent.objects.filter(tenant=self.request.tenant, user_id__in=members).select_related("user")


class InvitationViewSet(viewsets.ModelViewSet):
    """Admin/HR: invite people into the organisation."""

    serializer_class = InvitationSerializer
    permission_classes = [HasRole(Role.ADMIN, Role.HR)]
    http_method_names = ["get", "post", "delete", "head", "options"]
    search_fields = ("email",)
    ordering = ("-created_at",)

    def get_queryset(self):
        return Invitation.objects.filter(tenant=self.request.tenant).select_related("invited_by")

    def perform_create(self, serializer):
        inv = serializer.save(tenant=self.request.tenant, invited_by=self.request.user)
        emails.send_invitation_email(inv)

    @action(detail=True, methods=["post"])
    def resend(self, request, pk=None):
        inv = self.get_object()
        if inv.accepted_at:
            return Response({"detail": "Already accepted."}, status=400)
        inv.expires_at = _invite_expiry()
        inv.save(update_fields=["expires_at"])
        emails.send_invitation_email(inv)
        return Response({"detail": "Invitation re-sent."})


class InvitationInfoView(APIView):
    """Public: show who the invite is for before the user accepts."""

    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request):
        token = request.query_params.get("token", "")
        inv = Invitation.objects.select_related("tenant").filter(token=token).first()
        if not inv or not inv.is_valid:
            return Response({"detail": "Invitation is invalid or expired."}, status=400)
        existing = User.objects.filter(email__iexact=inv.email).exists()
        return Response(
            {"email": inv.email, "tenant": inv.tenant.name, "role": inv.role, "existing_user": existing}
        )


class AcceptInvitationView(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    serializer_class = AcceptInvitationSerializer

    @transaction.atomic
    def post(self, request):
        ser = AcceptInvitationSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        inv = (
            Invitation.objects.select_related("tenant", "employee")
            .select_for_update(of=("self",))
            .filter(token=d["token"])
            .first()
        )
        if not inv or not inv.is_valid:
            return Response({"detail": "Invitation is invalid or expired."}, status=400)
        user = User.objects.filter(email__iexact=inv.email).first()
        if user is None:
            if not d.get("password"):
                raise ValidationError({"password": ["Password is required for a new account."]})
            try:
                passwords.check_password(d["password"], policy=passwords.tenant_policy(inv.tenant))
            except ValidationError as exc:
                raise ValidationError({"password": exc.detail}) from exc
            user = User.objects.create_user(
                email=inv.email,
                password=d["password"],
                first_name=d.get("first_name") or (inv.employee.first_name if inv.employee else ""),
                last_name=d.get("last_name") or (inv.employee.last_name if inv.employee else ""),
            )
        membership, _ = Membership.objects.update_or_create(
            user=user, tenant=inv.tenant, defaults={"role": inv.role, "is_active": True}
        )
        if not user.memberships.filter(is_default=True).exists():
            membership.is_default = True
            membership.save(update_fields=["is_default"])
        inv.accepted_at = timezone.now()
        inv.save(update_fields=["accepted_at"])

        from apps.employees.models import Employee

        with tenant_context(inv.tenant):
            if inv.employee_id:
                Employee.objects.filter(pk=inv.employee_id).update(user=user, work_email=inv.email)
                # people already report to them: give the login the role it needs to approve
                if Employee.objects.filter(manager_id=inv.employee_id).exists():
                    from apps.employees.services import ensure_manager_role

                    ensure_manager_role(Employee.objects.get(pk=inv.employee_id), inv.tenant)
            elif not Employee.objects.filter(user=user).exists():
                Employee.objects.create(
                    tenant=inv.tenant,
                    user=user,
                    first_name=user.first_name or inv.email.split("@")[0],
                    last_name=user.last_name,
                    work_email=inv.email,
                    employee_code=inv.tenant.next_employee_code(),
                    created_by=inv.invited_by,
                )
        return Response(tokens_for(user, membership, request=request), status=status.HTTP_200_OK)


class JoinRequestViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin / HR: people who signed up for this organisation and wait to be let in."""

    serializer_class = JoinRequestSerializer
    permission_classes = [HasRole(Role.ADMIN, Role.HR)]
    filterset_fields = ("status",)
    search_fields = ("user__email", "user__first_name", "user__last_name")
    ordering = ("-created_at",)

    def get_queryset(self):
        return JoinRequest.objects.filter(tenant=self.request.tenant).select_related("user", "decided_by")

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        ser = JoinDecisionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        role = ser.validated_data["role"]
        if role == Role.ADMIN and request.membership.role != Role.ADMIN:
            raise ValidationError({"role": ["Only an admin can grant the admin role."]})
        jr = join_requests.approve(
            self.get_object(), actor=request.user, role=role, note=ser.validated_data["note"]
        )
        record(request, "approve", jr, {"role": role}, object_repr=f"Join request: {jr.user.email}")
        return Response(JoinRequestSerializer(jr).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        ser = JoinDecisionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        jr = join_requests.reject(self.get_object(), actor=request.user, note=ser.validated_data["note"])
        record(request, "reject", jr, {"note": jr.note}, object_repr=f"Join request: {jr.user.email}")
        return Response(JoinRequestSerializer(jr).data)


class MemberViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet
):
    """Admin: manage users of the organisation (roles, deactivate).

    No create or delete: people join through invitations and leave by being deactivated.
    POST is allowed only for the sign-out-everywhere action (there is no create route).
    """

    serializer_class = MemberSerializer
    http_method_names = ["get", "post", "patch", "head", "options"]
    search_fields = ("user__email", "user__first_name", "user__last_name")
    filterset_fields = ("role", "is_active")
    ordering = ("user__email",)

    def get_permissions(self):
        if self.request.method in permissions.SAFE_METHODS:
            return [HasRole(Role.ADMIN, Role.HR)()]
        return [HasRole(Role.ADMIN)()]

    def get_queryset(self):
        from django.db.models import OuterRef, Subquery

        from apps.employees.models import Employee

        emp = Employee.objects.filter(user_id=OuterRef("user_id")).values("id")[:1]
        return (
            Membership.objects.filter(tenant=self.request.tenant)
            .select_related("user")
            .annotate(employee_id=Subquery(emp))
        )

    def perform_update(self, serializer):
        m = serializer.instance
        vd = serializer.validated_data
        if m.user_id == self.request.user.id:
            if vd.get("role", m.role) != Role.ADMIN:
                raise ValidationError({"role": ["You cannot remove your own admin role."]})
            if vd.get("is_active") is False:
                raise ValidationError({"is_active": ["You cannot deactivate yourself."]})
        serializer.save()
        if vd.get("is_active") is False:  # removed from the organisation: end their sessions here
            security.revoke_sessions(UserSession.objects.filter(user_id=m.user_id, tenant=self.request.tenant))

    @action(detail=True, methods=["post"], url_path="sign-out-everywhere")
    def sign_out_everywhere(self, request, pk=None):
        """Admin: end every session this member has in this organisation."""
        m = self.get_object()
        n = security.revoke_sessions(UserSession.objects.filter(user_id=m.user_id, tenant=request.tenant))
        return Response({"revoked": n})
