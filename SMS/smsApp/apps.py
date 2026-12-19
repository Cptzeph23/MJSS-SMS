
from django.apps import AppConfig


class SmsappConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "smsApp"
    verbose_name = "Accounts & RBAC Core"

    def ready(self):
        from . import signals  # noqa: F401
