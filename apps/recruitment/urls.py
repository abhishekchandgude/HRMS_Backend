from django.urls import path
from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register("jobs", views.JobOpeningViewSet, basename="recruitment-job")
router.register("candidates", views.CandidateViewSet, basename="recruitment-candidate")
router.register("applications", views.ApplicationViewSet, basename="recruitment-application")
router.register("interviews", views.InterviewViewSet, basename="recruitment-interview")
router.register("offers", views.OfferViewSet, basename="recruitment-offer")

urlpatterns = [
    path("dashboard/", views.DashboardView.as_view(), name="recruitment-dashboard"),
    path("interviewers/", views.InterviewersView.as_view(), name="recruitment-interviewers"),
    path("public/<slug:slug>/jobs/", views.PublicJobListView.as_view(), name="careers-jobs"),
    path("public/<slug:slug>/jobs/<uuid:pk>/", views.PublicJobDetailView.as_view(), name="careers-job"),
    path("public/<slug:slug>/jobs/<uuid:pk>/apply/", views.PublicApplyView.as_view(), name="careers-apply"),
    *router.urls,
]
