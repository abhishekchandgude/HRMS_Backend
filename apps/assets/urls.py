from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register("categories", views.AssetCategoryViewSet, basename="asset-category")
router.register("items", views.AssetViewSet, basename="asset")
router.register("assignments", views.AssignmentViewSet, basename="asset-assignment")
router.register("requests", views.AssetRequestViewSet, basename="asset-request")

urlpatterns = router.urls
