from rest_framework.routers import SimpleRouter

from . import views

# "policies" must be registered before the root ("") prefix so its URLs win.
router = SimpleRouter()
router.register("policies", views.PolicyViewSet, basename="policy")
router.register("", views.AnnouncementViewSet, basename="announcement")

urlpatterns = router.urls
