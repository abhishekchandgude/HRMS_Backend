import logging

from django.core.exceptions import PermissionDenied
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError
from django.http import Http404
from rest_framework import exceptions, status
from rest_framework.response import Response
from rest_framework.views import exception_handler

from .tenancy import TenantContextError

log = logging.getLogger(__name__)


def api_exception_handler(exc, context):
    """Uniform error envelope: {"detail": str, "errors": {field: [msg]}, "code": str}."""
    if isinstance(exc, DjangoValidationError):
        exc = exceptions.ValidationError(
            detail=exc.message_dict if hasattr(exc, "message_dict") else exc.messages
        )
    if isinstance(exc, TenantContextError):
        exc = exceptions.PermissionDenied("No active organisation for this request.")
    if isinstance(exc, IntegrityError):
        log.warning("IntegrityError: %s", exc)
        return Response(
            {"detail": "This record conflicts with an existing one.", "code": "conflict"},
            status=status.HTTP_409_CONFLICT,
        )

    response = exception_handler(exc, context)
    if response is None:
        return None

    data = response.data
    detail = getattr(exc, "detail", None)
    code = getattr(detail, "code", None) if isinstance(detail, str) else None
    payload = {"code": code or getattr(exc, "default_code", "error")}
    if isinstance(exc, exceptions.ValidationError):
        if isinstance(data, dict):
            payload["detail"] = "Validation failed."
            payload["errors"] = data
        else:
            payload["detail"] = data[0] if isinstance(data, list) and data else "Validation failed."
            payload["errors"] = {"non_field_errors": data}
    elif isinstance(data, dict) and "detail" in data:
        payload["detail"] = data["detail"]
    elif isinstance(exc, (Http404, PermissionDenied)):
        payload["detail"] = str(exc) or "Not found."
    else:
        payload["detail"] = data
    response.data = payload
    return response
