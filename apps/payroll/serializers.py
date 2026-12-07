from decimal import Decimal

from rest_framework import serializers

from apps.employees.models import Employee
from apps.employees.serializers import EmployeeLiteSerializer

from . import services
from .models import PayrollConfig, PayRun, Payslip, SalaryComponent, SalaryStructure

MONTHS = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
]


def _currency(ctx):
    req = ctx.get("request")
    tenant = getattr(req, "tenant", None)
    return getattr(tenant, "currency", "INR") or "INR"


class PayrollConfigSerializer(serializers.ModelSerializer):
    currency = serializers.SerializerMethodField()
    country = serializers.SerializerMethodField()

    class Meta:
        model = PayrollConfig
        fields = (
            "pf_enabled",
            "pf_employee_rate",
            "pf_employer_rate",
            "pf_wage_ceiling",
            "esi_enabled",
            "esi_employee_rate",
            "esi_employer_rate",
            "esi_gross_limit",
            "pt_enabled",
            "pt_slabs",
            "tds_enabled",
            "tds_regime",
            "tds_slabs",
            "tds_standard_deduction",
            "tds_rebate_limit",
            "tds_cess_rate",
            "lop_basis",
            "currency",
            "country",
            "updated_at",
        )
        read_only_fields = ("tds_regime", "updated_at")

    def get_currency(self, obj):
        return obj.tenant.currency

    def get_country(self, obj):
        return obj.tenant.country

    def _validate_slabs(self, slabs, value_key, label):
        if not isinstance(slabs, list) or not slabs:
            raise serializers.ValidationError(f"Add at least one {label} slab.")
        cleaned, open_ended = [], 0
        for s in slabs:
            if not isinstance(s, dict):
                raise serializers.ValidationError("Each slab must be an object.")
            up_to = s.get("up_to")
            if up_to in ("", None):
                up_to = None
                open_ended += 1
            else:
                try:
                    up_to = float(Decimal(str(up_to)))
                except Exception:
                    raise serializers.ValidationError("Slab limits must be numbers.")
                if up_to <= 0:
                    raise serializers.ValidationError("Slab limits must be positive.")
            try:
                val = float(Decimal(str(s.get(value_key, 0) or 0)))
            except Exception:
                raise serializers.ValidationError(f"Slab {value_key} must be a number.")
            if val < 0 or (value_key == "rate" and val > 100):
                raise serializers.ValidationError(f"Slab {value_key} is out of range.")
            cleaned.append(
                {
                    "up_to": int(up_to) if up_to is not None and up_to == int(up_to) else up_to,
                    value_key: int(val) if val == int(val) else val,
                }
            )
        if open_ended != 1:
            raise serializers.ValidationError("Exactly one slab must be open-ended (no upper limit).")
        limits = [s["up_to"] for s in cleaned if s["up_to"] is not None]
        if len(set(limits)) != len(limits):
            raise serializers.ValidationError("Slab limits must be unique.")
        return sorted(cleaned, key=lambda s: (s["up_to"] is None, s["up_to"] or 0))

    def validate_pt_slabs(self, v):
        return self._validate_slabs(v, "amount", "professional tax")

    def validate_tds_slabs(self, v):
        return self._validate_slabs(v, "rate", "income tax")

    def validate(self, attrs):
        for f in (
            "pf_employee_rate",
            "pf_employer_rate",
            "esi_employee_rate",
            "esi_employer_rate",
            "tds_cess_rate",
        ):
            if f in attrs and not (0 <= attrs[f] <= 100):
                raise serializers.ValidationError({f: ["Must be between 0 and 100."]})
        for f in ("pf_wage_ceiling", "esi_gross_limit", "tds_standard_deduction", "tds_rebate_limit"):
            if attrs.get(f) is not None and attrs[f] < 0:
                raise serializers.ValidationError({f: ["Cannot be negative."]})
        return attrs


class SalaryComponentSerializer(serializers.ModelSerializer):
    class Meta:
        model = SalaryComponent
        fields = (
            "id",
            "name",
            "code",
            "kind",
            "calculation",
            "value",
            "taxable",
            "is_active",
            "order",
            "created_at",
        )
        read_only_fields = ("id", "created_at")

    def validate_code(self, v):
        v = v.upper().strip().replace(" ", "_")
        if v in ("PF", "ESI", "PT", "TDS", "PF_ER", "ESI_ER") or v.startswith("ADJ"):
            raise serializers.ValidationError("This code is reserved for statutory items.")
        qs = SalaryComponent.objects.filter(code=v)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A component with this code already exists.")
        return v

    def validate(self, attrs):
        kind = attrs.get("kind", getattr(self.instance, "kind", "earning"))
        calc = attrs.get("calculation", getattr(self.instance, "calculation", "fixed"))
        value = attrs.get("value", getattr(self.instance, "value", Decimal("0")))
        if value < 0:
            raise serializers.ValidationError({"value": ["Cannot be negative."]})
        if calc in ("percent_ctc", "percent_basic") and value > 100:
            raise serializers.ValidationError({"value": ["A percentage cannot exceed 100."]})
        if kind == "deduction" and calc in ("balancing", "percent_ctc"):
            raise serializers.ValidationError({"calculation": ["Deductions must be fixed or % of basic."]})
        code = attrs.get("code", getattr(self.instance, "code", ""))
        if self.instance and self.instance.code == services.BASIC and code != services.BASIC:
            raise serializers.ValidationError({"code": ["The BASIC code is used by statutory rules."]})
        return attrs


class SalaryStructureSerializer(serializers.ModelSerializer):
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)
    employee = serializers.PrimaryKeyRelatedField(queryset=Employee.objects.none())
    monthly_gross = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    monthly_deductions = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    currency = serializers.SerializerMethodField()
    is_current = serializers.SerializerMethodField()

    class Meta:
        model = SalaryStructure
        fields = (
            "id",
            "employee",
            "employee_detail",
            "annual_ctc",
            "effective_from",
            "lines",
            "employer_pf",
            "monthly_gross",
            "monthly_deductions",
            "notes",
            "currency",
            "is_current",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "employer_pf", "created_at", "updated_at")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["employee"].queryset = Employee.objects.all()

    def get_currency(self, obj):
        return _currency(self.context)

    def get_is_current(self, obj):
        current_ids = self.context.get("current_ids")
        return str(obj.pk) in current_ids if current_ids is not None else None

    def validate_annual_ctc(self, v):
        if v <= 0:
            raise serializers.ValidationError("Annual CTC must be greater than zero.")
        return v

    def validate(self, attrs):
        if "lines" in attrs:
            attrs["lines"] = services.normalize_lines(attrs["lines"])
        employee = attrs.get("employee", getattr(self.instance, "employee", None))
        eff = attrs.get("effective_from", getattr(self.instance, "effective_from", None))
        if employee and eff:
            qs = SalaryStructure.objects.filter(employee=employee, effective_from=eff)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(
                    {
                        "effective_from": [
                            "A structure with this effective date already exists for the employee."
                        ]
                    }
                )
        if self.instance and "employee" in attrs and attrs["employee"].pk != self.instance.employee_id:
            raise serializers.ValidationError({"employee": ["Cannot move a structure to another employee."]})
        lines = attrs.get("lines", getattr(self.instance, "lines", []))
        ctc = attrs.get("annual_ctc", getattr(self.instance, "annual_ctc", None))
        if ctc is not None and lines:
            gross = sum((Decimal(str(x["amount"])) for x in lines if x["kind"] == "earning"), Decimal("0"))
            if gross * 12 > ctc * Decimal("1.0001"):
                raise serializers.ValidationError({"lines": ["Monthly earnings x 12 exceed the annual CTC."]})
        return attrs

    def _stamp(self, instance):
        instance.employer_pf = services.employer_pf_for_lines(instance.employee.tenant, instance.lines)
        instance.save(update_fields=["employer_pf", "updated_at"])
        return instance

    def create(self, validated):
        return self._stamp(super().create(validated))

    def update(self, instance, validated):
        return self._stamp(super().update(instance, validated))


class SuggestSerializer(serializers.Serializer):
    annual_ctc = serializers.DecimalField(max_digits=14, decimal_places=2)


class PayRunSerializer(serializers.ModelSerializer):
    period_label = serializers.SerializerMethodField()
    currency = serializers.SerializerMethodField()

    class Meta:
        model = PayRun
        fields = (
            "id",
            "year",
            "month",
            "period_label",
            "status",
            "notes",
            "employee_count",
            "total_gross",
            "total_deductions",
            "total_net",
            "total_employer",
            "computed_at",
            "processed_at",
            "payment_date",
            "paid_at",
            "currency",
            "created_at",
        )
        read_only_fields = tuple(f for f in fields if f not in ("year", "month", "notes"))

    def get_period_label(self, obj):
        return f"{MONTHS[obj.month - 1]} {obj.year}"

    def get_currency(self, obj):
        return _currency(self.context)

    def validate_month(self, v):
        if not 1 <= v <= 12:
            raise serializers.ValidationError("Month must be 1-12.")
        return v

    def validate_year(self, v):
        if not 2000 <= v <= 2100:
            raise serializers.ValidationError("Invalid year.")
        return v


class PayslipListSerializer(serializers.ModelSerializer):
    # a plain string id (the default related field yields a UUID object in .data)
    employee = serializers.UUIDField(source="employee_id", read_only=True)
    employee_detail = EmployeeLiteSerializer(source="employee", read_only=True)
    period_label = serializers.SerializerMethodField()
    year = serializers.IntegerField(source="run.year", read_only=True)
    month = serializers.IntegerField(source="run.month", read_only=True)
    run_status = serializers.CharField(source="run.status", read_only=True)
    payment_date = serializers.DateField(source="run.payment_date", read_only=True)
    currency = serializers.SerializerMethodField()
    has_adjustments = serializers.SerializerMethodField()

    class Meta:
        model = Payslip
        fields = (
            "id",
            "run",
            "year",
            "month",
            "period_label",
            "run_status",
            "payment_date",
            "employee",
            "employee_detail",
            "days_in_month",
            "working_days",
            "lop_days",
            "lop_override",
            "paid_days",
            "gross_earnings",
            "total_deductions",
            "net_pay",
            "employer_contributions",
            "annual_ctc",
            "has_adjustments",
            "currency",
        )

    def get_period_label(self, obj):
        return f"{MONTHS[obj.run.month - 1]} {obj.run.year}"

    def get_currency(self, obj):
        return _currency(self.context)

    def get_has_adjustments(self, obj):
        return bool(obj.adjustments)


class PayslipSerializer(PayslipListSerializer):
    company = serializers.SerializerMethodField()

    class Meta(PayslipListSerializer.Meta):
        fields = PayslipListSerializer.Meta.fields + (
            "lines",
            "employer_lines",
            "adjustments",
            "employee_info",
            "meta",
            "company",
            "updated_at",
        )

    def get_company(self, obj):
        req = self.context.get("request")
        tenant = getattr(req, "tenant", None)
        if tenant is None:
            return None
        logo = None
        if tenant.logo:
            try:
                logo = req.build_absolute_uri(tenant.logo.url)
            except Exception:
                logo = None
        return {"name": tenant.name, "address": tenant.address, "logo": logo, "country": tenant.country}


class AdjustmentsSerializer(serializers.Serializer):
    adjustments = serializers.ListField(child=serializers.DictField(), allow_empty=True)
    lop_override = serializers.DecimalField(max_digits=4, decimal_places=1, allow_null=True, required=False)

    def validate_lop_override(self, v):
        if v is not None and v < 0:
            raise serializers.ValidationError("Cannot be negative.")
        return v


class MarkPaidSerializer(serializers.Serializer):
    payment_date = serializers.DateField()
