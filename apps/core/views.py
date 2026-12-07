from django.conf import settings
from django.db import connection
from django.http import JsonResponse
from django.views.decorators.http import require_GET

from . import crypto


def health(request):
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT 1")
        db = "ok"
    except Exception as exc:  # pragma: no cover
        db = f"error: {exc}"
    return JsonResponse({"status": "ok", "database": db})


@require_GET
def crypto_public_key(request):
    """Server public key for the end-to-end API encryption handshake (always plaintext)."""
    return JsonResponse(
        {
            "alg": crypto.ALG,
            "key": crypto.b64e(crypto.server_public_key_raw()),
            "required": bool(getattr(settings, "API_ENCRYPTION_REQUIRED", False)),
            "enabled": bool(getattr(settings, "API_ENCRYPTION_ENABLED", True)),
        }
    )
