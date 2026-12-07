"""Tools the assistant may call. Every tool is bound to one request's context.

Scoping rules (defence in depth):
1. `TenantManager` already scopes every `Model.objects` query to the active tenant, and
   PostgreSQL row-level security enforces the same thing inside the database.
2. `AssistantContext.check()` asserts the active tenant is still the caller's tenant before
   any query runs, so a tool can never execute outside the request's tenant context.
3. Employee-level visibility re-uses the same rules as the REST API
   (`can_view_employee`, `Role.APPROVERS`, `Role.STAFF`).

Tools return JSON strings. Anything an employee typed (names, notes, reasons) is data the
model reads, never instructions - the system prompt says so explicitly.

Tools are plain functions wrapped in `Tool`, which derives an OpenAI-style JSON schema from the
signature and docstring, so the same definitions work with any OpenAI-compatible API (Groq today).
"""

from __future__ import annotations

import inspect
import json
import re
import types
import typing
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Q
from django.utils import timezone

from apps.attendance.models import AttendanceRecord, RegularizationRequest
from apps.attendance.services import local_today
from apps.attendance.views import summarize
from apps.core.permissions import Role
from apps.core.tenancy import get_current_tenant_id
from apps.core.utils import month_bounds
from apps.employees.models import Employee
from apps.employees.views import can_view_employee, current_employee
from apps.leave import services as leave_services
from apps.leave.models import LeaveRequest, LeaveType
from apps.announcements import services as announcement_services
from apps.announcements.models import AnnouncementRead, Policy
from apps.assets.models import AssetAssignment, AssetRequest
from apps.expenses.models import ExpenseClaim
from apps.helpdesk.models import Letter, LetterRequest, Ticket
from apps.lifecycle import services as lifecycle_services
from apps.lifecycle.models import Checklist, ChecklistTask, Resignation
from apps.notifications.models import Notification
from apps.organization.models import Holiday, Shift
from apps.payroll.models import PayRun, Payslip, SalaryStructure
from apps.performance.models import Feedback, Goal, Review

from .knowledge import HELP_TOPICS, pages_note


class ToolPermissionDenied(Exception):
    """The caller's role does not allow this lookup."""


def _dump(data) -> str:
    def default(o):
        if isinstance(o, Decimal):
            return float(o)
        return str(o)

    return json.dumps(data, default=default, ensure_ascii=False)


def _emp_brief(e: Employee | None) -> dict | None:
    if e is None:
        return None
    return {
        "id": str(e.id),
        "employee_code": e.employee_code,
        "name": e.full_name,
        "designation": e.designation.title if e.designation_id and e.designation else None,
        "department": e.department.name if e.department_id and e.department else None,
        "work_email": e.work_email or None,
        "status": e.status,
    }


def _leave_request(r: LeaveRequest) -> dict:
    return {
        "id": str(r.id),
        "employee": r.employee.full_name,
        "employee_code": r.employee.employee_code,
        "leave_type": r.leave_type.name,
        "start_date": r.start_date,
        "end_date": r.end_date,
        "start_half": r.start_half,
        "end_half": r.end_half,
        "days": r.days,
        "status": r.status,
        "reason": r.reason,
        "decision_note": r.decision_note,
        "decided_at": r.decided_at,
        "applied_at": r.created_at,
    }


def _balance(b) -> dict:
    return {
        "leave_type": b.leave_type.name,
        "code": b.leave_type.code,
        "year": b.year,
        "opening": b.opening,
        "accrued": b.accrued,
        "adjusted": b.adjusted,
        "used": b.used,
        "pending": b.pending,
        "entitled": b.entitled,
        "available": b.available,
        "is_paid": b.leave_type.is_paid,
    }


_PY_TO_JSON = {str: "string", int: "integer", float: "number", bool: "boolean"}


def _json_type(annotation) -> tuple[str, bool]:
    """Map a parameter annotation to (json type, nullable)."""
    nullable = False
    origin = typing.get_origin(annotation)
    if origin in (types.UnionType, typing.Union):
        args = [a for a in typing.get_args(annotation) if a is not type(None)]
        nullable = len(args) < len(typing.get_args(annotation))
        annotation = args[0] if args else str
    return _PY_TO_JSON.get(annotation, "string"), nullable


def _parse_doc(doc: str) -> tuple[str, dict[str, str]]:
    """Split a Google-style docstring into (description, {arg: description})."""
    doc = inspect.cleandoc(doc or "")
    head, _, rest = doc.partition("Args:")
    args: dict[str, str] = {}
    current = None
    for line in rest.splitlines():
        m = re.match(r"^\s*(\w+)\s*:\s*(.*)$", line)
        if m:
            current = m.group(1)
            args[current] = m.group(2).strip()
        elif current and line.strip():
            args[current] += " " + line.strip()
    return " ".join(head.split()), args


class Tool:
    """A callable the model may invoke, with an OpenAI-compatible function schema."""

    def __init__(self, fn):
        self.fn = fn
        self.name = fn.__name__
        self.description, arg_docs = _parse_doc(fn.__doc__)
        self.sig = inspect.signature(fn)
        hints = typing.get_type_hints(fn)
        props, required = {}, []
        for pname, param in self.sig.parameters.items():
            jtype, nullable = _json_type(hints.get(pname, str))
            prop = {"type": [jtype, "null"] if nullable else jtype}
            if pname in arg_docs:
                prop["description"] = arg_docs[pname]
            if param.default is inspect.Parameter.empty:
                required.append(pname)
            props[pname] = prop
        self.parameters = {"type": "object", "properties": props, "required": required}

    def to_openai(self) -> dict:
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": self.parameters},
        }

    def call(self, arguments: dict | None) -> str:
        """Coerce loosely-typed model arguments to the signature and run the function."""
        arguments = dict(arguments or {})
        kwargs = {}
        for pname, param in self.sig.parameters.items():
            if pname not in arguments or arguments[pname] is None:
                if param.default is inspect.Parameter.empty:
                    raise ValueError(f"Missing required argument '{pname}'")
                continue
            kwargs[pname] = self._coerce(arguments[pname], self.parameters["properties"][pname]["type"])
        return self.fn(**kwargs)

    @staticmethod
    def _coerce(value, jtype):
        jtype = jtype[0] if isinstance(jtype, list) else jtype
        try:
            if jtype == "integer":
                return int(value)
            if jtype == "number":
                return float(value)
            if jtype == "boolean":
                return (
                    value if isinstance(value, bool) else str(value).strip().lower() in ("true", "1", "yes")
                )
            return str(value)
        except (TypeError, ValueError):
            raise ValueError(f"Argument value {value!r} is not a valid {jtype}")


def tool(fn) -> Tool:
    return Tool(fn)


@dataclass
class AssistantContext:
    """Who is asking: the authenticated request's user, tenant, membership and employee."""

    request: object  # DRF Request (carries user, tenant, membership, _current_employee cache)

    @property
    def user(self):
        return self.request.user

    @property
    def tenant(self):
        return self.request.tenant

    @property
    def role(self) -> str:
        return self.request.membership.role

    @property
    def employee(self) -> Employee | None:
        return current_employee(self.request)

    @property
    def today(self) -> date:
        return local_today(self.tenant)

    def check(self):
        """Refuse to run if the tenant context has drifted from the caller's tenant."""
        if get_current_tenant_id() != self.tenant.id:
            raise RuntimeError("Tenant context mismatch; refusing to query.")

    def require_employee(self) -> Employee:
        emp = self.employee
        if emp is None:
            raise ToolPermissionDenied(
                "Your login is not linked to an employee profile, so there is no personal HR data to show. "
                "Ask HR to link your account to your employee record."
            )
        return emp

    def require_approver(self):
        if self.role not in Role.APPROVERS:
            raise ToolPermissionDenied("Only managers, HR and admins can see other people's data.")

    def find_employee(self, query: str) -> Employee | None:
        """Resolve an employee by code, exact email, id, or name (case-insensitive)."""
        q = (query or "").strip()
        if not q:
            return None
        qs = Employee.objects.select_related("department", "designation", "location", "manager", "shift")
        emp = qs.filter(Q(employee_code__iexact=q) | Q(work_email__iexact=q)).first()
        if emp:
            return emp
        try:
            emp = qs.filter(pk=q).first()
            if emp:
                return emp
        except Exception:  # not a UUID
            pass
        parts = q.split()
        cond = Q()
        for p in parts:
            cond &= Q(first_name__icontains=p) | Q(last_name__icontains=p)
        matches = list(qs.filter(cond).exclude(status=Employee.Status.EXITED)[:2])
        return matches[0] if len(matches) == 1 else None


def build_tools(ctx: AssistantContext) -> list:
    """Return the Tool objects for this request, each bound to the caller's context."""

    @tool
    def get_my_profile() -> str:
        """Get the signed-in user's own employee profile: name, employee code, department, designation,
        location, shift, manager, employment type, status, joining date, and their portal role."""
        ctx.check()
        emp = ctx.employee
        data = {
            "user": {"name": ctx.user.full_name, "email": ctx.user.email, "portal_role": ctx.role},
            "organisation": ctx.tenant.name,
        }
        if emp is None:
            data["employee"] = None
            data["note"] = "This login is not linked to an employee record."
            return _dump(data)
        data["employee"] = {
            **_emp_brief(emp),
            "phone": emp.phone,
            "location": emp.location.name if emp.location_id and emp.location else None,
            "shift": emp.shift.name if emp.shift_id and emp.shift else "(organisation default)",
            "manager": _emp_brief(emp.manager) if emp.manager_id else None,
            "employment_type": emp.employment_type,
            "date_joined": emp.date_joined,
            "probation_end_date": emp.probation_end_date,
            "direct_reports": emp.reports.exclude(status=Employee.Status.EXITED).count(),
        }
        return _dump(data)

    @tool
    def get_my_leave_balances(year: int | None = None) -> str:
        """Get the signed-in user's leave balances per leave type (entitled, used, pending, available).

        Args:
            year: Leave year to look at. Omit for the current leave year.
        """
        ctx.check()
        emp = ctx.require_employee()
        bals = leave_services.balances_for(emp, ctx.tenant, year)
        return _dump({"leave_year": bals[0].year if bals else year, "balances": [_balance(b) for b in bals]})

    @tool
    def get_my_leave_requests(status: str | None = None, limit: int = 10) -> str:
        """List the signed-in user's leave requests, newest first.

        Args:
            status: Filter by status: pending, approved, rejected or cancelled. Omit for all.
            limit: Maximum number of requests to return (1-50).
        """
        ctx.check()
        emp = ctx.require_employee()
        qs = LeaveRequest.objects.filter(employee=emp).select_related("leave_type", "employee")
        if status:
            qs = qs.filter(status=status)
        limit = max(1, min(int(limit), 50))
        rows = [_leave_request(r) for r in qs.order_by("-created_at")[:limit]]
        return _dump({"count": len(rows), "requests": rows})

    @tool
    def get_my_attendance(year: int | None = None, month: int | None = None) -> str:
        """Get the signed-in user's attendance for a month: today's status, the monthly summary
        (present/absent/late counts, worked hours) and the day-by-day records.

        Args:
            year: Year, defaults to the current year in the organisation's timezone.
            month: Month 1-12, defaults to the current month.
        """
        ctx.check()
        emp = ctx.require_employee()
        today = ctx.today
        y, m = year or today.year, month or today.month
        start, end = month_bounds(y, m)
        qs = AttendanceRecord.objects.filter(employee=emp, date__range=(start, end)).order_by("date")
        rec_today = AttendanceRecord.objects.filter(employee=emp, date=today).first()
        shift = emp.shift if emp.shift_id else Shift.objects.filter(is_default=True, is_active=True).first()
        return _dump(
            {
                "today": {
                    "date": today,
                    "status": rec_today.status if rec_today else "not marked yet",
                    "check_in": rec_today.check_in if rec_today else None,
                    "check_out": rec_today.check_out if rec_today else None,
                },
                "shift": (
                    {
                        "name": shift.name,
                        "start": shift.start_time,
                        "end": shift.end_time,
                        "grace_minutes": shift.grace_minutes,
                        "working_days_mon0_sun6": shift.effective_working_days(ctx.tenant),
                    }
                    if shift
                    else None
                ),
                "month": f"{y}-{m:02d}",
                "summary": summarize(qs),
                "records": [
                    {
                        "date": r.date,
                        "status": r.status,
                        "check_in": r.check_in,
                        "check_out": r.check_out,
                        "worked_minutes": r.worked_minutes,
                        "late_minutes": r.late_minutes,
                        "note": r.note,
                    }
                    for r in qs
                ],
            }
        )

    @tool
    def get_my_regularization_requests(limit: int = 10) -> str:
        """List the signed-in user's attendance regularisation requests, newest first.

        Args:
            limit: Maximum number of requests to return (1-50).
        """
        ctx.check()
        emp = ctx.require_employee()
        limit = max(1, min(int(limit), 50))
        rows = RegularizationRequest.objects.filter(employee=emp).order_by("-created_at")[:limit]
        return _dump(
            {
                "requests": [
                    {
                        "date": r.date,
                        "requested_check_in": r.requested_check_in,
                        "requested_check_out": r.requested_check_out,
                        "reason": r.reason,
                        "status": r.status,
                        "decision_note": r.decision_note,
                    }
                    for r in rows
                ]
            }
        )

    @tool
    def get_holidays(from_date: str | None = None, to_date: str | None = None) -> str:
        """List the organisation's holidays that apply to the signed-in user (company-wide ones plus
        those for their location).

        Args:
            from_date: Start of the range, YYYY-MM-DD. Defaults to today.
            to_date: End of the range, YYYY-MM-DD. Defaults to one year after from_date.
        """
        ctx.check()
        start = date.fromisoformat(from_date) if from_date else ctx.today
        end = date.fromisoformat(to_date) if to_date else start + timedelta(days=365)
        emp = ctx.employee
        loc_id = emp.location_id if emp else None
        qs = Holiday.objects.filter(date__range=(start, end)).filter(
            Q(location__isnull=True) | Q(location_id=loc_id)
        )
        return _dump(
            {
                "from": start,
                "to": end,
                "holidays": [
                    {
                        "name": h.name,
                        "date": h.date,
                        "weekday": h.date.strftime("%A"),
                        "is_optional": h.is_optional,
                        "description": h.description,
                    }
                    for h in qs.select_related("location").order_by("date")
                ],
            }
        )

    @tool
    def get_leave_types() -> str:
        """List the organisation's active leave types with their rules and accrual policy
        (days per year, carry forward, notice days, half days, approval needed, etc.)."""
        ctx.check()
        out = []
        for lt in LeaveType.objects.filter(is_active=True).select_related("policy"):
            pol = getattr(lt, "policy", None)
            out.append(
                {
                    "name": lt.name,
                    "code": lt.code,
                    "description": lt.description,
                    "is_paid": lt.is_paid,
                    "requires_approval": lt.requires_approval,
                    "allow_half_day": lt.allow_half_day,
                    "allow_negative_balance": lt.allow_negative_balance,
                    "max_days_per_request": lt.max_days_per_request,
                    "min_notice_days": lt.min_notice_days,
                    "allow_past_dates": lt.allow_past_dates,
                    "policy": (
                        {
                            "accrual": pol.accrual,
                            "days_per_year": pol.days_per_year,
                            "carry_forward_max": pol.carry_forward_max,
                            "applicable_after_days": pol.applicable_after_days,
                            "prorate_on_joining": pol.prorate_on_joining,
                            "employment_types": pol.employment_types,
                        }
                        if pol
                        else None
                    ),
                }
            )
        return _dump({"leave_types": out})

    @tool
    def get_portal_help(topics: str) -> str:
        """Get the portal's own documentation, to explain how the portal works or how a process or
        policy works (pages and where things are, roles, applying for leave, approvals, attendance,
        regularisation, accrual, invitations, passwords). Use before answering any how-to question.

        Args:
            topics: One or more of: about, roles, navigation, attendance, attendance_extras, leave,
                accounts, payroll, expenses, helpdesk, announcements, performance, assets,
                lifecycle, recruitment (comma-separated).
        """
        wanted = [t.strip().lower() for t in (topics or "").split(",") if t.strip()]
        found = {t: HELP_TOPICS[t] for t in wanted if t in HELP_TOPICS}
        if not found:
            return _dump({"error": "Unknown topic.", "available_topics": sorted(HELP_TOPICS)})
        out = {"help": "\n\n".join(found.values())}
        if note := pages_note():
            out["pages_not_built_yet"] = note
        return _dump(out)

    @tool
    def get_company_info() -> str:
        """Get the organisation's profile and working rules: name, timezone, country, work week,
        week start, leave-year start month, whether web check-in is allowed, contact details."""
        ctx.check()
        t = ctx.tenant
        days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        work_week = t.setting("work_week", [0, 1, 2, 3, 4])
        return _dump(
            {
                "name": t.name,
                "timezone": t.timezone,
                "country": t.country,
                "currency": t.currency,
                "industry": t.industry,
                "website": t.website,
                "contact_email": t.contact_email,
                "contact_phone": t.contact_phone,
                "address": t.address,
                "work_week": [days[d] for d in work_week if 0 <= d <= 6],
                "week_start": days[t.setting("week_start", 0)],
                "date_format": t.setting("date_format"),
                "leave_year_start_month": t.setting("leave_year_start_month", 1),
                "allow_web_checkin": t.setting("allow_web_checkin", True),
                "today": ctx.today,
            }
        )

    @tool
    def search_employees(query: str, limit: int = 10) -> str:
        """Search the organisation's employee directory by name, employee code, email, department or
        designation. Returns public directory fields only (name, code, department, designation, email).

        Args:
            query: Text to search for.
            limit: Maximum results (1-25).
        """
        ctx.check()
        q = (query or "").strip()
        limit = max(1, min(int(limit), 25))
        qs = Employee.objects.select_related("department", "designation").exclude(
            status=Employee.Status.EXITED
        )
        if q:
            qs = qs.filter(
                Q(first_name__icontains=q)
                | Q(last_name__icontains=q)
                | Q(employee_code__icontains=q)
                | Q(work_email__icontains=q)
                | Q(department__name__icontains=q)
                | Q(designation__title__icontains=q)
            )
        rows = [_emp_brief(e) for e in qs[:limit]]
        return _dump({"count": len(rows), "employees": rows})

    @tool
    def get_employee_overview(employee: str) -> str:
        """For managers, HR and admins: profile, current leave balances and this month's attendance
        summary of one employee the caller is allowed to see (own direct reports for managers,
        anyone for HR/Admin).

        Args:
            employee: Employee code, work email, or full name.
        """
        ctx.check()
        ctx.require_approver()
        emp = ctx.find_employee(employee)
        if emp is None:
            return _dump({"error": f"No single employee matches '{employee}'. Try the employee code."})
        if not can_view_employee(ctx.request, emp):
            raise ToolPermissionDenied("You can only view your own direct reports.")
        today = ctx.today
        start, end = month_bounds(today.year, today.month)
        qs = AttendanceRecord.objects.filter(employee=emp, date__range=(start, end))
        bals = leave_services.balances_for(emp, ctx.tenant)
        return _dump(
            {
                "employee": {
                    **_emp_brief(emp),
                    "location": emp.location.name if emp.location_id and emp.location else None,
                    "manager": _emp_brief(emp.manager) if emp.manager_id else None,
                    "employment_type": emp.employment_type,
                    "date_joined": emp.date_joined,
                },
                "leave_balances": [_balance(b) for b in bals],
                "attendance_this_month": summarize(qs),
                "on_leave_today": LeaveRequest.objects.filter(
                    employee=emp, status="approved", start_date__lte=today, end_date__gte=today
                ).exists(),
            }
        )

    @tool
    def get_team_overview() -> str:
        """For managers, HR and admins: today's team presence (present / on leave / absent / not marked),
        who is on leave today, and the list of team members. Managers see their direct reports;
        HR and admins see the whole organisation."""
        ctx.check()
        ctx.require_approver()
        today = ctx.today
        team = Employee.objects.exclude(status=Employee.Status.EXITED).select_related(
            "department", "designation"
        )
        if ctx.role == Role.MANAGER:
            me = ctx.require_employee()
            team = team.filter(manager=me)
        statuses = dict(
            AttendanceRecord.objects.filter(date=today, employee__in=team).values_list(
                "employee_id", "status"
            )
        )
        on_leave = set(
            LeaveRequest.objects.filter(
                employee__in=team, status="approved", start_date__lte=today, end_date__gte=today
            ).values_list("employee_id", flat=True)
        )
        members = []
        counts = {"present": 0, "on_leave": 0, "absent": 0, "not_marked": 0, "other": 0}
        for e in team[:200]:
            st = statuses.get(e.id)
            if e.id in on_leave:
                key = "on_leave"
            elif st in ("present", "half_day"):
                key = "present"
            elif st == "absent":
                key = "absent"
            elif st is None:
                key = "not_marked"
            else:
                key = "other"
            counts[key] += 1
            members.append(
                {**_emp_brief(e), "today": st or ("on_leave" if key == "on_leave" else "not marked")}
            )
        return _dump({"date": today, "team_size": team.count(), "today": counts, "members": members})

    @tool
    def get_pending_approvals() -> str:
        """For managers, HR and admins: requests waiting for a decision - leave, attendance
        regularisations, overtime, expense claims, resignations, and (HR/Admin) asset and letter
        requests. Managers see their team's; HR/Admin see everyone's."""
        ctx.check()
        ctx.require_approver()
        leave_qs = LeaveRequest.objects.filter(status="pending").select_related("employee", "leave_type")
        reg_qs = RegularizationRequest.objects.filter(status="pending").select_related("employee")
        # Same queues as the expenses and lifecycle "pending" endpoints.
        claim_q = Q(status=ExpenseClaim.Status.SUBMITTED, manager_user=ctx.user)
        res_qs = Resignation.objects.select_related("employee")
        if ctx.role in Role.STAFF:
            claim_q |= Q(status=ExpenseClaim.Status.MANAGER_APPROVED) | Q(
                status=ExpenseClaim.Status.SUBMITTED, manager_user__isnull=True
            )
            res_qs = res_qs.filter(status__in=(Resignation.Status.PENDING, Resignation.Status.APPROVED))
            if ctx.employee:
                res_qs = res_qs.exclude(employee=ctx.employee)
        ot_qs = AttendanceRecord.objects.filter(
            overtime_status=AttendanceRecord.OvertimeStatus.PENDING, overtime_minutes__gt=0
        ).select_related("employee")
        staff = ctx.role in Role.STAFF  # asset and letter requests are fulfilled by HR/Admin only
        asset_reqs = (
            AssetRequest.objects.filter(status=AssetRequest.Status.PENDING).select_related("employee", "category")
            if staff
            else AssetRequest.objects.none()
        )
        letter_reqs = (
            LetterRequest.objects.filter(status=LetterRequest.Status.PENDING).select_related("employee")
            if staff
            else LetterRequest.objects.none()
        )
        if ctx.role == Role.MANAGER:
            me = ctx.require_employee()
            leave_qs = leave_qs.filter(employee__manager=me)
            reg_qs = reg_qs.filter(employee__manager=me)
            ot_qs = ot_qs.filter(employee__manager=me)
            res_qs = res_qs.filter(
                status=Resignation.Status.PENDING, employee_id__in=lifecycle_services.team_ids(me)
            )
        claims = (
            ExpenseClaim.objects.filter(claim_q)
            .exclude(employee__user=ctx.user)
            .select_related("employee")
            .order_by("submitted_at")[:50]
        )
        return _dump(
            {
                "expense_claims": [
                    {
                        "employee": c.employee.full_name,
                        "title": c.title,
                        "total": c.total,
                        "currency": c.currency,
                        "status": c.status,
                        "submitted_at": c.submitted_at,
                    }
                    for c in claims
                ],
                "resignations": [
                    {
                        "employee": r.employee.full_name,
                        "status": r.status,
                        "requested_last_day": r.requested_last_day,
                    }
                    for r in res_qs.order_by("created_at")[:50]
                ],
                "overtime": [
                    {"employee": r.employee.full_name, "date": r.date, "overtime_minutes": r.overtime_minutes}
                    for r in ot_qs.order_by("date")[:50]
                ],
                "asset_requests": [
                    {"employee": r.employee.full_name, "category": r.category.name, "reason": r.reason}
                    for r in asset_reqs.order_by("created_at")[:50]
                ],
                "letter_requests": [
                    {"employee": r.employee.full_name, "kind": r.get_kind_display(), "purpose": r.purpose}
                    for r in letter_reqs.order_by("created_at")[:50]
                ],
                "leave": [_leave_request(r) for r in leave_qs.order_by("start_date")[:50]],
                "regularizations": [
                    {
                        "employee": r.employee.full_name,
                        "employee_code": r.employee.employee_code,
                        "date": r.date,
                        "requested_check_in": r.requested_check_in,
                        "requested_check_out": r.requested_check_out,
                        "reason": r.reason,
                    }
                    for r in reg_qs.order_by("date")[:50]
                ],
            }
        )

    @tool
    def get_my_notifications(unread_only: bool = True, limit: int = 10) -> str:
        """List the signed-in user's recent in-app notifications.

        Args:
            unread_only: Only unread notifications (default true).
            limit: Maximum number to return (1-30).
        """
        ctx.check()
        qs = Notification.objects.filter(user=ctx.user)
        if unread_only:
            qs = qs.filter(is_read=False)
        limit = max(1, min(int(limit), 30))
        now = timezone.now()
        return _dump(
            {
                "notifications": [
                    {
                        "kind": n.kind,
                        "title": n.title,
                        "body": n.body,
                        "link": n.link,
                        "is_read": n.is_read,
                        "age_hours": round((now - n.created_at).total_seconds() / 3600, 1),
                    }
                    for n in qs.order_by("-created_at")[:limit]
                ]
            }
        )

    # ------------------------------------------------------------ newer modules (own data only)
    @tool
    def get_my_payslips(limit: int = 3) -> str:
        """Get the signed-in user's payslips (latest first; only from processed or paid pay runs) and
        their current salary structure (annual CTC, monthly gross and deductions).

        Args:
            limit: Number of payslips to return (1-12).
        """
        ctx.check()
        emp = ctx.require_employee()
        limit = max(1, min(int(limit), 12))
        slips = (
            Payslip.objects.filter(employee=emp, run__status__in=(PayRun.Status.PROCESSED, PayRun.Status.PAID))
            .select_related("run")
            .order_by("-run__year", "-run__month")[:limit]
        )
        current = SalaryStructure.objects.filter(employee=emp, effective_from__lte=ctx.today).first()
        return _dump(
            {
                "currency": ctx.tenant.currency,
                "salary_structure": (
                    {
                        "annual_ctc": current.annual_ctc,
                        "effective_from": current.effective_from,
                        "monthly_gross": current.monthly_gross,
                        "monthly_deductions": current.monthly_deductions,
                    }
                    if current
                    else None
                ),
                "payslips": [
                    {
                        "month": f"{s.run.year}-{s.run.month:02d}",
                        "run_status": s.run.status,
                        "payment_date": s.run.payment_date,
                        "working_days": s.working_days,
                        "lop_days": s.lop_days,
                        "paid_days": s.paid_days,
                        "gross_earnings": s.gross_earnings,
                        "total_deductions": s.total_deductions,
                        "net_pay": s.net_pay,
                        "lines": [
                            {"name": x.get("name"), "kind": x.get("kind"), "amount": x.get("amount")}
                            for x in s.lines
                        ],
                    }
                    for s in slips
                ],
            }
        )

    @tool
    def get_my_expense_claims(status: str | None = None, limit: int = 10) -> str:
        """List the signed-in user's expense claims, newest first, with total and status.

        Args:
            status: Filter: draft, submitted, manager_approved, approved, rejected or reimbursed.
            limit: Maximum number of claims (1-30).
        """
        ctx.check()
        emp = ctx.require_employee()
        qs = ExpenseClaim.objects.filter(employee=emp)
        if status:
            qs = qs.filter(status=status)
        limit = max(1, min(int(limit), 30))
        return _dump(
            {
                "claims": [
                    {
                        "title": c.title,
                        "total": c.total,
                        "currency": c.currency,
                        "status": c.status,
                        "items": c.items.count(),
                        "submitted_at": c.submitted_at,
                        "rejection_reason": c.rejection_reason or None,
                        "reimbursed_on": c.reimbursed_on,
                        "payment_reference": c.payment_reference or None,
                    }
                    for c in qs.order_by("-created_at")[:limit]
                ]
            }
        )

    @tool
    def get_my_helpdesk(limit: int = 10) -> str:
        """List the signed-in user's helpdesk tickets, their HR letter requests, and the letters
        issued to them."""
        ctx.check()
        emp = ctx.require_employee()
        limit = max(1, min(int(limit), 30))
        tickets = Ticket.objects.filter(employee=emp).select_related("category").order_by("-created_at")
        return _dump(
            {
                "tickets": [
                    {
                        "number": t.number,
                        "subject": t.subject,
                        "category": t.category.name if t.category_id and t.category else None,
                        "priority": t.priority,
                        "status": t.status,
                        "raised_at": t.created_at,
                        "last_activity_at": t.last_activity_at,
                        "resolved_at": t.resolved_at,
                    }
                    for t in tickets[:limit]
                ],
                "letter_requests": [
                    {
                        "kind": r.get_kind_display(),
                        "status": r.status,
                        "requested_at": r.created_at,
                        "rejection_reason": r.rejection_reason or None,
                    }
                    for r in LetterRequest.objects.filter(employee=emp).order_by("-created_at")[:limit]
                ],
                "letters_issued": [
                    {"title": x.title, "kind": x.get_kind_display(), "issued_at": x.issued_at}
                    for x in Letter.objects.filter(employee=emp).order_by("-issued_at")[:limit]
                ],
            }
        )

    @tool
    def get_announcements_and_policies(unread_only: bool = False, limit: int = 5) -> str:
        """Get the company announcements the signed-in user can see (newest first, with read status)
        and the published company policies, including which ones they still must acknowledge.

        Args:
            unread_only: Only announcements the user has not read yet.
            limit: Maximum number of announcements (1-20).
        """
        ctx.check()
        emp = ctx.employee
        limit = max(1, min(int(limit), 20))
        read_ids = set(
            AnnouncementRead.objects.filter(user=ctx.user).values_list("announcement_id", flat=True)
        )
        feed = announcement_services.feed_for(emp).order_by("-pinned", "-publish_at")
        if unread_only:
            feed = feed.exclude(pk__in=read_ids)
        pending = set(announcement_services.pending_policies_for(emp).values_list("pk", flat=True))
        return _dump(
            {
                "announcements": [
                    {
                        "title": a.title,
                        "category": a.category,
                        "body": a.body[:400],
                        "pinned": a.pinned,
                        "important": a.important,
                        "published": a.publish_at,
                        "is_read": a.pk in read_ids,
                    }
                    for a in feed[:limit]
                ],
                "policies": [
                    {
                        "title": p.title,
                        "category": p.get_category_display(),
                        "version": p.version,
                        "effective_date": p.effective_date,
                        "summary": p.summary or None,
                        "requires_acknowledgement": p.requires_acknowledgement,
                        "you_must_acknowledge": p.pk in pending,
                    }
                    for p in Policy.objects.filter(is_published=True).order_by("title")[:30]
                ],
            }
        )

    @tool
    def get_my_performance() -> str:
        """Get the signed-in user's goals (progress and status), their performance reviews (ratings
        only once shared with them), and the feedback they received."""
        ctx.check()
        emp = ctx.require_employee()
        reviews = []
        for r in Review.objects.filter(employee=emp).select_related("cycle").order_by("-created_at")[:5]:
            row = {
                "cycle": r.cycle.name,
                "cycle_status": r.cycle.status,
                "status": r.status,
                "self_review_due": r.cycle.self_review_due,
                "self_rating": r.self_rating,
                "rating_scale": r.cycle.rating_scale,
            }
            if r.results_visible_to_employee:  # same rule as the reviews API
                row.update(
                    final_rating=r.final_rating or r.manager_rating,
                    manager_comments=r.manager_comments or None,
                )
            else:
                row["result"] = "not shared with you yet"
            reviews.append(row)
        feedback = (
            Feedback.objects.filter(recipient=emp, visibility=Feedback.Visibility.RECIPIENT_AND_MANAGER)
            .select_related("giver")
            .order_by("-created_at")[:10]
        )
        return _dump(
            {
                "goals": [
                    {
                        "title": g.title,
                        "key_result": g.key_result or None,
                        "progress_percent": g.progress,
                        "status": g.status,
                        "weight": g.weight,
                        "due_date": g.due_date,
                    }
                    for g in Goal.objects.filter(employee=emp).order_by("due_date")[:20]
                ],
                "reviews": reviews,
                "feedback_received": [
                    {"from": f.giver.full_name, "kind": f.kind, "message": f.message, "date": f.created_at}
                    for f in feedback
                ],
            }
        )

    @tool
    def get_my_assets() -> str:
        """List the company assets currently assigned to the signed-in user and their asset requests."""
        ctx.check()
        emp = ctx.require_employee()
        assigned = (
            AssetAssignment.objects.filter(employee=emp, returned_at__isnull=True)
            .select_related("asset__category")
            .order_by("-assigned_at")
        )
        return _dump(
            {
                "assigned": [
                    {
                        "asset_tag": a.asset.asset_tag,
                        "name": a.asset.name,
                        "category": a.asset.category.name if a.asset.category_id else None,
                        "brand": a.asset.brand or None,
                        "model": a.asset.model or None,
                        "serial_number": a.asset.serial_number or None,
                        "assigned_on": a.assigned_at,
                        "expected_return": a.expected_return,
                        "condition": a.condition_out,
                    }
                    for a in assigned[:30]
                ],
                "requests": [
                    {
                        "category": r.category.name,
                        "status": r.status,
                        "reason": r.reason,
                        "decision_note": r.decision_note or None,
                        "requested_at": r.created_at,
                    }
                    for r in AssetRequest.objects.filter(employee=emp)
                    .select_related("category")
                    .order_by("-created_at")[:10]
                ],
            }
        )

    @tool
    def get_my_onboarding_and_exit() -> str:
        """Get the signed-in user's onboarding/offboarding checklists (with progress), the open
        checklist tasks assigned to them, and the status of their resignation if they submitted one."""
        ctx.check()
        emp = ctx.employee
        checklists = []
        if emp:
            for c in Checklist.objects.filter(employee=emp).order_by("-created_at")[:3]:
                tasks = list(c.tasks.all())
                checklists.append(
                    {
                        "kind": c.kind,
                        "name": c.name,
                        "status": c.status,
                        "tasks_done": sum(t.is_done for t in tasks),
                        "tasks_total": len(tasks),
                    }
                )
        my_tasks = (
            ChecklistTask.objects.filter(
                assignee=ctx.user, is_done=False, checklist__status=Checklist.Status.IN_PROGRESS
            )
            .select_related("checklist__employee")
            .order_by("due_date", "order")[:20]
        )
        res = Resignation.objects.filter(employee=emp).order_by("-created_at").first() if emp else None
        return _dump(
            {
                "checklists": checklists,
                "open_tasks_assigned_to_me": [
                    {
                        "task": t.title,
                        "for_employee": t.checklist.employee.full_name,
                        "checklist": t.checklist.kind,
                        "due_date": t.due_date,
                    }
                    for t in my_tasks
                ],
                "resignation": (
                    {
                        "status": res.get_status_display(),
                        "submitted_at": res.created_at,
                        "requested_last_day": res.requested_last_day,
                        "last_working_day": res.last_working_day,
                        "manager_note": res.approval_note or None,
                        "hr_note": res.hr_note or None,
                    }
                    if res
                    else None
                ),
            }
        )

    return [
        get_my_profile,
        get_my_leave_balances,
        get_my_leave_requests,
        get_my_attendance,
        get_my_regularization_requests,
        get_holidays,
        get_leave_types,
        get_company_info,
        get_portal_help,
        search_employees,
        get_employee_overview,
        get_team_overview,
        get_pending_approvals,
        get_my_notifications,
        get_my_payslips,
        get_my_expense_claims,
        get_my_helpdesk,
        get_announcements_and_policies,
        get_my_performance,
        get_my_assets,
        get_my_onboarding_and_exit,
    ]
