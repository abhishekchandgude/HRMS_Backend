from django.urls import include, path
from rest_framework.routers import DefaultRouter

from . import platform

router = DefaultRouter()
router.register("companies", platform.PlatformCompanyViewSet, basename="platform-company")
router.register("users", platform.PlatformUserViewSet, basename="platform-user")

urlpatterns = [
    path("stats/", platform.PlatformStatsView.as_view(), name="platform-stats"),
    path("members/<uuid:pk>/", platform.PlatformMemberView.as_view(), name="platform-member"),
    path("", include(router.urls)),
]
