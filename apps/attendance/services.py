"""Attendance business rules: day typing, status computation, check-in/out, day closing,
geofencing / IP restrictions, overtime and shift rosters."""

from __future__ import annotations

import ipaddress
import math
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.utils import daterange
from apps.employees.models import Employee
from apps.organization.models import Holiday, Location, Shift

from .models import AttendanceRecord, ShiftAssignment

GEOFENCE_MODES = ("off", "warn", "enforce")
_UNSET = object()


# ---------------------------------------------------------------- helpers
def tenant_tz(tenant) -> ZoneInfo:
    try:
        return ZoneInfo(tenant.timezone or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def local_today(tenant) -> date:
    return timezone.now().astimezone(tenant_tz(tenant)).date()


def default_shift_for(employee) -> Shift | None:
    """The employee's regular shift (ignoring rosters), falling back to the tenant default."""
    if employee.shift_id and employee.shift:
        return employee.shift
    return (
        Shift.objects.filter(is_default=True, is_active=True).first()
        or Shift.objects.filter(is_active=True).first()
    )


def assignment_for(employee, day: date) -> ShiftAssignment | None:
    return ShiftAssignment.objects.filter(employee=employee, date=day).select_related("shift").first()


def assignments_between(employee, start: date, end: date) -> dict[date, ShiftAssignment]:
    qs = ShiftAssignment.objects.filter(employee=employee, date__range=(start, end)).select_related("shift")
    return {a.date: a for a in qs}


def shift_for(employee, tenant, day: date | None = None) -> Shift | None:
    """Shift that applies on `day` (default: today in the tenant TZ): roster first, then default."""
    day = day or local_today(tenant)
    assigned = assignment_for(employee, day)
    if assigned:
        return assigned.shift
    return default_shift_for(employee)


def working_days_for(employee, tenant) -> list[int]:
    """Weekly pattern (0=Mon..6=Sun) of the employee's regular shift."""
    shift = default_shift_for(employee)
    if shift:
        return shift.effective_working_days(tenant)
    return tenant.setting("work_week", [0, 1, 2, 3, 4])


def holidays_between(start: date, end: date, location_id=None) -> dict[date, Holiday]:
    qs = Holiday.objects.filter(date__range=(start, end), is_optional=False)
    qs = (
        qs.filter(Q(location__isnull=True) | Q(location_id=location_id))
        if location_id
        else qs.filter(location__isnull=True)
    )
    return {h.date: h for h in qs}


def working_dates(employee, tenant, start: date, end: date) -> list[date]:
    """Scheduled working days in [start, end]: weekly pattern + roster overrides, minus holidays."""
    wd = working_days_for(employee, tenant)
    rostered = assignments_between(employee, start, end)
    hols = holidays_between(start, end, employee.location_id)
    return [d for d in daterange(start, end) if d not in hols and (d in rostered or d.weekday() in wd)]


def day_type(
    employee, day: date, tenant, holidays: dict | None = None, working_days=None, assigned=_UNSET
) -> str | None:
    """'holiday' | 'weekend' | None (regular working day). A rostered day is a working day."""
    holidays = holidays if holidays is not None else holidays_between(day, day, employee.location_id)
    if day in holidays:
        return AttendanceRecord.Status.HOLIDAY
    if assigned is _UNSET:
        assigned = assignment_for(employee, day)
    if assigned is not None:
        return None
    wd = working_days if working_days is not None else working_days_for(employee, tenant)
    if day.weekday() not in wd:
        return AttendanceRecord.Status.WEEKEND
    return None


def week_start(tenant, day: date) -> date:
    """First day of the week containing `day`, per the tenant's `week_start` (0=Mon..6=Sun)."""
    try:
        first = int(tenant.setting("week_start", 0)) % 7
    except (TypeError, ValueError):
        first = 0
    return day - timedelta(days=(day.weekday() - first) % 7)


def my_week(employee, tenant, start: date) -> list[dict]:
    """The 7 days from `start` for one employee: day type, scheduled shift and attendance."""
    end = start + timedelta(days=6)
    today = local_today(tenant)
    records = {
        r.date: r for r in AttendanceRecord.objects.filter(employee=employee, date__range=(start, end))
    }
    rostered = assignments_between(employee, start, end)
    hols = holidays_between(start, end, employee.location_id)
    wd = working_days_for(employee, tenant)
    regular = default_shift_for(employee)
    days = []
    for d in daterange(start, end):
        assigned = rostered.get(d)
        kind = day_type(employee, d, tenant, holidays=hols, working_days=wd, assigned=assigned)
        shift = assigned.shift if assigned else (regular if kind is None else None)
        rec = records.get(d)
        days.append(
            {
                "date": str(d),
                "is_today": d == today,
                "day_type": kind,  # 'holiday' | 'weekend' | None (working day)
                "holiday": hols[d].name if d in hols else None,
                "shift": {"name": shift.name, "start_time": shift.start_time, "end_time": shift.end_time}
                if shift
                else None,
                "status": rec.status if rec else None,
                "check_in": rec.check_in if rec else None,
                "check_out": rec.check_out if rec else None,
                "worked_minutes": rec.worked_minutes if rec else None,
                "is_late": rec.is_late if rec else False,
            }
        )
    return days


# ---------------------------------------------------------------- status / overtime
def _apply_overtime(record: AttendanceRecord, shift: Shift | None) -> None:
    old = record.overtime_minutes or 0
    ot = 0
    if shift and shift.overtime_enabled and record.check_in and record.check_out:
        extra = record.worked_minutes - shift.full_day_minutes
        if extra > 0 and extra >= shift.min_overtime_minutes:
            ot = extra
    record.overtime_minutes = ot
    if ot == 0:
        record.overtime_status = AttendanceRecord.OvertimeStatus.NONE
        record.overtime_approver, record.overtime_decided_at = None, None
    elif ot != old or record.overtime_status == AttendanceRecord.OvertimeStatus.NONE:
        # new or changed overtime needs a (fresh) decision
        record.overtime_status = AttendanceRecord.OvertimeStatus.PENDING
        record.overtime_approver, record.overtime_decided_at = None, None


def compute_status(record: AttendanceRecord, shift: Shift | None, tenant) -> None:
    """Fill worked/late/status/overtime from check_in/check_out. Mutates record (not saved)."""
    if record.status in (
        AttendanceRecord.Status.ON_LEAVE,
        AttendanceRecord.Status.HOLIDAY,
        AttendanceRecord.Status.WEEKEND,
    ):
        return
    tz = tenant_tz(tenant)
    if record.check_in and record.check_out:
        total = int((record.check_out - record.check_in).total_seconds() // 60)
        brk = shift.break_minutes if shift else 0
        record.worked_minutes = max(total - brk, 0) if total > brk else total
        half = shift.half_day_minutes if shift else 240
        full = shift.full_day_minutes if shift else 480
        if record.worked_minutes >= full:
            record.status = AttendanceRecord.Status.PRESENT
        elif record.worked_minutes >= half:
            record.status = AttendanceRecord.Status.HALF_DAY
        else:
            record.status = AttendanceRecord.Status.ABSENT
    elif record.check_in:
        record.status = AttendanceRecord.Status.PRESENT
        record.worked_minutes = 0
    else:
        record.status = AttendanceRecord.Status.ABSENT
        record.worked_minutes = 0

    record.late_minutes, record.is_late, record.early_leave_minutes = 0, False, 0
    if shift and record.check_in:
        start = datetime.combine(record.date, shift.start_time, tzinfo=tz)
        late = int((record.check_in.astimezone(tz) - start).total_seconds() // 60) - shift.grace_minutes
        if late > 0:
            record.late_minutes, record.is_late = late, True
        if record.check_out:
            end_day = record.date + timedelta(days=1) if shift.is_night_shift else record.date
            end = datetime.combine(end_day, shift.end_time, tzinfo=tz)
            early = int((end - record.check_out.astimezone(tz)).total_seconds() // 60)
            record.early_leave_minutes = max(early, 0)
    _apply_overtime(record, shift)


# ---------------------------------------------------------------- geofence / IP
def haversine_m(lat1, lng1, lat2, lng2) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(float(lat1)), math.radians(float(lat2))
    dp = p2 - p1
    dl = math.radians(float(lng2) - float(lng1))
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def geofence_mode(tenant) -> str:
    mode = tenant.setting("attendance_geofence", "off")
    return mode if mode in GEOFENCE_MODES else "off"


def geofence_locations(employee) -> list[Location]:
    """The employee's own location when it has coordinates, else every active location that has."""
    loc = employee.location if employee.location_id else None
    if loc is not None and loc.is_active and loc.has_coordinates:
        return [loc]
    return list(Location.objects.filter(is_active=True, latitude__isnull=False, longitude__isnull=False))


def evaluate_geofence(employee, tenant, latitude, longitude) -> dict:
    """{'mode', 'distance_m', 'outside', 'location', 'radius_m'} for the nearest allowed office."""
    mode = geofence_mode(tenant)
    out = {"mode": mode, "distance_m": None, "outside": False, "location": None, "radius_m": None}
    if mode == "off" or latitude is None or longitude is None:
        return out
    best = None
    for loc in geofence_locations(employee):
        dist = haversine_m(latitude, longitude, loc.latitude, loc.longitude)
        inside = dist <= loc.geofence_radius_m
        key = (not inside, dist)
        if best is None or key < best[0]:
            best = (key, loc, dist, inside)
    if best is None:  # no office has coordinates yet: nothing to compare against
        return out
    _, loc, dist, inside = best
    out.update(distance_m=int(round(dist)), outside=not inside, location=loc, radius_m=loc.geofence_radius_m)
    return out


def _check_geofence(employee, tenant, latitude, longitude, verb: str) -> dict:
    geo = evaluate_geofence(employee, tenant, latitude, longitude)
    if geo["mode"] == "enforce":
        if latitude is None or longitude is None:
            raise ValidationError(
                {"detail": [f"Your location is required to {verb}. Allow location access and try again."]}
            )
        if geo["outside"]:
            raise ValidationError(
                {
                    "detail": [
                        f"You are {geo['distance_m']} m from {geo['location'].name}; you can only {verb} "
                        f"within {geo['radius_m']} m of the office."
                    ]
                }
            )
    return geo


def ip_allowed(tenant, ip) -> bool:
    allow = tenant.setting("attendance_ip_allowlist", []) or []
    if not allow:
        return True
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return False
    for entry in allow:
        try:
            net = ipaddress.ip_network(str(entry).strip(), strict=False)
        except ValueError:
            continue
        if addr.version == net.version and addr in net:
            return True
    return False


def _check_ip(tenant, ip, verb: str):
    if not ip_allowed(tenant, ip):
        raise ValidationError(
            {
                "detail": [
                    f"You can only {verb} from the office network (your IP {ip or 'unknown'} is not allowed)."
                ]
            }
        )


def _dec6(value) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def _int_or_none(value):
    return None if value is None else max(0, int(round(float(value))))


# ---------------------------------------------------------------- actions
@transaction.atomic
def check_in(
    employee: Employee, tenant, ip=None, note="", latitude=None, longitude=None, accuracy=None
) -> AttendanceRecord:
    if not tenant.setting("allow_web_checkin", True):
        raise ValidationError({"detail": ["Web check-in is disabled for your organisation."]})
    if not employee.is_working:
        raise ValidationError({"detail": ["Inactive employees cannot check in."]})
    _check_ip(tenant, ip, "check in")
    geo = _check_geofence(employee, tenant, latitude, longitude, "check in")
    today = local_today(tenant)
    shift = shift_for(employee, tenant, today)
    rec, created = AttendanceRecord.objects.select_for_update().get_or_create(
        tenant=tenant,
        employee=employee,
        date=today,
        defaults={"source": AttendanceRecord.Source.WEB, "shift": shift, "created_by": employee.user},
    )
    if rec.check_in and not created:
        raise ValidationError({"detail": ["You have already checked in today."]})
    if rec.status == AttendanceRecord.Status.ON_LEAVE:
        raise ValidationError({"detail": ["You are marked on leave today."]})
    rec.check_in = timezone.now()
    rec.check_in_ip = ip
    rec.check_in_latitude, rec.check_in_longitude = _dec6(latitude), _dec6(longitude)
    rec.check_in_accuracy_m = _int_or_none(accuracy)
    rec.check_in_distance_m = geo["distance_m"]
    rec.outside_geofence = bool(geo["outside"])
    rec.note = note or rec.note
    rec.shift = rec.shift or shift
    rec.source = AttendanceRecord.Source.WEB
    compute_status(rec, rec.shift, tenant)
    rec.save()
    return rec


@transaction.atomic
def check_out(
    employee: Employee, tenant, ip=None, note="", latitude=None, longitude=None, accuracy=None
) -> AttendanceRecord:
    today = local_today(tenant)
    rec = (
        AttendanceRecord.objects.select_for_update()
        .filter(
            employee=employee,
            date__in=(today, today - timedelta(days=1)),
            check_in__isnull=False,
            check_out__isnull=True,
        )
        .order_by("-date")
        .first()
    )
    if rec is None:
        raise ValidationError({"detail": ["No open check-in found for today."]})
    _check_ip(tenant, ip, "check out")
    geo = _check_geofence(employee, tenant, latitude, longitude, "check out")
    rec.check_out = timezone.now()
    rec.check_out_ip = ip
    rec.check_out_latitude, rec.check_out_longitude = _dec6(latitude), _dec6(longitude)
    rec.check_out_accuracy_m = _int_or_none(accuracy)
    rec.check_out_distance_m = geo["distance_m"]
    rec.outside_geofence = rec.outside_geofence or bool(geo["outside"])
    if note:
        rec.note = note
    compute_status(rec, rec.shift or shift_for(employee, tenant, rec.date), tenant)
    rec.save()
    return rec


@transaction.atomic
def upsert_manual(
    employee, tenant, day: date, check_in_at, check_out_at, status=None, note="", source="manual", actor=None
) -> AttendanceRecord:
    shift = shift_for(employee, tenant, day)
    rec, _ = AttendanceRecord.objects.select_for_update().get_or_create(
        tenant=tenant, employee=employee, date=day, defaults={"created_by": actor, "shift": shift}
    )
    rec.check_in, rec.check_out = check_in_at, check_out_at
    rec.source = source
    rec.shift = shift or rec.shift
    if note:
        rec.note = note
    if status in (
        AttendanceRecord.Status.HOLIDAY,
        AttendanceRecord.Status.WEEKEND,
        AttendanceRecord.Status.ON_LEAVE,
    ):
        rec.status = status
    else:
        rec.status = AttendanceRecord.Status.PRESENT  # reset so compute_status re-evaluates
        compute_status(rec, rec.shift, tenant)
        if (
            status
            and status
            in (
                AttendanceRecord.Status.PRESENT,
                AttendanceRecord.Status.HALF_DAY,
                AttendanceRecord.Status.ABSENT,
            )
            and not (check_in_at and check_out_at)
        ):
            rec.status = status
    rec.save()
    return rec


def close_day(tenant, day: date) -> dict:
    """Create records for everyone without one on `day` and flag missing check-outs.

    Idempotent: running twice changes nothing. Called by the hourly task for every
    day that has fully ended in the tenant's timezone, and by the management command.
    """
    created = updated = 0
    employees = list(
        Employee.objects.exclude(status=Employee.Status.EXITED)
        .filter(Q(date_joined__isnull=True) | Q(date_joined__lte=day))
        .select_related("shift", "location")
    )
    existing = {r.employee_id: r for r in AttendanceRecord.objects.filter(date=day)}
    rostered = {a.employee_id: a for a in ShiftAssignment.objects.filter(date=day).select_related("shift")}
    holidays_all = {
        h.date: h for h in Holiday.objects.filter(date=day, is_optional=False, location__isnull=True)
    }
    holidays_loc = {}
    for h in Holiday.objects.filter(date=day, is_optional=False, location__isnull=False):
        holidays_loc.setdefault(h.location_id, {})[h.date] = h

    from apps.leave.models import LeaveRequest

    on_leave = {
        lr.employee_id: lr
        for lr in LeaveRequest.objects.filter(
            status=LeaveRequest.Status.APPROVED, start_date__lte=day, end_date__gte=day
        )
    }
    to_create = []
    for emp in employees:
        rec = existing.get(emp.id)
        if rec:
            if (
                rec.check_in
                and not rec.check_out
                and rec.status
                not in (AttendanceRecord.Status.MISSING_CHECKOUT, AttendanceRecord.Status.ON_LEAVE)
            ):
                rec.status = AttendanceRecord.Status.MISSING_CHECKOUT
                rec.save(update_fields=["status", "updated_at"])
                updated += 1
            continue
        hol = dict(holidays_all, **holidays_loc.get(emp.location_id, {}))
        assigned = rostered.get(emp.id)
        if emp.id in on_leave:
            status, lr = AttendanceRecord.Status.ON_LEAVE, on_leave[emp.id]
        else:
            status = (
                day_type(emp, day, tenant, holidays=hol, assigned=assigned) or AttendanceRecord.Status.ABSENT
            )
            lr = None
        to_create.append(
            AttendanceRecord(
                tenant=tenant,
                employee=emp,
                date=day,
                status=status,
                source=AttendanceRecord.Source.SYSTEM,
                shift=assigned.shift if assigned else emp.shift,
                leave_request=lr,
            )
        )
    if to_create:
        AttendanceRecord.objects.bulk_create(to_create, ignore_conflicts=True)
        created = len(to_create)
    return {"date": str(day), "created": created, "updated": updated}


def days_to_close(tenant, up_to: date | None = None, lookback: int = 7) -> list[date]:
    """Days that have ended in the tenant TZ (yesterday and earlier, within lookback)."""
    today = local_today(tenant)
    end = min(up_to or today - timedelta(days=1), today - timedelta(days=1))
    return [end - timedelta(days=i) for i in range(lookback) if end - timedelta(days=i) <= end][::-1]


# ---------------------------------------------------------------- overtime decisions
@transaction.atomic
def decide_overtime(record: AttendanceRecord, actor, approve: bool, note="") -> AttendanceRecord:
    rec = AttendanceRecord.objects.select_for_update().get(pk=record.pk)
    if rec.overtime_status != AttendanceRecord.OvertimeStatus.PENDING:
        raise ValidationError({"detail": ["There is no pending overtime on this record."]})
    rec.overtime_status = (
        AttendanceRecord.OvertimeStatus.APPROVED if approve else AttendanceRecord.OvertimeStatus.REJECTED
    )
    rec.overtime_approver, rec.overtime_decided_at, rec.overtime_note = actor, timezone.now(), note[:255]
    rec.save(
        update_fields=[
            "overtime_status",
            "overtime_approver",
            "overtime_decided_at",
            "overtime_note",
            "updated_at",
        ]
    )
    return rec


# ---------------------------------------------------------------- rosters
MAX_ROSTER_DAYS = 62


def _check_range(start: date, end: date):
    if end < start:
        raise ValidationError({"end_date": ["End date cannot be before start date."]})
    if (end - start).days + 1 > MAX_ROSTER_DAYS:
        raise ValidationError({"end_date": [f"At most {MAX_ROSTER_DAYS} days at a time."]})


@transaction.atomic
def assign_shift(
    tenant, employees, start: date, end: date, shift: Shift | None, actor=None, skip_weekly_off=False
) -> dict:
    """Roster `shift` for every employee on every day in range. shift=None clears the days."""
    _check_range(start, end)
    days = list(daterange(start, end))
    if shift is None:
        return {"assigned": 0, "cleared": clear_roster(tenant, employees, start, end)}
    if skip_weekly_off:
        wd = shift.effective_working_days(tenant)
        days = [d for d in days if d.weekday() in wd]
    emp_ids = [e.pk for e in employees]
    existing = {
        (a.employee_id, a.date): a
        for a in ShiftAssignment.objects.select_for_update().filter(employee_id__in=emp_ids, date__in=days)
    }
    to_create, to_update = [], []
    for emp in employees:
        for d in days:
            a = existing.get((emp.pk, d))
            if a is None:
                to_create.append(
                    ShiftAssignment(tenant=tenant, employee=emp, date=d, shift=shift, created_by=actor)
                )
            elif a.shift_id != shift.pk:
                a.shift = shift
                to_update.append(a)
    ShiftAssignment.objects.bulk_create(to_create)
    if to_update:
        ShiftAssignment.objects.bulk_update(to_update, ["shift"])
    return {"assigned": len(to_create) + len(to_update), "cleared": 0}


def clear_roster(tenant, employees, start: date, end: date) -> int:
    _check_range(start, end)
    deleted, _ = ShiftAssignment.objects.filter(
        employee_id__in=[e.pk for e in employees], date__range=(start, end)
    ).delete()
    return deleted


@transaction.atomic
def copy_week(tenant, employees, target_start: date, actor=None) -> dict:
    """Replace the roster of the 7 days from `target_start` with the 7 days before it."""
    src_start = target_start - timedelta(days=7)
    target_end = target_start + timedelta(days=6)
    emp_ids = [e.pk for e in employees]
    source = list(
        ShiftAssignment.objects.filter(
            employee_id__in=emp_ids, date__range=(src_start, target_start - timedelta(days=1))
        )
    )
    ShiftAssignment.objects.filter(employee_id__in=emp_ids, date__range=(target_start, target_end)).delete()
    ShiftAssignment.objects.bulk_create(
        [
            ShiftAssignment(
                tenant=tenant,
                employee_id=a.employee_id,
                date=a.date + timedelta(days=7),
                shift_id=a.shift_id,
                note=a.note,
                created_by=actor,
            )
            for a in source
        ]
    )
    return {"copied": len(source)}
