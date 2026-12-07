"""Leave rules: day counting, balance accounting, apply/approve/reject/cancel, accrual."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.attendance.models import AttendanceRecord
from apps.attendance.services import day_type, holidays_between, local_today, shift_for, working_days_for
from apps.core.utils import daterange
from apps.employees.models import Employee

from .models import CompOffClaim, LeaveBalance, LeaveEncashment, LeavePolicy, LeaveRequest, LeaveType

HALF = Decimal("0.5")
ONE = Decimal("1.0")
ZERO = Decimal("0.0")


def round_half(value: Decimal) -> Decimal:
    """Round to the nearest half day (12.33 -> 12.5, 12.2 -> 12.0)."""
    return (Decimal(value) * 2).quantize(Decimal("1")) / 2


# ------------------------------------------------------------ leave year
def leave_year_for(tenant, day: date) -> int:
    start_month = int(tenant.setting("leave_year_start_month", 1) or 1)
    return day.year if day.month >= start_month else day.year - 1


def leave_year_bounds(tenant, year: int) -> tuple[date, date]:
    start_month = int(tenant.setting("leave_year_start_month", 1) or 1)
    start = date(year, start_month, 1)
    end = date(year + 1, start_month, 1) - timedelta(days=1)
    return start, end


# ------------------------------------------------------------ day counting
def count_leave_days(employee, tenant, start: date, end: date, start_half="full", end_half="full") -> Decimal:
    """Working days in range, excluding weekly offs and holidays, honouring half days."""
    wd = working_days_for(employee, tenant)
    hols = holidays_between(start, end, employee.location_id)
    days = ZERO
    for d in daterange(start, end):
        if d.weekday() not in wd or d in hols:
            continue
        days += ONE
    if days == ZERO:
        return ZERO
    if start == end:
        if start_half != "full":
            days -= HALF
    else:
        if start_half == "second":
            days -= HALF
        if end_half == "first":
            days -= HALF
    return max(days, ZERO)


# ------------------------------------------------------------ balances
def get_or_create_balance(employee, leave_type, year, tenant=None) -> LeaveBalance:
    tenant = tenant or employee.tenant
    bal, created = LeaveBalance.objects.get_or_create(
        tenant=tenant, employee=employee, leave_type=leave_type, year=year
    )
    if created:
        policy = (
            getattr(leave_type, "policy", None) or LeavePolicy.objects.filter(leave_type=leave_type).first()
        )
        if policy:
            _initial_credit(bal, policy, tenant)
    return bal


def _eligible(employee, policy) -> bool:
    if policy.employment_types and employee.employment_type not in policy.employment_types:
        return False
    if policy.applicable_after_days and employee.date_joined:
        if (timezone.localdate() - employee.date_joined).days < policy.applicable_after_days:
            return False
    return True


def _initial_credit(bal: LeaveBalance, policy: LeavePolicy, tenant):
    """First-time balance for a year: carry forward from previous year + yearly credit (prorated)."""
    prev = LeaveBalance.objects.filter(
        employee=bal.employee, leave_type=bal.leave_type, year=bal.year - 1
    ).first()
    if prev and policy.carry_forward_max > 0:
        bal.opening = max(min(prev.available, policy.carry_forward_max), ZERO)
    if policy.accrual == LeavePolicy.Accrual.YEARLY and _eligible(bal.employee, policy):
        credit = policy.days_per_year
        ys, ye = leave_year_bounds(tenant, bal.year)
        joined = bal.employee.date_joined
        if policy.prorate_on_joining and joined and ys < joined <= ye:
            months_left = 12 - ((joined.year - ys.year) * 12 + joined.month - ys.month)
            credit = round_half(policy.days_per_year * Decimal(months_left) / Decimal(12))
        bal.accrued = credit
    elif policy.accrual == LeavePolicy.Accrual.MONTHLY:
        # credit the months already elapsed in this leave year
        today = local_today(tenant)
        ys, _ = leave_year_bounds(tenant, bal.year)
        if today >= ys and _eligible(bal.employee, policy):
            elapsed = (today.year - ys.year) * 12 + today.month - ys.month + 1
            elapsed = max(1, min(elapsed, 12))
            bal.accrued = round_half(policy.days_per_year / Decimal(12) * Decimal(elapsed))
            bal.last_accrued_month = elapsed
    bal.save()


def balances_for(employee, tenant, year=None) -> list[LeaveBalance]:
    year = year or leave_year_for(tenant, local_today(tenant))
    out = []
    for lt in LeaveType.objects.filter(is_active=True).select_related("policy"):
        out.append(get_or_create_balance(employee, lt, year, tenant))
    return out


# ------------------------------------------------------------ apply / decide
def validate_request(
    employee, tenant, leave_type: LeaveType, start: date, end: date, start_half, end_half, exclude_pk=None
) -> Decimal:
    if end < start:
        raise ValidationError({"end_date": ["End date cannot be before start date."]})
    if (end - start).days > 365:
        raise ValidationError({"end_date": ["A single request cannot exceed one year."]})
    if not leave_type.is_active:
        raise ValidationError({"leave_type": ["This leave type is not active."]})
    if not leave_type.allow_half_day and (start_half != "full" or end_half != "full"):
        raise ValidationError({"start_half": ["Half days are not allowed for this leave type."]})
    today = local_today(tenant)
    if start < today and not leave_type.allow_past_dates:
        raise ValidationError({"start_date": ["This leave type cannot be applied for past dates."]})
    if leave_type.min_notice_days and start >= today and (start - today).days < leave_type.min_notice_days:
        raise ValidationError(
            {"start_date": [f"Requires at least {leave_type.min_notice_days} days notice."]}
        )

    overlap = LeaveRequest.objects.filter(
        employee=employee, status__in=("pending", "approved"), start_date__lte=end, end_date__gte=start
    )
    if exclude_pk:
        overlap = overlap.exclude(pk=exclude_pk)
    if overlap.exists():
        raise ValidationError({"start_date": ["You already have leave overlapping these dates."]})

    days = count_leave_days(employee, tenant, start, end, start_half, end_half)
    if days <= ZERO:
        raise ValidationError({"start_date": ["The selected dates contain no working days."]})
    if leave_type.max_days_per_request and days > leave_type.max_days_per_request:
        raise ValidationError({"end_date": [f"Maximum {leave_type.max_days_per_request} days per request."]})

    if leave_type.is_paid and not leave_type.allow_negative_balance:
        year = leave_year_for(tenant, start)
        bal = get_or_create_balance(employee, leave_type, year, tenant)
        if bal.available < days:
            raise ValidationError(
                {"leave_type": [f"Insufficient balance: {bal.available} day(s) available, {days} requested."]}
            )
    return days


@transaction.atomic
def apply(
    employee,
    tenant,
    *,
    leave_type,
    start_date,
    end_date,
    start_half="full",
    end_half="full",
    reason="",
    contact_during_leave="",
    attachment=None,
    actor=None,
) -> LeaveRequest:
    days = validate_request(employee, tenant, leave_type, start_date, end_date, start_half, end_half)
    req = LeaveRequest.objects.create(
        tenant=tenant,
        employee=employee,
        leave_type=leave_type,
        start_date=start_date,
        end_date=end_date,
        start_half=start_half,
        end_half=end_half,
        days=days,
        reason=reason,
        contact_during_leave=contact_during_leave,
        attachment=attachment,
        created_by=actor,
    )
    year = leave_year_for(tenant, start_date)
    bal = get_or_create_balance(employee, leave_type, year, tenant)
    LeaveBalance.objects.filter(pk=bal.pk).update(pending=F("pending") + days)
    if not leave_type.requires_approval:
        approve(req, tenant, actor=None, note="Auto-approved", auto=True)
    return req


def _mark_attendance(req: LeaveRequest, tenant):
    """Write ON_LEAVE attendance rows for the leave span (skips weekly offs/holidays)."""
    emp = req.employee
    wd = working_days_for(emp, tenant)
    hols = holidays_between(req.start_date, req.end_date, emp.location_id)
    for d in daterange(req.start_date, req.end_date):
        if d.weekday() not in wd or d in hols:
            continue
        rec, _ = AttendanceRecord.objects.get_or_create(
            tenant=tenant,
            employee=emp,
            date=d,
            defaults={
                "status": AttendanceRecord.Status.ON_LEAVE,
                "source": AttendanceRecord.Source.SYSTEM,
                "leave_request": req,
                "shift": emp.shift,
            },
        )
        if rec.status != AttendanceRecord.Status.ON_LEAVE and not rec.check_in:
            rec.status, rec.leave_request = AttendanceRecord.Status.ON_LEAVE, req
            rec.save(update_fields=["status", "leave_request", "updated_at"])


def _unmark_attendance(req: LeaveRequest):
    AttendanceRecord.objects.filter(leave_request=req, check_in__isnull=True).delete()
    AttendanceRecord.objects.filter(leave_request=req).update(leave_request=None)


def needs_hr_stage(req: LeaveRequest, by_staff: bool) -> bool:
    """True when this approval only completes the manager stage of a two-level leave type."""
    return req.leave_type.approval_levels >= 2 and req.approval_stage == 1 and not by_staff


@transaction.atomic
def approve(req: LeaveRequest, tenant, actor, note="", auto=False, by_staff=True) -> LeaveRequest:
    """Approve a pending request. For two-level types a manager's approval moves it to HR (still pending);
    an HR/admin approval is always final."""
    req = LeaveRequest.objects.select_for_update().select_related("leave_type").get(pk=req.pk)
    if req.status != LeaveRequest.Status.PENDING:
        raise ValidationError({"detail": ["This request has already been decided."]})
    if not auto and needs_hr_stage(req, by_staff):
        req.approval_stage = 2
        req.manager_approver, req.manager_approved_at, req.manager_note = actor, timezone.now(), note
        req.save(update_fields=["approval_stage", "manager_approver", "manager_approved_at", "manager_note", "updated_at"])
        return req
    req.status = LeaveRequest.Status.APPROVED
    req.approver, req.decided_at, req.decision_note = actor, timezone.now(), note
    req.save()
    year = leave_year_for(tenant, req.start_date)
    bal = get_or_create_balance(req.employee, req.leave_type, year, tenant)
    LeaveBalance.objects.filter(pk=bal.pk).update(pending=F("pending") - req.days, used=F("used") + req.days)
    _mark_attendance(req, tenant)
    return req


@transaction.atomic
def reject(req: LeaveRequest, tenant, actor, note="") -> LeaveRequest:
    req = LeaveRequest.objects.select_for_update().get(pk=req.pk)
    if req.status != LeaveRequest.Status.PENDING:
        raise ValidationError({"detail": ["This request has already been decided."]})
    req.status = LeaveRequest.Status.REJECTED
    req.approver, req.decided_at, req.decision_note = actor, timezone.now(), note
    req.save()
    year = leave_year_for(tenant, req.start_date)
    LeaveBalance.objects.filter(employee=req.employee, leave_type=req.leave_type, year=year).update(
        pending=F("pending") - req.days
    )
    return req


@transaction.atomic
def cancel(req: LeaveRequest, tenant, actor, note="") -> LeaveRequest:
    req = LeaveRequest.objects.select_for_update().get(pk=req.pk)
    if req.status not in (LeaveRequest.Status.PENDING, LeaveRequest.Status.APPROVED):
        raise ValidationError({"detail": ["Only pending or approved leave can be cancelled."]})
    if req.status == LeaveRequest.Status.APPROVED and req.end_date < local_today(tenant):
        raise ValidationError({"detail": ["Leave that has already been taken cannot be cancelled. Ask HR."]})
    year = leave_year_for(tenant, req.start_date)
    if req.status == LeaveRequest.Status.PENDING:
        LeaveBalance.objects.filter(employee=req.employee, leave_type=req.leave_type, year=year).update(
            pending=F("pending") - req.days
        )
    else:
        LeaveBalance.objects.filter(employee=req.employee, leave_type=req.leave_type, year=year).update(
            used=F("used") - req.days
        )
        _unmark_attendance(req)
    req.status = LeaveRequest.Status.CANCELLED
    req.decision_note = note or req.decision_note
    req.save()
    return req


# ------------------------------------------------------------ accrual
def run_monthly_accrual(tenant) -> dict:
    """Credit days_per_year/12 for the current month to every eligible balance. Idempotent."""
    today = local_today(tenant)
    year = leave_year_for(tenant, today)
    ys, _ = leave_year_bounds(tenant, year)
    month_index = (today.year - ys.year) * 12 + today.month - ys.month + 1  # 1..12
    credited = 0
    policies = LeavePolicy.objects.filter(
        accrual=LeavePolicy.Accrual.MONTHLY, leave_type__is_active=True
    ).select_related("leave_type")
    employees = list(
        Employee.objects.exclude(status=Employee.Status.EXITED).filter(
            Q(date_joined__isnull=True) | Q(date_joined__lte=today)
        )
    )
    for policy in policies:
        monthly = round_half(policy.days_per_year / Decimal(12))
        for emp in employees:
            if not _eligible(emp, policy):
                continue
            bal = get_or_create_balance(emp, policy.leave_type, year, tenant)
            if bal.last_accrued_month >= month_index:
                continue
            missing = month_index - bal.last_accrued_month
            LeaveBalance.objects.filter(pk=bal.pk).update(
                accrued=F("accrued") + monthly * missing, last_accrued_month=month_index
            )
            credited += 1
    return {"tenant": tenant.slug, "year": year, "month_index": month_index, "credited": credited}


# ------------------------------------------------------------ comp-off
def comp_off_type() -> LeaveType | None:
    return LeaveType.objects.filter(is_comp_off=True, is_active=True).first()


@transaction.atomic
def claim_comp_off(employee, tenant, *, work_date: date, days: Decimal, reason="", actor=None) -> CompOffClaim:
    lt = comp_off_type()
    if lt is None:
        raise ValidationError({"detail": ["Comp-off is not set up. HR needs a leave type marked as comp-off."]})
    if employee.status == Employee.Status.EXITED:
        raise ValidationError({"detail": ["Exited employees cannot claim comp-off."]})
    days = Decimal(days)
    if days not in (HALF, ONE):
        raise ValidationError({"days": ["Claim a full day (1) or half day (0.5)."]})
    today = local_today(tenant)
    if work_date > today:
        raise ValidationError({"work_date": ["You can only claim a day you have already worked."]})
    if (today - work_date).days > lt.comp_off_validity_days:
        raise ValidationError({"work_date": [f"Comp-off must be claimed within {lt.comp_off_validity_days} days."]})
    if day_type(employee, work_date, tenant) is None:
        raise ValidationError({"work_date": ["That was a regular working day, not a weekly off or holiday."]})
    rec = AttendanceRecord.objects.filter(employee=employee, date=work_date, check_in__isnull=False).first()
    if rec is None:
        raise ValidationError({"work_date": ["No check-in is recorded for that day."]})
    shift = shift_for(employee, tenant, work_date)
    need = (shift.full_day_minutes if days == ONE else shift.half_day_minutes) if shift else (480 if days == ONE else 240)
    if rec.worked_minutes < need:
        raise ValidationError(
            {"days": [f"You worked {rec.worked_minutes // 60}h {rec.worked_minutes % 60}m; "
                      f"a {'full' if days == ONE else 'half'}-day comp-off needs {need // 60}h {need % 60}m."]}
        )
    if CompOffClaim.objects.filter(employee=employee, work_date=work_date, status__in=CompOffClaim.OPEN).exists():
        raise ValidationError({"work_date": ["You already have a comp-off claim for that day."]})
    return CompOffClaim.objects.create(
        tenant=tenant, employee=employee, leave_type=lt, work_date=work_date, days=days, reason=reason, created_by=actor
    )


@transaction.atomic
def decide_comp_off(claim: CompOffClaim, tenant, actor, approve: bool, note="") -> CompOffClaim:
    claim = CompOffClaim.objects.select_for_update().select_related("leave_type").get(pk=claim.pk)
    if claim.status != CompOffClaim.Status.PENDING:
        raise ValidationError({"detail": ["This claim has already been decided."]})
    claim.approver, claim.decided_at, claim.decision_note = actor, timezone.now(), note
    if not approve:
        claim.status = CompOffClaim.Status.REJECTED
        claim.save()
        return claim
    claim.status = CompOffClaim.Status.APPROVED
    claim.credit_year = leave_year_for(tenant, local_today(tenant))
    claim.expires_on = claim.work_date + timedelta(days=claim.leave_type.comp_off_validity_days)
    claim.save()
    bal = get_or_create_balance(claim.employee, claim.leave_type, claim.credit_year, tenant)
    LeaveBalance.objects.filter(pk=bal.pk).update(accrued=F("accrued") + claim.days)
    return claim


def cancel_comp_off(claim: CompOffClaim) -> CompOffClaim:
    if claim.status != CompOffClaim.Status.PENDING:
        raise ValidationError({"detail": ["Only a pending claim can be cancelled."]})
    claim.status = CompOffClaim.Status.CANCELLED
    claim.save(update_fields=["status", "updated_at"])
    return claim


@transaction.atomic
def expire_comp_offs(tenant) -> int:
    """Lapse approved credits past their expiry. Leave taken is assumed to use the oldest credit first,
    so a credit only loses the part that later-expiring credits cannot account for."""
    today = local_today(tenant)
    due = list(
        CompOffClaim.objects.select_for_update()
        .filter(status=CompOffClaim.Status.APPROVED, expires_on__lt=today)
        .order_by("expires_on")
    )
    n = 0
    for claim in due:
        bal = get_or_create_balance(claim.employee, claim.leave_type, claim.credit_year, tenant)
        later = sum(
            (c.days for c in CompOffClaim.objects.filter(
                employee=claim.employee, leave_type=claim.leave_type, credit_year=claim.credit_year,
                status=CompOffClaim.Status.APPROVED, expires_on__gte=today,
            )),
            ZERO,
        )
        unused = min(max(bal.available - later, ZERO), claim.days)
        if unused > ZERO:
            LeaveBalance.objects.filter(pk=bal.pk).update(accrued=F("accrued") - unused)
        claim.status = CompOffClaim.Status.EXPIRED
        claim.expired_days = unused
        claim.save(update_fields=["status", "expired_days", "updated_at"])
        n += 1
    return n


# ------------------------------------------------------------ encashment
def encashed_this_year(employee, leave_type, year) -> Decimal:
    rows = LeaveEncashment.objects.filter(
        employee=employee, leave_type=leave_type, year=year,
        status__in=(LeaveEncashment.Status.PENDING, LeaveEncashment.Status.APPROVED, LeaveEncashment.Status.PAID),
    ).values_list("days", flat=True)
    return sum(rows, ZERO)


@transaction.atomic
def request_encashment(employee, tenant, *, leave_type: LeaveType, days: Decimal, reason="", actor=None):
    if not leave_type.allow_encashment or not leave_type.is_active:
        raise ValidationError({"leave_type": ["This leave type cannot be encashed."]})
    if employee.status == Employee.Status.EXITED:
        raise ValidationError({"detail": ["Exited employees are settled through the full and final settlement."]})
    days = Decimal(days)
    if days <= ZERO or days * 2 != int(days * 2):
        raise ValidationError({"days": ["Enter a positive number of days in half-day steps."]})
    year = leave_year_for(tenant, local_today(tenant))
    if leave_type.encashment_max_days is not None:
        done = encashed_this_year(employee, leave_type, year)
        if done + days > leave_type.encashment_max_days:
            left = max(leave_type.encashment_max_days - done, ZERO)
            raise ValidationError({"days": [f"At most {leave_type.encashment_max_days} day(s) a year; {left} left."]})
    bal = get_or_create_balance(employee, leave_type, year, tenant)
    bal = LeaveBalance.objects.select_for_update().get(pk=bal.pk)
    if bal.available - days < leave_type.encashment_min_balance:
        raise ValidationError(
            {"days": [f"{bal.available} day(s) available and {leave_type.encashment_min_balance} must remain."]}
        )
    enc = LeaveEncashment.objects.create(
        tenant=tenant, employee=employee, leave_type=leave_type, year=year, days=days, reason=reason, created_by=actor
    )
    LeaveBalance.objects.filter(pk=bal.pk).update(pending=F("pending") + days)
    return enc


def encashment_rate(employee, tenant) -> Decimal | None:
    """Per-day rate: monthly Basic / 30 from the current salary structure (None without one)."""
    from apps.payroll.services import BASIC, structure_on

    structure = structure_on(employee, local_today(tenant))
    if structure is None:
        return None
    basic = sum((Decimal(str(x.get("amount") or 0)) for x in structure.lines if x.get("code") == BASIC), ZERO)
    if basic <= ZERO:
        return None
    return (basic / Decimal(30)).quantize(Decimal("0.01"))


def _release(enc: LeaveEncashment, tenant, *, to_encashed=False):
    bal = get_or_create_balance(enc.employee, enc.leave_type, enc.year, tenant)
    upd = {"pending": F("pending") - enc.days}
    if to_encashed:
        upd["encashed"] = F("encashed") + enc.days
    LeaveBalance.objects.filter(pk=bal.pk).update(**upd)


@transaction.atomic
def decide_encashment(enc: LeaveEncashment, tenant, actor, approve: bool, note="", amount=None):
    enc = LeaveEncashment.objects.select_for_update().get(pk=enc.pk)
    if enc.status != LeaveEncashment.Status.PENDING:
        raise ValidationError({"detail": ["This request has already been decided."]})
    if not approve:
        if not (note or "").strip():
            raise ValidationError({"note": ["Give a reason for rejecting."]})
        enc.status = LeaveEncashment.Status.REJECTED
        _release(enc, tenant)
    else:
        rate = encashment_rate(enc.employee, tenant)
        if amount is None:
            if rate is None:
                raise ValidationError({"amount": ["No salary structure with Basic pay: enter the amount to pay."]})
            amount = rate * enc.days
        amount = Decimal(amount).quantize(Decimal("0.01"))
        if amount <= ZERO:
            raise ValidationError({"amount": ["Amount must be greater than zero."]})
        enc.per_day_rate = rate
        enc.amount = amount
        enc.status = LeaveEncashment.Status.APPROVED
        _release(enc, tenant, to_encashed=True)
    enc.approver, enc.decided_at, enc.decision_note = actor, timezone.now(), note
    enc.save()
    return enc


@transaction.atomic
def cancel_encashment(enc: LeaveEncashment, tenant) -> LeaveEncashment:
    enc = LeaveEncashment.objects.select_for_update().get(pk=enc.pk)
    if enc.status != LeaveEncashment.Status.PENDING:
        raise ValidationError({"detail": ["Only a pending request can be cancelled."]})
    enc.status = LeaveEncashment.Status.CANCELLED
    enc.save(update_fields=["status", "updated_at"])
    _release(enc, tenant)
    return enc
