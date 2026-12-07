from django.apps import AppConfig


class LifecycleConfig(AppConfig):
    name = "apps.lifecycle"
    label = "lifecycle"
    verbose_name = "Onboarding and exit"

    def ready(self):
        from . import signals  # noqa: F401
