from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from apps.core.views import crypto_public_key, health

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/health/", health, name="health"),
    path("api/v1/crypto/public-key/", crypto_public_key, name="crypto-public-key"),
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path("api/docs/", SpectacularSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
    path("api/v1/auth/", include("apps.accounts.urls")),
    path("api/v1/tenants/", include("apps.tenants.urls")),
    path("api/v1/platform/", include("apps.tenants.platform_urls")),
    path("api/v1/org/", include("apps.organization.urls")),
    path("api/v1/employees/", include("apps.employees.urls")),
    path("api/v1/attendance/", include("apps.attendance.urls")),
    path("api/v1/leave/", include("apps.leave.urls")),
    path("api/v1/notifications/", include("apps.notifications.urls")),
    path("api/v1/audit/", include("apps.audit.urls")),
    path("api/v1/reports/", include("apps.reports.urls")),
    path("api/v1/dashboard/", include("apps.dashboard.urls")),
    path("api/v1/assistant/", include("apps.assistant.urls")),
    path("api/v1/payroll/", include("apps.payroll.urls")),
    path("api/v1/lifecycle/", include("apps.lifecycle.urls")),
    path("api/v1/assets/", include("apps.assets.urls")),
    path("api/v1/expenses/", include("apps.expenses.urls")),
    path("api/v1/helpdesk/", include("apps.helpdesk.urls")),
    path("api/v1/announcements/", include("apps.announcements.urls")),
    path("api/v1/performance/", include("apps.performance.urls")),
    path("api/v1/recruitment/", include("apps.recruitment.urls")),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
