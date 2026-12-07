from django.urls import path

from .views import CurrentTenantView, TenantLookupView, TenantSignupView

urlpatterns = [
    path("signup/", TenantSignupView.as_view(), name="tenant-signup"),
    path("lookup/", TenantLookupView.as_view(), name="tenant-lookup"),
    path("me/", CurrentTenantView.as_view(), name="tenant-me"),
]
