from django.utils import timezone
from rest_framework import exceptions
from rest_framework_simplejwt.authentication import JWTAuthentication

from apps.core.tenancy import set_current_tenant

from .models import Membership
from .security import is_session_revoked


class TenantJWTAuthentication(JWTAuthentication):
    """JWT auth that also resolves and activates the tenant.

    The access token carries `tenant_id`. We verify the user still has an
    active membership there, attach `request.tenant` / `request.membership`
    and activate the tenant context (ORM scoping + Postgres RLS variable).
    A platform super-admin may authenticate without a tenant. Tokens whose
    device session (`sid` claim) was signed out are refused.
    """

    def authenticate(self, request):
        result = super().authenticate(request)
        if result is None:
            return None
        user, token = result
        sid = token.get("sid")
        # tokens issued before sessions existed carry no sid and stay valid until they expire
        if sid and is_session_revoked(sid):
            raise exceptions.AuthenticationFailed("This session was signed out.", "session_revoked")
        tenant_id = token.get("tenant_id")
        request.tenant = None
        request.membership = None
        if tenant_id:
            membership = (
                Membership.objects.select_related("tenant", "user")
                .filter(user=user, tenant_id=tenant_id, is_active=True)
                .first()
            )
            if membership is None or not membership.tenant.is_active:
                raise exceptions.AuthenticationFailed(
                    "Your access to this organisation has been revoked.", "tenant_revoked"
                )
            request.tenant = membership.tenant
            request.membership = membership
            set_current_tenant(membership.tenant)
            # cheap "last used" touch, at most once an hour
            if (
                not membership.last_used_at
                or (timezone.now() - membership.last_used_at).total_seconds() > 3600
            ):
                Membership.objects.filter(pk=membership.pk).update(last_used_at=timezone.now())
        elif not user.is_superuser:
            raise exceptions.AuthenticationFailed("Token has no organisation.", "no_tenant")
        return user, token
