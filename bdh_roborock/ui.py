"""Turn what the connection knows into what the page shows.

Everything here is plain data for ``app.js``: the state name, the status
strip, the room list, whether rooms may be chosen and the job view. Keeping
it server-side keeps the rules in one tested place.
"""

import datetime
import time

from . import connection, masks, store

COLORS = {1: "#f0b27a", 2: "#85c1e9", 3: "#d98880", 4: "#3498db", 5: "#cd6155", 6: "#f39c12",
          7: "#58d68d", 8: "#f5b041", 9: "#fcd451", 10: "#48c9b0", 11: "#5499c7", 12: "#c39bd3"}

CLEANING = {5, 11, 17, 18, 26, 34, 6301, 6302, 6303, 6304, 6305, 6306, 6307, 6308, 6309}
RETURNING = {6, 15, 6310}
DOCK_BUSY = {22: ("Emptying the bin", "The dock is emptying the robot · about a minute", "bin"),
             23: ("Washing the mop", "A few minutes", "drop"),
             25: ("Washing the mop", "A few minutes", "drop"),
             33: ("Washing the mop", "A few minutes", "drop")}
CHARGED = {100}
CHARGING = {8}
ERROR = {12, 9}
OFFLINE = {101}

ERRORS = {
    1: "Laser sensor blocked", 2: "Bumper stuck", 3: "Wheels lifted", 4: "Cliff sensor dirty",
    5: "Main brush jammed", 6: "Side brush jammed", 7: "Wheel jammed", 8: "Stuck",
    9: "Dust bin missing", 10: "Filter blocked", 12: "Low battery", 13: "Charging problem",
    14: "Battery problem", 18: "Fan problem", 20: "Robot tilted", 22: "Dust bin full",
    24: "No-go zone", 26: "Wall sensor dirty", 27: "Clean the vibrarise", 32: "Dock blocked",
}

# What to do about it: the sub-line under "Needs help" (the pill names the error).
HINTS = {
    1: "Wipe the laser cover on top of the robot", 2: "Tap the bumper to free it",
    3: "Put the robot back on the floor", 4: "Wipe the sensors under the robot",
    5: "Clear hair or string from the main brush", 6: "Clear the side brush",
    7: "Check the wheels for anything caught", 8: "Move the robot somewhere clear",
    9: "Put the dust bin back", 10: "Clean or replace the filter", 12: "Put the robot on its dock",
    13: "Check the dock's charging contacts", 18: "Check the robot in the Roborock app",
    20: "Put the robot on a flat floor", 22: "Empty the dust bin", 24: "Move it out of the no-go zone",
    26: "Wipe the wall sensor on the side", 32: "Clear the space in front of the dock",
}
HINT_DEFAULT = "Check the robot, then press its power button"


def colour(seg):
    return COLORS[(int(seg) - 1) % 12 + 1]


def fmt_time(ts):
    if not ts:
        return ""
    from django.utils import timezone

    moment = timezone.localtime(datetime.datetime.fromtimestamp(ts, datetime.UTC))
    return moment.strftime("%I:%M %p").lstrip("0")


def fmt_day(ts):
    if not ts:
        return ""
    from django.utils import timezone

    moment = timezone.localtime(datetime.datetime.fromtimestamp(ts, datetime.UTC))
    return moment.strftime("%a, %b %d, ").replace(" 0", " ") + fmt_time(ts)


def fmt_area(mm2):
    if not isinstance(mm2, (int, float)) or mm2 <= 0:
        return None
    m2 = mm2 / 1_000_000
    return (f"{round(m2):,}" if m2 >= 1000 else f"{m2:.1f}") + " m²"


def rooms(conn, view=None, mapping=None, room_names=None):
    """Room chips: ``[{seg, name, color, unnamed}]``, named A-Z then unnamed.

    Pass captured ``view``/``mapping``/``room_names`` to label one snapshot.
    """
    view = conn.map_view() if view is None else view
    mapping = conn.mapping if mapping is None else mapping
    room_names = conn.room_names if room_names is None else room_names
    out = []
    for seg, iot in mapping.items():
        name = room_names.get(str(iot)) or ""
        out.append({"seg": seg, "name": name, "color": colour(seg), "unnamed": not name})
    unnamed = [r for r in out if r["unnamed"]]

    def top(r):
        if view is not None and r["seg"] in view.rooms:
            return (view.rooms[r["seg"]].box[1], r["seg"])
        return (10**6, r["seg"])

    for n, r in enumerate(sorted(unnamed, key=top), 1):
        r["name"] = f"Unnamed room {n}"
    return sorted(out, key=lambda r: (r["unnamed"], r["name"].lower()))


def build(conn, admin, now=None):
    now = time.time() if now is None else now
    out = {"admin": admin, "now": fmt_time(now)}
    if not connection.lan_granted():
        return dict(out, state="notready")
    account = store.account()
    robot = store.home_data()
    if not account or not robot:
        return dict(out, state="signedout")
    conn.ensure_started()
    conn.touch()
    out["reauth"] = bool(account.get("revoked"))
    out["checking"] = bool(account.get("checking")) and not out["reauth"]
    out["robot_name"] = robot["device"].get("name") or robot["product"].get("name")

    status = conn.status
    age = None if conn.status_at is None else now - conn.status_at
    if status is None:
        if now - (conn.started or now) < connection.CONNECT_GRACE:
            return dict(out, state="connecting")
        cached = store.read_cache(store.duid_hash(robot["device"]["duid"])).get("status")
        status = cached if isinstance(cached, dict) else {}
        link = "unreachable"
    elif age < connection.STALE_AFTER:
        link = "live"
    elif age < connection.UNREACHABLE_AFTER:
        link = "stale"
    else:
        link = "unreachable"
    if status.get("state") in OFFLINE:
        link = "unreachable"
    out["link"] = link
    out["last_heard"] = fmt_time(conn.status_at)
    out["gen"] = conn.gen

    # One capture of each moving part: the poll loop may replace any of them
    # while this runs.
    snap, binding, mapping, room_names = conn.map_snapshot(), conn.binding, conn.mapping, conn.room_names
    index = connection.current_map(status)
    # Rooms may be chosen only on a fresh room binding read from the robot
    # over local TCP. The map image is not needed: the list is the primary
    # way to choose rooms.
    bound = binding is not None and conn.binding_ok(now, binding) and link != "unreachable"
    # Chips that can be chosen are labelled from the very mapping their
    # revision is derived from (binding.mapping -> binding.rev), never from a
    # separately read conn.mapping, which may belong to another binding.
    chips = dict(binding.mapping) if bound else mapping
    room_list = rooms(conn, conn.map_view(snap), chips, room_names)
    names = {r["seg"]: r["name"] for r in room_list}
    out["rooms"] = room_list
    out["rooms_ok"] = bound
    out["rooms_off"] = None if bound else (conn.binding_error if conn.binding_error == "floors" else "unverified")
    out["rev"] = binding.rev if bound else None
    out["map"] = {
        "available": snap.raw is not None and snap.index == index,
        "rev": conn.map_key(snap, mapping, room_names),
        "at": fmt_time(snap.at),
        "stale": bool(snap.at and now - snap.at > connection.MAP_FRESH) or out["reauth"],
    }
    out["robot"] = strip(status, link, conn, names, now)
    out["state"] = out["robot"].pop("ui")
    out["job"] = job_view(status, link, conn, names)
    return out


def strip(status, link, conn, names, now):
    state = status.get("state")
    battery = status.get("battery") if isinstance(status.get("battery"), int) else None
    error = status.get("error_code") or 0
    in_cleaning = status.get("in_cleaning") or 0
    job = conn.job
    r = {"batt": battery, "stale": link != "live", "unreach": link == "unreachable", "ctl": [],
         "tone": "ok", "ico": "robot"}

    def started():
        return fmt_time(job["started"]) if job else None

    def room_progress():
        # The room it is in, or the next one it will clean: rooms done + 1.
        if not job or not job.get("segs"):
            return None
        segs = job["segs"]
        done = len([s for s in job["seen"] if s in segs])
        return min(done + 1, len(segs)), len(segs)

    def cleaning_sub(paused=False):
        rp = room_progress()
        bits = []
        if rp:
            bits.append(f"Room {rp[0]} of {rp[1]}")
        elif job and job.get("segs") is None:
            bits.append("Whole home")
        if paused:
            bits.append("paused")
        elif not job:
            return "Started outside the hub"
        elif started():
            bits.append(f"started {started()}")
        return " · ".join(bits) or "Cleaning"

    def facts():
        seconds = status.get("clean_time")
        area = fmt_area(status.get("clean_area"))
        parts = []
        if isinstance(seconds, int) and not isinstance(seconds, bool):
            parts.append("just started" if seconds < 60 else f"{round(seconds / 60)} min")
        if area:
            parts.append(area + " so far")
        return " · ".join(parts) or None

    now_room = names.get(job.get("now")) if job else None
    if error or state in ERROR:
        r.update(ui="error", t="Needs help", sub=HINTS.get(error, HINT_DEFAULT),
                 ico="warn", tone="bad", pill=["bad", "warn", ERRORS.get(error, "Error")],
                 disabled="Robot needs help first", ctl=["home"])
    elif state in RETURNING:
        r.update(ui="returning", t="Going back to the dock", sub="On its way", ico="home", tone="busy",
                 ctl=["pause"])
    elif state in CLEANING:
        r.update(ui="cleaning", t=f"Cleaning {now_room}" if now_room else "Cleaning", sub=cleaning_sub(),
                 ico="clean", tone="busy", ctl=["pause", "home"], facts2=facts(),
                 prog=status.get("clean_percent") if isinstance(status.get("clean_percent"), int) else None)
    elif state == 10:
        resumable = not status.get("in_returning") and in_cleaning in connection.RESUME
        r.update(ui="paused", t=f"Paused in {now_room}" if now_room else "Paused", sub=cleaning_sub(True),
                 ico="pause", tone="busy", ctl=["resume", "home"] if resumable else ["home"], facts2=facts())
    elif state in DOCK_BUSY:
        t, sub, ico = DOCK_BUSY[state]
        r.update(ui="dockbusy", t=t, sub=sub, ico=ico, tone="busy", dockbusy=True)
    elif status.get("dry_status") == 1 and not in_cleaning:
        r.update(ui="drying", t="Drying the mop", sub="Cleaning again stops drying", ico="sun", tone="busy")
    elif state in CHARGING and in_cleaning:
        # Recharging part-way through a job: the robot carries on by itself.
        r.update(ui="charging", t="Charging", sub="Charging to finish the clean", tone="busy")
    elif state in CHARGING and battery is not None and battery < 100:
        r.update(ui="charging", t="Charging", sub="Ready to clean", tone="busy")
    elif state in CHARGING | CHARGED:
        r.update(ui="docked", t="Docked", sub="Charged and ready")
    elif in_cleaning:
        # A job is open but the robot isn't paused: it stopped. The server
        # only resumes a paused job (resuming a stopped one could start a
        # different clean), so only Send home is offered, and the page says why.
        r.update(ui="paused", t="Stopped mid-clean", sub=cleaning_sub(), ico="pause", tone="busy",
                 ctl=["home"], noresume=True)
    else:
        r.update(ui="idle", t="Ready", sub="Off the dock", ctl=["home"])

    if link == "stale":
        r["sub"] = f"Last update {fmt_time(conn.status_at)} · checking"
    r["docked"] = r["ui"] in ("docked", "charging", "dockbusy", "drying")
    if link == "unreachable":
        r.update(ico="wifioff", tone="slate", disabled="Can't reach the robot", ctlOff=True, prog=None,
                 sub=f"Last heard from {fmt_time(conn.status_at)}" if conn.status_at else "No answer yet")
        r["ui"] = "offline"
    return r


def job_view(status, link, conn, names):
    in_cleaning = status.get("in_cleaning") or 0
    state = status.get("state")
    if not in_cleaning and state not in CLEANING | RETURNING | {10, 12}:
        return None
    job = conn.job
    if job is None:
        return {"outside": True, "rooms": []}
    if not job.get("segs"):
        return {"whole": True, "rooms": []}
    returning = state in RETURNING
    chips = []
    for seg in job["segs"]:
        if seg in job["seen"]:
            tag = "done"
        elif seg == job.get("now"):
            tag = ("skipped" if returning else "stopped" if state == 12
                   else "lastseen" if link == "unreachable" else "now")
        else:
            tag = "skipped" if returning else "next"
        chips.append({"seg": seg, "name": names.get(seg, f"Room {seg}"), "color": colour(seg), "tag": tag})
    order = {"done": 0, "now": 1, "stopped": 1, "lastseen": 1, "next": 2, "skipped": 2}
    chips.sort(key=lambda c: order[c["tag"]])
    return {"rooms": chips, "returning": returning}


def map_json(conn):
    """The map drawing for the page, or ``{"off": reason}``.

    Built from one captured snapshot (bytes, room mapping, names), so the
    ``key`` always names exactly the drawing returned; the page drops replies
    whose key it didn't ask for. The drawing is display-only: nothing ties a
    cloud map to the robot's current layout, so its shapes are never tappable
    (rooms are chosen from the list, which comes from the robot itself).
    """
    snap, mapping, room_names = conn.map_snapshot(), conn.mapping, conn.room_names
    key = conn.map_key(snap, mapping, room_names)
    if snap.raw is None:
        return {"off": "unavailable", "key": key}
    view = conn.map_view(snap)
    if view is None:
        return {"off": "unsupported", "key": key}
    try:
        data = view.as_json(commandable=set())
    except masks.Unsupported:
        return {"off": "unsupported", "key": key}
    names = {r["seg"]: r["name"] for r in rooms(conn, view, mapping, room_names)}
    for room in data["rooms"]:
        room["name"] = names.get(room["seg"], "")
        room["color"] = colour(room["seg"])
        room["tap"] = False
    data["key"] = key
    data["rev"] = None
    return data
