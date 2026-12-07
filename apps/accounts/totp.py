"""Time-based one-time passwords (RFC 6238 over RFC 4226 HOTP), standard library only.

30 second steps, 6 digits, HMAC-SHA1: the defaults every authenticator app
(Google Authenticator, Microsoft Authenticator, 1Password, ...) uses.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote, urlencode

STEP_SECONDS = 30
DIGITS = 6
WINDOW = 1  # accept the previous and the next step to absorb clock drift
RECOVERY_CODE_COUNT = 10
_RECOVERY_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i


def generate_secret(nbytes: int = 20) -> str:
    """Random base32 secret (160 bits, as RFC 4226 recommends), without padding."""
    return base64.b32encode(secrets.token_bytes(nbytes)).decode("ascii").rstrip("=")


def _key(secret: str) -> bytes:
    cleaned = secret.replace(" ", "").upper()
    return base64.b32decode(cleaned + "=" * (-len(cleaned) % 8))


def hotp(key: bytes, counter: int, digits: int = DIGITS) -> str:
    """RFC 4226 HOTP value for a raw key and counter."""
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(code % (10**digits)).zfill(digits)


def time_step(at: float | None = None) -> int:
    return int((time.time() if at is None else at) // STEP_SECONDS)


def totp(secret: str, at: float | None = None) -> str:
    return hotp(_key(secret), time_step(at))


def normalize_code(code) -> str:
    return "".join(ch for ch in str(code or "") if ch.isdigit())


def verify(secret: str, code, *, at: float | None = None, last_step: int | None = None) -> int | None:
    """Return the matched time step when `code` is valid, else None.

    Codes from one step either side are accepted. A step that is not newer than
    `last_step` (the last code the user successfully used) is refused, so a code
    can never be replayed within its validity window.
    """
    code = normalize_code(code)
    if not secret or len(code) != DIGITS:
        return None
    try:
        key = _key(secret)
    except (ValueError, TypeError):
        return None
    current = time_step(at)
    for step in range(current - WINDOW, current + WINDOW + 1):
        if last_step is not None and step <= last_step:
            continue
        if hmac.compare_digest(hotp(key, step), code):
            return step
    return None


def provisioning_uri(secret: str, account: str, issuer: str) -> str:
    """otpauth:// URI understood by authenticator apps (also what a QR code would encode)."""
    label = quote(f"{issuer}:{account}", safe="@")
    query = urlencode(
        {"secret": secret, "issuer": issuer, "algorithm": "SHA1", "digits": DIGITS, "period": STEP_SECONDS},
        quote_via=quote,
    )
    return f"otpauth://totp/{label}?{query}"


# ---------------------------------------------------------------- recovery codes
def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> list[str]:
    def one():
        raw = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(10))
        return f"{raw[:5]}-{raw[5:]}"

    return [one() for _ in range(count)]


def normalize_recovery_code(code) -> str:
    return "".join(ch for ch in str(code or "").lower() if ch.isalnum())


def hash_recovery_code(code) -> str:
    """Recovery codes are 50-bit random strings, so a plain SHA-256 is enough (no slow KDF)."""
    return hashlib.sha256(normalize_recovery_code(code).encode()).hexdigest()
