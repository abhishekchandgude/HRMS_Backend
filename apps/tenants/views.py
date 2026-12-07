from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from apps.accounts import join_requests
from apps.core.permissions import HasRole, IsTenantMember, Role

from . import lookup
from .models import Tenant
from .serializers import (
    JoinSignupSerializer,
    TenantLookupSerializer,
    TenantMatchSerializer,
    TenantSerializer,
    TenantSignupSerializer,
)
from .services import create_tenant_with_admin, notify_platform_admins_of_signup


class SignupThrottle(AnonRateThrottle):
    scope = "signup"


class TenantSignupView(APIView):
    """Public: register a company and its first admin.

    The company starts PENDING: nobody can sign in to it until a platform
    super-admin approves it, so no tokens are returned here.
    """

    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = [SignupThrottle]
    serializer_class = TenantSignupSerializer

    def post(self, request):
        if request.data.get("tenant_id"):
            return self._join(request)
        ser = TenantSignupSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        tenant, user, _ = create_tenant_with_admin(**ser.validated_data, status=Tenant.Status.PENDING)
        notify_platform_admins_of_signup(tenant, user)
        return Response(
            {
                "status": tenant.status,
                "company": tenant.name,
                "company_code": tenant.slug,
                "email": user.email,
                "detail": "Your organisation has been registered and is waiting for approval. "
                "We will email you as soon as it is approved.",
            },
            status=status.HTTP_201_CREATED,
        )

    def _join(self, request):
        """Existing company picked: ask its admins instead of the platform super-admin."""
        ser = JoinSignupSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        jr = join_requests.create(**ser.validated_data)
        return Response(
            {
                "status": "join_pending",
                "company": jr.tenant.name,
                "email": jr.user.email,
                "detail": f"Your request to join {jr.tenant.name} was sent to its administrators. "
                "We will email you as soon as they approve it.",
            },
            status=status.HTTP_201_CREATED,
        )


class LookupThrottle(AnonRateThrottle):
    scope = "tenant_lookup"


class TenantLookupView(APIView):
    """Public: find the company to join at signup, by company code or work-email domain.

    Never lists all companies: only exact code matches or companies tied to the domain come back.
    """

    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = [LookupThrottle]
    serializer_class = TenantLookupSerializer

    def post(self, request):
        ser = TenantLookupSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        code, domain = ser.validated_data["code"], ser.validated_data["domain"]
        matches = lookup.by_code(code) if code else lookup.by_domain(domain)
        return Response(
            {
                "matches": TenantMatchSerializer(matches, many=True).data,
                "personal_email": bool(not code and lookup.is_personal(domain)),
            }
        )


class CurrentTenantView(generics.RetrieveUpdateAPIView):
    serializer_class = TenantSerializer

    def get_permissions(self):
        if self.request.method in permissions.SAFE_METHODS:
            return [IsTenantMember()]
        return [HasRole(Role.ADMIN)()]

    def get_object(self):
        return self.request.tenant
