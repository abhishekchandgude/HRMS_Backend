import logging

from celery import shared_task
from django.db import transaction

from apps.core.tenancy import tenant_context
from apps.tenants.models import Tenant

from . import services

log = logging.getLogger(__name__)


def accrue_for_tenant(tenant):
    """Monthly accrual plus lapsing expired comp-off credits (both idempotent, safe to run daily)."""
    with transaction.atomic(), tenant_context(tenant):
        result = services.run_monthly_accrual(tenant)
        result["comp_off_expired"] = services.expire_comp_offs(tenant)
        return result


@shared_task(ignore_result=True)
def run_monthly_accrual_for_all_tenants():
    for tenant in Tenant.objects.filter(status__in=("active", "trial")):
        try:
            log.info("leave accrual: %s", accrue_for_tenant(tenant))
        except Exception:
            log.exception("leave accrual failed for %s", tenant.slug)
