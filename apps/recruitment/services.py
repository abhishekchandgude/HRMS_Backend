"""Recruitment business logic shared by the staff API, the public careers API and demo data."""

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.accounts import emails
from apps.accounts.models import Invitation, Membership
from apps.audit.mixins import record, snapshot
from apps.core.permissions import Role
from apps.employees.models import Employee, EmploymentHistory
from apps.notifications.models import Notification
from apps.notifications.services import notify_many

from .models import Application, Candidate, JobOpening, Offer

ALLOWED_RESUME_EXT = (".pdf", ".doc", ".docx")
MAX_RESUME_BYTES = 5 * 1024 * 1024


def validate_resume(f):
    if not f:
        return f
    name = (getattr(f, "name", "") or "").lower()
    if not name.endswith(ALLOWED_RESUME_EXT):
        raise ValidationError("Upload the resume as a PDF, DOC or DOCX file.")
    if f.size > MAX_RESUME_BYTES:
        raise ValidationError("The resume must be 5 MB or smaller.")
    return f


# --------------------------------------------------------------------------- access
def role_of(request):
    m = getattr(request, "membership", None)
    return m.role if m else None


def is_staff(request) -> bool:
    return role_of(request) in Role.STAFF


def manager_job_q(me, prefix=""):
    """Q for objects whose job is managed by `me` (prefix e.g. 'job__' or 'application__job__')."""
    return Q(**{f"{prefix}hiring_manager": me})


def can_manage_application(request, application, me) -> bool:
    """Move stages / rate: staff, or the hiring manager of the job."""
    if is_staff(request):
        return True
    return bool(me and application.job.hiring_manager_id == me.pk)


# --------------------------------------------------------------------------- recipients
def hr_users(tenant):
    """HR members; falls back to admins when the company has no HR role yet."""
    qs = Membership.objects.filter(tenant=tenant, is_active=True, user__is_active=True).select_related("user")
    users = [m.user for m in qs.filter(role=Role.HR)]
    return users or [m.user for m in qs.filter(role=Role.ADMIN)]


def hiring_manager_user(job):
    mgr = job.hiring_manager
    return mgr.user if mgr is not None and mgr.user_id else None


# --------------------------------------------------------------------------- pipeline
def set_stage(application, to_stage, *, by=None, note="", rejection_reason=None):
    from .models import StageEvent

    from_stage = application.stage
    application.stage = to_stage
    application.stage_changed_at = timezone.now()
    fields = ["stage", "stage_changed_at", "updated_at"]
    if rejection_reason is not None:
        application.rejection_reason = rejection_reason
        fields.append("rejection_reason")
    application.save(update_fields=fields)
    StageEvent.objects.create(
        tenant_id=application.tenant_id,
        application=application,
        from_stage=from_stage,
        to_stage=to_stage,
        by=by if by is not None and by.is_authenticated else None,
        note=note,
    )
    return application


def create_application(candidate, job, *, by=None, cover_letter="", note="", source_label=""):
    from .models import StageEvent

    app = Application.objects.create(
        candidate=candidate,
        job=job,
        cover_letter=cover_letter,
        created_by=by if by is not None and getattr(by, "is_authenticated", False) else None,
    )
    StageEvent.objects.create(
        tenant_id=app.tenant_id,
        application=app,
        from_stage="",
        to_stage=Application.Stage.APPLIED,
        by=by if by is not None and getattr(by, "is_authenticated", False) else None,
        note=note or (f"Applied via {source_label}" if source_label else "Added to the pipeline"),
    )
    return app


def notify_new_application(application, tenant):
    job = application.job
    users = [hiring_manager_user(job), *hr_users(tenant)]
    notify_many(
        users,
        kind=Notification.Kind.RECRUITMENT,
        title=f"New application: {application.candidate.full_name}",
        body=f"{application.candidate.full_name} applied for {job.title}.",
        link=f"/recruitment/applications/{application.pk}",
        tenant=tenant,
    )


def notify_interviewers(interview, users):
    app = interview.application
    when = timezone.localtime(interview.scheduled_at).strftime("%d %b %Y, %H:%M %Z")
    notify_many(
        users,
        kind=Notification.Kind.RECRUITMENT,
        title=f"Interview scheduled: {app.candidate.full_name}",
        body=(
            f"{interview.round_name} for {app.job.title} on {when} "
            f"({interview.get_mode_display()}, {interview.duration_minutes} min)."
        ),
        link=f"/recruitment/applications/{app.pk}",
    )


# --------------------------------------------------------------------------- hire
def _split_name(full_name):
    parts = (full_name or "").strip().split(None, 1)
    first = parts[0] if parts else "Candidate"
    last = parts[1] if len(parts) > 1 else ""
    return first[:60], last[:60]


@transaction.atomic
def hire(application, *, request, tenant, send_invite=False, override=False, date_joined=None):
    """Turn an application into an Employee (mirrors EmployeeViewSet.perform_create)."""
    application = (
        Application.objects.select_for_update(of=("self",))
        .select_related(
            "candidate", "job__department", "job__designation", "job__location", "job__hiring_manager"
        )
        .get(pk=application.pk)
    )
    if application.stage == Application.Stage.HIRED:
        raise ValidationError({"detail": ["This candidate has already been hired."]})
    if application.stage in (Application.Stage.REJECTED, Application.Stage.WITHDRAWN) and not override:
        raise ValidationError({"detail": ["This application is closed. Reopen it before hiring."]})
    offer = Offer.objects.filter(application=application).first()
    accepted = offer is not None and offer.status == Offer.Status.ACCEPTED
    if not accepted and not override:
        raise ValidationError(
            {"detail": ["Hiring needs an accepted offer. Mark the offer as accepted or use the HR override."]}
        )
    candidate, job = application.candidate, application.job
    email = candidate.email.lower()

    active = Employee.objects.exclude(status=Employee.Status.EXITED).count()
    if active >= tenant.max_employees:
        raise ValidationError(
            {"detail": [f"Your plan allows {tenant.max_employees} employees. Upgrade to add more."]}
        )
    if Employee.objects.filter(work_email__iexact=email).exclude(status=Employee.Status.EXITED).exists():
        raise ValidationError({"detail": ["An active employee already uses this email address."]})
    if (
        send_invite
        and Membership.objects.filter(tenant=tenant, user__email__iexact=email, is_active=True).exists()
    ):
        raise ValidationError(
            {"send_invite": ["This email already belongs to a member of your organisation."]}
        )

    joined = (offer.joining_date if accepted else None) or date_joined or timezone.localdate()
    first, last = _split_name(candidate.full_name)
    emp = Employee.objects.create(
        tenant=tenant,
        created_by=request.user,
        employee_code=tenant.next_employee_code(),
        first_name=first,
        last_name=last,
        work_email=email,
        phone=candidate.phone,
        department=job.department,
        designation=job.designation,
        location=job.location,
        manager=job.hiring_manager,
        employment_type=job.employment_type,
        date_joined=joined,
        status=Employee.Status.PROBATION,
    )
    record(request, "create", emp, changes={"after": snapshot(emp), "source": "recruitment"})
    EmploymentHistory.objects.create(
        tenant=tenant,
        employee=emp,
        effective_date=emp.date_joined or timezone.localdate(),
        department=emp.department,
        designation=emp.designation,
        manager=emp.manager,
        status=emp.status,
        note="Joined",
        created_by=request.user,
    )

    application.hired_employee = emp
    application.save(update_fields=["hired_employee", "updated_at"])
    set_stage(
        application,
        Application.Stage.HIRED,
        by=request.user,
        note=f"Hired as {emp.employee_code}" + ("" if accepted else " (HR override)"),
    )

    hires = Application.objects.filter(job=job, stage=Application.Stage.HIRED).count()
    job_closed = False
    if hires >= job.openings and job.status != JobOpening.Status.CLOSED:
        job.status = JobOpening.Status.CLOSED
        job.save()
        job_closed = True

    invitation = None
    if send_invite:
        Invitation.objects.filter(tenant=tenant, employee=emp, accepted_at__isnull=True).delete()
        invitation = Invitation.objects.create(
            tenant=tenant, email=email, role=Role.EMPLOYEE, employee=emp, invited_by=request.user
        )
        emails.send_invitation_email(invitation)

    record(request, "update", application, changes={"stage": {"to": "hired"}, "employee": str(emp.pk)})
    return emp, invitation, job_closed


def find_candidate(email):
    return Candidate.objects.filter(email=(email or "").strip().lower()).first()
