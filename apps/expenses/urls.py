from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register("categories", views.ExpenseCategoryViewSet, basename="expense-category")
router.register("claims", views.ExpenseClaimViewSet, basename="expense-claim")
router.register("items", views.ExpenseItemViewSet, basename="expense-item")

urlpatterns = router.urls
