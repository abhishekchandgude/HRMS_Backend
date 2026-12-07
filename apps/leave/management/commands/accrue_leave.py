"""Run monthly leave accrual and lapse expired comp-off credits for all tenants (idempotent).

Schedule monthly (or daily, it is safe) with Task Scheduler / cron:
    python manage.py accrue_leave
"""

from django.core.management.base import BaseCommand

from apps.leave.tasks import accrue_for_tenant
from apps.tenants.models import Tenant


class Command(BaseCommand):
    help = "Credit monthly leave accruals and expire old comp-off credits for every active tenant."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", help="Only this tenant slug")

    def handle(self, *args, **opts):
        qs = Tenant.objects.filter(status__in=("active", "trial"))
        if opts["tenant"]:
            qs = qs.filter(slug=opts["tenant"])
        for t in qs:
            self.stdout.write(str(accrue_for_tenant(t)))
