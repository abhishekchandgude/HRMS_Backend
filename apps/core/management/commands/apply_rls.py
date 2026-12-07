"""Enable PostgreSQL row-level security on every tenant-scoped table.

Idempotent: run after every `migrate`. The policy allows a row when
`app.tenant_id` matches the row's tenant, or when no tenant is set
(migrations, platform admin, scheduled jobs iterating tenants). The ORM
`TenantManager` already returns nothing without a tenant, so RLS is the
second line of defence for the case where a tenant IS active but a query
forgot to filter.
"""

from django.apps import apps
from django.core.management.base import BaseCommand
from django.db import connection

from apps.core.models import TenantModel

POLICY = "tenant_isolation"


def tenant_tables():
    for model in apps.get_models():
        if issubclass(model, TenantModel) and not model._meta.abstract and not model._meta.proxy:
            yield model._meta.db_table


class Command(BaseCommand):
    help = "Enable row-level security policies on tenant tables (PostgreSQL only)."

    def add_arguments(self, parser):
        parser.add_argument("--disable", action="store_true", help="Drop policies and disable RLS")

    def handle(self, *args, **options):
        if connection.vendor != "postgresql":
            self.stdout.write(self.style.WARNING("Not PostgreSQL; skipping RLS."))
            return
        tables = sorted(set(tenant_tables()))
        with connection.cursor() as cur:
            for table in tables:
                if options["disable"]:
                    cur.execute(f'DROP POLICY IF EXISTS {POLICY} ON "{table}"')
                    cur.execute(f'ALTER TABLE "{table}" NO FORCE ROW LEVEL SECURITY')
                    cur.execute(f'ALTER TABLE "{table}" DISABLE ROW LEVEL SECURITY')
                    continue
                cur.execute(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
                cur.execute(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY')  # applies to the owner too
                cur.execute(f'DROP POLICY IF EXISTS {POLICY} ON "{table}"')
                cur.execute(
                    f'''
                    CREATE POLICY {POLICY} ON "{table}"
                    USING (
                        nullif(current_setting('app.tenant_id', true), '') IS NULL
                        OR tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid
                    )
                    WITH CHECK (
                        nullif(current_setting('app.tenant_id', true), '') IS NULL
                        OR tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid
                    )
                    '''
                )
        verb = "disabled" if options["disable"] else "enabled"
        self.stdout.write(self.style.SUCCESS(f"RLS {verb} on {len(tables)} tables."))
