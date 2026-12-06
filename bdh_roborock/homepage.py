"""The homepage tile line. Reads the cache only: it never connects."""

from bdh_sdk import INFO, ON, WARN, Status

from . import connection, store, ui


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
