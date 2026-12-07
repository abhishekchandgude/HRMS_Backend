import io
import json
import logging

from django.conf import settings
from django.http import HttpResponse, JsonResponse

from . import crypto
from .tenancy import _current_tenant, activate_db_tenant

log = logging.getLogger(__name__)


class TenantContextMiddleware:
    """Guarantees the tenant context is clean before and after every request.

    The tenant itself is activated by `TenantJWTAuthentication` once the JWT
    has been validated; this middleware only guarantees that a worker thread
    never carries a tenant over to the next request.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = _current_tenant.set(None)
        try:
            return self.get_response(request)
        finally:
            _current_tenant.reset(token)
            try:
                activate_db_tenant(None)
            except Exception:  # connection may already be closed
                pass


class ApiEncryptionMiddleware:
    """Transparent end-to-end encryption of API request and response bodies.

    See `apps.core.crypto` for the protocol. Applies to paths under API_ENCRYPTION_PREFIX
    (default /api/v1/). Requests that present `X-Client-Key` get their body decrypted and
    their response encrypted. When API_ENCRYPTION_REQUIRED is on, requests without it are
    refused (except the public-key endpoint, which must stay readable).
    """

    HEADER_KEY = "HTTP_X_CLIENT_KEY"
    HEADER_ENC = "HTTP_X_ENCRYPTED"
    HEADER_CT = "HTTP_X_ORIGINAL_CONTENT_TYPE"

    def __init__(self, get_response):
        self.get_response = get_response

    # -- helpers --------------------------------------------------------------
    @staticmethod
    def _enabled():
        return getattr(settings, "API_ENCRYPTION_ENABLED", True)

    @staticmethod
    def _required():
        return getattr(settings, "API_ENCRYPTION_REQUIRED", False)

    @staticmethod
    def _prefix():
        return getattr(settings, "API_ENCRYPTION_PREFIX", "/api/v1/")

    @staticmethod
    def _exempt(path):
        exempt = getattr(settings, "API_ENCRYPTION_EXEMPT", ("/api/v1/crypto/",))
        return any(path.startswith(p) for p in exempt)

    @staticmethod
    def _error(detail, code, status=400):
        resp = JsonResponse({"detail": detail, "code": code}, status=status)
        resp["X-Encrypted"] = "0"
        return resp

    # -- main -----------------------------------------------------------------
    def __call__(self, request):
        path = request.path
        if not self._enabled() or not path.startswith(self._prefix()) or self._exempt(path):
            return self.get_response(request)

        client_key_b64 = request.META.get(self.HEADER_KEY)
        if not client_key_b64:
            if self._required() and request.method != "OPTIONS":
                return self._error("Encrypted transport is required for this API.", "encryption_required")
            return self.get_response(request)

        try:
            key = crypto.derive_shared_key(crypto.b64d(client_key_b64))
        except crypto.CryptoError as exc:
            return self._error(f"Bad client key: {exc}", "bad_client_key")

        # A POST without a body (e.g. "mark all read") carries no data, so there is nothing to decrypt.
        if (
            request.META.get(self.HEADER_ENC) == "1"
            and request.method not in ("GET", "HEAD", "OPTIONS")
            and request.body
        ):
            try:
                plain = crypto.decrypt_json(key, request.body)
            except crypto.CryptoError as exc:
                return self._error(f"Could not decrypt request: {exc}", "bad_encryption")
            self._replace_body(request, plain, request.META.get(self.HEADER_CT, "application/json"))

        response = self.get_response(request)
        return self._encrypt_response(response, key)

    @staticmethod
    def _replace_body(request, plain: bytes, content_type: str):
        request._body = plain
        request._stream = io.BytesIO(plain)
        request._read_started = False
        request.META["CONTENT_TYPE"] = content_type
        request.META["CONTENT_LENGTH"] = str(len(plain))
        request._set_content_type_params(request.META)
        # drop any cached parsed data (none expected this early, but be safe)
        for attr in ("_post", "_files"):
            if hasattr(request, attr):
                delattr(request, attr)

    @staticmethod
    def _encrypt_response(response, key: bytes):
        if getattr(response, "streaming", False):
            # Streaming bodies are not encrypted; none of our API views stream.
            response["X-Encrypted"] = "0"
            return response
        if not isinstance(response, HttpResponse):
            return response
        original_ct = response.get("Content-Type", "application/octet-stream")
        body = response.content
        response.content = json.dumps(crypto.encrypt(key, body), separators=(",", ":")).encode()
        # CommonMiddleware (inner) already stamped the plaintext length; fix it for the envelope.
        response["Content-Length"] = str(len(response.content))
        response["Content-Type"] = "application/json"
        response["X-Encrypted"] = "1"
        response["X-Original-Content-Type"] = original_ct
        return response
