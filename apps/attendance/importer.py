"""CSV import of biometric / time-clock data.

Two layouts are accepted (header row required, extra columns ignored):

* daily:   employee_code,date,check_in,check_out     (HH:MM in the tenant time zone)
* punches: employee_code,timestamp                   (first and last punch per work day)

Each punch is given a work day. Normally that is its local date, but an early-morning punch
belongs to the evening before when the shift that evening (rostered, else regular) runs past
midnight and the punch is within NIGHT_SPILL of its end, or when it follows the previous punch
by at most CONTINUATION (someone staying late). So a 22:00 to 06:00 night shift becomes one
record for the evening it began rather than two half-days.

Every row (daily) or employee-day (punches) yields a result: created / updated / error.
"""

from __future__ import annotations

import csv
import io
from datetime import date, datetime, time, timedelta

from apps.employees.models import Employee
from apps.organization.models import Shift

from . import services
from .models import AttendanceRecord, ShiftAssignment

DAILY_COLUMNS = ("employee_code", "date", "check_in", "check_out")
PUNCH_COLUMNS = ("employee_code", "timestamp")
MAX_ROWS = 5000
NIGHT_SPILL = timedelta(hours=4)  # punches up to 4 h after a night shift's end still count for it
CONTINUATION = timedelta(hours=4)  # a punch this soon after the previous one continues its work day
MAX_WORK_DAY = timedelta(hours=20)  # a continuation never stretches a work day beyond this

TEMPLATES = {
    "daily": [list(DAILY_COLUMNS), ["EMP0001", "2025-01-15", "09:05", "18:10"]],
    "punches": [
        list(PUNCH_COLUMNS),
        ["EMP0001", "2025-01-15 09:05"],
        ["EMP0001", "2025-01-15 13:02"],
        ["EMP0001", "2025-01-15 18:10"],
    ],
}


class CsvImportError(ValueError):
    pass


def template_csv(kind: str) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    for row in TEMPLATES.get(kind, TEMPLATES["daily"]):
        w.writerow(row)
    return buf.getvalue()


def _parse_date(value: str) -> date:
    value = value.strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise CsvImportError(f"Invalid date '{value}' (use YYYY-MM-DD).")


def _parse_time(value: str) -> time:
    value = value.strip()
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(value, fmt).time()
        except ValueError:
            continue
    raise CsvImportError(f"Invalid time '{value}' (use HH:MM, 24-hour).")


def _parse_timestamp(value: str, tz) -> datetime:
    value = value.strip()
    dt = None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%d/%m/%Y %H:%M", "%d/%m/%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%d-%m-%Y %H:%M:%S"):
            try:
                dt = datetime.strptime(value, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        raise CsvImportError(f"Invalid timestamp '{value}' (use YYYY-MM-DD HH:MM).")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def _crosses_midnight(shift) -> bool:
    return bool(shift and (shift.is_night_shift or shift.end_time <= shift.start_time))


def _work_days(emp, punches: list, rostered: dict, fallback) -> dict:
    """{work_day: [(timestamp, row), ...]} for one employee's sorted punches."""
    regular = emp.shift if emp.shift_id and emp.shift and emp.shift.is_active else fallback
    days: dict = {}
    prev_ts = prev_day = first_of_prev = None
    for ts, n in punches:
        local = ts.date()
        evening = local - timedelta(days=1)
        shift = rostered.get((emp.pk, evening), regular)
        day = local
        if prev_day is not None and ts - prev_ts <= CONTINUATION and ts - first_of_prev <= MAX_WORK_DAY:
            day = prev_day  # still the same stretch of work
        elif _crosses_midnight(shift):
            shift_end = datetime.combine(local, shift.end_time, tzinfo=ts.tzinfo)
            if ts <= shift_end + NIGHT_SPILL:
                day = evening
        bucket = days.setdefault(day, [])
        bucket.append((ts, n))
        prev_ts, prev_day, first_of_prev = ts, day, bucket[0][0]
    return days


def detect_kind(fieldnames) -> str:
    cols = {(c or "").strip().lower() for c in (fieldnames or [])}
    if {"employee_code", "date", "check_in"} <= cols:
        return "daily"
    if {"employee_code", "timestamp"} <= cols:
        return "punches"
    raise CsvImportError(
        "Unrecognised columns. Use employee_code,date,check_in,check_out or employee_code,timestamp."
    )


def run_import(tenant, text: str, actor=None, dry_run: bool = False) -> dict:
    reader = csv.DictReader(io.StringIO(text))
    kind = detect_kind(reader.fieldnames)
    rows = []
    for raw in reader:
        rows.append({(k or "").strip().lower(): (v or "").strip() for k, v in raw.items() if k})
        if len(rows) > MAX_ROWS:
            raise CsvImportError(f"Maximum {MAX_ROWS} rows per import.")
    tz = services.tenant_tz(tenant)
    today = services.local_today(tenant)
    employees = {e.employee_code.upper(): e for e in Employee.objects.select_related("shift", "location")}
    results: list[dict] = []

    # entries: (row_no, employee, day, check_in_at, check_out_at)
    entries = []
    if kind == "daily":
        for n, r in enumerate(rows, start=2):
            code = r.get("employee_code", "")
            try:
                emp = employees.get(code.upper())
                if not emp:
                    raise CsvImportError(f"Unknown employee code '{code}'.")
                day = _parse_date(r.get("date", ""))
                if not r.get("check_in"):
                    raise CsvImportError("check_in is required.")
                ci = datetime.combine(day, _parse_time(r["check_in"]), tzinfo=tz)
                co = None
                if r.get("check_out"):
                    co = datetime.combine(day, _parse_time(r["check_out"]), tzinfo=tz)
                    if co <= ci:  # overnight shift
                        co += timedelta(days=1)
                entries.append((n, emp, day, ci, co))
            except CsvImportError as exc:
                results.append({"row": n, "employee_code": code, "date": r.get("date") or None,
                                "result": "error", "message": str(exc)})
    else:
        per_emp: dict = {}
        for n, r in enumerate(rows, start=2):
            code = r.get("employee_code", "")
            try:
                emp = employees.get(code.upper())
                if not emp:
                    raise CsvImportError(f"Unknown employee code '{code}'.")
                ts = _parse_timestamp(r.get("timestamp", ""), tz)
                per_emp.setdefault(emp.pk, (emp, []))[1].append((ts, n))
            except CsvImportError as exc:
                results.append({"row": n, "employee_code": code, "date": None, "result": "error",
                                "message": str(exc)})
        all_ts = [ts for _, punches in per_emp.values() for ts, _ in punches]
        rostered = {}
        if all_ts:
            rostered = {
                (a.employee_id, a.date): a.shift
                for a in ShiftAssignment.objects.filter(
                    employee_id__in=list(per_emp),
                    date__range=(min(all_ts).date() - timedelta(days=1), max(all_ts).date()),
                ).select_related("shift")
            }
        fallback = (
            Shift.objects.filter(is_default=True, is_active=True).first()
            or Shift.objects.filter(is_active=True).first()
        )
        for emp, punches in per_emp.values():
            for day, punches_of_day in _work_days(emp, sorted(set(punches)), rostered, fallback).items():
                ci = punches_of_day[0][0]
                co = punches_of_day[-1][0] if len(punches_of_day) > 1 else None
                entries.append((min(n for _, n in punches_of_day), emp, day, ci, co))
        entries.sort(key=lambda e: e[0])

    seen: set = set()
    existing = set(
        AttendanceRecord.objects.filter(
            employee_id__in={e[1].pk for e in entries}, date__in={e[2] for e in entries}
        ).values_list("employee_id", "date")
    )
    for n, emp, day, ci, co in entries:
        base = {"row": n, "employee_code": emp.employee_code, "date": str(day),
                "check_in": ci.isoformat(), "check_out": co.isoformat() if co else None}
        if day > today:
            results.append({**base, "result": "error", "message": "Date is in the future."})
            continue
        if emp.date_joined and day < emp.date_joined:
            results.append({**base, "result": "error", "message": "Date is before the employee joined."})
            continue
        key = (emp.pk, day)
        outcome = "updated" if key in existing or key in seen else "created"
        seen.add(key)
        if not dry_run:
            services.upsert_manual(
                emp, tenant, day, ci, co, source=AttendanceRecord.Source.BIOMETRIC,
                note="Biometric import", actor=actor,
            )
        results.append({**base, "result": outcome, "message": ""})

    results.sort(key=lambda r: r["row"])
    summary = {k: sum(1 for r in results if r["result"] == k) for k in ("created", "updated", "error")}
    return {"kind": kind, "dry_run": dry_run, "summary": summary, "results": results}
