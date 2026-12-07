"""Check-in location rule: the admin stores office coordinates on a Location, then picks a company-wide
mode (off / warn / enforce). Check-ins are compared with the nearest office."""

import pytest

from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.organization.models import Location

from .conftest import add_member, login

pytestmark = pytest.mark.django_db

OFFICE = {"latitude": 12.971599, "longitude": 77.594566}
NEAR = {"latitude": 12.9720, "longitude": 77.5950}  # about 65 m from the office
FAR = {"latitude": 12.9800, "longitude": 77.5946}  # about 940 m from the office


@pytest.fixture
def company(tenant_a):
    tenant, admin = tenant_a
    emp_user, emp = add_member(tenant, "worker@acme.test", Role.EMPLOYEE, first="Wanda")
    return {"tenant": tenant, "admin": admin, "emp_user": emp_user, "emp": emp}


def add_office(api, company, **coords):
    login(api, company["admin"].email)
    body = {"name": "Head Office", "country": "IN", "timezone": "Asia/Kolkata", "geofence_radius_m": 200, **coords}
    r = api.post("/api/v1/org/locations/", body, format="json")
    assert r.status_code == 201, r.content
    return r.data


def set_mode(api, company, mode):
    login(api, company["admin"].email)
    return api.patch("/api/v1/tenants/me/", {"settings": {"attendance_geofence": mode}}, format="json")


def check_in(api, company, coords=None):
    login(api, company["emp_user"].email)
    return api.post("/api/v1/attendance/check-in/", {"note": "", **(coords or {})}, format="json")


def test_admin_saves_office_coordinates_and_radius(api, company):
    data = add_office(api, company, **OFFICE)
    assert float(data["latitude"]) == pytest.approx(OFFICE["latitude"])
    assert data["geofence_radius_m"] == 200
    with tenant_context(company["tenant"]):
        assert Location.objects.get(pk=data["id"]).has_coordinates


def test_only_latitude_without_longitude_is_refused(api, company):
    login(api, company["admin"].email)
    r = api.post("/api/v1/org/locations/", {"name": "Half", "latitude": 12.9}, format="json")
    assert r.status_code == 400
    assert "latitude" in r.data["errors"]


def test_employee_cannot_change_office_coordinates(api, company):
    office = add_office(api, company, **OFFICE)
    login(api, company["emp_user"].email)
    r = api.patch(f"/api/v1/org/locations/{office['id']}/", {"latitude": 1, "longitude": 1}, format="json")
    assert r.status_code == 403


def test_mode_defaults_to_off_and_check_in_needs_no_location(api, company):
    login(api, company["admin"].email)
    assert api.get("/api/v1/tenants/me/").data["settings"]["attendance_geofence"] == "off"
    r = check_in(api, company)
    assert r.status_code == 201, r.content
    assert r.data["outside_geofence"] is False


def test_rule_cannot_be_switched_on_before_any_office_has_coordinates(api, company):
    add_office(api, company)  # an office without coordinates
    r = set_mode(api, company, "enforce")
    assert r.status_code == 400
    assert "attendance_geofence" in r.data["errors"]["settings"]


def test_unknown_mode_is_refused(api, company):
    add_office(api, company, **OFFICE)
    assert set_mode(api, company, "strict").status_code == 400


def test_only_admin_can_change_the_mode(api, company):
    add_office(api, company, **OFFICE)
    login(api, company["emp_user"].email)
    r = api.patch("/api/v1/tenants/me/", {"settings": {"attendance_geofence": "enforce"}}, format="json")
    assert r.status_code == 403


def test_enforce_refuses_check_in_without_location(api, company):
    add_office(api, company, **OFFICE)
    assert set_mode(api, company, "enforce").status_code == 200
    r = check_in(api, company)
    assert r.status_code == 400
    assert "location is required" in str(r.data)


def test_enforce_refuses_check_in_far_from_office(api, company):
    add_office(api, company, **OFFICE)
    set_mode(api, company, "enforce")
    r = check_in(api, company, FAR)
    assert r.status_code == 400
    assert "Head Office" in str(r.data) and "200 m" in str(r.data)


def test_enforce_allows_check_in_inside_radius_and_records_distance(api, company):
    add_office(api, company, **OFFICE)
    set_mode(api, company, "enforce")
    r = check_in(api, company, {**NEAR, "accuracy": 15})
    assert r.status_code == 201, r.content
    assert r.data["outside_geofence"] is False
    assert 30 < r.data["check_in_distance_m"] < 120
    assert r.data["check_in_accuracy_m"] == 15


def test_warn_allows_check_in_outside_but_flags_it(api, company):
    add_office(api, company, **OFFICE)
    set_mode(api, company, "warn")
    r = check_in(api, company, FAR)
    assert r.status_code == 201, r.content
    assert r.data["outside_geofence"] is True
    login(api, company["admin"].email)
    flagged = api.get("/api/v1/attendance/records/", {"outside_geofence": "true"}).data
    assert flagged["count"] == 1


def test_employee_is_compared_with_their_own_office(api, company):
    add_office(api, company, **OFFICE)
    branch = add_office(api, company, name="Branch", latitude=FAR["latitude"], longitude=FAR["longitude"])
    with tenant_context(company["tenant"]):
        company["emp"].location_id = branch["id"]
        company["emp"].save(update_fields=["location"])
    set_mode(api, company, "enforce")
    # standing at head office, but assigned to the branch about 940 m away
    r = check_in(api, company, NEAR)
    assert r.status_code == 400
    assert "Branch" in str(r.data)


def test_today_and_dashboard_report_the_mode(api, company):
    add_office(api, company, **OFFICE)
    set_mode(api, company, "warn")
    login(api, company["emp_user"].email)
    assert api.get("/api/v1/attendance/today/").data["geofence"] == "warn"
    assert api.get("/api/v1/dashboard/summary/").data["attendance_today"]["geofence"] == "warn"
