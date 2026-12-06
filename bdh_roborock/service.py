"""Shared policy and operations for HTTP, voice and occupancy."""

import threading

from bdh_sdk import ADMIN, ALL_MODES
from bdh_sdk.settings import app_setting, as_bool
from bdh_sdk.storage import app_state

lock = threading.RLock()
state = app_state("roborock")


class AppError(Exception):
    pass


class PermissionDenied(AppError):
    pass


def can_control(mode):
    return mode in ALL_MODES and (
        mode == ADMIN or app_setting("roborock", "guest_control", False, cast=as_bool)
    )


def snapshot():
    saved = state.get("device", {})
    return {
        "name": app_setting("roborock", "device_name", "Example switch"),
        "enabled": saved.get("enabled", False),
        "example": True,
    }


def set_enabled(enabled, mode):
    if not can_control(mode):
        raise PermissionDenied("Admin access is required to change this device.")
    if type(enabled) is not bool:
        raise AppError("Enabled must be a boolean.")
    with lock:
        saved = state.get("device", {})
        saved["enabled"] = enabled
        state.set("device", saved)
    return snapshot()
