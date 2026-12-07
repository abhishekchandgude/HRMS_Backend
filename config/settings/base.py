"""Base settings shared by every environment."""

from datetime import timedelta
from pathlib import Path

import environ

BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env(
    DEBUG=(bool, False),
    ALLOWED_HOSTS=(list, ["localhost", "127.0.0.1"]),
    CORS_ALLOWED_ORIGINS=(list, ["http://localhost:5173", "http://localhost:8080"]),
    DATABASE_URL=(str, "postgres://hrms_app:hrms_app@localhost:5432/hrms"),
    REDIS_URL=(str, ""),  # empty -> in-process cache, no Redis needed
    CELERY_BROKER_URL=(str, ""),  # empty -> tasks run inline (eager), no broker needed
    EMAIL_URL=(str, "consolemail://"),
    DEFAULT_FROM_EMAIL=(str, "HRMS <no-reply@hrms.local>"),
    FRONTEND_URL=(str, "http://localhost:5173"),
    JWT_ACCESS_MINUTES=(int, 30),
    JWT_REFRESH_DAYS=(int, 7),
    MEDIA_ROOT=(str, str(BASE_DIR / "media")),
    # documents, receipts, attachments, resumes: never served by URL, only via API download actions
    PRIVATE_MEDIA_ROOT=(str, str(BASE_DIR / "private_media")),
    DB_CONN_POOL=(bool, True),
    API_ENCRYPTION_ENABLED=(bool, True),
    API_ENCRYPTION_REQUIRED=(bool, True),
    API_CRYPTO_PRIVATE_KEY=(str, ""),
    ASSISTANT_ENABLED=(str, "auto"),  # auto = on when the model server answers; true/false to force
    ASSISTANT_BASE_URL=(str, "https://api.groq.com/openai/v1"),  # any OpenAI-compatible API
    ASSISTANT_API_KEY=(str, ""),  # Groq key; without one the assistant stays hidden
    ASSISTANT_MODEL=(str, "openai/gpt-oss-120b"),
    # SMS / WhatsApp alerts: "console" only logs; "twilio" sends through the Twilio REST API
    SMS_PROVIDER=(str, "console"),
    WHATSAPP_PROVIDER=(str, "console"),
    TWILIO_ACCOUNT_SID=(str, ""),
    TWILIO_AUTH_TOKEN=(str, ""),
    TWILIO_SMS_FROM=(str, ""),
    TWILIO_WHATSAPP_FROM=(str, ""),
    SMS_DEFAULT_COUNTRY_CODE=(str, ""),  # e.g. +91: prefixed to numbers saved without one
    NOTIFICATION_IMPORTANT_KINDS=(list, ["security", "payroll"]),  # kinds that may go out by SMS/WhatsApp
)
environ.Env.read_env(BASE_DIR / ".env")

SECRET_KEY = env("SECRET_KEY", default="dev-insecure-change-me")
DEBUG = env("DEBUG")
ALLOWED_HOSTS = env("ALLOWED_HOSTS")
FRONTEND_URL = env("FRONTEND_URL")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # third party
    "rest_framework",
    "rest_framework_simplejwt.token_blacklist",
    "django_filters",
    "drf_spectacular",
    "corsheaders",
    # project
    "apps.core",
    "apps.tenants",
    "apps.accounts",
    "apps.organization",
    "apps.employees",
    "apps.attendance",
    "apps.leave",
    "apps.notifications",
    "apps.audit",
    "apps.reports",
    "apps.dashboard",
    "apps.assistant",
    "apps.payroll",
    "apps.lifecycle",
    "apps.assets",
    "apps.expenses",
    "apps.helpdesk",
    "apps.announcements",
    "apps.performance",
    "apps.recruitment",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "apps.core.middleware.ApiEncryptionMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "apps.core.middleware.TenantContextMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

# --- Database -------------------------------------------------------------
DATABASES = {"default": env.db("DATABASE_URL")}
DATABASES["default"]["ENGINE"] = "django.db.backends.postgresql"
DATABASES["default"]["ATOMIC_REQUESTS"] = True  # one transaction per request -> SET LOCAL for RLS
if env("DB_CONN_POOL"):
    DATABASES["default"]["OPTIONS"] = {"pool": {"min_size": 2, "max_size": 20, "timeout": 10}}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --- Auth -----------------------------------------------------------------
AUTH_USER_MODEL = "accounts.User"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 8}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# --- I18N -----------------------------------------------------------------
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

# --- Static / media -------------------------------------------------------
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "/media/"  # public files only: avatars and company logos
MEDIA_ROOT = env("MEDIA_ROOT")
PRIVATE_MEDIA_ROOT = env("PRIVATE_MEDIA_ROOT")  # see apps/core/files.py
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "private": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
        "OPTIONS": {"location": PRIVATE_MEDIA_ROOT, "base_url": "/private-files-are-not-served/"},
    },
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
FILE_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024

# --- Cache ----------------------------------------------------------------
REDIS_URL = env("REDIS_URL")
if REDIS_URL:
    CACHES = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": REDIS_URL,
            "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
            "KEY_PREFIX": "hrms",
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "hrms",
            "KEY_PREFIX": "hrms",
        }
    }

# --- Celery ---------------------------------------------------------------
# Without a broker (default for local dev) Celery runs every task inline, synchronously.
# Scheduled jobs are also exposed as management commands (close_attendance, accrue_leave)
# so they can be run from Windows Task Scheduler / cron without a Celery beat process.
CELERY_BROKER_URL = env("CELERY_BROKER_URL") or "memory://"
CELERY_RESULT_BACKEND = REDIS_URL or None
CELERY_TASK_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TIMEZONE = TIME_ZONE
CELERY_TASK_ALWAYS_EAGER = not env("CELERY_BROKER_URL")
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_BEAT_SCHEDULE = {
    "close-attendance-day": {
        "task": "apps.attendance.tasks.close_attendance_for_all_tenants",
        "schedule": 60 * 60,  # hourly; task itself only closes days that have ended in the tenant TZ
    },
    "monthly-leave-accrual": {
        "task": "apps.leave.tasks.run_monthly_accrual_for_all_tenants",
        "schedule": 60 * 60 * 6,
    },
}

# --- Email ----------------------------------------------------------------
vars().update(env.email_url("EMAIL_URL"))
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL")

# --- CORS -----------------------------------------------------------------
CORS_ALLOWED_ORIGINS = env("CORS_ALLOWED_ORIGINS")
CORS_ALLOW_CREDENTIALS = True
CORS_ALLOW_HEADERS = [
    "accept",
    "authorization",
    "content-type",
    "x-requested-with",
    "x-tenant-id",
    "x-client-key",
    "x-encrypted",
    "x-original-content-type",
]
CORS_EXPOSE_HEADERS = ["X-Encrypted", "X-Original-Content-Type", "Content-Disposition"]

# --- DRF ------------------------------------------------------------------
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["apps.accounts.authentication.TenantJWTAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_PAGINATION_CLASS": "apps.core.pagination.StandardPagination",
    "PAGE_SIZE": 25,
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "EXCEPTION_HANDLER": "apps.core.exceptions.api_exception_handler",
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.AnonRateThrottle",
        "rest_framework.throttling.UserRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "anon": "60/min",
        "user": "600/min",
        "login": "10/min",
        "signup": "10/hour",
        "tenant_lookup": "20/min",  # company codes are guessable; keep guessing slow
        "assistant": "30/min",
    },
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "TEST_REQUEST_DEFAULT_FORMAT": "json",
    "URL_FORMAT_OVERRIDE": None,
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=env("JWT_ACCESS_MINUTES")),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=env("JWT_REFRESH_DAYS")),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "UPDATE_LAST_LOGIN": True,
    "AUTH_HEADER_TYPES": ("Bearer",),
    "USER_ID_FIELD": "id",
    "USER_ID_CLAIM": "user_id",
}

SPECTACULAR_SETTINGS = {
    "TITLE": "HRMS API",
    "DESCRIPTION": "Multi-tenant HRMS: organisation, employees, attendance and leave.",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,
    "SCHEMA_PATH_PREFIX": r"/api/v1",
}

# --- Logging --------------------------------------------------------------
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"std": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "std"}},
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {"django.request": {"level": "WARNING"}},
}

# --- End-to-end API payload encryption (see apps.core.crypto) ------------
API_ENCRYPTION_ENABLED = env("API_ENCRYPTION_ENABLED")
API_ENCRYPTION_REQUIRED = env("API_ENCRYPTION_REQUIRED")  # refuse plaintext calls under /api/v1/
API_ENCRYPTION_PREFIX = "/api/v1/"
API_ENCRYPTION_EXEMPT = ("/api/v1/crypto/",)
API_CRYPTO_PRIVATE_KEY = env("API_CRYPTO_PRIVATE_KEY")  # base64 PKCS8; empty = derived from SECRET_KEY

# --- Project --------------------------------------------------------------
HRMS = {
    "INVITATION_EXPIRY_DAYS": 7,
    "PASSWORD_RESET_EXPIRY_HOURS": 2,
    "MAX_EXPORT_ROWS": 20000,
    # In-portal AI assistant: Groq (openai/gpt-oss-120b) through its OpenAI-compatible API.
    # ENABLED "auto" shows the widget only while the API answers with the configured key.
    "ASSISTANT": {
        "ENABLED": env("ASSISTANT_ENABLED"),
        "BASE_URL": env("ASSISTANT_BASE_URL"),
        "API_KEY": env("ASSISTANT_API_KEY"),
        "MODEL": env("ASSISTANT_MODEL"),
        "MAX_TOKENS": 1024,
        "MAX_TOOL_ROUNDS": 6,
        "TIMEOUT_SECONDS": 120,
    },
}

# --- Notification channels (apps.notifications.channels) -----------------
# Under Django's test environment the providers are always forced to "console".
NOTIFICATION_CHANNELS = {
    "SMS_PROVIDER": env("SMS_PROVIDER").lower(),
    "WHATSAPP_PROVIDER": env("WHATSAPP_PROVIDER").lower(),
    "TWILIO_ACCOUNT_SID": env("TWILIO_ACCOUNT_SID"),
    "TWILIO_AUTH_TOKEN": env("TWILIO_AUTH_TOKEN"),
    "TWILIO_SMS_FROM": env("TWILIO_SMS_FROM"),
    "TWILIO_WHATSAPP_FROM": env("TWILIO_WHATSAPP_FROM"),
    "DEFAULT_COUNTRY_CODE": env("SMS_DEFAULT_COUNTRY_CODE"),
    "IMPORTANT_KINDS": env("NOTIFICATION_IMPORTANT_KINDS"),
    "TIMEOUT_SECONDS": 10,
}

# --- Account security (apps.accounts.security) ---------------------------
HRMS_SECURITY = {
    "MFA_TOKEN_MAX_AGE": 300,  # seconds between the password step and the 2FA code
    "MFA_TOKEN_MAX_FAILURES": 5,  # wrong codes before the password step must be repeated
    "SESSION_REVOKED_CACHE_SECONDS": 30,  # how long a revoked-session check is cached per process
}
