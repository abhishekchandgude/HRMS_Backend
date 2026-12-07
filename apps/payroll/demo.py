"""Demo payroll data: config, default components, a structure for everyone and two paid runs."""

from datetime import date
from decimal import Decimal

from apps.core.utils import month_bounds

from . import services
from .models import PayRun, Payslip, SalaryStructure

# annual CTC by people-key; anything not listed gets DEFAULT_CTC
CTC_IN = {
    "admin": 3600000,
    "hr": 1500000,
    "manager": 2400000,
    "dev1": 1800000,
    "dev2": 1200000,
    "dev3": 450000,
    "pm": 2000000,
    "sales1": 900000,
    "acct": 240000,
}
CTC_US = {"admin": 180000, "hr": 95000, "manager": 140000, "emp1": 110000, "emp2": 72000}


def _prev_month(year, month, n=1):
    for _ in range(n):
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    return year, month


def seed(tenant, people: dict) -> None:
    services.get_config(tenant)
    services.ensure_components(tenant)
    indian = (tenant.country or "").upper() == "IN"
    table = CTC_IN if indian else CTC_US
    default_ctc = 600000 if indian else 80000
    today = services.local_today(tenant)

    for key, emp in people.items():
        if emp is None or SalaryStructure.objects.filter(employee=emp).exists():
            continue
        ctc = Decimal(table.get(key, default_ctc))
        joined = emp.date_joined or date(today.year - 1, 4, 1)
        # an earlier structure plus a 10% appraisal on 1 April (or 1 Jan) for the longer-serving staff
        first_from = max(joined, date(today.year - 2, 1, 1))
        appraisal = date(today.year if today.month >= 4 else today.year - 1, 4 if indian else 1, 1)
        if first_from < appraisal and key not in ("dev3", "emp2"):
            old = (ctc / Decimal("1.10")).quantize(Decimal("1000"))
            _make_structure(tenant, emp, old, first_from, "Joining structure")
            _make_structure(tenant, emp, ctc, appraisal, "Annual appraisal")
        else:
            _make_structure(tenant, emp, ctc, first_from, "Joining structure")

    # two completed months, both paid
    for n in (2, 1):
        y, m = _prev_month(today.year, today.month, n)
        if PayRun.objects.filter(year=y, month=m).exists():
            continue
        run = PayRun.objects.create(tenant=tenant, year=y, month=m)
        services.compute_run(run, tenant)
        if n == 1:
            # a couple of one-off items so the payslips show adjustments
            bonus_key = "dev1" if indian else "emp1"
            reimb_key = "sales1" if indian else "emp2"
            for key, adj in (
                (
                    bonus_key,
                    {"category": "bonus", "amount": "15000" if indian else "1500", "note": "Spot award"},
                ),
                (
                    reimb_key,
                    {"category": "reimbursement", "amount": "2400" if indian else "250", "note": "Travel"},
                ),
            ):
                emp = people.get(key)
                slip = Payslip.objects.filter(run=run, employee=emp).first() if emp else None
                if slip:
                    slip.adjustments = [adj]
                    services.recompute_payslip(slip, tenant)
        services.process_run(run)
        _, end = month_bounds(y, m)
        services.mark_paid(run, end, notify_employees=False)


def _make_structure(tenant, emp, ctc, effective_from, note):
    split = services.suggest_structure(tenant, ctc)
    lines = services.normalize_lines(
        [{"component": x["component"], "amount": x["amount"]} for x in split["lines"]]
    )
    SalaryStructure.objects.create(
        tenant=tenant,
        employee=emp,
        annual_ctc=ctc,
        effective_from=effective_from,
        lines=lines,
        employer_pf=services.employer_pf_for_lines(tenant, lines),
        notes=note,
    )
