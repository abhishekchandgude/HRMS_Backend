"""Announcements (audience targeting, read receipts, celebrations) and policies (acknowledgements)."""

from datetime import date, timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from apps.core.tenancy import tenant_context
from apps.notifications.models import Notification
from apps.organization.models import Department, Location

from .conftest import add_member, login

pytestmark = pytest.mark.django_db

BASE = "/api/v1/announcements/"
POL = "/api/v1/announcements/policies/"


@pytest.fixture
def org(tenant_a):
    ta, admin = tenant_a
    with tenant_context(ta):
        eng = Department.objects.create(tenant=ta, name="Engineering")
        sales = Department.objects.create(tenant=ta, name="Sales")
        blr = Location.objects.create(tenant=ta, name="Bangalore")
        nyc = Location.objects.create(tenant=ta, name="New York")
    hr, _ = add_member(ta, "hr@acme.test", "hr", first="Hana")
    _, dev = add_member(ta, "dev@acme.test", "employee", first="Dev", department=eng, location=blr)
    _, dev_nyc = add_member(ta, "devnyc@acme.test", "employee", first="Nia", department=eng, location=nyc)
    _, seller = add_member(ta, "sales@acme.test", "employee", first="Sam", department=sales, location=blr)
    _, loner = add_member(ta, "loner@acme.test", "employee", first="Lo")
    return {"tenant": ta, "admin": admin, "hr": hr, "eng": eng, "sales": sales, "blr": blr, "nyc": nyc,
            "dev": dev, "dev_nyc": dev_nyc, "seller": seller, "loner": loner}


def titles(api):
    r = api.get(BASE)
    assert r.status_code == 200, r.content
    return {a["title"] for a in r.data["results"]}


def create(api, **data):
    body = {"title": "Hello", "body": "World", "category": "general", **data}
    r = api.post(BASE, body, format="json")
    assert r.status_code == 201, r.content
    return r.data


def test_audience_targeting_and_isolation(api, org, tenant_b):
    login(api, "hr@acme.test")
    create(api, title="All hands")
    create(api, title="Eng only", audience_all=False, departments=[str(org["eng"].id)])
    create(api, title="Bangalore only", audience_all=False, locations=[str(org["blr"].id)])
    create(api, title="Eng in Bangalore", audience_all=False, departments=[str(org["eng"].id)],
           locations=[str(org["blr"].id)])
    create(api, title="Future", publish_at=(timezone.now() + timedelta(days=2)).isoformat())
    create(api, title="Old", publish_at=(timezone.now() - timedelta(days=3)).isoformat(),
           expires_at=(timezone.now() - timedelta(days=1)).isoformat())

    login(api, "dev@acme.test")
    assert titles(api) == {"All hands", "Eng only", "Bangalore only", "Eng in Bangalore"}
    login(api, "devnyc@acme.test")
    assert titles(api) == {"All hands", "Eng only"}
    login(api, "sales@acme.test")
    assert titles(api) == {"All hands", "Bangalore only"}
    login(api, "loner@acme.test")  # no department / location: only "everyone" posts
    assert titles(api) == {"All hands"}

    # staff see scheduled + expired with scope=all
    login(api, "hr@acme.test")
    r = api.get(BASE, {"scope": "all"})
    assert r.data["count"] == 6

    # other tenant sees nothing; cannot open by id
    tb, admin_b = tenant_b
    login(api, admin_b.email)
    assert api.get(BASE, {"scope": "all"}).data["count"] == 0
    login(api, "hr@acme.test")
    some_id = api.get(BASE).data["results"][0]["id"]
    login(api, admin_b.email)
    assert api.get(f"{BASE}{some_id}/").status_code == 404


def test_notifications_on_publish_and_scheduled(api, org):
    login(api, "hr@acme.test")
    create(api, title="Eng news", audience_all=False, departments=[str(org["eng"].id)])
    with tenant_context(org["tenant"]):
        notified = set(
            Notification.objects.filter(kind="announcement", title="Eng news").values_list("user__email", flat=True)
        )
    assert notified == {"dev@acme.test", "devnyc@acme.test"}

    future = create(api, title="Later", publish_at=(timezone.now() + timedelta(hours=1)).isoformat())
    with tenant_context(org["tenant"]):
        assert not Notification.objects.filter(title="Later").exists()
        from apps.announcements.models import Announcement

        Announcement.objects.filter(pk=future["id"]).update(publish_at=timezone.now() - timedelta(minutes=1))
    login(api, "loner@acme.test")
    assert api.get(f"{BASE}unread-count/").data["count"] == 1  # "Eng news" is not for loner
    with tenant_context(org["tenant"]):
        assert Notification.objects.filter(title="Later").count() == 5  # 6 people minus the author
    api.get(BASE)  # second listing does not notify again
    with tenant_context(org["tenant"]):
        assert Notification.objects.filter(title="Later").count() == 5


def test_read_receipts_and_stats(api, org):
    login(api, "hr@acme.test")
    a = create(api, title="Read me", audience_all=False, departments=[str(org["eng"].id)], pinned=True)
    create(api, title="Unpinned")
    login(api, "dev@acme.test")
    feed = api.get(BASE).data["results"]
    assert feed[0]["title"] == "Read me" and feed[0]["pinned"] is True
    assert api.get(f"{BASE}unread-count/").data["count"] == 2
    detail = api.get(f"{BASE}{a['id']}/")
    assert detail.status_code == 200 and detail.data["is_read"] is True
    assert api.get(f"{BASE}unread-count/").data["count"] == 1
    assert api.post(f"{BASE}mark-all-read/").data["marked"] == 1
    assert api.get(f"{BASE}unread-count/").data["count"] == 0

    # employees cannot see stats or write
    assert api.get(f"{BASE}{a['id']}/stats/").status_code == 403
    assert api.post(BASE, {"title": "x", "body": "y"}, format="json").status_code == 403
    assert api.patch(f"{BASE}{a['id']}/", {"title": "x"}, format="json").status_code == 403

    login(api, "hr@acme.test")
    stats = api.get(f"{BASE}{a['id']}/stats/").data
    assert stats["audience"] == 2 and stats["read"] == 1
    assert stats["read_by"][0]["employee"]["first_name"] == "Dev"
    assert stats["not_read_by"][0]["employee"]["first_name"] == "Nia"


def test_announcement_validation(api, org):
    login(api, "hr@acme.test")
    r = api.post(BASE, {"title": "T", "body": "B", "audience_all": False}, format="json")
    assert r.status_code == 400 and "audience_all" in r.data["errors"]
    now = timezone.now()
    r = api.post(BASE, {"title": "T", "body": "B", "publish_at": now.isoformat(),
                        "expires_at": (now - timedelta(hours=1)).isoformat()}, format="json")
    assert r.status_code == 400 and "expires_at" in r.data["errors"]


def test_cross_tenant_department_rejected(api, org, tenant_b):
    tb, _ = tenant_b
    with tenant_context(tb):
        other = Department.objects.create(tenant=tb, name="Foreign")
    login(api, "hr@acme.test")
    r = api.post(BASE, {"title": "T", "body": "B", "audience_all": False, "departments": [str(other.id)]},
                 format="json")
    assert r.status_code == 400


def test_celebrations_hide_birth_year(api, org):
    today = timezone.localdate()
    soon = today + timedelta(days=5)
    with tenant_context(org["tenant"]):
        dev = org["dev"]
        dev.date_of_birth = date(1990, soon.month, min(soon.day, 28))
        dev.date_joined = date(today.year - 3, soon.month, min(soon.day, 28))
        dev.save()
        far = org["seller"]
        far.date_of_birth = today + timedelta(days=60) - timedelta(days=365 * 30)
        far.save()
    login(api, "loner@acme.test")
    r = api.get(f"{BASE}celebrations/")
    assert r.status_code == 200
    kinds = {(c["type"], c["employee"]["first_name"]) for c in r.data}
    assert ("birthday", "Dev") in kinds and ("anniversary", "Dev") in kinds
    assert ("birthday", "Sam") not in kinds  # 60 days away
    anniversary = next(c for c in r.data if c["type"] == "anniversary" and c["employee"]["first_name"] == "Dev")
    assert anniversary["years"] == 3
    for c in r.data:  # never the birth date or year
        assert set(c) == {"type", "employee", "month", "day", "days_until", "years"}
        assert "date_of_birth" not in c["employee"]


# --------------------------------------------------------------------------- policies
def make_policy(api, **data):
    body = {"title": "Code of conduct", "category": "conduct", "summary": "Be kind", "body": "Rules...",
            "version": "1.0", "requires_acknowledgement": True, **data}
    r = api.post(POL, body, format="json")
    assert r.status_code == 201, r.content
    return r.data


def test_policy_ack_lifecycle(api, org, tenant_b):
    login(api, "hr@acme.test")
    p = make_policy(api)
    make_policy(api, title="Draft only", requires_acknowledgement=False)

    login(api, "dev@acme.test")
    assert api.get(POL).data["count"] == 0  # unpublished hidden
    assert api.get(f"{POL}pending-count/").data["count"] == 0

    login(api, "hr@acme.test")
    r = api.post(f"{POL}{p['id']}/publish/")
    assert r.status_code == 200 and r.data["is_published"] is True
    assert api.post(f"{POL}{p['id']}/publish/").status_code == 400

    login(api, "dev@acme.test")
    lst = api.get(POL).data["results"]
    assert [x["title"] for x in lst] == ["Code of conduct"] and lst[0]["acknowledged"] is False
    assert api.get(f"{POL}pending-count/").data["count"] == 1
    assert api.post(f"{POL}{p['id']}/publish/").status_code == 403
    r = api.post(f"{POL}{p['id']}/acknowledge/")
    assert r.status_code == 200 and r.data["acknowledged"] is True
    assert api.post(f"{POL}{p['id']}/acknowledge/").status_code == 200  # idempotent
    assert api.get(f"{POL}pending-count/").data["count"] == 0
    assert api.get(f"{POL}{p['id']}/status/").status_code == 403

    login(api, "hr@acme.test")
    st = api.get(f"{POL}{p['id']}/status/").data
    assert st["acknowledged"] == 1 and st["total"] == 6 and st["pending"] == 5
    r = api.post(f"{POL}{p['id']}/remind/")
    assert r.status_code == 200 and r.data["reminded"] == 5

    # version label is immutable through PATCH, changes only through new-version
    r = api.patch(f"{POL}{p['id']}/", {"version": "9.9", "summary": "Be very kind"}, format="json")
    assert r.status_code == 200 and r.data["version"] == "1.0"
    assert api.post(f"{POL}{p['id']}/new-version/", {"version": "1.0"}, format="json").status_code == 400
    r = api.post(f"{POL}{p['id']}/new-version/", {"version": "2.0", "body": "New rules"}, format="json")
    assert r.status_code == 200 and r.data["version"] == "2.0"
    assert api.get(f"{POL}{p['id']}/status/").data["acknowledged"] == 0

    login(api, "dev@acme.test")
    assert api.get(f"{POL}pending-count/").data["count"] == 1  # must acknowledge again

    tb, admin_b = tenant_b
    login(api, admin_b.email)
    assert api.get(POL).data["count"] == 0
    assert api.get(f"{POL}{p['id']}/").status_code == 404


def test_policy_file_validation(api, org, settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    login(api, "hr@acme.test")
    bad = SimpleUploadedFile("evil.exe", b"MZ...", content_type="application/octet-stream")
    r = api.post(POL, {"title": "IT", "version": "1", "file": bad}, format="multipart")
    assert r.status_code == 400 and "file" in r.data["errors"]
    r = api.post(POL, {"title": "Empty", "version": "1"}, format="multipart")
    assert r.status_code == 400 and "body" in r.data["errors"]
    pdf = SimpleUploadedFile("it-policy.pdf", b"%PDF-1.4 test", content_type="application/pdf")
    r = api.post(POL, {"title": "IT", "version": "1", "file": pdf, "requires_acknowledgement": "true"},
                 format="multipart")
    assert r.status_code == 201, r.content
    assert r.data["file_name"] == "it-policy.pdf"
    assert r.data["file"] == f"/api/v1/announcements/policies/{r.data['id']}/file/"
