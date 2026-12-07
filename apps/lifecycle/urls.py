from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register("templates", views.ChecklistTemplateViewSet, basename="lifecycle-template")
router.register("checklists", views.ChecklistViewSet, basename="lifecycle-checklist")
router.register("tasks", views.ChecklistTaskViewSet, basename="lifecycle-task")
router.register("resignations", views.ResignationViewSet, basename="lifecycle-resignation")
router.register("settlements", views.SettlementViewSet, basename="lifecycle-settlement")

urlpatterns = router.urls
