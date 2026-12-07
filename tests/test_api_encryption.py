"""End-to-end API encryption: a Python client speaking the browser protocol."""

import base64
import json

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.test import APIClient

from apps.core import crypto

pytestmark = pytest.mark.django_db


class EncryptedClient:
    """Minimal client implementing the browser side of the protocol."""

    def __init__(self):
        self.api = APIClient()
        info = self.api.get("/api/v1/crypto/public-key/").json()
        assert info["alg"] == crypto.ALG
        server_pub_raw = base64.b64decode(info["key"])
        self.priv = ec.generate_private_key(ec.SECP256R1())
        self.pub_raw = self.priv.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        shared = self.priv.exchange(
            ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), server_pub_raw)
        )
        self.key = HKDF(
            algorithm=hashes.SHA256(), length=32, salt=crypto.HKDF_SALT, info=self.pub_raw + server_pub_raw
        ).derive(shared)
        self.token = None

    def _headers(self, extra=None):
        h = {"HTTP_X_CLIENT_KEY": crypto.b64e(self.pub_raw), "HTTP_X_ENCRYPTED": "1"}
        if self.token:
            h["HTTP_AUTHORIZATION"] = f"Bearer {self.token}"
        h.update(extra or {})
        return h

    def _open(self, response):
        assert response["X-Encrypted"] == "1", response.content
        if response.has_header("Content-Length"):
            assert int(response["Content-Length"]) == len(response.content), "Content-Length must match envelope"
        env = json.loads(response.content)
        plain = AESGCM(self.key).decrypt(crypto.b64d(env["iv"]), crypto.b64d(env["data"]), None)
        ct = response["X-Original-Content-Type"]
        return (json.loads(plain) if "json" in ct else plain), ct

    def get(self, path):
        r = self.api.get(path, **self._headers())
        return r.status_code, *self._open(r)

    def post_json(self, path, body):
        env = crypto.encrypt(self.key, json.dumps(body).encode())
        r = self.api.generic(
            "POST", path, json.dumps(env), content_type="application/json",
            **self._headers({"HTTP_X_ORIGINAL_CONTENT_TYPE": "application/json"}),
        )
        return r.status_code, *self._open(r)

    def post_multipart(self, path, fields: dict, file_field: str, upload: SimpleUploadedFile):
        boundary = "----hrmsBoundary123"
        parts = []
        for k, v in fields.items():
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; filename=\"{upload.name}\"\r\n"
            f"Content-Type: {upload.content_type}\r\n\r\n".encode() + upload.read() + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode())
        raw = b"".join(parts)
        env = crypto.encrypt(self.key, raw)
        r = self.api.generic(
            "POST", path, json.dumps(env), content_type="application/json",
            **self._headers({"HTTP_X_ORIGINAL_CONTENT_TYPE": f"multipart/form-data; boundary={boundary}"}),
        )
        return r.status_code, *self._open(r)


def test_public_key_endpoint_is_plaintext_and_stable():
    api = APIClient()
    a = api.get("/api/v1/crypto/public-key/")
    b = api.get("/api/v1/crypto/public-key/")
    assert a.status_code == 200 and a.get("X-Encrypted") != "1"
    assert a.json()["key"] == b.json()["key"]
    assert len(base64.b64decode(a.json()["key"])) == 65


def test_encrypted_login_and_json_roundtrip(tenant_a):
    ta, admin = tenant_a
    c = EncryptedClient()
    status, data, ct = c.post_json("/api/v1/auth/login/", {"email": admin.email, "password": "Passw0rd!xyz"})
    assert status == 200, data
    assert "json" in ct and data["access"] and data["tenant"]["slug"] == "acme"
    c.token = data["access"]
    status, me, _ = c.get("/api/v1/auth/me/")
    assert status == 200 and me["email"] == admin.email
    status, dept, _ = c.post_json("/api/v1/org/departments/", {"name": "Crypto"})
    assert status == 201 and dept["name"] == "Crypto"
    # errors are encrypted too, with status codes preserved
    status, err, _ = c.post_json("/api/v1/org/departments/", {"name": "Crypto"})
    assert status == 409 and err["code"] == "conflict"


def test_encrypted_multipart_upload_and_binary_response(tenant_a):
    ta, admin = tenant_a
    c = EncryptedClient()
    status, data, _ = c.post_json("/api/v1/auth/login/", {"email": admin.email, "password": "Passw0rd!xyz"})
    c.token = data["access"]
    csv = b"employee_code,first_name,last_name\nE900,Enc,Rypted\n"
    status, res, _ = c.post_multipart(
        "/api/v1/employees/import/", {}, "file", SimpleUploadedFile("e.csv", csv, content_type="text/csv")
    )
    assert status == 200, res
    assert res["created"] == 1
    # xlsx report comes back encrypted with its original content type announced
    status, blob, ct = c.get("/api/v1/reports/employees/?export=xlsx")
    assert status == 200 and ct.startswith("application/vnd.openxmlformats") and blob[:2] == b"PK"


def test_wrong_key_or_tampered_body_is_rejected(tenant_a):
    ta, admin = tenant_a
    c = EncryptedClient()
    env = crypto.encrypt(c.key, json.dumps({"email": admin.email, "password": "Passw0rd!xyz"}).encode())
    env["data"] = crypto.b64e(bytes([b ^ 1 for b in crypto.b64d(env["data"])]))  # flip bits
    r = c.api.generic("POST", "/api/v1/auth/login/", json.dumps(env), content_type="application/json", **c._headers())
    assert r.status_code == 400 and r.json()["code"] == "bad_encryption"
    r = c.api.get("/api/v1/auth/me/", HTTP_X_CLIENT_KEY="bm90LWEta2V5")
    assert r.status_code == 400 and r.json()["code"] == "bad_client_key"


@override_settings(API_ENCRYPTION_REQUIRED=True)
def test_plaintext_refused_when_required(tenant_a):
    ta, admin = tenant_a
    api = APIClient()
    r = api.post("/api/v1/auth/login/", {"email": admin.email, "password": "Passw0rd!xyz"}, format="json")
    assert r.status_code == 400 and r.json()["code"] == "encryption_required"
    assert api.get("/api/v1/crypto/public-key/").status_code == 200  # handshake stays open
    assert api.get("/api/health/").status_code == 200  # outside the API prefix
    c = EncryptedClient()
    status, data, _ = c.post_json("/api/v1/auth/login/", {"email": admin.email, "password": "Passw0rd!xyz"})
    assert status == 200 and data["access"]


def test_bodyless_encrypted_post_is_accepted(tenant_a):
    """The browser marks every request X-Encrypted: 1; a POST without a body has nothing to decrypt."""
    ta, admin = tenant_a
    c = EncryptedClient()
    status, data, _ = c.post_json("/api/v1/auth/login/", {"email": admin.email, "password": "Passw0rd!xyz"})
    c.token = data["access"]
    for path in ("/api/v1/auth/guide/complete/", "/api/v1/notifications/read-all/"):
        r = c.api.post(path, **c._headers())
        status, body, _ = r.status_code, *c._open(r)
        assert status == 200, (path, body)
