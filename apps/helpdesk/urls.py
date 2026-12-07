from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register("categories", views.TicketCategoryViewSet, basename="ticket-category")
router.register("tickets", views.TicketViewSet, basename="ticket")
router.register("letter-templates", views.LetterTemplateViewSet, basename="letter-template")
router.register("letter-requests", views.LetterRequestViewSet, basename="letter-request")
router.register("letters", views.LetterViewSet, basename="letter")

urlpatterns = router.urls
