from django.db.models.signals import post_save
from django.dispatch import receiver

from apps.core.tenancy import get_current_tenant
from apps.employees.models import Employee


@receiver(post_save, sender=Employee, dispatch_uid="lifecycle_auto_onboarding")
def start_default_onboarding(sender, instance, created, raw=False, **kwargs):
    """Start the default onboarding checklist for a new employee (only inside a tenant context)."""
    if not created or raw:
        return
    tenant = get_current_tenant()
    if tenant is None or tenant.pk != instance.tenant_id:
        return
    from .services import auto_start_onboarding

    auto_start_onboarding(instance)
