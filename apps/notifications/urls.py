from django.urls import path
from rest_framework.routers import SimpleRouter

from .views import ChannelsView, NotificationPreferenceView, NotificationViewSet, TestEmailView

router = SimpleRouter()
router.register("", NotificationViewSet, basename="notification")
# explicit paths first: the router's detail route would otherwise swallow them as a pk
urlpatterns = [
    path("preferences/", NotificationPreferenceView.as_view(), name="notification-preferences"),
    path("channels/", ChannelsView.as_view(), name="notification-channels"),
    path("test-email/", TestEmailView.as_view(), name="notification-test-email"),
    *router.urls,
]
