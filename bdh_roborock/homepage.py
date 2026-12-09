"""The homepage tile line and the hub's quick actions.

The tile line reads the cache only: it never connects. Quick actions are
listed from the same eligibility rule the tap is re-checked against on fresh
status under the write lock (:func:`connection.eligible`).
"""

import time

from bdh_sdk import ALL_MODES, INFO, ON, WARN, Shortcut, Status
from bdh_sdk.tools import ToolError

from . import connection, dock, store, ui

SHORTCUT_BUDGET = 4.0      # the hub stops waiting for a quick action after 5.5 s
LIVE_FOR = connection.UNREACHABLE_AFTER   # a live sample younger than this lists actions
CACHED_FOR = 15 * 60       # ...a cached one (before the app has connected) this old

SHORTCUTS = {
    "whole": Shortcut("whole", "Clean whole home", "fa-solid fa-house", order=60, modes=ALL_MODES),
    "pause": Shortcut("pause", "Pause cleaning", "fa-solid fa-pause", order=61, modes=ALL_MODES),
    "resume": Shortcut("resume", "Resume cleaning", "fa-solid fa-play", order=61, modes=ALL_MODES),
    "home": Shortcut("home", "Send home", "fa-solid fa-house", order=62, modes=ALL_MODES),
}
SENT = "Sent"   # acknowledged by the robot; nothing watches for it taking effect
NOT_CONFIRMED = "Not confirmed - check the robot"


READY_FOR = 12 * 3600      # the tile says "Ready" / "Off the dock" from a status up to this old (#25)


def _nb(text):
    """No lone word on a wrapped tile line: "AM"/"PM" stay with the time, the last word with the one before."""
    text = text.replace(" AM", "\u00a0AM").replace(" PM", "\u00a0PM")
    head, sep, tail = text.rpartition(" ")
    return f"{head}\u00a0{tail}" if sep and " " in head else text


def _docked(status):
    return (ui.on_dock(status) or status.get("state") in ui.DOCK_BUSY
            or (status.get("dry_status") == 1 and not status.get("in_cleaning")))


def status(mode=None):
    """The tile, in priority order (#25): set-up, help, reach, running, blocked, last clean, ready."""
    if not connection.lan_granted():
        return Status("Not set up", level=WARN)
    robot = store.home_data()
    if not robot or not store.account():
        return Status("Not set up", level=WARN)
    conn = connection.manager()
    now = time.time()
    robot_hash = store.duid_hash(robot["device"]["duid"])
    if conn.status_at is not None and isinstance(conn.status, dict):
        current, at = conn.status, conn.status_at
    else:
        cache = store.read_cache(robot_hash)
        current, at = cache.get("status"), cache.get("status_at")
        current = current if isinstance(current, dict) else None
        at = at if isinstance(at, (int, float)) and not isinstance(at, bool) else None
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
    # The cache keeps both dock fields, so this works while the app sleeps, from a status of any age:
    # a problem only clears when a person fixes it.
    blocking = dock.blocking(current)
    if blocking:
        return Status(_nb("Not ready · " + dock.tile_text(blocking)), level=WARN)
    from . import history

    failure = history.peek(robot_hash).get("failure")
    if failure is not None and not failure.get("acked"):
        return Status("Last clean didn't finish", level=WARN)
    docked = _docked(current)
    if at is None or now - at > READY_FOR:
        # Too old to vouch for: the last-known state with its time, never "Ready" and no battery.
        when = ui.fmt_when(at, now) if at is not None else ""
        word = "Docked" if docked else "Last seen off the dock"
        return Status(_nb(f"{word} · checked {when}") if when else word, level=INFO)
    if not docked:
        return Status("Off the dock" + pct, level=INFO)
    attention = dock.conditions(current)
    if attention:
        return Status(_nb("Ready · " + dock.tile_text(attention)), level=WARN)
    watcher = getattr(conn, "watcher", None)
    starts = history.cloud_starts(watcher.sched if watcher is not None else history.load_sched(robot_hash))
    at_next = history.cloud_run(starts, now, now + history.CHECK_DAYS * 86400)
    if at_next is None:
        return Status("Ready", level=INFO)
    return Status(_nb("Ready · Next clean " + ui.fmt_next(at_next, now)), level=INFO)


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
    # A tap can wake the app from idle stop: wait for the local session, keeping the send reserve.
    if not conn.wait_local(deadline - connection.SEND_RESERVE - 0.2):
        raise ToolError("Still connecting, try again")
    result = conn.command(shortcut_id, gen=conn.gen, deadline=deadline, shortcut=True)
    if result["result"] == connection.NOT_SENT:
        if result.get("reason") == "stale":
            return result["stale"]
        raise ToolError(_FAILED.get(result.get("reason"), "Can't reach the robot"))
    if result["result"] == connection.MAYBE:
        return NOT_CONFIRMED
    return SENT


_FAILED = {"robot_error": "The robot needs help", "busy_robot": "The robot is busy", "busy": "Still busy, try again",
           "robot_refused": "The robot didn't accept that", "unsupported": "The robot didn't accept that",
           "relinked": "Try again", "signedout": "Try again", "restart": "Can't reach the robot"}

