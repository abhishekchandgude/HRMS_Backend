from .tenancy import get_current_tenant


class TenantCreateMixin:
    """Stamp tenant + creator on create. Works with any ModelViewSet."""

    def perform_create(self, serializer):
        serializer.save(tenant=get_current_tenant(), created_by=self.request.user)
