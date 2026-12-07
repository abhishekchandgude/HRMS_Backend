from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register("locations", views.LocationViewSet, basename="location")
router.register("departments", views.DepartmentViewSet, basename="department")
router.register("designations", views.DesignationViewSet, basename="designation")
router.register("shifts", views.ShiftViewSet, basename="shift")
router.register("holidays", views.HolidayViewSet, basename="holiday")

urlpatterns = router.urls
