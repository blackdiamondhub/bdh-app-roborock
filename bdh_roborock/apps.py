from django.apps import AppConfig


class HubAppConfig(AppConfig):
    name = "bdh_roborock"
    verbose_name = "Roborock"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        # Before anything can log: tokens, keys, emails and codes never reach a log line.
        from . import redact

        redact.install()
