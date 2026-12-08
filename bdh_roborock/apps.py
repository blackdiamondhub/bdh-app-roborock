from django.apps import AppConfig


class HubAppConfig(AppConfig):
    name = "bdh_roborock"
    verbose_name = "Roborock"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        # Before anything can log: tokens, keys, emails and codes never reach a log line.
        from . import redact

        redact.install()
        _autostart()


AUTOSTART_AFTER = 5.0


def _serving():
    """True only in the process that serves the app (not manage.py, tests or lint)."""
    import sys

    spec = getattr(sys.modules.get("__main__"), "__spec__", None)
    return getattr(spec, "name", None) in ("bdh_sdk.runtime", "bdh_sdk.runtime.__main__")


def _autostart():
    """A scheduled wake starts this process with no page open: connect so the watcher runs.

    Only when it is set up and allowed on the LAN; never in tests or management commands.
    """
    if not _serving():
        return
    import threading

    def start():
        import logging

        try:
            from . import connection, store

            if connection.lan_granted() and store.home_data() and store.user_data():
                connection.manager().ensure_started()
        except Exception as err:  # noqa: BLE001 - the next page view starts it instead
            logging.getLogger(__name__).warning("Roborock autostart failed: %s", type(err).__name__)

    timer = threading.Timer(AUTOSTART_AFTER, start)
    timer.daemon = True
    timer.start()
