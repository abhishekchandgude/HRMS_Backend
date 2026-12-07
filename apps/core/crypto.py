"""End-to-end API payload encryption.

Protocol (ECIES-style, stateless on the server):

1. The client fetches the server's static P-256 public key (``GET /api/v1/crypto/public-key/``).
2. The client generates an ephemeral P-256 key pair, performs ECDH with the server key and
   derives a 256-bit AES-GCM key with HKDF-SHA256
   (``salt = b"hrms-api-v1"``, ``info = client_pub || server_pub``).
3. Every request carries ``X-Client-Key`` (client public key, base64 raw point) and
   ``X-Encrypted: 1``. Bodies are sent as ``{"iv": b64, "data": b64}`` (12-byte IV,
   ciphertext || 16-byte tag) with ``X-Original-Content-Type`` naming the real content type,
   so JSON *and* multipart uploads are covered. Responses use the same envelope.

The server derives the same key per request (cached briefly per client key), so no session
state is needed and any number of worker processes can serve the same client.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from functools import lru_cache

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.core.cache import cache

ALG = "ECDH-P256+HKDF-SHA256+AES-256-GCM"
HKDF_SALT = b"hrms-api-v1"
CURVE = ec.SECP256R1()


class CryptoError(ValueError):
    pass


def b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def b64d(text: str) -> bytes:
    try:
        return base64.b64decode(text, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise CryptoError("invalid base64") from exc


# ------------------------------------------------------------------ server key
@lru_cache(maxsize=1)
def server_private_key() -> ec.EllipticCurvePrivateKey:
    """Static server key. From API_CRYPTO_PRIVATE_KEY (base64 PKCS8 DER) or derived from SECRET_KEY."""
    raw = getattr(settings, "API_CRYPTO_PRIVATE_KEY", "") or ""
    if raw:
        key = serialization.load_der_private_key(base64.b64decode(raw), password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            raise CryptoError("API_CRYPTO_PRIVATE_KEY is not an EC key")
        return key
    # Deterministic fallback so dev/test need no extra configuration.
    scalar = int.from_bytes(hashlib.sha256(b"hrms-api-key:" + settings.SECRET_KEY.encode()).digest(), "big")
    order = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
    return ec.derive_private_key(scalar % (order - 1) + 1, CURVE)


def server_public_key_raw() -> bytes:
    return server_private_key().public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


def generate_private_key_b64() -> str:
    """For `manage.py generate_api_key`: a fresh key to put in API_CRYPTO_PRIVATE_KEY."""
    key = ec.generate_private_key(CURVE)
    der = key.private_bytes(
        serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return b64e(der)


# ------------------------------------------------------------------ key agreement
def derive_shared_key(client_pub_raw: bytes) -> bytes:
    if len(client_pub_raw) != 65 or client_pub_raw[0] != 4:
        raise CryptoError("client key must be an uncompressed P-256 point")
    cache_key = "apikey:" + hashlib.sha256(client_pub_raw).hexdigest()
    cached = cache.get(cache_key)
    if cached:
        return cached
    try:
        client_pub = ec.EllipticCurvePublicKey.from_encoded_point(CURVE, client_pub_raw)
    except Exception as exc:  # noqa: BLE001
        raise CryptoError("invalid client public key") from exc
    shared = server_private_key().exchange(ec.ECDH(), client_pub)
    key = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=HKDF_SALT, info=client_pub_raw + server_public_key_raw()
    ).derive(shared)
    cache.set(cache_key, key, 15 * 60)
    return key


# ------------------------------------------------------------------ envelope
def encrypt(key: bytes, plaintext: bytes) -> dict:
    iv = os.urandom(12)
    data = AESGCM(key).encrypt(iv, plaintext, None)
    return {"iv": b64e(iv), "data": b64e(data)}


def decrypt(key: bytes, envelope: dict) -> bytes:
    if not isinstance(envelope, dict) or "iv" not in envelope or "data" not in envelope:
        raise CryptoError("envelope must contain iv and data")
    iv, data = b64d(envelope["iv"]), b64d(envelope["data"])
    if len(iv) != 12:
        raise CryptoError("iv must be 12 bytes")
    try:
        return AESGCM(key).decrypt(iv, data, None)
    except Exception as exc:  # noqa: BLE001
        raise CryptoError("decryption failed") from exc


def encrypt_json(key: bytes, plaintext: bytes) -> bytes:
    return json.dumps(encrypt(key, plaintext), separators=(",", ":")).encode()


def decrypt_json(key: bytes, body: bytes) -> bytes:
    try:
        envelope = json.loads(body or b"{}")
    except ValueError as exc:
        raise CryptoError("body is not a JSON envelope") from exc
    return decrypt(key, envelope)
