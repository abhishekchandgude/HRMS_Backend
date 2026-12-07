import logging

from django.conf import settings
from django.utils import timezone
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import HasRole, IsTenantMember, Role

from . import channels
from .emailing import send_email
from .models import Notification, NotificationPreference

log = logging.getLogger(__name__)


class NotificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Notification
        fields = ("id", "kind", "title", "body", "link", "is_read", "read_at", "created_at")
        read_only_fields = fields


class NotificationViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = NotificationSerializer
    permission_classes = [IsTenantMember]
    filterset_fields = ("is_read", "kind")

    def get_queryset(self):
        return Notification.objects.filter(user=self.request.user)

    @action(detail=False, methods=["get"], url_path="unread-count")
    def unread_count(self, request):
        return Response({"count": self.get_queryset().filter(is_read=False).count()})

    @action(detail=True, methods=["post"], url_path="read")
    def mark_read(self, request, pk=None):
        self.get_queryset().filter(pk=pk).update(is_read=True, read_at=timezone.now())
        return Response({"detail": "ok"})

    @action(detail=False, methods=["post"], url_path="read-all")
    def mark_all_read(self, request):
        n = self.get_queryset().filter(is_read=False).update(is_read=True, read_at=timezone.now())
        return Response({"updated": n})


# ---------------------------------------------------------------- preferences
class NotificationPreferenceSerializer(serializers.ModelSerializer):
    class Meta:
        model = NotificationPreference
        fields = ("email_enabled", "sms_enabled", "whatsapp_enabled", "muted_kinds", "updated_at")
        read_only_fields = ("updated_at",)

    def validate_muted_kinds(self, value):
        valid = set(Notification.Kind.values)
        if not isinstance(value, list) or any(k not in valid for k in value):
            raise serializers.ValidationError("Unknown notification type.")
        return sorted(set(value))


class NotificationPreferenceView(APIView):
    """GET / PATCH my notification channels for the current organisation."""

    permission_classes = [IsTenantMember]
    serializer_class = NotificationPreferenceSerializer

    def _payload(self, request, pref):
        data = NotificationPreferenceSerializer(pref).data
        data["kinds"] = [{"value": v, "label": label} for v, label in Notification.Kind.choices]
        data["important_kinds"] = sorted(channels.important_kinds())
        data["has_phone"] = bool(channels.normalize_phone(request.user.phone))
        data["providers"] = {c: channels.provider_name(c) for c in channels.CHANNELS}
        return data

    def get(self, request):
        return Response(self._payload(request, NotificationPreference.for_user(request.user, request.tenant)))

    def patch(self, request):
        pref, _ = NotificationPreference.objects.get_or_create(user=request.user, tenant=request.tenant)
        ser = NotificationPreferenceSerializer(pref, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        return Response(self._payload(request, pref))

    put = patch


# ---------------------------------------------------------------- delivery settings (admin)
def email_backend_info() -> dict:
    backend = settings.EMAIL_BACKEND
    lowered = backend.lower()
    if "console" in lowered:
        kind = "console"
    elif "smtp" in lowered:
        kind = "smtp"
    elif "locmem" in lowered:
        kind = "memory"
    elif "filebased" in lowered:
        kind = "file"
    elif "dummy" in lowered:
        kind = "dummy"
    else:
        kind = "other"
    info = {"backend": backend, "kind": kind, "from_email": settings.DEFAULT_FROM_EMAIL, "delivers": kind in ("smtp", "other")}
    if kind == "smtp":  # host details only; never the user name or password
        info.update(
            host=getattr(settings, "EMAIL_HOST", ""),
            port=getattr(settings, "EMAIL_PORT", None),
            use_tls=bool(getattr(settings, "EMAIL_USE_TLS", False)),
            use_ssl=bool(getattr(settings, "EMAIL_USE_SSL", False)),
        )
    return info


class ChannelsView(APIView):
    """Admin: which email / SMS / WhatsApp providers are active (no secrets)."""

    permission_classes = [HasRole(Role.ADMIN)]

    def get(self, request):
        return Response({"email": email_backend_info(), **channels.describe()})


class TestEmailView(APIView):
    """Admin: send a test email to yourself and report which backend handled it."""

    permission_classes = [HasRole(Role.ADMIN)]

    def post(self, request):
        info = email_backend_info()
        error = ""
        try:
            sent = send_email(
                request.user.email,
                f"[{request.tenant.name}] HRMS Portal test email",
                heading="Email delivery is working",
                greeting=f"Hello {request.user.first_name or 'there'},",
                paragraphs=[
                    "This is a test email from HRMS Portal. "
                    "If you can read it, email delivery is set up correctly."
                ],
                org=request.tenant.name,
                fail_silently=False,
            )
        except Exception as exc:  # SMTP auth / connection problems are reported, not raised
            log.warning("test email failed: %s", exc)
            sent, error = 0, f"{type(exc).__name__}: {exc}"[:300]
        return Response({"sent": bool(sent), "to": request.user.email, "error": error, **info})
