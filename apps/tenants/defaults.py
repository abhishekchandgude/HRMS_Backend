"""Starter data every new company gets, so it is usable on first sign-in.

The company admin can edit or delete all of it. Holidays are deliberately not
seeded: dates differ by country and year.
"""

from datetime import time
from decimal import Decimal

from apps.core.tenancy import tenant_context

# (leave type fields, policy fields)
DEFAULT_LEAVE_TYPES = [
    (
        {"name": "Casual Leave", "code": "CL", "color": "#2563eb"},
        {"accrual": "yearly", "days_per_year": Decimal("12"), "carry_forward_max": Decimal("0")},
    ),
    (
        {"name": "Sick Leave", "code": "SL", "color": "#dc2626", "min_notice_days": 0},
        {"accrual": "yearly", "days_per_year": Decimal("8")},
    ),
    (
        {
            "name": "Earned Leave",
            "code": "EL",
            "color": "#16a34a",
            "min_notice_days": 3,
            "allow_past_dates": False,
        },
        {"accrual": "monthly", "days_per_year": Decimal("18"), "carry_forward_max": Decimal("30")},
    ),
    (
        {
            "name": "Leave Without Pay",
            "code": "LWP",
            "color": "#6b7280",
            "is_paid": False,
            "allow_negative_balance": True,
        },
        {"accrual": "none", "days_per_year": Decimal("0")},
    ),
]

DEFAULT_SHIFT = {
    "name": "General (9-6)",
    "start_time": time(9, 0),
    "end_time": time(18, 0),
    "is_default": True,
}

DEFAULT_DEPARTMENTS = ["Administration", "Human Resources", "Finance", "Operations", "Sales"]

DEFAULT_DESIGNATIONS = [
    ("Intern", 1),
    ("Associate", 2),
    ("Senior Associate", 3),
    ("Team Lead", 4),
    ("Manager", 5),
    ("Director", 6),
]


def create_default_leave_types():
    """Create the standard leave types and their policies in the current tenant.

    Returns {code: LeaveType}."""
    from apps.leave.models import LeavePolicy, LeaveType

    created = {}
    for type_fields, policy_fields in DEFAULT_LEAVE_TYPES:
        lt = LeaveType.objects.create(**type_fields)
        LeavePolicy.objects.create(leave_type=lt, **policy_fields)
        created[lt.code] = lt
    return created


def seed_tenant_defaults(tenant):
    """Fill each empty category with starter data. Categories that already have rows are left alone,
    so this is safe to run again. Returns the names of the categories that were seeded."""
    from apps.leave.models import LeaveType
    from apps.organization.models import Department, Designation, Shift

    seeded = []
    with tenant_context(tenant):
        if not LeaveType.objects.exists():
            create_default_leave_types()
            seeded.append("leave types")
        if not Shift.objects.exists():
            Shift.objects.create(**DEFAULT_SHIFT)
            seeded.append("shifts")
        if not Department.objects.exists():
            Department.objects.bulk_create([Department(tenant=tenant, name=n) for n in DEFAULT_DEPARTMENTS])
            seeded.append("departments")
        if not Designation.objects.exists():
            Designation.objects.bulk_create(
                [Designation(tenant=tenant, title=t, level=lvl) for t, lvl in DEFAULT_DESIGNATIONS]
            )
            seeded.append("designations")
    return seeded
