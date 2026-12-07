"""Recruitment: the application detail view (stage history, interviews, feedback)."""

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.recruitment.models import (
    Application,
    Candidate,
    Interview,
    InterviewFeedback,
    JobOpening,
    StageEvent,
)

from .conftest import add_member, login

pytestmark = pytest.mark.django_db


def test_application_detail_and_interviewer_access(api, tenant_a):
    tenant, _ = tenant_a
    add_member(tenant, "hr@acme.test", Role.HR, first="Hana")
    # interviewers are chosen from approvers (admin / HR / manager)
    interviewer, _ = add_member(tenant, "iv@acme.test", Role.MANAGER, first="Ivan")
    add_member(tenant, "mgr2@acme.test", Role.MANAGER, first="Mia")
    with tenant_context(tenant):
        job = JobOpening.objects.create(title="Backend engineer", status="open")
        cand = Candidate.objects.create(full_name="Cara Candidate", email="cara@example.com")
        app = Application.objects.create(candidate=cand, job=job)
        StageEvent.objects.create(application=app, from_stage="", to_stage="applied")
        iv = Interview.objects.create(
            application=app, round_name="Tech round", scheduled_at=timezone.now() + timedelta(days=1)
        )
        iv.interviewers.add(interviewer)
        InterviewFeedback.objects.create(interview=iv, interviewer=interviewer, rating=4, recommendation="yes")

    # HR opens the application: history and interviews come back in one response
    # (this returned a 500 when the same prefetches were added twice)
    login(api, "hr@acme.test")
    r = api.get(f"/api/v1/recruitment/applications/{app.pk}/")
    assert r.status_code == 200, r.content
    assert [h["to_stage"] for h in r.data["history"]] == ["applied"]
    assert [i["round_name"] for i in r.data["interviews"]] == ["Tech round"]

    # a manager who sits on the interview sees it; one who is not involved does not
    login(api, "iv@acme.test")
    assert api.get(f"/api/v1/recruitment/applications/{app.pk}/").status_code == 200
    login(api, "mgr2@acme.test")
    assert api.get(f"/api/v1/recruitment/applications/{app.pk}/").status_code == 404
