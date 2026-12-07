"""Performance: goals + check-ins, review cycle lifecycle, review privacy, calibration/sharing, feedback."""

import pytest

from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.notifications.models import Notification
from apps.performance.models import Goal, Review

from .conftest import add_member, login

pytestmark = pytest.mark.django_db

BASE = "/api/v1/performance"


@pytest.fixture
def org(tenant_a):
    tenant, admin = tenant_a
    add_member(tenant, "hr@acme.test", Role.HR, first="Hana")
    _, mgr = add_member(tenant, "mgr@acme.test", Role.MANAGER, first="Max")
    _, emp = add_member(tenant, "emp@acme.test", Role.EMPLOYEE, first="Eve", manager=mgr)
    _, other = add_member(tenant, "other@acme.test", Role.EMPLOYEE, first="Otto")
    return {"tenant": tenant, "mgr": mgr, "emp": emp, "other": other}


def make_cycle(api, name="H1 2026", questions=("What went well?", "What to improve?"), expect=201):
    r = api.post(
        f"{BASE}/cycles/",
        {
            "name": name,
            "period_start": "2026-01-01",
            "period_end": "2026-06-30",
            "questions": list(questions),
            "rating_scale": 5,
        },
        format="json",
    )
    assert r.status_code == expect, r.content
    return r.data


def review_of(api, scope="mine"):
    r = api.get(f"{BASE}/reviews/", {"scope": scope})
    assert r.status_code == 200, r.content
    return r.data["results"]


# --------------------------------------------------------------------------- goals
def test_goal_weights_progress_and_permissions(api, org):
    login(api, "hr@acme.test")
    cycle = make_cycle(api)

    login(api, "emp@acme.test")
    r = api.post(f"{BASE}/goals/", {"title": "Ship v2", "cycle": cycle["id"], "weight": 70}, format="json")
    assert r.status_code == 201, r.content
    goal = r.data
    assert str(goal["employee"]) == str(org["emp"].pk)
    # weights in one cycle cannot exceed 100%
    r = api.post(f"{BASE}/goals/", {"title": "Docs", "cycle": cycle["id"], "weight": 40}, format="json")
    assert r.status_code == 400 and "weight" in r.data["errors"]
    # an employee cannot set goals for a colleague
    r = api.post(f"{BASE}/goals/", {"title": "X", "employee": str(org["other"].pk)}, format="json")
    assert r.status_code == 403

    # check-in: progress > 0 moves not_started -> on_track, manager is told
    r = api.post(f"{BASE}/goals/{goal['id']}/check-ins/", {"progress": 40, "note": "halfway-ish"}, format="json")
    assert r.status_code == 201, r.content
    assert r.data["progress"] == 40 and r.data["status"] == Goal.Status.ON_TRACK
    with tenant_context(org["tenant"]):
        assert Notification.objects.filter(user=org["mgr"].user, title__contains="checked in").exists()
    # 100% completes it
    r = api.post(f"{BASE}/goals/{goal['id']}/check-ins/", {"progress": 100}, format="json")
    assert r.data["status"] == Goal.Status.COMPLETED

    # manager sees it in team scope; a peer sees nothing
    login(api, "mgr@acme.test")
    assert [g["id"] for g in api.get(f"{BASE}/goals/", {"scope": "team"}).data["results"]] == [goal["id"]]
    login(api, "other@acme.test")
    assert api.get(f"{BASE}/goals/").data["count"] == 0
    assert api.get(f"{BASE}/goals/{goal['id']}/").status_code == 404


def test_manager_can_set_goal_for_report(api, org):
    login(api, "mgr@acme.test")
    r = api.post(f"{BASE}/goals/", {"title": "Mentor intern", "employee": str(org["emp"].pk)}, format="json")
    assert r.status_code == 201, r.content
    with tenant_context(org["tenant"]):
        assert Notification.objects.filter(user=org["emp"].user, title__startswith="New goal").exists()


# --------------------------------------------------------------------------- cycles + reviews
def test_cycle_validation_and_only_staff_manage(api, org):
    login(api, "emp@acme.test")
    make_cycle(api, expect=403)
    login(api, "hr@acme.test")
    r = api.post(
        f"{BASE}/cycles/",
        {"name": "Bad", "period_start": "2026-06-01", "period_end": "2026-01-01", "questions": ["q"]},
        format="json",
    )
    assert r.status_code == 400 and "period_end" in r.data["errors"]
    empty = make_cycle(api, name="Empty", questions=())
    r = api.post(f"{BASE}/cycles/{empty['id']}/launch/")
    assert r.status_code == 400 and "questions" in r.data["errors"]
    # drafts are invisible to employees
    login(api, "emp@acme.test")
    assert api.get(f"{BASE}/cycles/").data["count"] == 0


def test_full_review_flow_with_privacy(api, org):
    login(api, "hr@acme.test")
    cycle = make_cycle(api)
    r = api.post(f"{BASE}/cycles/{cycle['id']}/launch/")
    assert r.status_code == 200, r.content
    assert r.data["status"] == "active" and r.data["review_count"] == 5  # admin, hr, mgr, emp, other
    # launched cycles lock their questions; draft-only delete
    r = api.patch(f"{BASE}/cycles/{cycle['id']}/", {"questions": ["new"]}, format="json")
    assert r.status_code == 400
    assert api.delete(f"{BASE}/cycles/{cycle['id']}/").status_code == 400

    # employee drafts a self-review; the manager must not see the draft
    login(api, "emp@acme.test")
    (mine,) = review_of(api)
    assert mine["permissions"]["self_review"] is True
    rid = mine["id"]
    r = api.post(f"{BASE}/reviews/{rid}/self-review/", {"answers": ["Shipped", "Testing"], "rating": 4}, format="json")
    assert r.status_code == 200, r.content
    login(api, "mgr@acme.test")
    r = api.get(f"{BASE}/reviews/{rid}/")
    assert r.data["self_answers"] == [] and r.data["self_rating"] is None
    # manager cannot review before the self-review is submitted
    assert api.post(f"{BASE}/reviews/{rid}/manager-review/", {"rating": 3}, format="json").status_code == 403

    login(api, "emp@acme.test")
    r = api.post(f"{BASE}/reviews/{rid}/self-review/", {"answers": ["Shipped", "Testing"], "rating": 4, "submit": True}, format="json")
    assert r.status_code == 200 and r.data["status"] == Review.Status.PENDING_MANAGER
    # cannot edit once submitted
    assert api.post(f"{BASE}/reviews/{rid}/self-review/", {"rating": 5}, format="json").status_code == 403

    login(api, "mgr@acme.test")
    assert [x["id"] for x in review_of(api, "to_review")] == [rid]
    r = api.post(
        f"{BASE}/reviews/{rid}/manager-review/",
        {"answers": ["Solid", "Docs"], "rating": 3, "comments": "Good half", "submit": True},
        format="json",
    )
    assert r.status_code == 200 and r.data["status"] == Review.Status.COMPLETED, r.content
    # a peer can't see the review at all
    login(api, "other@acme.test")
    assert api.get(f"{BASE}/reviews/{rid}/").status_code == 404

    # the employee does not see the manager rating until HR shares it
    login(api, "emp@acme.test")
    r = api.get(f"{BASE}/reviews/{rid}/")
    assert r.data["manager_rating"] is None and r.data["manager_comments"] == ""

    login(api, "hr@acme.test")
    r = api.post(f"{BASE}/reviews/{rid}/calibrate/", {"final_rating": 9}, format="json")
    assert r.status_code == 400  # outside the 1..5 scale
    r = api.post(f"{BASE}/reviews/{rid}/calibrate/", {"final_rating": 4, "hr_comments": "Calibrated"}, format="json")
    assert r.status_code == 200 and r.data["final_rating"] == 4
    report = api.get(f"{BASE}/cycles/{cycle['id']}/report/").data
    assert report["total"] == 5 and report["completed"] == 1 and report["avg_final_rating"] == 4
    assert api.post(f"{BASE}/reviews/{rid}/share/").status_code == 200

    login(api, "emp@acme.test")
    r = api.get(f"{BASE}/reviews/{rid}/")
    assert r.data["manager_rating"] == 3 and r.data["final_rating"] == 4 and r.data["results_visible"]
    # an employee cannot calibrate or share
    assert api.post(f"{BASE}/reviews/{rid}/calibrate/", {"final_rating": 5}, format="json").status_code == 403

    login(api, "hr@acme.test")
    r = api.post(f"{BASE}/cycles/{cycle['id']}/close/")
    assert r.status_code == 200 and r.data["status"] == "closed"
    assert api.post(f"{BASE}/cycles/{cycle['id']}/close/").status_code == 400


def test_self_review_submit_requires_all_answers(api, org):
    login(api, "hr@acme.test")
    cycle = make_cycle(api)
    api.post(f"{BASE}/cycles/{cycle['id']}/launch/")
    login(api, "emp@acme.test")
    (mine,) = review_of(api)
    r = api.post(f"{BASE}/reviews/{mine['id']}/self-review/", {"answers": ["only one"], "rating": 4, "submit": True}, format="json")
    assert r.status_code == 400
    r = api.post(f"{BASE}/reviews/{mine['id']}/self-review/", {"answers": ["a", "b"], "submit": True}, format="json")
    assert r.status_code == 400 and "rating" in r.data["errors"]


# --------------------------------------------------------------------------- feedback
def test_feedback_visibility(api, org):
    login(api, "other@acme.test")
    r = api.post(f"{BASE}/feedback/", {"recipient": str(org["other"].pk), "message": "me"}, format="json")
    assert r.status_code == 400  # not to yourself
    r = api.post(
        f"{BASE}/feedback/", {"recipient": str(org["emp"].pk), "message": "Great demo", "kind": "praise"}, format="json"
    )
    assert r.status_code == 201, r.content
    praise_id = r.data["id"]
    r = api.post(
        f"{BASE}/feedback/",
        {"recipient": str(org["emp"].pk), "message": "Speak up more", "kind": "suggestion", "visibility": "manager_only"},
        format="json",
    )
    assert r.status_code == 201, r.content
    private_id = r.data["id"]

    login(api, "emp@acme.test")
    received = {f["id"] for f in api.get(f"{BASE}/feedback/", {"direction": "received"}).data["results"]}
    assert received == {praise_id}
    assert api.get(f"{BASE}/feedback/{private_id}/").status_code == 404
    # only the giver (or HR) may delete
    assert api.delete(f"{BASE}/feedback/{praise_id}/").status_code == 403

    login(api, "mgr@acme.test")
    team = {f["id"] for f in api.get(f"{BASE}/feedback/", {"direction": "team"}).data["results"]}
    assert team == {praise_id, private_id}

    login(api, "other@acme.test")
    assert api.delete(f"{BASE}/feedback/{praise_id}/").status_code == 204


def test_performance_is_tenant_isolated(api, org, tenant_b):
    login(api, "hr@acme.test")
    cycle = make_cycle(api)
    login(api, "admin@globex.test")
    assert api.get(f"{BASE}/cycles/").data["count"] == 0
    assert api.get(f"{BASE}/cycles/{cycle['id']}/").status_code == 404
