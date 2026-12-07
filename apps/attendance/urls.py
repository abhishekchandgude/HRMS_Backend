from django.urls import include, path
from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register("records", views.AttendanceRecordViewSet, basename="attendance-record")
router.register("regularizations", views.RegularizationViewSet, basename="regularization")
router.register("roster", views.RosterViewSet, basename="roster")

urlpatterns = [
    path("check-in/", views.CheckInView.as_view(), name="check-in"),
    path("check-out/", views.CheckOutView.as_view(), name="check-out"),
    path("today/", views.TodayView.as_view(), name="attendance-today"),
    path("", include(router.urls)),
]
