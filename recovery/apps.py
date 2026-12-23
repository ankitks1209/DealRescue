from django.apps import AppConfig
from django.db.backends.signals import connection_created


class RecoveryConfig(AppConfig):
    name = "recovery"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        from .db_guard import guard_on_connection

        connection_created.connect(
            guard_on_connection, dispatch_uid="dealrescue_db_target_guard"
        )
