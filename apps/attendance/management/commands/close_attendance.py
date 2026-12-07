"""Close attendance days (mark absent / weekend / holiday / on leave) for all tenants.

Schedule this once a day with Windows Task Scheduler or cron when no Celery worker runs:
    python manage.py close_attendance
"""

from django.core.management.base import BaseCommand

from apps.attendance.tasks import close_pending_days
from apps.tenants.models import Tenant


class Command(BaseCommand):
    help = "Create attendance records for ended days for every active tenant."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", help="Only this tenant slug")
        parser.add_argument("--lookback", type=int, default=7)

    def handle(self, *args, **opts):
        qs = Tenant.objects.filter(status__in=("active", "trial"))
        if opts["tenant"]:
            qs = qs.filter(slug=opts["tenant"])
        for t in qs:
            res = close_pending_days(t, lookback=opts["lookback"])
            self.stdout.write(f"{t.slug}: {res}")
