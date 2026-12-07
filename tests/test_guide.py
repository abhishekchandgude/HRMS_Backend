"""First-login product tour: shown once per organisation, never again after finish/skip."""

from apps.accounts.models import Membership
from apps.core.permissions import Role

from .conftest import add_member, login, make_tenant


def test_guide_shown_until_completed(api, tenant_a):
    tenant, _ = tenant_a
    add_member(tenant, "new@acme.test", Role.EMPLOYEE)
    login(api, "new@acme.test")
    assert api.get("/api/v1/auth/me/").data["show_guide"] is True

    r = api.post("/api/v1/auth/guide/complete/")
    assert r.status_code == 200 and r.data["show_guide"] is False
    assert api.get("/api/v1/auth/me/").data["show_guide"] is False

    # signing in again (new session) does not bring it back
    login(api, "new@acme.test")
    assert api.get("/api/v1/auth/me/").data["show_guide"] is False

    # completing twice keeps the first timestamp
    first = Membership.objects.get(user__email="new@acme.test").guide_completed_at
    api.post("/api/v1/auth/guide/complete/")
    assert Membership.objects.get(user__email="new@acme.test").guide_completed_at == first


def test_guide_is_per_organisation(api, tenant_a):
    tenant, _ = tenant_a
    user, _ = add_member(tenant, "multi@acme.test", Role.EMPLOYEE)
    other, _ = make_tenant("Globex Inc", "globex")
    Membership.objects.create(user=user, tenant=other, role=Role.EMPLOYEE)

    login(api, "multi@acme.test")
    api.post("/api/v1/auth/guide/complete/")
    assert api.get("/api/v1/auth/me/").data["show_guide"] is False

    r = api.post("/api/v1/auth/switch-tenant/", {"tenant_id": str(other.id)}, format="json")
    assert r.status_code == 200, r.content
    api.credentials(HTTP_AUTHORIZATION=f"Bearer {r.data['access']}")
    assert api.get("/api/v1/auth/me/").data["show_guide"] is True


def test_guide_complete_requires_auth(api, db):
    assert api.post("/api/v1/auth/guide/complete/").status_code == 401
