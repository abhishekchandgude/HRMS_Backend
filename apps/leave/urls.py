from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register("types", views.LeaveTypeViewSet, basename="leave-type")
router.register("balances", views.LeaveBalanceViewSet, basename="leave-balance")
router.register("requests", views.LeaveRequestViewSet, basename="leave-request")
router.register("comp-off", views.CompOffClaimViewSet, basename="comp-off-claim")
router.register("encashments", views.LeaveEncashmentViewSet, basename="leave-encashment")

urlpatterns = router.urls
