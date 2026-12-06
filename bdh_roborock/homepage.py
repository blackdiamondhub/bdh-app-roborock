from bdh_sdk import INFO, ON, Status

from .service import snapshot


def status(mode=None):
    current = snapshot()
    return Status(
        f"{current['name']}: {'on' if current['enabled'] else 'off'} (example)",
        level=ON if current["enabled"] else INFO,
        refresh=60,
    )
