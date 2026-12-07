from django.urls import include, path
from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register("invitations", views.InvitationViewSet, basename="invitation")
router.register("members", views.MemberViewSet, basename="member")
router.register("join-requests", views.JoinRequestViewSet, basename="join-request")

urlpatterns = [
    path("login/", views.LoginView.as_view(), name="login"),
    path("login/mfa/", views.MfaLoginView.as_view(), name="login-mfa"),
    path("refresh/", views.RefreshView.as_view(), name="token-refresh"),
    path("logout/", views.LogoutView.as_view(), name="logout"),
    path("switch-tenant/", views.SwitchTenantView.as_view(), name="switch-tenant"),
    path("me/", views.MeView.as_view(), name="me"),
    path("guide/complete/", views.GuideCompleteView.as_view(), name="guide-complete"),
    path("change-password/", views.ChangePasswordView.as_view(), name="change-password"),
    path("password-policy/", views.PasswordPolicyView.as_view(), name="password-policy"),
    path("2fa/", views.TwoFactorStatusView.as_view(), name="2fa-status"),
    path("2fa/setup/", views.TwoFactorSetupView.as_view(), name="2fa-setup"),
    path("2fa/enable/", views.TwoFactorEnableView.as_view(), name="2fa-enable"),
    path("2fa/disable/", views.TwoFactorDisableView.as_view(), name="2fa-disable"),
    path("2fa/recovery-codes/", views.RecoveryCodesView.as_view(), name="2fa-recovery-codes"),
    path("sessions/", views.SessionListView.as_view(), name="sessions"),
    path("sessions/revoke-others/", views.SessionRevokeOthersView.as_view(), name="sessions-revoke-others"),
    path("sessions/<uuid:pk>/revoke/", views.SessionRevokeView.as_view(), name="session-revoke"),
    path("login-events/", views.MyLoginEventsView.as_view(), name="my-login-events"),
    path("security/login-events/", views.TenantLoginEventsView.as_view(), name="tenant-login-events"),
    path("forgot-password/", views.ForgotPasswordView.as_view(), name="forgot-password"),
    path("reset-password/", views.ResetPasswordView.as_view(), name="reset-password"),
    path("invitation-info/", views.InvitationInfoView.as_view(), name="invitation-info"),
    path("accept-invite/", views.AcceptInvitationView.as_view(), name="accept-invite"),
    path("", include(router.urls)),
]
