import tempfile

from .base import *  # noqa: F401,F403

# private uploads made by tests go to a throw-away folder, never the real private_media
STORAGES["private"] = {  # noqa: F405
    **STORAGES["private"],  # noqa: F405
    "OPTIONS": {**STORAGES["private"]["OPTIONS"], "location": tempfile.mkdtemp(prefix="hrms-private-test-")},  # noqa: F405
}

DEBUG = False
SECRET_KEY = "test-secret-key-that-is-long-enough-for-hmac-sha256-0123456789"
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
DATABASES["default"].pop("OPTIONS", None)  # noqa: F405  (no pool in tests)
REST_FRAMEWORK["DEFAULT_THROTTLE_CLASSES"] = []  # noqa: F405
REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"] = {  # noqa: F405
    k: None for k in ("anon", "user", "login", "signup", "tenant_lookup", "assistant")
}
API_ENCRYPTION_REQUIRED = False  # functional tests use plaintext; test_api_encryption covers the protocol
# Tests never reach a real model server or use a real key from .env (e.g. a Groq key).
HRMS["ASSISTANT"].update(  # noqa: F405
    ENABLED="false", BASE_URL="http://127.0.0.1:9/v1", API_KEY="test-key", MODEL="test-model"
)
