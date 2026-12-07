from django.urls import include, path
from rest_framework.routers import SimpleRouter

from . import views

router = SimpleRouter()
router.register("", views.EmployeeViewSet, basename="employee")

sub = SimpleRouter()
sub.register("addresses", views.AddressViewSet, basename="employee-address")
sub.register("emergency-contacts", views.EmergencyContactViewSet, basename="employee-emergency")
sub.register("bank", views.BankDetailViewSet, basename="employee-bank")
sub.register("documents", views.DocumentViewSet, basename="employee-document")

urlpatterns = [
    path("<uuid:employee_pk>/", include(sub.urls)),
    path("", include(router.urls)),
]
