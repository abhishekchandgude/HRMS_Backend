from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register("goals", views.GoalViewSet, basename="goal")
router.register("cycles", views.ReviewCycleViewSet, basename="review-cycle")
router.register("reviews", views.ReviewViewSet, basename="review")
router.register("feedback", views.FeedbackViewSet, basename="feedback")

urlpatterns = router.urls
