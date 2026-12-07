"""Assets: inventory, assign/return, visibility, employee requests, exit blocker."""

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.notifications.models import Notification

from .conftest import add_member, login

pytestmark = pytest.mark.django_db

BASE = "/api/v1/assets"


@pytest.fixture
def org(tenant_a):
    tenant, admin = tenant_a
    add_member(tenant, "hr@acme.test", Role.HR, first="Hana")
    _, mgr = add_member(tenant, "mgr@acme.test", Role.MANAGER, first="Max")
    _, emp = add_member(tenant, "emp@acme.test", Role.EMPLOYEE, first="Eve", manager=mgr)
    _, other = add_member(tenant, "other@acme.test", Role.EMPLOYEE, first="Otto")
    return {"tenant": tenant, "mgr": mgr, "emp": emp, "other": other}


def setup_stock(api, n=2):
    r = api.post(f"{BASE}/categories/", {"name": "Laptop"}, format="json")
    assert r.status_code == 201, r.content
    cat = r.data
    assets = []
    for i in range(n):
        r = api.post(f"{BASE}/items/", {"asset_tag": f"LT-{i:03}", "name": "ThinkPad", "category": cat["id"]}, format="json")
        assert r.status_code == 201, r.content
        assets.append(r.data)
    return cat, assets


def test_only_staff_manage_inventory(api, org):
    login(api, "emp@acme.test")
    assert api.post(f"{BASE}/categories/", {"name": "Phone"}, format="json").status_code == 403
    login(api, "hr@acme.test")
    cat, (asset, _) = setup_stock(api)
    r = api.post(f"{BASE}/items/", {"asset_tag": "X", "name": "X", "category": cat["id"], "status": "assigned"}, format="json")
    assert r.status_code == 400  # must start in stock
    login(api, "emp@acme.test")
    r = api.post(f"{BASE}/items/", {"asset_tag": "Y", "name": "Y", "category": cat["id"]}, format="json")
    assert r.status_code == 403
    assert api.get(f"{BASE}/items/").data["count"] == 0  # sees only what is assigned to them


def test_assign_return_and_visibility(api, org):
    login(api, "hr@acme.test")
    cat, (asset, spare) = setup_stock(api)
    today = timezone.localdate()
    r = api.post(
        f"{BASE}/items/{asset['id']}/assign/",
        {"employee": str(org["emp"].pk), "expected_return": (today - timedelta(days=1)).isoformat()},
        format="json",
    )
    assert r.status_code == 400  # return before assignment
    r = api.post(f"{BASE}/items/{asset['id']}/assign/", {"employee": str(org["emp"].pk)}, format="json")
    assert r.status_code == 201, r.content
    assert api.post(f"{BASE}/items/{asset['id']}/assign/", {"employee": str(org["other"].pk)}, format="json").status_code == 400
    assert api.get(f"{BASE}/items/{asset['id']}/").data["status"] == "assigned"
    with tenant_context(org["tenant"]):
        assert Notification.objects.filter(user=org["emp"].user, title__startswith="Asset assigned").exists()
    # history keeps an assigned asset from being deleted
    assert api.delete(f"{BASE}/items/{asset['id']}/").status_code == 400
    assert api.get(f"{BASE}/items/summary/").data["assigned"] == 1

    # the holder and their manager see it; a colleague does not
    login(api, "emp@acme.test")
    assert [a["id"] for a in api.get(f"{BASE}/items/").data["results"]] == [asset["id"]]
    assert len(api.get(f"{BASE}/assignments/mine/").data) == 1
    assert api.post(f"{BASE}/items/{asset['id']}/return/", {}, format="json").status_code == 403
    login(api, "mgr@acme.test")
    assert api.get(f"{BASE}/items/{asset['id']}/").status_code == 200
    login(api, "other@acme.test")
    assert api.get(f"{BASE}/items/{asset['id']}/").status_code == 404
    assert api.get(f"{BASE}/assignments/unreturned/{org['emp'].pk}/").status_code == 403

    login(api, "hr@acme.test")
    r = api.post(f"{BASE}/items/{asset['id']}/return/", {"condition_in": "fair", "status": "in_repair"}, format="json")
    assert r.status_code == 200, r.content
    assert api.get(f"{BASE}/items/{asset['id']}/").data["status"] == "in_repair"
    assert api.post(f"{BASE}/items/{asset['id']}/return/", {}, format="json").status_code == 400  # not assigned
    # an asset in repair cannot be handed out
    assert api.post(f"{BASE}/items/{asset['id']}/assign/", {"employee": str(org["other"].pk)}, format="json").status_code == 400
    # an unused asset can be deleted
    assert api.delete(f"{BASE}/items/{spare['id']}/").status_code == 204


def test_asset_request_fulfil_reject_cancel(api, org):
    login(api, "hr@acme.test")
    cat, (asset, _) = setup_stock(api)

    login(api, "emp@acme.test")
    r = api.post(f"{BASE}/requests/", {"category": cat["id"], "reason": "Mine broke"}, format="json")
    assert r.status_code == 201, r.content
    req = r.data
    assert api.post(f"{BASE}/requests/", {"category": cat["id"], "reason": "again"}, format="json").status_code == 400
    assert api.post(f"{BASE}/requests/{req['id']}/fulfil/", {"asset": asset["id"]}, format="json").status_code == 403

    login(api, "other@acme.test")
    assert api.get(f"{BASE}/requests/{req['id']}/").status_code == 404

    login(api, "hr@acme.test")
    assert api.get(f"{BASE}/items/summary/").data["pending_requests"] == 1
    r = api.post(f"{BASE}/requests/{req['id']}/fulfil/", {"asset": asset["id"]}, format="json")
    assert r.status_code == 200 and r.data["status"] == "fulfilled", r.content
    assert api.post(f"{BASE}/requests/{req['id']}/reject/", {"note": "x"}, format="json").status_code == 400

    login(api, "emp@acme.test")
    req2 = api.post(f"{BASE}/requests/", {"category": cat["id"], "reason": "Second screen"}, format="json").data
    login(api, "hr@acme.test")
    assert api.post(f"{BASE}/requests/{req2['id']}/reject/", {"note": " "}, format="json").status_code == 400
    assert api.post(f"{BASE}/requests/{req2['id']}/cancel/").status_code == 403  # only the requester
    login(api, "emp@acme.test")
    r = api.post(f"{BASE}/requests/{req2['id']}/cancel/")
    assert r.status_code == 200 and r.data["status"] == "cancelled"


def test_unreturned_asset_blocks_exit(api, org):
    login(api, "hr@acme.test")
    _, (asset, _) = setup_stock(api)
    api.post(f"{BASE}/items/{asset['id']}/assign/", {"employee": str(org["emp"].pk)}, format="json")

    login(api, "emp@acme.test")
    last = (timezone.localdate() + timedelta(days=30)).isoformat()
    rid = api.post("/api/v1/lifecycle/resignations/", {"reason": "Moving", "requested_last_day": last}, format="json").data["id"]
    login(api, "hr@acme.test")
    api.post(f"/api/v1/lifecycle/resignations/{rid}/accept/", {"last_working_day": last}, format="json")
    blockers = api.get(f"/api/v1/lifecycle/resignations/{rid}/exit-check/").data["blockers"]
    assert any("LT-000" in b for b in blockers)


def test_assets_are_tenant_isolated(api, org, tenant_b):
    login(api, "hr@acme.test")
    _, (asset, _) = setup_stock(api)
    login(api, "admin@globex.test")
    assert api.get(f"{BASE}/items/").data["count"] == 0
    assert api.get(f"{BASE}/items/{asset['id']}/").status_code == 404
    assert api.get(f"{BASE}/categories/").data == []
