import logging

from celery import shared_task
from django.db import transaction

from apps.core.tenancy import tenant_context
from apps.tenants.models import Tenant

from . import services

log = logging.getLogger(__name__)


def close_pending_days(tenant, lookback: int = 7):
    results = []
    with transaction.atomic(), tenant_context(tenant):
        for day in services.days_to_close(tenant, lookback=lookback):
            results.append(services.close_day(tenant, day))
    return results


@shared_task(ignore_result=True)
def close_attendance_for_all_tenants():
    for tenant in Tenant.objects.filter(status__in=("active", "trial")):
        try:
            res = close_pending_days(tenant)
            log.info("attendance closed for %s: %s", tenant.slug, res)
        except Exception:
            log.exception("attendance close failed for %s", tenant.slug)
