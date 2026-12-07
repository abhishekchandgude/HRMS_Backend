"""Give existing companies the starter data new companies get on creation.

    python manage.py seed_tenant_defaults --tenant acme
    python manage.py seed_tenant_defaults --all

Only empty categories are filled; anything a company already set up is left alone.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.tenants.defaults import seed_tenant_defaults
from apps.tenants.models import Tenant


class Command(BaseCommand):
    help = "Seed default leave types, shift, departments and designations for existing companies."

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument("--tenant", help="Slug of one company")
        group.add_argument("--all", action="store_true", help="Every company")

    def handle(self, *args, tenant=None, all=False, **options):
        if all:
            tenants = Tenant.objects.order_by("name")
        else:
            tenants = Tenant.objects.filter(slug=tenant)
            if not tenants.exists():
                raise CommandError(f"No company with slug {tenant!r}")
        for t in tenants:
            with transaction.atomic():
                seeded = seed_tenant_defaults(t)
            msg = f"seeded {', '.join(seeded)}" if seeded else "already set up, nothing to add"
            self.stdout.write(f"{t.slug}: {msg}")
