"""Request-scoped tenant context.

The active tenant lives in a ContextVar so it is isolated per thread (WSGI) and
per task (ASGI/asyncio). `TenantManager` reads it to scope every query, and
`activate_db_tenant` pushes it into PostgreSQL (`app.tenant_id`) so row-level
security policies see the same value.
"""

from __future__ import annotations

import contextvars
from contextlib import contextmanager

from django.db import connection

_current_tenant: contextvars.ContextVar = contextvars.ContextVar("hrms_current_tenant", default=None)


class TenantContextError(RuntimeError):
    """Raised when tenant-scoped data is touched without an active tenant."""


def get_current_tenant():
    return _current_tenant.get()


def get_current_tenant_id():
    tenant = _current_tenant.get()
    return tenant.id if tenant is not None else None


def require_current_tenant():
    tenant = _current_tenant.get()
    if tenant is None:
        raise TenantContextError("No active tenant in context")
    return tenant


def set_current_tenant(tenant):
    """Set tenant in Python context and in the DB session. Returns a reset token."""
    token = _current_tenant.set(tenant)
    activate_db_tenant(tenant)
    return token


def reset_current_tenant(token):
    _current_tenant.reset(token)
    activate_db_tenant(None)


def activate_db_tenant(tenant):
    """Expose the tenant id to PostgreSQL for RLS policies.

    Inside a transaction `SET LOCAL` is used so the value dies with the
    transaction (safe with connection pooling). Outside one we fall back to a
    session-level setting that is cleared again on reset.
    """
    if connection.vendor != "postgresql":
        return
    value = str(tenant.id) if tenant is not None else ""
    local = "true" if connection.in_atomic_block else "false"
    with connection.cursor() as cur:
        cur.execute("SELECT set_config('app.tenant_id', %s, %s)", [value, local == "true"])


@contextmanager
def tenant_context(tenant):
    """Run a block as the given tenant (used by Celery tasks, commands, tests)."""
    token = set_current_tenant(tenant)
    try:
        yield tenant
    finally:
        reset_current_tenant(token)


@contextmanager
def no_tenant():
    """Explicitly run with no tenant (platform-level code)."""
    token = _current_tenant.set(None)
    activate_db_tenant(None)
    try:
        yield
    finally:
        _current_tenant.reset(token)
