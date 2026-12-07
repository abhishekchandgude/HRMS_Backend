"""Onboarding / offboarding checklists, resignations and exits."""

import logging
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.accounts.models import Membership
from apps.core.permissions import Role
from apps.core.tenancy import require_current_tenant
from apps.employees.models import Employee, EmploymentHistory
from apps.notifications.models import Notification
from apps.notifications.services import notify, notify_many

from .models import (
    AssigneeRole,
    Checklist,
    ChecklistTask,
    ChecklistTemplate,
    Kind,
    Resignation,
    Settlement,
    TemplateTask,
)

log = logging.getLogger(__name__)

DEFAULT_NOTICE_DAYS = 30

DEFAULT_TEMPLATES = {
    Kind.ONBOARDING: (
        "Standard onboarding",
        "Default steps for every new joiner.",
        [
            ("Send welcome email and first-day schedule", "", AssigneeRole.HR, -3),
            ("Prepare laptop and accounts (email, chat, HRMS)", "", AssigneeRole.ADMIN, -1),
            ("Collect ID, address proof and bank details", "Upload under My profile > Documents.", AssigneeRole.EMPLOYEE, 0),
            ("Sign offer letter, NDA and policies", "", AssigneeRole.EMPLOYEE, 1),
            ("Introduce the team and assign a buddy", "", AssigneeRole.MANAGER, 1),
            ("Set 30/60/90-day goals", "", AssigneeRole.MANAGER, 7),
            ("Complete mandatory compliance training", "", AssigneeRole.EMPLOYEE, 14),
            ("30-day check-in", "", AssigneeRole.HR, 30),
        ],
    ),
    Kind.OFFBOARDING: (
        "Standard offboarding",
        "Default steps before an employee's last working day.",
        [
            ("Plan and complete knowledge transfer", "", AssigneeRole.MANAGER, -14),
            ("Hand over documents and open work", "", AssigneeRole.EMPLOYEE, -7),
            ("Fill the exit interview", "Lifecycle > My resignation.", AssigneeRole.EMPLOYEE, -3),
            ("Return laptop, ID card and other assets", "", AssigneeRole.EMPLOYEE, 0),
            ("Revoke system access", "", AssigneeRole.ADMIN, 0),
            ("Prepare full and final settlement", "", AssigneeRole.HR, 7),
            ("Issue relieving and experience letters", "", AssigneeRole.HR, 7),
        ],
    ),
}


# ------------------------------------------------------------------ helpers
def team_ids(me) -> set:
    """Ids of everyone below `me` in the reporting chain (max depth 10)."""
    return me.team_ids()


def staff_users(exclude_user_id=None):
    tenant = require_current_tenant()
    qs = Membership.objects.filter(
        tenant=tenant, is_active=True, role__in=Role.STAFF, user__is_active=True
    ).select_related("user")
    if exclude_user_id:
        qs = qs.exclude(user_id=exclude_user_id)
    return [m.user for m in qs]


def notice_period_days(tenant) -> int:
    try:
        return int(tenant.setting("notice_period_days", DEFAULT_NOTICE_DAYS) or DEFAULT_NOTICE_DAYS)
    except (TypeError, ValueError):
        return DEFAULT_NOTICE_DAYS


def _manager_user(employee):
    m = employee.manager
    if m is not None and m.user_id and m.pk != employee.pk:
        return m.user
    return None


# ------------------------------------------------------------------ templates
def ensure_default_templates(actor=None):
    """Create the standard template for each kind that has none yet."""
    for kind, (name, description, tasks) in DEFAULT_TEMPLATES.items():
        if ChecklistTemplate.objects.filter(kind=kind).exists():
            continue
        tpl = ChecklistTemplate.objects.create(
            kind=kind, name=name, description=description, is_default=True, created_by=actor
        )
        TemplateTask.objects.bulk_create(
            [
                TemplateTask(
                    tenant=tpl.tenant,
                    template=tpl,
                    order=i,
                    title=title,
                    description=desc,
                    assignee_role=role,
                    due_offset_days=offset,
                    created_by=actor,
                )
                for i, (title, desc, role, offset) in enumerate(tasks, start=1)
            ]
        )


def default_template(kind):
    return (
        ChecklistTemplate.objects.filter(kind=kind, is_active=True)
        .order_by("-is_default", "created_at")
        .first()
    )


# ------------------------------------------------------------------ checklists
def resolve_assignee(role, employee):
    if role == AssigneeRole.EMPLOYEE:
        return employee.user if employee.user_id else None
    if role == AssigneeRole.MANAGER:
        return _manager_user(employee)
    return None  # HR / admin pool


def can_act(user, membership_role, task) -> bool:
    if membership_role in Role.STAFF:
        return True
    return task.assignee_id is not None and task.assignee_id == user.pk


@transaction.atomic
def start_checklist(employee, template, *, actor=None, anchor_date=None, resignation=None, notify_people=True):
    if employee.status == Employee.Status.EXITED:
        raise ValidationError({"employee": ["This employee has already exited."]})
    if Checklist.objects.filter(
        employee=employee, kind=template.kind, status=Checklist.Status.IN_PROGRESS
    ).exists():
        raise ValidationError(
            {"employee": [f"An {template.get_kind_display().lower()} checklist is already in progress."]}
        )
    if anchor_date is None:
        if template.kind == Kind.ONBOARDING:
            anchor_date = employee.date_joined or timezone.localdate()
        else:
            anchor_date = (resignation.last_working_day if resignation else None) or timezone.localdate()
    if isinstance(anchor_date, str):  # an unsaved/unrefreshed model may still hold an ISO string
        anchor_date = date.fromisoformat(anchor_date)
    checklist = Checklist.objects.create(
        employee=employee,
        template=template,
        resignation=resignation,
        kind=template.kind,
        name=template.name,
        anchor_date=anchor_date,
        created_by=actor,
    )
    tasks = []
    for t in template.tasks.all():
        tasks.append(
            ChecklistTask(
                tenant=checklist.tenant,
                checklist=checklist,
                order=t.order,
                title=t.title,
                description=t.description,
                assignee_role=t.assignee_role,
                assignee=resolve_assignee(t.assignee_role, employee),
                due_date=anchor_date + timedelta(days=t.due_offset_days),
                created_by=actor,
            )
        )
    ChecklistTask.objects.bulk_create(tasks)
    if not tasks:
        checklist.status = Checklist.Status.COMPLETED
        checklist.completed_at = timezone.now()
        checklist.save(update_fields=["status", "completed_at", "updated_at"])
    elif notify_people:
        _notify_assignees(checklist, tasks)
    return checklist


def _notify_assignees(checklist, tasks):
    employee = checklist.employee
    label = checklist.get_kind_display().lower()
    counts: dict = {}
    pool = 0
    users = {}
    for t in tasks:
        if t.assignee_id:
            counts[t.assignee_id] = counts.get(t.assignee_id, 0) + 1
            users[t.assignee_id] = t.assignee
        else:
            pool += 1
    for uid, n in counts.items():
        is_self = employee.user_id == uid
        notify(
            users[uid],
            kind=Notification.Kind.LIFECYCLE,
            link="/lifecycle",
            title=(
                f"Your {label} checklist has started"
                if is_self
                else f"{n} {label} task(s) for {employee.full_name}"
            ),
            body=f"You have {n} task(s) on the '{checklist.name}' checklist.",
        )
    if pool:
        notify_many(
            [u for u in staff_users(exclude_user_id=employee.user_id) if u.pk not in counts],
            kind=Notification.Kind.LIFECYCLE,
            link="/lifecycle",
            title=f"{pool} HR {label} task(s) for {employee.full_name}",
            body=f"Checklist '{checklist.name}' started.",
        )


@transaction.atomic
def set_task_done(task, *, actor, done=True, note=""):
    checklist = Checklist.objects.select_for_update().get(pk=task.checklist_id)
    if checklist.status == Checklist.Status.CANCELLED:
        raise ValidationError({"detail": ["This checklist was cancelled."]})
    task.is_done = done
    task.done_by = actor if done else None
    task.done_at = timezone.now() if done else None
    if note or not done:
        task.note = note
    task.save()
    remaining = checklist.tasks.filter(is_done=False).exists()
    if not remaining and checklist.status != Checklist.Status.COMPLETED:
        checklist.status = Checklist.Status.COMPLETED
        checklist.completed_at = timezone.now()
        checklist.save(update_fields=["status", "completed_at", "updated_at"])
        starter = checklist.created_by
        recipients = [starter] if starter else staff_users()
        notify_many(
            [u for u in recipients if u and u.pk != actor.pk],
            kind=Notification.Kind.LIFECYCLE,
            link="/lifecycle/onboarding" if checklist.kind == Kind.ONBOARDING else "/lifecycle/exits",
            title=f"{checklist.get_kind_display()} complete for {checklist.employee.full_name}",
            body=f"All tasks on '{checklist.name}' are done.",
        )
    elif remaining and checklist.status == Checklist.Status.COMPLETED:
        checklist.status = Checklist.Status.IN_PROGRESS
        checklist.completed_at = None
        checklist.save(update_fields=["status", "completed_at", "updated_at"])
    return task


def auto_start_onboarding(employee):
    """post_save hook: start the default onboarding checklist for a new joiner if one is configured."""
    if employee.status == Employee.Status.EXITED:
        return None
    tpl = ChecklistTemplate.objects.filter(kind=Kind.ONBOARDING, is_default=True, is_active=True).first()
    if tpl is None:
        return None
    try:
        with transaction.atomic():
            return start_checklist(employee, tpl, actor=employee.created_by)
    except Exception:  # never block employee creation
        log.exception("auto onboarding failed for %s", employee.pk)
        return None


# ------------------------------------------------------------------ resignation
def open_resignation(employee):
    return Resignation.objects.filter(employee=employee, status__in=Resignation.OPEN).first()


def _notify_employee(resignation, title, body=""):
    emp = resignation.employee
    if emp.user_id:
        notify(emp.user, kind=Notification.Kind.LIFECYCLE, link="/lifecycle/resignation", title=title, body=body)


def submit_resignation(employee, *, reason, requested_last_day, actor):
    if employee.status in (Employee.Status.EXITED, Employee.Status.NOTICE):
        raise ValidationError({"detail": ["You are already serving notice or have exited."]})
    if open_resignation(employee):
        raise ValidationError({"detail": ["You already have an open resignation."]})
    if requested_last_day < timezone.localdate():
        raise ValidationError({"requested_last_day": ["Cannot be in the past."]})
    res = Resignation.objects.create(
        employee=employee, reason=reason, requested_last_day=requested_last_day, created_by=actor
    )
    approvers = [u for u in _approvers(employee) if u.pk != actor.pk]
    notify_many(
        approvers,
        kind=Notification.Kind.LIFECYCLE,
        link="/approvals",
        title=f"Resignation from {employee.full_name}",
        body=f"Requested last working day {requested_last_day}. {reason[:160]}",
    )
    return res


def _approvers(employee):
    """The reporting manager when they can act in /approvals (approver role), else HR/admin."""
    mgr = _manager_user(employee)
    if mgr and Membership.objects.filter(
        tenant=require_current_tenant(), user=mgr, is_active=True, role__in=Role.APPROVERS
    ).exists():
        return [mgr]
    return staff_users(exclude_user_id=employee.user_id)


def withdraw(res, *, actor):
    if res.status != Resignation.Status.PENDING:
        raise ValidationError({"detail": ["Only a pending resignation can be withdrawn."]})
    res.status = Resignation.Status.WITHDRAWN
    res.save(update_fields=["status", "updated_at"])
    notify_many(
        [u for u in _approvers(res.employee) if u.pk != actor.pk],
        kind=Notification.Kind.LIFECYCLE,
        link="/lifecycle/exits",
        title=f"{res.employee.full_name} withdrew their resignation",
    )
    return res


def approve(res, *, actor, note=""):
    if res.status != Resignation.Status.PENDING:
        raise ValidationError({"detail": ["Only a pending resignation can be approved."]})
    res.status = Resignation.Status.APPROVED
    res.approved_by = actor
    res.approved_at = timezone.now()
    res.approval_note = note
    res.save()
    _notify_employee(res, "Your resignation was approved by your manager", note or "HR will confirm your last day.")
    notify_many(
        staff_users(exclude_user_id=actor.pk),
        kind=Notification.Kind.LIFECYCLE,
        link="/approvals",
        title=f"Resignation of {res.employee.full_name} needs HR acceptance",
        body=f"Approved by {actor.full_name}.",
    )
    return res


def reject(res, *, actor, note):
    if res.status not in (Resignation.Status.PENDING, Resignation.Status.APPROVED):
        raise ValidationError({"detail": ["This resignation can no longer be rejected."]})
    if not (note or "").strip():
        raise ValidationError({"note": ["Give a reason for rejecting."]})
    res.status = Resignation.Status.REJECTED
    res.approved_by = res.approved_by or actor
    res.approved_at = res.approved_at or timezone.now()
    res.approval_note = note
    res.save()
    _notify_employee(res, "Your resignation was not accepted", note)
    return res


@transaction.atomic
def accept(res, *, actor, last_working_day=None, note=""):
    if res.status not in (Resignation.Status.PENDING, Resignation.Status.APPROVED):
        raise ValidationError({"detail": ["Only a pending or approved resignation can be accepted."]})
    tenant = require_current_tenant()
    submitted = timezone.localtime(res.created_at).date() if res.created_at else timezone.localdate()
    lwd = last_working_day or submitted + timedelta(days=notice_period_days(tenant))
    if lwd < submitted:
        raise ValidationError({"last_working_day": ["Cannot be before the resignation date."]})
    if res.status == Resignation.Status.PENDING:
        res.approved_by = actor
        res.approved_at = timezone.now()
    res.status = Resignation.Status.ACCEPTED
    res.accepted_by = actor
    res.accepted_at = timezone.now()
    res.last_working_day = lwd
    res.hr_note = note
    res.save()
    emp = res.employee
    emp.status = Employee.Status.NOTICE
    emp.save(update_fields=["status", "updated_at"])
    EmploymentHistory.objects.create(
        employee=emp,
        effective_date=timezone.localdate(),
        department=emp.department,
        designation=emp.designation,
        manager=emp.manager,
        status=emp.status,
        note=f"Resigned; last working day {lwd}",
        created_by=actor,
    )
    ensure_default_templates(actor)
    tpl = default_template(Kind.OFFBOARDING)
    if tpl and not Checklist.objects.filter(
        employee=emp, kind=Kind.OFFBOARDING, status=Checklist.Status.IN_PROGRESS
    ).exists():
        start_checklist(emp, tpl, actor=actor, anchor_date=lwd, resignation=res)
    _notify_employee(res, "Your resignation was accepted", f"Your last working day is {lwd}. {note}".strip())
    mgr = _manager_user(emp)
    if mgr and mgr.pk != actor.pk:
        notify(
            mgr,
            kind=Notification.Kind.LIFECYCLE,
            link="/lifecycle/exits",
            title=f"{emp.full_name} is serving notice",
            body=f"Last working day {lwd}.",
        )
    return res


def exit_blockers(res):
    """What still stands between this resignation and a completed exit."""
    from apps.assets.services import unreturned_assets

    blockers = []
    open_lists = Checklist.objects.filter(
        employee=res.employee, kind=Kind.OFFBOARDING, status=Checklist.Status.IN_PROGRESS
    )
    for c in open_lists:
        left = c.tasks.filter(is_done=False).count()
        blockers.append(f"Offboarding checklist '{c.name}' has {left} open task(s).")
    assets = list(unreturned_assets(res.employee))
    if assets:
        tags = ", ".join(a.asset.asset_tag for a in assets[:5])
        blockers.append(f"{len(assets)} asset(s) not returned ({tags}).")
    return blockers


@transaction.atomic
def complete_exit(res, *, actor, force=False, exit_reason=""):
    if res.status != Resignation.Status.ACCEPTED:
        raise ValidationError({"detail": ["Accept the resignation before completing the exit."]})
    blockers = exit_blockers(res)
    if blockers and not force:
        raise ValidationError({"detail": blockers})
    emp = res.employee
    emp.status = Employee.Status.EXITED
    emp.date_exited = res.last_working_day or timezone.localdate()
    emp.exit_reason = exit_reason or res.reason
    emp.save(update_fields=["status", "date_exited", "exit_reason", "updated_at"])
    EmploymentHistory.objects.create(
        employee=emp,
        effective_date=emp.date_exited,
        department=emp.department,
        designation=emp.designation,
        manager=emp.manager,
        status=emp.status,
        note="Exited",
        created_by=actor,
    )
    if emp.user_id:
        Membership.objects.filter(tenant=require_current_tenant(), user_id=emp.user_id).update(is_active=False)
    res.status = Resignation.Status.COMPLETED
    res.completed_by = actor
    res.completed_at = timezone.now()
    res.save()
    return res


# ------------------------------------------------------------------ settlement
def settlement_prefill(res) -> dict:
    from apps.leave.services import balances_for

    tenant = require_current_tenant()
    lwd = res.last_working_day or timezone.localdate()
    encash = Decimal("0")
    try:
        for b in balances_for(res.employee, tenant):
            if b.leave_type.is_paid and b.available > 0:
                encash += b.available
    except Exception:  # leave module misconfigured: HR fills it in by hand
        log.exception("could not read leave balances for settlement")
    submitted = timezone.localtime(res.created_at).date()
    served = (lwd - submitted).days
    shortfall = max(0, notice_period_days(tenant) - served)
    return {
        "pending_salary_days": Decimal(lwd.day),
        "leave_encashment_days": encash,
        "notice_recovery_days": Decimal(shortfall),
    }


def create_settlement(res, *, actor, **fields):
    if res.status not in (Resignation.Status.ACCEPTED, Resignation.Status.COMPLETED):
        raise ValidationError({"resignation": ["Accept the resignation first."]})
    if Settlement.objects.filter(resignation=res).exists():
        raise ValidationError({"resignation": ["A settlement already exists for this exit."]})
    data = settlement_prefill(res)
    data.update({k: v for k, v in fields.items() if v is not None})
    return Settlement.objects.create(resignation=res, employee=res.employee, created_by=actor, **data)
