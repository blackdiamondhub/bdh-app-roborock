"""The homepage tile line and the hub's quick actions.

The tile line reads the cache only: it never connects. Quick actions are
listed from the same eligibility rule the tap is re-checked against on fresh
status under the write lock (:func:`connection.eligible`).
"""

import time

from bdh_sdk import ALL_MODES, INFO, ON, WARN, Shortcut, Status
from bdh_sdk.tools import ToolError

from . import connection, store, ui

SHORTCUT_BUDGET = 4.0      # the hub stops waiting for a quick action after 5.5 s
LIVE_FOR = connection.UNREACHABLE_AFTER   # a live sample younger than this lists actions
CACHED_FOR = 15 * 60       # ...a cached one (before the app has connected) this old

SHORTCUTS = {
    "whole": Shortcut("whole", "Clean whole home", "fa-solid fa-house", order=60, modes=ALL_MODES),
    "pause": Shortcut("pause", "Pause cleaning", "fa-solid fa-pause", order=61, modes=ALL_MODES),
    "resume": Shortcut("resume", "Resume cleaning", "fa-solid fa-play", order=61, modes=ALL_MODES),
    "home": Shortcut("home", "Send home", "fa-solid fa-house", order=62, modes=ALL_MODES),
}
DONE = {"whole": "Started", "pause": "Paused", "resume": "Cleaning again", "home": "Going home"}
SENT = "Sent"
NOT_CONFIRMED = "Not confirmed - check the robot"


def status(mode=None):
    if not connection.lan_granted():
        return Status("Not ready", level=WARN)
    robot = store.home_data()
    if not robot or not store.account():
        return Status("Not set up", level=WARN)
    conn = connection.manager()
    live = conn.status if conn.status_at is not None else None
    cached = store.read_cache(store.duid_hash(robot["device"]["duid"])).get("status")
    current = live or (cached if isinstance(cached, dict) else None)
    if not current:
        return Status("Roborock", level=INFO)
    battery = current.get("battery")
    pct = f" · {battery}%" if isinstance(battery, int) else ""
    state = current.get("state")
    if current.get("error_code") or state in ui.ERROR:
        return Status("Needs help", level=WARN)
    if state in ui.OFFLINE:
        return Status("Can't reach the robot", level=WARN)
    if state in ui.CLEANING:
        return Status("Cleaning" + pct, level=ON, refresh=30)
    if state == 10:
        return Status("Paused" + pct, level=ON, refresh=30)
    if state in ui.RETURNING:
        return Status("Going back to the dock", level=ON, refresh=30)
    if state in ui.CHARGING | ui.CHARGED:
        return Status("Docked" + pct, level=INFO)
    return Status("Ready" + pct, level=INFO)


def _current_status(conn, robot, now=None):
    """The newest status judged by its own sample time, or ``None`` when too old.

    Live samples carry ``conn.status_at``; cached ones the cache's ``status_at``
    (when that sample was read, not when the cache was last written).
    """
    now = time.time() if now is None else now
    if conn.status is not None and conn.status_at is not None:
        return conn.status if now - conn.status_at < LIVE_FOR else None
    cache = store.read_cache(store.duid_hash(robot["device"]["duid"]))
    cached, at = cache.get("status"), cache.get("status_at")
    if isinstance(cached, dict) and isinstance(at, int) and now - at < CACHED_FOR:
        return cached
    return None


def shortcuts(mode=None):
    if not connection.lan_granted():
        return []
    robot = store.home_data()
    if not robot or not store.user_data():
        return []
    conn = connection.manager()
    current = _current_status(conn, robot)
    if conn.status is None:
        # Never block the hub's listing; the next one sees live status.
        conn.ensure_started()
    if current is None or current.get("state") in ui.OFFLINE:
        return []
    return [SHORTCUTS[a] for a in ("whole", "pause", "resume", "home") if connection.eligible(a, current)]


def run_shortcut(shortcut_id):
    if shortcut_id not in SHORTCUTS:
        raise ToolError("Unknown action")
    deadline = time.monotonic() + SHORTCUT_BUDGET
    if not connection.lan_granted() or not store.home_data() or not store.user_data():
        raise ToolError("The robot vacuum isn't set up")
    conn = connection.manager()
    if not conn.ensure_started():
        raise ToolError("Try again")
    result = conn.command(shortcut_id, gen=conn.gen, deadline=deadline, shortcut=True)
    if result["result"] == connection.NOT_SENT:
        if result.get("reason") == "stale":
            return result["stale"]
        raise ToolError(_FAILED.get(result.get("reason"), "Can't reach the robot"))
    if result["result"] == connection.MAYBE:
        return NOT_CONFIRMED
    return DONE[shortcut_id] if _seen(conn, shortcut_id, result, deadline) else SENT


_FAILED = {"robot_error": "The robot needs help", "busy_robot": "The robot is busy", "busy": "Still busy, try again",
           "robot_refused": "The robot didn't accept that", "unsupported": "The robot didn't accept that",
           "relinked": "Try again", "signedout": "Try again", "restart": "Can't reach the robot"}


def _seen(conn, action, result, deadline):
    """A quick look (within the hub's wait) for the command taking effect."""
    since = conn._clock()

    def done():
        if conn.status_asked is None or conn.status_asked <= since:
            return False
        state = (conn.status or {}).get("state")
        if action == "whole":
            return result.get("job") is not None and conn.job_phase(result["job"]) == "started"
        if action == "pause":
            return state == connection.PAUSED
        if action == "resume":
            return state in connection.CLEANING_STATES
        return state in connection.RETURNING_STATES or state in connection.AT_HOME

    while time.monotonic() < deadline - 0.6:
        try:
            conn.call(conn.refresh_status(), max(0.1, min(1.5, deadline - 0.6 - time.monotonic())))
        except Exception:  # noqa: BLE001 - only watching
            return False
        if done():
            return True
        time.sleep(0.3)
    return False
