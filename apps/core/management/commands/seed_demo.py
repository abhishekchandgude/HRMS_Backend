"""Create two demo tenants with users in every role, org data, attendance, leave, payroll and recruitment.

    python manage.py seed_demo
Logins (password for all: Demo@12345):
    Acme   : admin@acme.demo, hr@acme.demo, manager@acme.demo, dev1@acme.demo ...
    Globex : admin@globex.demo, hr@globex.demo, manager@globex.demo, emp1@globex.demo ...
"""

import random
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import Membership, User
from apps.attendance.models import AttendanceRecord
from apps.attendance.services import close_day, compute_status
from apps.core.permissions import Role
from apps.core.tenancy import tenant_context
from apps.employees.models import Employee
from apps.leave.services import apply, approve
from apps.organization.models import Department, Designation, Holiday, Location, Shift
from apps.payroll import demo as payroll_demo
from apps.recruitment import demo as recruitment_demo
from apps.tenants.defaults import create_default_leave_types
from apps.tenants.models import Tenant

PASSWORD = "Demo@12345"

ACME = {
    "name": "Acme Corp",
    "slug": "acme",
    "timezone": "Asia/Kolkata",
    "country": "IN",
    "departments": ["Engineering", "Product", "Human Resources", "Sales", "Finance"],
    "designations": [
        ("Software Engineer", 2),
        ("Senior Engineer", 3),
        ("Engineering Manager", 5),
        ("Product Manager", 4),
        ("HR Executive", 2),
        ("HR Manager", 4),
        ("Sales Executive", 2),
        ("Accountant", 2),
        ("CEO", 9),
    ],
    "locations": [
        ("Bengaluru HQ", "Bengaluru", "Asia/Kolkata", True),
        ("Pune", "Pune", "Asia/Kolkata", False),
    ],
    "people": [
        # email prefix, first, last, role, dept, designation, manager prefix
        ("admin", "Arjun", "Mehta", Role.ADMIN, "Engineering", "CEO", None),
        ("hr", "Priya", "Nair", Role.HR, "Human Resources", "HR Manager", "admin"),
        ("manager", "Rohan", "Iyer", Role.MANAGER, "Engineering", "Engineering Manager", "admin"),
        ("dev1", "Asha", "Verma", Role.EMPLOYEE, "Engineering", "Software Engineer", "manager"),
        ("dev2", "Kabir", "Singh", Role.EMPLOYEE, "Engineering", "Senior Engineer", "manager"),
        ("dev3", "Meera", "Pillai", Role.EMPLOYEE, "Engineering", "Software Engineer", "manager"),
        ("pm", "Dev", "Sharma", Role.EMPLOYEE, "Product", "Product Manager", "admin"),
        ("sales1", "Nikhil", "Rao", Role.EMPLOYEE, "Sales", "Sales Executive", "admin"),
        ("acct", "Sneha", "Das", Role.EMPLOYEE, "Finance", "Accountant", "admin"),
    ],
}
GLOBEX = {
    "name": "Globex Inc",
    "slug": "globex",
    "timezone": "America/New_York",
    "country": "US",
    "departments": ["Operations", "Engineering", "People"],
    "designations": [
        ("Operations Analyst", 2),
        ("Ops Lead", 4),
        ("Engineer", 2),
        ("People Partner", 3),
        ("COO", 8),
    ],
    "locations": [("New York", "New York", "America/New_York", True)],
    "people": [
        ("admin", "Hank", "Scorpio", Role.ADMIN, "Operations", "COO", None),
        ("hr", "Jane", "Doe", Role.HR, "People", "People Partner", "admin"),
        ("manager", "Frank", "Grimes", Role.MANAGER, "Operations", "Ops Lead", "admin"),
        ("emp1", "Lenny", "Leonard", Role.EMPLOYEE, "Operations", "Operations Analyst", "manager"),
        ("emp2", "Carl", "Carlson", Role.EMPLOYEE, "Engineering", "Engineer", "manager"),
    ],
}


class Command(BaseCommand):
    help = "Seed two demo tenants with realistic data."

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true", help="Delete existing demo tenants first")

    def handle(self, *args, **opts):
        random.seed(7)
        if opts["reset"]:
            Tenant.objects.filter(slug__in=("acme", "globex")).delete()
            User.objects.filter(email__endswith=".demo").delete()
        for spec in (ACME, GLOBEX):
            if Tenant.objects.filter(slug=spec["slug"]).exists():
                self.stdout.write(f"{spec['slug']} exists, skipping (use --reset)")
                continue
            self.seed(spec)
        self.stdout.write(self.style.SUCCESS(f"Done. Password for every demo user: {PASSWORD}"))

    @transaction.atomic
    def seed(self, spec):
        tenant = Tenant.objects.create(
            name=spec["name"],
            slug=spec["slug"],
            timezone=spec["timezone"],
            country=spec["country"],
            status="active",
            plan="pro",
            max_employees=200,
        )
        domain = f"{spec['slug']}.demo"
        with tenant_context(tenant):
            depts = {n: Department.objects.create(name=n) for n in spec["departments"]}
            desigs = {t: Designation.objects.create(title=t, level=lvl) for t, lvl in spec["designations"]}
            locs = [
                Location.objects.create(name=n, city=c, timezone=tz, is_head_office=ho)
                for n, c, tz, ho in spec["locations"]
            ]
            shift = Shift.objects.create(
                name="General (9-6)", start_time=time(9, 0), end_time=time(18, 0), is_default=True
            )
            Shift.objects.create(name="Early (7-4)", start_time=time(7, 0), end_time=time(16, 0))
            year = date.today().year
            for name, d in [
                ("New Year", date(year, 1, 1)),
                ("Republic/Founders Day", date(year, 1, 26)),
                ("Labour Day", date(year, 5, 1)),
                ("Independence Day", date(year, 8, 15)),
                ("Festival Holiday", date(year, 10, 20)),
                ("Christmas", date(year, 12, 25)),
            ]:
                Holiday.objects.create(name=name, date=d)
            leave_types = create_default_leave_types()
            cl, sl = leave_types["CL"], leave_types["SL"]

            employees = {}
            for i, (prefix, first, last, role, dept, desig, mgr) in enumerate(spec["people"]):
                email = f"{prefix}@{domain}"
                user = User.objects.create_user(
                    email=email, password=PASSWORD, first_name=first, last_name=last
                )
                Membership.objects.create(user=user, tenant=tenant, role=role, is_default=True)
                emp = Employee.objects.create(
                    user=user,
                    first_name=first,
                    last_name=last,
                    work_email=email,
                    employee_code=tenant.next_employee_code(),
                    department=depts[dept],
                    designation=desigs[desig],
                    location=locs[i % len(locs)],
                    shift=shift,
                    manager=employees.get(mgr),
                    date_joined=date.today() - timedelta(days=400 - i * 37),
                    status="active" if i != len(spec["people"]) - 1 else "probation",
                    phone=f"+91 9{random.randint(100000000, 999999999)}"
                    if spec["country"] == "IN"
                    else f"+1 {random.randint(2000000000, 9999999999)}",
                    gender=random.choice(["male", "female"]),
                    employment_type="full_time",
                )
                employees[prefix] = emp
            depts["Engineering"].head = employees.get("manager")
            depts["Engineering"].save()

            # attendance history: last 30 days
            tz = ZoneInfo(tenant.timezone)
            today = timezone.now().astimezone(tz).date()
            for n in range(30, 0, -1):
                day = today - timedelta(days=n)
                if day.weekday() >= 5 or Holiday.objects.filter(date=day).exists():
                    continue
                for emp in employees.values():
                    if random.random() < 0.06:
                        continue  # absent -> close_day fills
                    ci = datetime.combine(day, time(9, random.randint(0, 40)), tzinfo=tz)
                    co = ci + timedelta(hours=random.choice([8, 9, 9, 9, 10]), minutes=random.randint(0, 59))
                    rec = AttendanceRecord(
                        employee=emp, date=day, check_in=ci, check_out=co, shift=shift, source="web"
                    )
                    compute_status(rec, shift, tenant)
                    rec.save()
            # leave: a couple approved in the past, one pending ahead
            mgr_user = employees["manager"].user
            for emp in [employees[k] for k in list(employees)[3:5]]:
                past = today - timedelta(days=random.randint(5, 20))
                while past.weekday() >= 5:
                    past -= timedelta(days=1)
                try:
                    req = apply(
                        emp,
                        tenant,
                        leave_type=sl,
                        start_date=past,
                        end_date=past,
                        reason="Fever",
                        actor=emp.user,
                    )
                    approve(req, tenant, actor=mgr_user, note="Get well soon")
                except Exception:
                    pass
            future = today + timedelta(days=10)
            while future.weekday() >= 5:
                future += timedelta(days=1)
            try:
                apply(
                    employees[list(employees)[3]],
                    tenant,
                    leave_type=cl,
                    start_date=future,
                    end_date=future + timedelta(days=1),
                    reason="Family function",
                    actor=None,
                )
            except Exception:
                pass
            for n in range(30, 0, -1):
                close_day(tenant, today - timedelta(days=n))
            payroll_demo.seed(tenant, employees)
            recruitment_demo.seed(tenant, employees)
        self.stdout.write(f"seeded {tenant.slug}: {len(spec['people'])} users")
