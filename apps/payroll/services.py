"""Payroll engine: config/defaults, CTC split, LOP, statutory deductions, pay runs.

Public helpers for other modules: `current_ctc(employee)` and `latest_payslip(employee)`.
"""

from __future__ import annotations

from datetime import date
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.utils import daterange, month_bounds
from apps.employees.models import Employee

from .models import PayrollConfig, PayRun, Payslip, SalaryComponent, SalaryStructure

ZERO = Decimal("0.00")
ONE = Decimal("1")
HALF = Decimal("0.5")
HUNDRED = Decimal("100")
CENT = Decimal("0.01")

BASIC = "BASIC"
HRA = "HRA"
SPECIAL = "SPECIAL"

ADJUSTMENT_CATEGORIES = {
    "bonus": ("Bonus", "earning", True),
    "arrears": ("Arrears", "earning", True),
    "reimbursement": ("Reimbursement", "earning", False),
    "recovery": ("Recovery", "deduction", False),
    "other": ("Other", None, True),
}

DEFAULT_COMPONENTS = [
    # code, name, kind, calculation, value, taxable, order
    (BASIC, "Basic", "earning", "percent_ctc", Decimal("50"), True, 1),
    (HRA, "House Rent Allowance", "earning", "percent_basic", Decimal("40"), True, 2),
    (SPECIAL, "Special Allowance", "earning", "balancing", ZERO, True, 3),
]


def D(value) -> Decimal:
    if value is None or value == "":
        return ZERO
    return value if isinstance(value, Decimal) else Decimal(str(value))


def r2(value) -> Decimal:
    return D(value).quantize(CENT, rounding=ROUND_HALF_UP)


def r0(value) -> Decimal:
    """Statutory amounts are rounded to whole currency units."""
    return D(value).quantize(ONE, rounding=ROUND_HALF_UP).quantize(CENT)


def ceil0(value) -> Decimal:
    return D(value).quantize(ONE, rounding=ROUND_CEILING).quantize(CENT)


def local_today(tenant) -> date:
    from apps.attendance.services import local_today as _lt

    return _lt(tenant)


# ------------------------------------------------------------------ config & defaults
def get_config(tenant) -> PayrollConfig:
    cfg = PayrollConfig.unscoped.filter(tenant=tenant).first()
    if cfg:
        return cfg
    indian = (tenant.country or "").upper() == "IN"
    try:
        with transaction.atomic():
            return PayrollConfig.objects.create(
                tenant=tenant,
                pf_enabled=indian,
                esi_enabled=indian,
                pt_enabled=indian,
                tds_enabled=indian,
            )
    except IntegrityError:
        return PayrollConfig.unscoped.get(tenant=tenant)


def ensure_components(tenant) -> None:
    """Seed Basic / HRA / Special Allowance the first time a tenant touches payroll."""
    if SalaryComponent.unscoped.filter(tenant=tenant).exists():
        return
    for code, name, kind, calc, value, taxable, order in DEFAULT_COMPONENTS:
        SalaryComponent.objects.get_or_create(
            tenant=tenant,
            code=code,
            defaults=dict(name=name, kind=kind, calculation=calc, value=value, taxable=taxable, order=order),
        )


def fy_start_month(tenant) -> int:
    return 4 if (tenant.country or "").upper() == "IN" else 1


def fy_bounds(tenant, day: date) -> tuple[date, date, str]:
    m = fy_start_month(tenant)
    start_year = day.year if day.month >= m else day.year - 1
    start = date(start_year, m, 1)
    end_month = m - 1 or 12
    end_year = start_year + (1 if m > 1 else 0)
    end = month_bounds(end_year, end_month)[1]
    label = f"FY {start_year}-{str(start_year + 1)[-2:]}" if m > 1 else str(start_year)
    return start, end, label


# ------------------------------------------------------------------ CTC split
def suggest_structure(tenant, annual_ctc) -> dict:
    """Split an annual CTC into monthly component amounts using the component rules."""
    ensure_components(tenant)
    cfg = get_config(tenant)
    annual_ctc = D(annual_ctc)
    if annual_ctc <= 0:
        raise ValidationError({"annual_ctc": ["Annual CTC must be greater than zero."]})
    monthly = annual_ctc / 12
    comps = list(SalaryComponent.objects.filter(is_active=True).order_by("order", "name"))
    amounts: dict[str, Decimal] = {}

    def amount_for(c):
        if c.calculation == SalaryComponent.Calculation.PERCENT_CTC:
            return r2(monthly * c.value / HUNDRED)
        if c.calculation == SalaryComponent.Calculation.FIXED:
            return r2(c.value)
        return None

    for c in comps:
        a = amount_for(c)
        if a is not None:
            amounts[c.code] = a
    basic = amounts.get(BASIC, ZERO)
    for c in comps:
        if c.calculation == SalaryComponent.Calculation.PERCENT_BASIC:
            amounts[c.code] = r2(basic * c.value / HUNDRED)

    employer_pf = ZERO
    if cfg.pf_enabled:
        employer_pf = r0(_pf_wage(basic, cfg) * cfg.pf_employer_rate / HUNDRED)

    fixed_earnings = sum((amounts[c.code] for c in comps if c.kind == "earning" and c.code in amounts), ZERO)
    balancing = [
        c for c in comps if c.calculation == SalaryComponent.Calculation.BALANCING and c.kind == "earning"
    ]
    remainder = r2(monthly) - fixed_earnings - employer_pf
    warnings = []
    if remainder < 0:
        warnings.append("Fixed components plus employer PF exceed the CTC; balancing allowance set to zero.")
        remainder = ZERO
    for i, c in enumerate(balancing):
        amounts[c.code] = remainder if i == 0 else ZERO
    if not balancing and remainder > 0:
        warnings.append("No balancing component is active; part of the CTC is unallocated.")

    lines = [
        {
            "component": str(c.id),
            "code": c.code,
            "name": c.name,
            "kind": c.kind,
            "taxable": c.taxable,
            "amount": str(amounts.get(c.code, ZERO)),
        }
        for c in comps
        if c.code in amounts and (c.kind == "earning" or amounts[c.code] > 0)
    ]
    gross = sum((D(x["amount"]) for x in lines if x["kind"] == "earning"), ZERO)
    return {
        "annual_ctc": str(r2(annual_ctc)),
        "monthly_ctc": str(r2(monthly)),
        "monthly_gross": str(r2(gross)),
        "employer_pf": str(employer_pf),
        "lines": lines,
        "warnings": warnings,
    }


def normalize_lines(raw_lines) -> list[dict]:
    """Validate client lines [{component, amount}] against the tenant's components and snapshot them."""
    if not isinstance(raw_lines, list) or not raw_lines:
        raise ValidationError({"lines": ["Add at least one salary component."]})
    ids = [str(x.get("component")) for x in raw_lines if isinstance(x, dict)]
    comps = {str(c.id): c for c in SalaryComponent.objects.filter(id__in=[i for i in ids if _is_uuid(i)])}
    out, seen = [], set()
    for x in raw_lines:
        if not isinstance(x, dict):
            raise ValidationError({"lines": ["Invalid line."]})
        cid = str(x.get("component"))
        comp = comps.get(cid)
        if comp is None:
            raise ValidationError({"lines": ["Unknown salary component."]})
        if cid in seen:
            raise ValidationError({"lines": [f"{comp.name} is listed twice."]})
        seen.add(cid)
        try:
            amount = r2(x.get("amount"))
        except Exception:
            raise ValidationError({"lines": [f"Invalid amount for {comp.name}."]})
        if amount < 0:
            raise ValidationError({"lines": [f"{comp.name} cannot be negative."]})
        out.append(
            {
                "component": cid,
                "code": comp.code,
                "name": comp.name,
                "kind": comp.kind,
                "taxable": comp.taxable,
                "amount": str(amount),
            }
        )
    if not any(line["kind"] == "earning" and D(line["amount"]) > 0 for line in out):
        raise ValidationError({"lines": ["At least one earning must be greater than zero."]})
    order = {c.id: c.order for c in comps.values()}
    out.sort(key=lambda line: (line["kind"] != "earning", order.get(line["component"], 0)))
    return out


def _is_uuid(v) -> bool:
    import uuid

    try:
        uuid.UUID(str(v))
        return True
    except ValueError:
        return False


def employer_pf_for_lines(tenant, lines) -> Decimal:
    cfg = get_config(tenant)
    if not cfg.pf_enabled:
        return ZERO
    basic = sum((D(x["amount"]) for x in lines if x.get("code") == BASIC), ZERO)
    return r0(_pf_wage(basic, cfg) * cfg.pf_employer_rate / HUNDRED)


# ------------------------------------------------------------------ public helpers
def structure_on(employee, day: date) -> SalaryStructure | None:
    return (
        SalaryStructure.unscoped.filter(
            tenant_id=employee.tenant_id, employee=employee, effective_from__lte=day
        )
        .order_by("-effective_from", "-created_at")
        .first()
    )


def current_ctc(employee) -> Decimal | None:
    """Annual CTC of the structure in force today, or None."""
    if employee is None:
        return None
    s = structure_on(employee, local_today(employee.tenant))
    return s.annual_ctc if s else None


def latest_payslip(employee):
    """Most recent payslip from a processed or paid run, or None."""
    if employee is None:
        return None
    return (
        Payslip.unscoped.filter(
            tenant_id=employee.tenant_id,
            employee=employee,
            run__status__in=(PayRun.Status.PROCESSED, PayRun.Status.PAID),
        )
        .select_related("run")
        .order_by("-run__year", "-run__month")
        .first()
    )


# ------------------------------------------------------------------ LOP
def lop_days_for(employee, tenant, start: date, end: date) -> Decimal:
    """Absent days (1), half days (0.5) and approved unpaid leave inside [start, end]."""
    from apps.attendance.models import AttendanceRecord
    from apps.attendance.services import holidays_between, working_days_for
    from apps.leave.models import LeaveRequest

    if end < start:
        return ZERO
    per_day: dict[date, Decimal] = {}
    for rec in AttendanceRecord.objects.filter(
        employee=employee, date__range=(start, end), status__in=("absent", "half_day")
    ).only("date", "status"):
        per_day[rec.date] = ONE if rec.status == "absent" else HALF

    unpaid = LeaveRequest.objects.filter(
        employee=employee,
        status=LeaveRequest.Status.APPROVED,
        leave_type__is_paid=False,
        start_date__lte=end,
        end_date__gte=start,
    )
    if unpaid.exists():
        wd = working_days_for(employee, tenant)
        hols = holidays_between(start, end, employee.location_id)
        for req in unpaid:
            for d in daterange(max(req.start_date, start), min(req.end_date, end)):
                if d.weekday() not in wd or d in hols:
                    continue
                portion = ONE
                if req.start_date == req.end_date:
                    if req.start_half != "full":
                        portion = HALF
                elif (d == req.start_date and req.start_half == "second") or (
                    d == req.end_date and req.end_half == "first"
                ):
                    portion = HALF
                per_day[d] = max(per_day.get(d, ZERO), portion)
    return sum(per_day.values(), ZERO)


# ------------------------------------------------------------------ statutory
def _pf_wage(basic: Decimal, cfg: PayrollConfig) -> Decimal:
    if cfg.pf_wage_ceiling is not None and cfg.pf_wage_ceiling > 0:
        return min(basic, cfg.pf_wage_ceiling)
    return basic


def professional_tax(gross: Decimal, cfg: PayrollConfig) -> Decimal:
    slabs = cfg.pt_slabs or []
    for s in sorted(slabs, key=lambda s: (s.get("up_to") is None, D(s.get("up_to") or 0))):
        up_to = s.get("up_to")
        if up_to is None or gross <= D(up_to):
            return r0(s.get("amount") or 0)
    return ZERO


def annual_income_tax(taxable_income: Decimal, cfg: PayrollConfig) -> Decimal:
    """New-regime tax on annual taxable income (after standard deduction), incl. 87A rebate and cess."""
    income = max(D(taxable_income), ZERO)
    tax, lower = ZERO, ZERO
    for s in sorted(cfg.tds_slabs or [], key=lambda s: (s.get("up_to") is None, D(s.get("up_to") or 0))):
        upper = s.get("up_to")
        upper = D(upper) if upper is not None else None
        if income <= lower:
            break
        top = income if upper is None else min(income, upper)
        tax += (top - lower) * D(s.get("rate")) / HUNDRED
        if upper is None:
            break
        lower = upper
    limit = D(cfg.tds_rebate_limit)
    if income <= limit:
        tax = ZERO
    elif limit > 0:
        tax = min(tax, income - limit)  # marginal relief around the rebate limit
    tax += tax * D(cfg.tds_cess_rate) / HUNDRED
    return r0(tax)


def tds_for(
    regular_taxable_monthly: Decimal, one_off_taxable: Decimal, cfg: PayrollConfig
) -> tuple[Decimal, dict]:
    """Monthly TDS estimate: projected annual tax on regular pay / 12, plus the full extra tax on one-offs."""
    projected = r2(regular_taxable_monthly * 12)
    std = D(cfg.tds_standard_deduction)
    base_tax = annual_income_tax(projected - std, cfg)
    with_one_offs = annual_income_tax(projected + one_off_taxable - std, cfg)
    monthly = r0(base_tax / 12 + (with_one_offs - base_tax))
    info = {
        "estimate": True,
        "regime": "new",
        "projected_annual_income": str(r2(projected + one_off_taxable)),
        "standard_deduction": str(r2(std)),
        "taxable_income": str(r2(max(projected + one_off_taxable - std, ZERO))),
        "annual_tax": str(with_one_offs if one_off_taxable else base_tax),
    }
    return monthly, info


# ------------------------------------------------------------------ payslip computation
def clean_adjustments(raw) -> list[dict]:
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise ValidationError({"adjustments": ["Must be a list."]})
    out = []
    for a in raw:
        if not isinstance(a, dict):
            raise ValidationError({"adjustments": ["Invalid adjustment."]})
        cat = a.get("category") or "other"
        if cat not in ADJUSTMENT_CATEGORIES:
            raise ValidationError({"adjustments": [f"Unknown category '{cat}'."]})
        label, forced_kind, default_taxable = ADJUSTMENT_CATEGORIES[cat]
        kind = forced_kind or a.get("kind") or "earning"
        if kind not in ("earning", "deduction"):
            raise ValidationError({"adjustments": ["Kind must be earning or deduction."]})
        try:
            amount = r2(a.get("amount"))
        except Exception:
            raise ValidationError({"adjustments": ["Invalid amount."]})
        if amount <= 0:
            raise ValidationError({"adjustments": [f"{label} amount must be greater than zero."]})
        taxable = bool(a.get("taxable", default_taxable)) if kind == "earning" else False
        out.append(
            {
                "category": cat,
                "kind": kind,
                "amount": str(amount),
                "note": str(a.get("note") or "")[:200],
                "taxable": taxable,
            }
        )
    return out


def _employee_info(emp: Employee) -> dict:
    bank = getattr(emp, "bank_detail", None) if _has_bank(emp) else None
    acct = bank.account_number if bank else ""
    return {
        "employee_code": emp.employee_code,
        "full_name": emp.full_name,
        "designation": emp.designation.title if emp.designation_id and emp.designation else "",
        "department": emp.department.name if emp.department_id and emp.department else "",
        "location": emp.location.name if emp.location_id and emp.location else "",
        "date_joined": emp.date_joined.isoformat() if emp.date_joined else None,
        "date_exited": emp.date_exited.isoformat() if emp.date_exited else None,
        "work_email": emp.work_email,
        "bank_name": bank.bank_name if bank else "",
        "account_masked": f"XXXX{acct[-4:]}" if acct else "",
        "ifsc": bank.ifsc_or_swift if bank else "",
        "pan": bank.tax_id if bank else "",
    }


def _has_bank(emp) -> bool:
    from apps.employees.models import BankDetail

    try:
        return emp.bank_detail is not None
    except BankDetail.DoesNotExist:
        return False


def compute_payslip(
    slip: Payslip, emp: Employee, structure: SalaryStructure, run: PayRun, cfg, tenant
) -> Payslip:
    """Fill every computed field of `slip` (not saved). Adjustments and LOP override are inputs."""
    start, end = month_bounds(run.year, run.month)
    dim = Decimal((end - start).days + 1)
    win_start = max(start, emp.date_joined) if emp.date_joined else start
    win_end = min(end, emp.date_exited) if emp.date_exited else end
    working = Decimal(max((win_end - win_start).days + 1, 0))

    if slip.lop_override is not None:
        lop = min(max(D(slip.lop_override), ZERO), working)
    else:
        lop = min(lop_days_for(emp, tenant, win_start, win_end), working)
    paid = working - lop
    factor = paid / dim if dim else ZERO

    lines: list[dict] = []
    regular_taxable = ZERO
    basic_earned = ZERO
    for line in structure.lines:
        if line.get("kind") != "earning":
            continue
        amt = r2(D(line["amount"]) * factor)
        if line.get("code") == BASIC:
            basic_earned += amt
        if line.get("taxable", True):
            regular_taxable += amt
        lines.append({"code": line["code"], "name": line["name"], "kind": "earning", "amount": str(amt)})

    adjustments = clean_adjustments(slip.adjustments)
    one_off_taxable = ZERO
    for i, a in enumerate(adjustments, start=1):
        label = ADJUSTMENT_CATEGORIES[a["category"]][0]
        name = f"{label}{' - ' + a['note'] if a['note'] else ''}"[:80]
        lines.append(
            {"code": f"ADJ{i}", "name": name, "kind": a["kind"], "amount": a["amount"], "adjustment": True}
        )
        if a["kind"] == "earning" and a["taxable"]:
            one_off_taxable += D(a["amount"])

    encashments = pending_encashments(emp, run, end)
    for enc in encashments:
        lines.append(
            {
                "code": "LEAVE_ENC",
                "name": f"Leave encashment - {enc.leave_type.name} ({enc.days} day(s))"[:80],
                "kind": "earning",
                "amount": str(r2(enc.amount)),
                "encashment": str(enc.pk),
            }
        )
        one_off_taxable += D(enc.amount)

    gross = sum((D(x["amount"]) for x in lines if x["kind"] == "earning"), ZERO)
    deductions: list[dict] = []
    employer: list[dict] = []
    meta: dict = {}

    if cfg.pf_enabled and basic_earned > 0:
        wage = _pf_wage(basic_earned, cfg)
        deductions.append(
            {
                "code": "PF",
                "name": "Provident Fund",
                "kind": "deduction",
                "amount": str(r0(wage * cfg.pf_employee_rate / HUNDRED)),
            }
        )
        employer.append(
            {"code": "PF_ER", "name": "Employer PF", "amount": str(r0(wage * cfg.pf_employer_rate / HUNDRED))}
        )
    if cfg.esi_enabled and structure.monthly_gross <= cfg.esi_gross_limit and gross > 0:
        deductions.append(
            {
                "code": "ESI",
                "name": "Employee State Insurance",
                "kind": "deduction",
                "amount": str(ceil0(gross * cfg.esi_employee_rate / HUNDRED)),
            }
        )
        employer.append(
            {
                "code": "ESI_ER",
                "name": "Employer ESI",
                "amount": str(ceil0(gross * cfg.esi_employer_rate / HUNDRED)),
            }
        )
    if cfg.pt_enabled and gross > 0:
        pt = professional_tax(gross, cfg)
        if pt > 0:
            deductions.append(
                {"code": "PT", "name": "Professional Tax", "kind": "deduction", "amount": str(pt)}
            )
    if cfg.tds_enabled:
        tds, info = tds_for(regular_taxable, one_off_taxable, cfg)
        meta["tds"] = info
        if tds > 0:
            deductions.append(
                {"code": "TDS", "name": "Income Tax (TDS, estimate)", "kind": "deduction", "amount": str(tds)}
            )
    for line in structure.lines:
        if line.get("kind") == "deduction" and D(line.get("amount")) > 0:
            deductions.append(
                {
                    "code": line["code"],
                    "name": line["name"],
                    "kind": "deduction",
                    "amount": str(r2(line["amount"])),
                }
            )

    earnings = [x for x in lines if x["kind"] == "earning"]
    adj_deductions = [x for x in lines if x["kind"] == "deduction"]
    all_lines = earnings + deductions + adj_deductions
    total_ded = sum((D(x["amount"]) for x in all_lines if x["kind"] == "deduction"), ZERO)

    slip.structure = structure
    slip.annual_ctc = structure.annual_ctc
    slip.employee_info = _employee_info(emp)
    slip.days_in_month = dim
    slip.working_days = working
    slip.lop_days = lop
    slip.paid_days = paid
    slip.adjustments = adjustments
    slip.lines = all_lines
    slip.employer_lines = employer
    slip.gross_earnings = r2(gross)
    slip.total_deductions = r2(total_ded)
    slip.net_pay = r2(gross - total_ded)
    slip.employer_contributions = r2(sum((D(x["amount"]) for x in employer), ZERO))
    meta["lop_source"] = "override" if slip.lop_override is not None else "attendance"
    if encashments:
        meta["encashments"] = [str(e.pk) for e in encashments]
    slip.meta = meta
    return slip


def pending_encashments(emp, run, month_end):
    """Approved leave encashments not yet paid: unlinked, or already linked to this run."""
    from apps.leave.models import LeaveEncashment

    return list(
        LeaveEncashment.objects.filter(
            employee=emp,
            status=LeaveEncashment.Status.APPROVED,
            decided_at__date__lte=month_end,
        )
        .filter(Q(pay_run__isnull=True) | Q(pay_run=run))
        .select_related("leave_type")
        .order_by("decided_at")
    )


def link_encashments(run, slips) -> None:
    """Point each included encashment at this run; release any the run no longer includes."""
    from apps.leave.models import LeaveEncashment

    ids = [i for s in slips for i in (s.meta or {}).get("encashments", [])]
    LeaveEncashment.objects.filter(pay_run=run).exclude(pk__in=ids).update(pay_run=None)
    if ids:
        LeaveEncashment.objects.filter(pk__in=ids).update(pay_run=run)


def eligible_employees(run: PayRun):
    start, end = month_bounds(run.year, run.month)
    return (
        Employee.objects.filter(Q(date_joined__isnull=True) | Q(date_joined__lte=end))
        .filter(Q(date_exited__isnull=True) | Q(date_exited__gte=start))
        .filter(~Q(status=Employee.Status.EXITED) | Q(date_exited__gte=start))
        .select_related("designation", "department", "location")
    )


def refresh_totals(run: PayRun) -> PayRun:
    slips = list(run.payslips.all())
    run.employee_count = len(slips)
    run.total_gross = r2(sum((s.gross_earnings for s in slips), ZERO))
    run.total_deductions = r2(sum((s.total_deductions for s in slips), ZERO))
    run.total_net = r2(sum((s.net_pay for s in slips), ZERO))
    run.total_employer = r2(sum((s.employer_contributions for s in slips), ZERO))
    run.save(
        update_fields=[
            "employee_count",
            "total_gross",
            "total_deductions",
            "total_net",
            "total_employer",
            "computed_at",
            "updated_at",
        ]
    )
    return run


@transaction.atomic
def compute_run(run: PayRun, tenant, actor=None) -> dict:
    """(Re)compute every payslip of a draft/processed run. Keeps HR adjustments and LOP overrides."""
    if run.is_locked:
        raise ValidationError({"detail": ["This pay run is paid and locked."]})
    cfg = get_config(tenant)
    _, end = month_bounds(run.year, run.month)
    existing = {s.employee_id: s for s in run.payslips.all()}
    skipped = []
    seen = set()
    for emp in eligible_employees(run):
        structure = structure_on(emp, end)
        if structure is None:
            skipped.append({"employee": str(emp.id), "name": emp.full_name, "reason": "No salary structure"})
            continue
        slip = existing.get(emp.id) or Payslip(tenant=tenant, run=run, employee=emp, created_by=actor)
        compute_payslip(slip, emp, structure, run, cfg, tenant)
        slip.save()
        seen.add(emp.id)
    stale = [s.pk for emp_id, s in existing.items() if emp_id not in seen]
    if stale:
        Payslip.objects.filter(pk__in=stale).delete()
    link_encashments(run, run.payslips.all())
    run.computed_at = timezone.now()
    refresh_totals(run)
    return {"computed": len(seen), "skipped": skipped, "removed": len(stale)}


def recompute_payslip(slip: Payslip, tenant) -> Payslip:
    run = slip.run
    if run.is_locked:
        raise ValidationError({"detail": ["This pay run is paid and locked."]})
    _, end = month_bounds(run.year, run.month)
    emp = Employee.objects.select_related("designation", "department", "location").get(pk=slip.employee_id)
    structure = structure_on(emp, end)
    if structure is None:
        raise ValidationError({"detail": ["This employee no longer has a salary structure for the month."]})
    compute_payslip(slip, emp, structure, run, get_config(tenant), tenant)
    if slip.net_pay < 0:
        raise ValidationError({"adjustments": ["Deductions exceed earnings; net pay would be negative."]})
    slip.save()
    link_encashments(run, run.payslips.all())
    run.computed_at = timezone.now()
    refresh_totals(run)
    return slip


def create_run(tenant, year: int, month: int, actor=None, notes="") -> tuple[PayRun, dict]:
    try:
        start, _ = month_bounds(year, month)
    except (TypeError, ValueError):
        raise ValidationError({"month": ["Invalid year/month."]})
    today = local_today(tenant)
    if start > date(today.year, today.month, 1):
        raise ValidationError({"month": ["You cannot run payroll for a future month."]})
    if PayRun.objects.filter(year=year, month=month).exists():
        raise ValidationError({"month": ["A pay run for this month already exists."]})
    ensure_components(tenant)
    with transaction.atomic():
        run = PayRun.objects.create(tenant=tenant, year=year, month=month, notes=notes, created_by=actor)
        summary = compute_run(run, tenant, actor)
    return run, summary


def process_run(run: PayRun) -> PayRun:
    if run.status != PayRun.Status.DRAFT:
        raise ValidationError({"detail": ["Only a draft pay run can be processed."]})
    if not run.payslips.exists():
        raise ValidationError({"detail": ["This pay run has no payslips."]})
    if run.payslips.filter(net_pay__lt=0).exists():
        raise ValidationError(
            {"detail": ["Some payslips have a negative net pay. Fix their adjustments first."]}
        )
    run.status = PayRun.Status.PROCESSED
    run.processed_at = timezone.now()
    run.save(update_fields=["status", "processed_at", "updated_at"])
    return run


def mark_paid(run: PayRun, payment_date: date, notify_employees=True) -> PayRun:
    if run.status != PayRun.Status.PROCESSED:
        raise ValidationError({"detail": ["Process the pay run before marking it paid."]})
    start, _ = month_bounds(run.year, run.month)
    if payment_date < start:
        raise ValidationError({"payment_date": ["Payment date cannot be before the pay period."]})
    run.status = PayRun.Status.PAID
    run.payment_date = payment_date
    run.paid_at = timezone.now()
    run.save(update_fields=["status", "payment_date", "paid_at", "updated_at"])
    from apps.leave.models import LeaveEncashment

    LeaveEncashment.objects.filter(pay_run=run, status=LeaveEncashment.Status.APPROVED).update(
        status=LeaveEncashment.Status.PAID, paid_at=run.paid_at
    )
    if notify_employees:
        from apps.notifications.models import Notification
        from apps.notifications.services import notify

        label = start.strftime("%B %Y")
        for slip in run.payslips.select_related("employee__user"):
            if slip.employee.user_id:
                notify(
                    slip.employee.user,
                    kind=Notification.Kind.PAYROLL,
                    link="/payroll",
                    title=f"Your payslip for {label} is ready",
                    body=f"Salary credited on {payment_date:%d %b %Y}. Open Payroll to view or download it.",
                )
    return run
