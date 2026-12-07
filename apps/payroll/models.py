"""Monthly payroll: statutory config, salary components, per-employee structures, pay runs and payslips."""

from decimal import Decimal

from django.db import models

from apps.core.models import TenantModel

ZERO = Decimal("0.00")

# Professional Tax (e.g. Karnataka): nothing up to 24,999 gross per month, 200 above.
DEFAULT_PT_SLABS = [{"up_to": 24999, "amount": 0}, {"up_to": None, "amount": 200}]

# New regime, FY 2025-26 (annual taxable income -> rate %).
DEFAULT_TDS_SLABS = [
    {"up_to": 400000, "rate": 0},
    {"up_to": 800000, "rate": 5},
    {"up_to": 1200000, "rate": 10},
    {"up_to": 1600000, "rate": 15},
    {"up_to": 2000000, "rate": 20},
    {"up_to": 2400000, "rate": 25},
    {"up_to": None, "rate": 30},
]


def money(**kw):
    return models.DecimalField(max_digits=14, decimal_places=2, default=ZERO, **kw)


def rate(default):
    return models.DecimalField(max_digits=6, decimal_places=3, default=Decimal(default))


def default_pt_slabs():
    return [dict(s) for s in DEFAULT_PT_SLABS]


def default_tds_slabs():
    return [dict(s) for s in DEFAULT_TDS_SLABS]


class PayrollConfig(TenantModel):
    """Statutory settings. Exactly one row per tenant, created on first access."""

    class LopBasis(models.TextChoices):
        CALENDAR = "calendar", "Calendar days of the month"

    pf_enabled = models.BooleanField(default=True)
    pf_employee_rate = rate("12.000")
    pf_employer_rate = rate("12.000")
    pf_wage_ceiling = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        default=Decimal("15000.00"),
        help_text="Monthly basic capped at this amount for PF; empty = no ceiling",
    )

    esi_enabled = models.BooleanField(default=True)
    esi_employee_rate = rate("0.750")
    esi_employer_rate = rate("3.250")
    esi_gross_limit = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("21000.00"))

    pt_enabled = models.BooleanField(default=True)
    pt_slabs = models.JSONField(default=default_pt_slabs, blank=True)

    tds_enabled = models.BooleanField(default=True)
    tds_regime = models.CharField(max_length=10, default="new", editable=False)
    tds_slabs = models.JSONField(default=default_tds_slabs, blank=True)
    tds_standard_deduction = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("75000.00"))
    tds_rebate_limit = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("1200000.00"),
        help_text="Section 87A: no tax when taxable income is at or below this",
    )
    tds_cess_rate = rate("4.000")

    lop_basis = models.CharField(max_length=10, choices=LopBasis.choices, default=LopBasis.CALENDAR)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("tenant",), name="uniq_payroll_config")]

    def __str__(self):
        return f"Payroll config {self.tenant_id}"


class SalaryComponent(TenantModel):
    class Kind(models.TextChoices):
        EARNING = "earning", "Earning"
        DEDUCTION = "deduction", "Deduction"

    class Calculation(models.TextChoices):
        FIXED = "fixed", "Fixed monthly amount"
        PERCENT_CTC = "percent_ctc", "% of monthly CTC"
        PERCENT_BASIC = "percent_basic", "% of basic"
        BALANCING = "balancing", "Balancing (remainder of CTC)"

    name = models.CharField(max_length=80)
    code = models.CharField(max_length=20)
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.EARNING)
    calculation = models.CharField(max_length=16, choices=Calculation.choices, default=Calculation.FIXED)
    value = models.DecimalField(
        max_digits=12, decimal_places=2, default=ZERO, help_text="Amount for fixed, percent for % types"
    )
    taxable = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ("order", "name")
        constraints = [models.UniqueConstraint(fields=("tenant", "code"), name="uniq_salary_component_code")]

    def __str__(self):
        return self.name


class SalaryStructure(TenantModel):
    """An employee's pay from `effective_from` until the next structure. Lines are monthly amounts."""

    employee = models.ForeignKey(
        "employees.Employee", on_delete=models.CASCADE, related_name="salary_structures"
    )
    annual_ctc = models.DecimalField(max_digits=14, decimal_places=2)
    effective_from = models.DateField()
    # [{component, code, name, kind, taxable, amount}] (monthly, snapshot of the component)
    lines = models.JSONField(default=list, blank=True)
    employer_pf = money(help_text="Monthly employer PF included in CTC")
    notes = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ("-effective_from", "-created_at")
        constraints = [
            models.UniqueConstraint(
                fields=("tenant", "employee", "effective_from"), name="uniq_salary_structure_date"
            )
        ]
        indexes = [models.Index(fields=("tenant", "employee", "effective_from"))]

    def __str__(self):
        return f"{self.employee_id} from {self.effective_from}"

    def _sum(self, kind):
        return sum(
            (Decimal(str(line.get("amount") or 0)) for line in self.lines if line.get("kind") == kind), ZERO
        )

    @property
    def monthly_gross(self) -> Decimal:
        return self._sum(SalaryComponent.Kind.EARNING)

    @property
    def monthly_deductions(self) -> Decimal:
        return self._sum(SalaryComponent.Kind.DEDUCTION)


class PayRun(TenantModel):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PROCESSED = "processed", "Processed"
        PAID = "paid", "Paid"

    year = models.PositiveSmallIntegerField()
    month = models.PositiveSmallIntegerField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    notes = models.CharField(max_length=255, blank=True)
    employee_count = models.PositiveIntegerField(default=0)
    total_gross = money()
    total_deductions = money()
    total_net = money()
    total_employer = money()
    computed_at = models.DateTimeField(null=True, blank=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    payment_date = models.DateField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-year", "-month")
        constraints = [models.UniqueConstraint(fields=("tenant", "year", "month"), name="uniq_pay_run_month")]

    def __str__(self):
        return f"Payroll {self.year}-{self.month:02d}"

    @property
    def is_locked(self):
        return self.status == self.Status.PAID


class Payslip(TenantModel):
    run = models.ForeignKey(PayRun, on_delete=models.CASCADE, related_name="payslips")
    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="payslips")
    structure = models.ForeignKey(
        SalaryStructure, null=True, blank=True, on_delete=models.SET_NULL, related_name="payslips"
    )
    # snapshot of employee + bank details at computation time (for printing)
    employee_info = models.JSONField(default=dict, blank=True)
    annual_ctc = money()
    days_in_month = models.DecimalField(max_digits=4, decimal_places=1, default=ZERO)
    working_days = models.DecimalField(
        max_digits=4, decimal_places=1, default=ZERO, help_text="Days employed in the month"
    )
    lop_days = models.DecimalField(max_digits=4, decimal_places=1, default=ZERO)
    lop_override = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True)
    paid_days = models.DecimalField(max_digits=4, decimal_places=1, default=ZERO)
    gross_earnings = money()
    total_deductions = money()
    net_pay = money()
    employer_contributions = money()
    # [{code, name, kind, amount}] earnings + deductions paid to/withheld from the employee
    lines = models.JSONField(default=list, blank=True)
    # [{code, name, amount}] employer cost (PF/ESI)
    employer_lines = models.JSONField(default=list, blank=True)
    # [{category, kind, amount, note, taxable}] one-off items entered by HR
    adjustments = models.JSONField(default=list, blank=True)
    meta = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ("employee__first_name", "employee__last_name")
        constraints = [
            models.UniqueConstraint(fields=("tenant", "run", "employee"), name="uniq_payslip_run_employee")
        ]
        indexes = [models.Index(fields=("tenant", "employee"))]

    def __str__(self):
        return f"Payslip {self.employee_id} {self.run_id}"

    def line_amount(self, code) -> Decimal:
        return sum((Decimal(str(x["amount"])) for x in self.lines if x.get("code") == code), ZERO)
