"""Smoke test: every GET endpoint in the API schema, as every role, against the demo data.

Fails on any server error (5xx). A 4xx is fine (e.g. 403 for a role that may not see a page),
but every endpoint the dashboard relies on must answer 200 for the roles that use it.
"""

import re

import pytest
from django.core.management import call_command
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APIClient

from apps.accounts.models import User

pytestmark = pytest.mark.django_db

PASSWORD = "Demo@12345"
ROLES = {
    "admin": "admin@acme.demo",
    "hr": "hr@acme.demo",
    "manager": "manager@acme.demo",
    "employee": "dev1@acme.demo",
}
# Endpoints that are not plain JSON reads or need extra setup; covered by their own tests.
SKIP = (
    "/api/v1/auth/",  # login/refresh/2FA flows
    "/api/v1/assistant/chat",  # calls an external model
)


@pytest.fixture
def demo(db):
    call_command("seed_demo", verbosity=0)
    User.objects.create_superuser(email="root@platform.test", password=PASSWORD, first_name="Root")


def client_for(email):
    c = APIClient(raise_request_exception=False)  # record a 500 and keep going
    r = c.post("/api/v1/auth/login/", {"email": email, "password": PASSWORD}, format="json")
    assert r.status_code == 200, (email, r.content)
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {r.data['access']}")
    return c


def get_paths():
    schema = SchemaGenerator().get_schema(request=None, public=True)
    return sorted(p for p, ops in schema["paths"].items() if "get" in ops and not p.startswith(SKIP))


def first_id(client, list_path):
    r = client.get(list_path)
    if r.status_code != 200:
        return None
    rows = r.data.get("results", r.data) if isinstance(r.data, dict) else r.data
    if isinstance(rows, list) and rows and isinstance(rows[0], dict):
        return rows[0].get("id")
    return None


def resolve(client, path):
    """Fill a single {param} from the parent list; skip deeper nesting."""
    params = re.findall(r"\{[^}]+\}", path)
    if not params:
        return path
    if len(params) > 1:
        return None
    parent = path[: path.index(params[0])]
    pk = first_id(client, parent)
    return path.replace(params[0], str(pk)) if pk else None


def test_every_get_endpoint_answers_without_server_error(demo):
    paths = get_paths()
    assert len(paths) > 50
    failures = []
    for role, email in {**ROLES, "superadmin": "root@platform.test"}.items():
        client = client_for(email)
        for path in paths:
            url = resolve(client, path)
            if url is None:
                continue
            r = client.get(url)
            if r.status_code >= 500:
                failures.append(f"{role:10} {r.status_code} GET {url}")
    assert not failures, "Server errors:\n" + "\n".join(failures)


DASHBOARD_ENDPOINTS = [
    "/api/v1/dashboard/summary/",
    "/api/v1/auth/me/",
    "/api/v1/notifications/",
    "/api/v1/assistant/status/",
]


@pytest.mark.parametrize("role", list(ROLES))
def test_dashboard_endpoints_work_for_every_company_role(demo, role):
    client = client_for(ROLES[role])
    for url in DASHBOARD_ENDPOINTS:
        r = client.get(url)
        assert r.status_code == 200, (role, url, r.status_code, r.content[:300])
    summary = client.get("/api/v1/dashboard/summary/").data
    assert summary["role"] == role and summary["employee"] is not None
    assert "attendance_today" in summary and "upcoming_holidays" in summary
    if role in ("admin", "hr"):
        assert summary["org"]["headcount"] > 0 and summary["attendance_trend"]
    if role in ("admin", "hr", "manager"):
        assert "pending_approvals" in summary and "team_today" in summary


def test_platform_dashboard_endpoints_for_superadmin(demo):
    client = client_for("root@platform.test")
    for url in (
        "/api/v1/platform/stats/",
        "/api/v1/platform/companies/",
        "/api/v1/platform/users/",
        "/api/v1/auth/me/",
    ):
        r = client.get(url)
        assert r.status_code == 200, (url, r.status_code, r.content[:300])


def test_attendance_monthly_summary_totals(demo):
    """Regression: aggregate aliases clashed with model field names and the endpoint crashed."""
    from datetime import timedelta

    from django.utils import timezone

    day = timezone.localdate() - timedelta(days=15)  # demo attendance covers the past 30 days
    client = client_for(ROLES["hr"])
    r = client.get("/api/v1/attendance/records/summary/", {"year": day.year, "month": day.month})
    assert r.status_code == 200, r.content[:300]
    rows = r.data["results"]
    assert rows and all("overtime_pending_minutes" in row for row in rows)
    assert sum(row["worked_minutes"] for row in rows) > 0
    assert sum(row["present"] for row in rows) > 0
