from django.urls import path
from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register("components", views.SalaryComponentViewSet, basename="salary-component")
router.register("structures", views.SalaryStructureViewSet, basename="salary-structure")
router.register("runs", views.PayRunViewSet, basename="pay-run")
router.register("payslips", views.PayslipViewSet, basename="payslip")

urlpatterns = [
    path("settings/", views.PayrollSettingsView.as_view(), name="payroll-settings"),
    *router.urls,
]
