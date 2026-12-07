"""Payroll: config, components, structures, pay runs, payslips, exports, scoping and isolation."""

import io
from datetime import date, timedelta
from decimal import Decimal

import pytest

from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.core.utils import month_bounds
from apps.payroll import services
from apps.payroll.models import PayrollConfig, Payslip

from .conftest import add_member, login, make_tenant

pytestmark = pytest.mark.django_db

D = Decimal


def last_month():
    today = date.today().replace(day=1) - timedelta(days=1)
    return today.year, today.month


def weekdays_in(year, month):
    start, end = month_bounds(year, month)
    d, out = start, []
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


@pytest.fixture
def org(tenant_a):
    """Acme (India) with HR, a manager and two reports, logged out."""
    tenant, admin = tenant_a
    hr_user, hr = add_member(tenant, "hr@acme.test", Role.HR, first="Hema", last="HR")
    mgr_user, mgr = add_member(tenant, "mgr@acme.test", Role.MANAGER, first="Mona", last="Manager")
    e1_user, e1 = add_member(tenant, "e1@acme.test", Role.EMPLOYEE, first="Esha", last="One", manager=mgr)
    e2_user, e2 = add_member(tenant, "e2@acme.test", Role.EMPLOYEE, first="Eli", last="Two", manager=mgr)
    return {"tenant": tenant, "admin": admin, "hr": hr, "mgr": mgr, "e1": e1, "e2": e2}


def create_structure(api, employee, ctc, effective_from="2024-01-01"):
    split = api.post("/api/v1/payroll/structures/suggest/", {"annual_ctc": ctc}, format="json")
    assert split.status_code == 200, split.content
    lines = [{"component": x["component"], "amount": x["amount"]} for x in split.data["lines"]]
    r = api.post(
        "/api/v1/payroll/structures/",
        {"employee": str(employee.id), "annual_ctc": ctc, "effective_from": effective_from, "lines": lines},
        format="json",
    )
    assert r.status_code == 201, r.content
    return r.data


def slip_line(slip, code):
    return sum((D(x["amount"]) for x in slip["lines"] if x["code"] == code), D("0"))


# ------------------------------------------------------------------ config & components
def test_config_defaults_by_country_and_staff_only(api, org):
    login(api, "hr@acme.test")
    r = api.get("/api/v1/payroll/settings/")
    assert r.status_code == 200
    assert r.data["pf_enabled"] and r.data["esi_enabled"] and r.data["tds_enabled"] and r.data["pt_enabled"]
    assert r.data["currency"] == "INR" and D(r.data["pf_wage_ceiling"]) == D("15000")
    comps = api.get("/api/v1/payroll/components/").data
    assert [c["code"] for c in comps] == ["BASIC", "HRA", "SPECIAL"]

    r = api.patch("/api/v1/payroll/settings/", {"pt_slabs": [{"up_to": 15000, "amount": 0}]}, format="json")
    assert r.status_code == 400  # needs an open-ended slab
    r = api.patch("/api/v1/payroll/settings/", {"pf_employee_rate": "120"}, format="json")
    assert r.status_code == 400
    r = api.patch("/api/v1/payroll/settings/", {"esi_enabled": False}, format="json")
    assert r.status_code == 200 and r.data["esi_enabled"] is False

    login(api, "e1@acme.test")
    assert api.get("/api/v1/payroll/settings/").status_code == 403
    assert api.get("/api/v1/payroll/components/").status_code == 403

    us, _ = make_tenant("Initrode", "initrode")
    us.country, us.currency = "US", "USD"
    us.save()
    with tenant_context(us):
        cfg = services.get_config(us)
        assert not (cfg.pf_enabled or cfg.esi_enabled or cfg.pt_enabled or cfg.tds_enabled)
    assert PayrollConfig.unscoped.filter(tenant=us).count() == 1


def test_component_validation(api, org):
    login(api, "hr@acme.test")
    r = api.post(
        "/api/v1/payroll/components/",
        {"name": "Provident", "code": "pf", "kind": "deduction", "calculation": "fixed", "value": 0},
        format="json",
    )
    assert r.status_code == 400  # reserved statutory code
    r = api.post(
        "/api/v1/payroll/components/",
        {"name": "Conveyance", "code": "conv", "kind": "earning", "calculation": "fixed", "value": 1600},
        format="json",
    )
    assert r.status_code == 201 and r.data["code"] == "CONV"
    basic = next(c for c in api.get("/api/v1/payroll/components/").data if c["code"] == "BASIC")
    assert api.delete(f"/api/v1/payroll/components/{basic['id']}/").status_code == 400


# ------------------------------------------------------------------ tax maths
def test_income_tax_new_regime(org):
    with tenant_context(org["tenant"]):
        cfg = services.get_config(org["tenant"])
    assert services.annual_income_tax(D("1200000"), cfg) == D("0")  # 87A rebate
    assert services.annual_income_tax(D("1250000"), cfg) == D("52000")  # marginal relief 50k + 4% cess
    assert services.annual_income_tax(D("2303400"), cfg) == D("286884")
    assert services.professional_tax(D("24999"), cfg) == D("0")
    assert services.professional_tax(D("25000"), cfg) == D("200")


# ------------------------------------------------------------------ structures & scoping
def test_suggest_and_structure_scoping(api, org):
    login(api, "hr@acme.test")
    s = api.post("/api/v1/payroll/structures/suggest/", {"annual_ctc": 1200000}, format="json").data
    amounts = {x["code"]: D(x["amount"]) for x in s["lines"]}
    assert amounts == {"BASIC": D("50000"), "HRA": D("20000"), "SPECIAL": D("28200")}
    assert D(s["employer_pf"]) == D("1800") and D(s["monthly_gross"]) == D("98200")

    st = create_structure(api, org["e1"], 1200000)
    assert D(st["employer_pf"]) == D("1800") and D(st["monthly_gross"]) == D("98200")
    # earnings above CTC are rejected
    r = api.post(
        "/api/v1/payroll/structures/",
        {
            "employee": str(org["e2"].id),
            "annual_ctc": 100000,
            "effective_from": "2024-01-01",
            "lines": [{"component": st["lines"][0]["component"], "amount": "50000"}],
        },
        format="json",
    )
    assert r.status_code == 400
    # duplicate effective date for the same employee
    r = api.post(
        "/api/v1/payroll/structures/",
        {
            "employee": str(org["e1"].id),
            "annual_ctc": 1200000,
            "effective_from": "2024-01-01",
            "lines": [{"component": x["component"], "amount": x["amount"]} for x in st["lines"]],
        },
        format="json",
    )
    assert r.status_code == 400
    rows = api.get("/api/v1/payroll/structures/employees/").data["results"]
    e1_row = next(x for x in rows if x["employee"]["id"] == str(org["e1"].id))
    assert D(e1_row["annual_ctc"]) == D("1200000")

    # the employee sees only their own structure, read-only
    login(api, "e1@acme.test")
    me = api.get("/api/v1/payroll/structures/me/").data
    assert me["current"]["id"] == st["id"] and len(me["history"]) == 1
    assert api.get("/api/v1/payroll/structures/").data["count"] == 1
    assert (
        api.patch(f"/api/v1/payroll/structures/{st['id']}/", {"notes": "x"}, format="json").status_code == 403
    )
    assert (
        api.post("/api/v1/payroll/structures/suggest/", {"annual_ctc": 1}, format="json").status_code == 403
    )

    # managers cannot see their team's salaries
    login(api, "mgr@acme.test")
    assert api.get("/api/v1/payroll/structures/").data["count"] == 0
    assert api.get(f"/api/v1/payroll/structures/{st['id']}/").status_code == 404
    assert api.get("/api/v1/payroll/structures/employees/").status_code == 403
    login(api, "e2@acme.test")
    assert api.get(f"/api/v1/payroll/structures/{st['id']}/").status_code == 404

    with tenant_context(org["tenant"]):
        assert services.current_ctc(org["e1"]) == D("1200000")
        assert services.current_ctc(org["e2"]) is None
        assert services.latest_payslip(org["e1"]) is None


# ------------------------------------------------------------------ pay runs
def test_pay_run_full_cycle(api, org):
    from apps.attendance.models import AttendanceRecord
    from apps.leave.models import LeaveRequest, LeaveType
    from apps.notifications.models import Notification

    tenant = org["tenant"]
    year, month = last_month()
    start, end = month_bounds(year, month)
    dim = D((end - start).days + 1)
    login(api, "hr@acme.test")
    create_structure(api, org["e1"], 1200000)
    create_structure(api, org["e2"], 2400000)
    create_structure(api, org["mgr"], 240000)

    # e2: one absent day + one approved unpaid leave day -> 2 LOP days
    wd = weekdays_in(year, month)
    with tenant_context(tenant):
        AttendanceRecord.objects.create(employee=org["e2"], date=wd[3], status="absent")
        lwp = LeaveType.objects.create(name="Leave without pay", code="LWP", is_paid=False)
        LeaveRequest.objects.create(
            employee=org["e2"], leave_type=lwp, start_date=wd[5], end_date=wd[5], days=1, status="approved"
        )
        # hr joined mid-month and gets a prorated payslip
        hr = org["hr"]
        hr.date_joined = start + timedelta(days=15)
        hr.save()
    create_structure(api, org["hr"], 600000, effective_from=str(start + timedelta(days=15)))

    assert (
        api.post("/api/v1/payroll/runs/", {"year": year + 1, "month": month}, format="json").status_code
        == 400
    )
    r = api.post("/api/v1/payroll/runs/", {"year": year, "month": month}, format="json")
    assert r.status_code == 201, r.content
    run = r.data
    assert run["status"] == "draft" and run["employee_count"] == 4
    assert any(s["name"].startswith("Admin") for s in r.data["summary"]["skipped"])  # admin has no structure
    assert api.post("/api/v1/payroll/runs/", {"year": year, "month": month}, format="json").status_code == 400

    slips = {s["employee"]: s for s in api.get(f"/api/v1/payroll/runs/{run['id']}/payslips/").data}
    e1 = api.get(f"/api/v1/payroll/payslips/{slips[str(org['e1'].id)]['id']}/").data
    assert D(e1["paid_days"]) == dim and D(e1["lop_days"]) == 0
    assert D(e1["gross_earnings"]) == D("98200")
    assert slip_line(e1, "PF") == D("1800") and slip_line(e1, "PT") == D("200")
    assert slip_line(e1, "TDS") == 0 and slip_line(e1, "ESI") == 0  # under 12L taxable, above ESI limit
    assert D(e1["net_pay"]) == D("96200") and D(e1["employer_contributions"]) == D("1800")
    assert e1["company"]["name"] == "Acme Corp" and e1["meta"]["tds"]["estimate"] is True

    e2 = api.get(f"/api/v1/payroll/payslips/{slips[str(org['e2'].id)]['id']}/").data
    assert D(e2["lop_days"]) == 2 and D(e2["paid_days"]) == dim - 2
    factor = (dim - 2) / dim
    expected_basic = (D("100000") * factor).quantize(D("0.01"))
    assert slip_line(e2, "BASIC") == expected_basic
    assert slip_line(e2, "TDS") > 0

    mgr = api.get(f"/api/v1/payroll/payslips/{slips[str(org['mgr'].id)]['id']}/").data
    assert slip_line(mgr, "ESI") > 0  # 20k gross is under the ESI limit
    assert any(x["code"] == "ESI_ER" for x in mgr["employer_lines"])

    hr_slip = slips[str(org["hr"].id)]
    assert D(hr_slip["working_days"]) == dim - 15 and D(hr_slip["paid_days"]) == dim - 15

    # adjustments: bonus is taxable, recovery is a deduction; LOP override
    url = f"/api/v1/payroll/payslips/{e1['id']}/adjustments/"
    r = api.post(
        url,
        {
            "adjustments": [
                {"category": "bonus", "amount": "300000", "note": "Annual bonus"},
                {"category": "recovery", "amount": "1000", "note": "Laptop damage"},
            ],
            "lop_override": "1",
        },
        format="json",
    )
    assert r.status_code == 200, r.content
    adj = r.data
    assert D(adj["lop_days"]) == 1
    assert slip_line(adj, "TDS") > 0  # the bonus pushes taxable income above 12L
    assert D(adj["net_pay"]) == D(adj["gross_earnings"]) - D(adj["total_deductions"])
    assert (
        api.post(url, {"adjustments": [{"category": "bonus", "amount": "-5"}]}, format="json").status_code
        == 400
    )
    assert (
        api.post(
            url, {"adjustments": [{"category": "recovery", "amount": "999999"}]}, format="json"
        ).status_code
        == 400
    )  # negative net pay

    # employees cannot see draft payslips nor edit adjustments
    login(api, "e1@acme.test")
    assert api.get("/api/v1/payroll/payslips/me/").data["results"] == []
    assert api.get(f"/api/v1/payroll/payslips/{e1['id']}/").status_code == 404
    assert api.post(url, {"adjustments": []}, format="json").status_code == 403
    assert api.get("/api/v1/payroll/runs/").status_code == 403

    login(api, "hr@acme.test")
    r = api.post(f"/api/v1/payroll/runs/{run['id']}/recalculate/")
    assert r.status_code == 200 and r.data["summary"]["computed"] == 4
    after = api.get(f"/api/v1/payroll/payslips/{e1['id']}/").data
    assert len(after["adjustments"]) == 2 and D(after["lop_days"]) == 1  # kept across recalculation

    assert (
        api.post(
            f"/api/v1/payroll/runs/{run['id']}/mark-paid/", {"payment_date": str(end)}, format="json"
        ).status_code
        == 400
    )  # must be processed first
    r = api.post(f"/api/v1/payroll/runs/{run['id']}/process/")
    assert r.status_code == 200 and r.data["status"] == "processed"

    # exports
    from openpyxl import load_workbook

    r = api.get(f"/api/v1/payroll/runs/{run['id']}/bank-export/")
    assert r.status_code == 200 and "spreadsheetml" in r["Content-Type"]
    ws = load_workbook(io.BytesIO(r.content)).active
    assert ws.max_row == 1 + 4 + 1  # header, 4 employees, total
    r = api.get(f"/api/v1/payroll/runs/{run['id']}/register-export/")
    assert r.status_code == 200
    ws = load_workbook(io.BytesIO(r.content)).active
    headers = [c.value for c in ws[1]]
    assert "Gross earnings" in headers and "Net pay" in headers and "Provident Fund" in headers

    # processed payslips become visible to the employee, with YTD
    login(api, "e1@acme.test")
    mine = api.get("/api/v1/payroll/payslips/me/").data
    assert len(mine["results"]) == 1 and D(mine["ytd"]["net"]) == D(after["net_pay"])
    assert mine["ytd"]["label"].startswith("FY ")
    assert api.get(f"/api/v1/payroll/payslips/{e1['id']}/").status_code == 200
    assert api.get(f"/api/v1/payroll/payslips/{e2['id']}/").status_code == 404

    login(api, "hr@acme.test")
    r = api.post(f"/api/v1/payroll/runs/{run['id']}/mark-paid/", {"payment_date": str(end)}, format="json")
    assert r.status_code == 200 and r.data["status"] == "paid"
    with tenant_context(tenant):
        notes = Notification.objects.filter(kind="payroll", user__email__in=["e1@acme.test", "e2@acme.test"])
        assert notes.count() == 2
        assert services.latest_payslip(org["e1"]).run_id is not None

    # paid runs are locked
    assert api.post(f"/api/v1/payroll/runs/{run['id']}/recalculate/").status_code == 400
    assert api.post(url, {"adjustments": []}, format="json").status_code == 400
    assert api.delete(f"/api/v1/payroll/runs/{run['id']}/").status_code == 400


def test_draft_run_can_be_deleted(api, org):
    year, month = last_month()
    login(api, "hr@acme.test")
    create_structure(api, org["e1"], 600000)
    run = api.post("/api/v1/payroll/runs/", {"year": year, "month": month}, format="json").data
    assert api.delete(f"/api/v1/payroll/runs/{run['id']}/").status_code == 204
    with tenant_context(org["tenant"]):
        assert Payslip.objects.count() == 0


# ------------------------------------------------------------------ isolation
def test_tenant_isolation(api, org, tenant_b):
    year, month = last_month()
    login(api, "hr@acme.test")
    st = create_structure(api, org["e1"], 900000)
    run = api.post("/api/v1/payroll/runs/", {"year": year, "month": month}, format="json").data
    slip = api.get(f"/api/v1/payroll/runs/{run['id']}/payslips/").data[0]

    tb, admin_b = tenant_b
    login(api, admin_b.email)
    assert api.get("/api/v1/payroll/runs/").data["count"] == 0
    assert api.get(f"/api/v1/payroll/runs/{run['id']}/").status_code == 404
    assert api.get(f"/api/v1/payroll/runs/{run['id']}/bank-export/").status_code == 404
    assert api.get(f"/api/v1/payroll/payslips/{slip['id']}/").status_code == 404
    assert api.get(f"/api/v1/payroll/structures/{st['id']}/").status_code == 404
    assert api.get("/api/v1/payroll/structures/").data["count"] == 0
    # cannot attach a structure to another tenant's employee
    comps = api.get("/api/v1/payroll/components/").data
    r = api.post(
        "/api/v1/payroll/structures/",
        {
            "employee": str(org["e1"].id),
            "annual_ctc": 100000,
            "effective_from": "2024-01-01",
            "lines": [{"component": comps[0]["id"], "amount": "1000"}],
        },
        format="json",
    )
    assert r.status_code == 400
    # nor use another tenant's component ids
    login(api, "hr@acme.test")
    r = api.post(
        "/api/v1/payroll/structures/",
        {
            "employee": str(org["e2"].id),
            "annual_ctc": 100000,
            "effective_from": "2024-01-01",
            "lines": [{"component": comps[0]["id"], "amount": "1000"}],
        },
        format="json",
    )
    assert r.status_code == 400
    # same month in tenant B is independent
    login(api, admin_b.email)
    assert api.post("/api/v1/payroll/runs/", {"year": year, "month": month}, format="json").status_code == 201
