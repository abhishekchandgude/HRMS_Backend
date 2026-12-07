"""Demo data for the recruitment module. Called by seed_demo inside `tenant_context(tenant)`."""

from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.utils import timezone

from apps.organization.models import Department, Designation, Location

from .models import Application, Candidate, Interview, InterviewFeedback, JobOpening, Offer, StageEvent


def _dept(name):
    return Department.objects.filter(name=name).first()


def _desig(title):
    return Designation.objects.filter(title=title).first()


def _move(app, stages, by, days_ago):
    """Record a realistic stage history up to the application's final stage."""
    when = timezone.now() - timedelta(days=days_ago)
    StageEvent.objects.create(application=app, from_stage="", to_stage="applied", note="Applied")
    prev = "applied"
    for i, st in enumerate(stages):
        ev = StageEvent.objects.create(application=app, from_stage=prev, to_stage=st, by=by)
        StageEvent.objects.filter(pk=ev.pk).update(created_at=when + timedelta(days=i + 1))
        prev = st
    app.stage = prev
    app.stage_changed_at = when + timedelta(days=len(stages))
    app.save(update_fields=["stage", "stage_changed_at"])


def seed(tenant, people: dict) -> None:
    admin, hr, manager = people.get("admin"), people.get("hr"), people.get("manager")
    hr_user = hr.user if hr else admin.user
    mgr_user = manager.user if manager else admin.user
    loc = Location.objects.order_by("-is_head_office", "name").first()
    is_acme = tenant.slug.startswith("acme")
    tz = ZoneInfo(tenant.timezone or "UTC")

    if is_acme:
        specs = [
            dict(
                title="Senior Backend Engineer",
                department=_dept("Engineering"),
                designation=_desig("Senior Engineer"),
                hiring_manager=manager,
                openings=2,
                experience_min=4,
                experience_max=8,
                salary_range="INR 25-35 LPA",
                show_salary=True,
                description=(
                    "Build and scale the APIs behind our HR platform. You will own services end to end, "
                    "from design reviews to production monitoring."
                ),
                requirements="- 4+ years with Python or Go\n- PostgreSQL and REST APIs\n- On-call rota",
            ),
            dict(
                title="Product Designer",
                department=_dept("Product"),
                designation=None,
                hiring_manager=people.get("pm"),
                openings=1,
                experience_min=2,
                experience_max=5,
                description="Shape the experience of employees and HR teams across web and mobile.",
                requirements="- Portfolio of shipped product work\n- Figma\n- Pairs with engineers",
            ),
            dict(
                title="Sales Executive",
                department=_dept("Sales"),
                designation=_desig("Sales Executive"),
                hiring_manager=people.get("sales1") or admin,
                openings=1,
                employment_type="full_time",
                experience_min=1,
                experience_max=3,
                description="Run demos and close mid-market deals across India.",
                requirements="- 1+ years of B2B SaaS sales\n- Excellent communication",
            ),
        ]
    else:
        specs = [
            dict(
                title="Operations Analyst",
                department=_dept("Operations"),
                designation=_desig("Operations Analyst"),
                hiring_manager=manager,
                openings=1,
                experience_min=1,
                experience_max=4,
                salary_range="USD 70-85k",
                show_salary=True,
                description="Turn operational data into decisions for our plants.",
                requirements="- SQL and spreadsheets\n- Clear written communication",
            ),
            dict(
                title="Software Engineer",
                department=_dept("Engineering"),
                designation=_desig("Engineer"),
                hiring_manager=manager,
                openings=1,
                experience_min=2,
                experience_max=6,
                description="Build internal tools used by every Globex team.",
                requirements="- TypeScript or Python\n- Testing discipline",
            ),
        ]
    jobs = [
        JobOpening.objects.create(status="open", is_public=True, location=loc, created_by=hr_user, **spec)
        for spec in specs
    ]
    JobOpening.objects.create(
        title="Finance Intern" if is_acme else "People Coordinator",
        department=_dept("Finance" if is_acme else "People"),
        location=loc,
        status="draft",
        employment_type="intern" if is_acme else "full_time",
        description="Draft opening, not yet published.",
        created_by=hr_user,
    )

    domain = "example.com"
    cands = [
        ("Ananya Kulkarni", "careers_page", "Backend Engineer", "Flipkart", "5.0", 0, ["interview"]),
        (
            "Vikram Joshi",
            "referral",
            "Software Engineer",
            "Infosys",
            "4.5",
            0,
            ["screening", "interview", "offer"],
        ),
        ("Rahul Menon", "linkedin", "SDE II", "Swiggy", "6.0", 0, ["screening"]),
        ("Fatima Sheikh", "job_board", "Developer", "TCS", "3.0", 0, []),
        ("Ishaan Gupta", "careers_page", "UX Designer", "Zomato", "3.5", 1, ["screening", "interview"]),
        ("Neha Kapoor", "agency", "Visual Designer", "Freelance", "2.0", 1, ["rejected"]),
        ("Arnav Bose", "careers_page", "Sales Associate", "Byju's", "2.0", -1, ["screening"]),
        ("Pooja Reddy", "linkedin", "Account Executive", "Freshworks", "2.5", -1, []),
    ]
    if not is_acme:
        cands = [
            ("Maggie Chen", "careers_page", "Data Analyst", "Initech", "3.0", 0, ["screening", "interview"]),
            (
                "Tom Becker",
                "referral",
                "Ops Associate",
                "Umbrella",
                "2.0",
                0,
                ["screening", "interview", "offer"],
            ),
            ("Priya Patel", "linkedin", "Analyst", "Hooli", "1.5", 0, []),
            ("Diego Alvarez", "job_board", "Full-stack Dev", "Pied Piper", "4.0", 1, ["screening"]),
            ("Sara Lund", "careers_page", "Engineer", "Vandelay", "2.5", 1, ["rejected"]),
            ("Omar Haddad", "agency", "Backend Dev", "Massive Dynamic", "5.0", 1, ["interview"]),
        ]

    for i, (name, source, title, company, exp, job_idx, stages) in enumerate(cands):
        job = jobs[job_idx]
        cand = Candidate.objects.create(
            full_name=name,
            email=f"{name.lower().replace(' ', '.').replace(chr(39), '')}@{domain}",
            phone=f"+91 98{i:02d}0 {12345 + i * 7:05d}" if is_acme else f"+1 555 01{i:02d}",
            current_title=title,
            current_company=company,
            total_experience=Decimal(exp),
            source=source,
            referred_by=people.get("dev2") if source == "referral" and is_acme else None,
            linkedin_url=f"https://www.linkedin.com/in/{name.lower().replace(' ', '-')}",
            tags=["backend"] if "Engineer" in job.title else [],
            created_by=hr_user,
        )
        app = Application.objects.create(
            candidate=cand,
            job=job,
            applied_at=timezone.now() - timedelta(days=20 - i),
            rating=(4 if "offer" in stages else 3) if stages else None,
            cover_letter="I would love to join the team." if source == "careers_page" else "",
            created_by=hr_user,
        )
        final = stages[-1] if stages else "applied"
        _move(app, stages, hr_user, days_ago=18 - i)
        if final == "rejected":
            Application.objects.filter(pk=app.pk).update(rejection_reason="Not enough relevant experience.")

        if final in ("interview", "offer"):
            past = final == "offer"
            day = timezone.localdate() + timedelta(days=(-5 if past else 2 + i % 3))
            iv = Interview.objects.create(
                application=app,
                round_name="Technical round" if "Engineer" in job.title else "Hiring manager round",
                scheduled_at=datetime.combine(day, time(11 + i % 4, 0), tzinfo=tz),
                duration_minutes=60,
                mode="video",
                meeting_link="https://meet.example.com/hrms-demo",
                status="completed" if past else "scheduled",
                created_by=hr_user,
            )
            iv.interviewers.set([mgr_user, hr_user] if past else [mgr_user])
            if past:
                InterviewFeedback.objects.create(
                    interview=iv,
                    interviewer=mgr_user,
                    rating=4,
                    recommendation="yes",
                    strengths="Strong fundamentals, clear communicator, good system design instincts.",
                    concerns="Limited experience leading projects.",
                )
                InterviewFeedback.objects.create(
                    interview=iv,
                    interviewer=hr_user,
                    rating=5,
                    recommendation="strong_yes",
                    strengths="Great culture add; motivated by the product.",
                    concerns="Notice period is 60 days.",
                )
        if final == "offer":
            Offer.objects.create(
                application=app,
                offered_ctc=Decimal("3200000") if is_acme else Decimal("82000"),
                joining_date=timezone.localdate() + timedelta(days=30),
                expiry_date=timezone.localdate() + timedelta(days=7),
                status="sent",
                sent_at=timezone.now() - timedelta(days=1),
                offer_letter=(
                    f"Dear {name},\n\nWe are delighted to offer you the position of {job.title} "
                    f"at {tenant.name}.\n\nRegards,\nPeople Team"
                ),
                created_by=hr_user,
            )
