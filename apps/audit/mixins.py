"""Explicit audit logging for viewsets (clearer than signals, no hidden queries)."""

import logging

from django.db import models
from django.db.models.fields.files import FieldFile
from django.forms.models import model_to_dict

from apps.core.tenancy import get_current_tenant

log = logging.getLogger(__name__)

SENSITIVE = {"password", "account_number", "tax_id", "token"}


def _serializable(value):
    if isinstance(value, models.Model):
        return str(value.pk)
    if isinstance(value, FieldFile):
        return value.name or None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def snapshot(instance) -> dict:
    data = model_to_dict(instance, exclude=["tenant", "created_by"])
    return {k: ("***" if k in SENSITIVE else _serializable(v)) for k, v in data.items()}


def diff(before: dict, after: dict) -> dict:
    return {k: {"from": before.get(k), "to": after.get(k)} for k in after if before.get(k) != after.get(k)}


def record(request, action, instance, changes=None, object_repr=None):
    from .models import AuditLog

    tenant = get_current_tenant()
    if tenant is None:
        return
    try:
        AuditLog.objects.create(
            tenant=tenant,
            created_by=getattr(request, "user", None)
            if getattr(request, "user", None) and request.user.is_authenticated
            else None,
            action=action,
            model=instance._meta.label_lower if hasattr(instance, "_meta") else str(instance),
            object_id=str(getattr(instance, "pk", "")),
            object_repr=(object_repr or str(instance))[:255],
            changes=changes or {},
            ip_address=(
                request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")[0].strip()
                or request.META.get("REMOTE_ADDR")
            )
            if request
            else None,
            user_agent=(request.META.get("HTTP_USER_AGENT", "")[:255] if request else ""),
        )
    except Exception:  # auditing must never break the request
        log.exception("audit log failed")


class AuditMixin:
    """Add to a ModelViewSet to log create/update/destroy with field diffs."""

    audit_actions = True

    def perform_create(self, serializer):
        super().perform_create(serializer)
        if self.audit_actions:
            record(
                self.request, "create", serializer.instance, changes={"after": snapshot(serializer.instance)}
            )

    def perform_update(self, serializer):
        before = snapshot(serializer.instance)
        super().perform_update(serializer)
        if self.audit_actions:
            after = snapshot(serializer.instance)
            record(self.request, "update", serializer.instance, changes=diff(before, after))

    def perform_destroy(self, instance):
        repr_, before = str(instance), snapshot(instance)
        super().perform_destroy(instance)
        if self.audit_actions:
            record(self.request, "delete", instance, changes={"before": before}, object_repr=repr_)
