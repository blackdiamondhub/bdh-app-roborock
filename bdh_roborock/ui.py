"""Turn what the connection knows into what the page shows.

Everything here is plain data for ``app.js``: the state name, the status
strip, the room list, whether rooms may be chosen and the job view. Keeping
it server-side keeps the rules in one tested place.
"""

import datetime
import time

from . import connection, dock, masks, rotation, store

# Room colours: consecutive entries come from different hue families (blue,
# orange, green, purple, yellow, red, teal, ...), so rooms with neighbouring
# segment ids never share a family; a family comes back at least six entries later.
COLORS = {1: "#3498db", 2: "#f39c12", 3: "#58d68d", 4: "#c39bd3", 5: "#fcd451", 6: "#cd6155",
          7: "#48c9b0", 8: "#b08968", 9: "#85c1e9", 10: "#e59866", 11: "#82e0aa", 12: "#e8a0bf"}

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
    14: "Battery problem", 15: "Wall sensor dirty", 16: "Robot tilted", 18: "Fan problem",
    20: "Floor sensor dirty", 21: "Bumper pressed", 22: "Can't find the dock", 23: "Couldn't get back to the dock",
    24: "No-go zone", 27: "Clean the vibrarise", 29: "Filter blocked",
    # 34–56: dock and mop-wash errors (python-roborock RoborockErrorCode, #23).
    34: "Dock can't empty the bin", 35: "Dock power problem", 36: "Wash roller jammed",
    37: "Wash roller not lowered", 38: "Clean-water tank empty", 39: "Dirty-water tank full",
    40: "Dock water filter missing", 41: "Clean-water tank empty", 42: "Dock water filter not fitted",
    43: "Positioning button problem", 44: "Dock water filter dirty", 45: "Wash roller jammed",
    48: "Can't fill the water", 49: "Can't drain the water", 51: "Robot too hot or cold",
    52: "Wash tray problem", 53: "Wash tray full", 54: "Mop holder fell off",
    55: "Check the wash tray", 56: "Speaker problem",
}

# What to do about it: the sub-line under "Needs help" (the pill names the error).
HINTS = {
    1: "Wipe the laser cover on top of the robot", 2: "Tap the bumper to free it",
    3: "Put the robot back on the floor", 4: "Wipe the sensors under the robot",
    5: "Clear hair or string from the main brush", 6: "Clear the side brush",
    7: "Check the wheels for anything caught", 8: "Move the robot somewhere clear",
    9: "Put the dust bin back", 10: "Clean or replace the filter", 12: "Put the robot on its dock",
    13: "Check the dock's charging contacts", 15: "Wipe the wall sensor on the side",
    16: "Put the robot on a flat floor", 18: "Check the robot in the Roborock app",
    20: "Wipe the sensors under the robot", 21: "Tap the bumper to free it",
    22: "Clear the space in front of the dock", 23: "Clear the space in front of the dock",
    24: "Move it out of the no-go zone", 29: "Clean or replace the filter",
    34: "Check the dust bag and dock filter", 35: "Check the dock is plugged in",
    36: "Clear anything caught in the dock's wash tray", 37: "Check the mop is fitted",
    38: "Fill the clean-water tank", 39: "Empty the dirty-water tank",
    40: "Refit the water filter in the dock", 41: "Fill the clean-water tank",
    42: "Refit the water filter in the dock", 43: "Check the robot in the Roborock app",
    44: "Rinse the dock's water filter", 45: "Clear anything caught in the dock's wash tray",
    48: "Check the clean-water tank is full and pushed in", 49: "Empty the dirty-water tank and push it back in",
    51: "Let the robot warm up or cool down", 52: "Rinse the wash tray under the dock",
    53: "Rinse the wash tray under the dock", 54: "Clip the mop holder back on",
    55: "Rinse the wash tray under the dock", 56: "Check the robot in the Roborock app",
}
HINT_DEFAULT = "Check the robot, then press its power button"
NOTE_STUCK = "Once the robot is free, press its power button to carry on, or tap Send home."


def stuck(error):
    from . import history

    return error in history.STUCK


def on_dock(status):
    """On the dock: charging or charged, or the robot says it's on its charger (also while in error)."""
    return status.get("state") in CHARGING | CHARGED or status.get("charge_status") == 1


DOCK_FOOTER_CLEARS = "This clears by itself once the dock sees it's fixed."
DOCK_EVENING_FROM = 18      # a run from 6 PM to the next morning (history.MORNING_HOUR) is "tonight's"


def day_word(at, now):
    """"Tonight's", "Today's", "Tomorrow's" or the weekday ("Friday's") for a run at ``at``.

    Named after the run's own time. "Tonight's" is the night now is in, or the
    next one: 6 PM to 8 AM, the same nights the 8 PM push calls "tonight", so
    the card and the push agree. A 1:00 AM run reads "Tonight's" from 8 AM the
    day before until it runs.
    """
    from django.utils import timezone

    from . import history

    def local(t):
        return timezone.localtime(datetime.datetime.fromtimestamp(t, datetime.UTC))

    here, run = local(now), local(at)
    # The night now is in (or the next one): 18:00 on ``eve`` to 08:00 the day after.
    eve = here.date() - datetime.timedelta(days=1) if here.hour < history.MORNING_HOUR else here.date()
    start = datetime.datetime.combine(eve, datetime.time(DOCK_EVENING_FROM), here.tzinfo)
    end = datetime.datetime.combine(eve + datetime.timedelta(days=1), datetime.time(history.MORNING_HOUR),
                                    here.tzinfo)
    if at - now <= 86400 and start.timestamp() <= at < end.timestamp():
        return "Tonight's"
    days = (run.date() - here.date()).days
    if days == 0:
        return "Today's"
    if days == 1:
        return "Tomorrow's"
    return run.strftime("%A") + "'s"


def dock_card(status, starts, now):
    """The "Dock needs attention" card: ``{"items", "blocking", "footer"}``, or ``None`` (#23).

    The footer names the next cloud Routine time within a day, only when
    something blocks it; never a Routine's name.
    """
    from . import history

    rows = dock.conditions(status)
    if not rows:
        return None
    blocking = any(r["blocking"] for r in rows)
    footer = DOCK_FOOTER_CLEARS
    at = history.cloud_run(starts, now, now + 86400) if blocking else None
    if at is not None:
        footer = f"{day_word(at, now)} clean at {fmt_time(at)} won't start until this is fixed."
    return {"items": [{"name": r["name"], "action": r["action"], "blocking": r["blocking"]} for r in rows],
            "blocking": blocking, "footer": footer, "timed": at is not None}


def cloud_schedule(conn):
    """The last saved cloud Routine starts (any age), or ``[]``."""
    from . import history

    watcher = getattr(conn, "watcher", None)
    if watcher is not None and hasattr(watcher, "sched"):
        return history.cloud_starts(watcher.sched)
    if not conn.robot:
        return []
    return history.cloud_starts(history.load_sched(store.duid_hash(conn.robot["device"]["duid"])))


def colour(seg):
    return COLORS[(int(seg) - 1) % 12 + 1]


def fmt_time(ts):
    if not ts:
        return ""
    from django.utils import timezone

    moment = timezone.localtime(datetime.datetime.fromtimestamp(ts, datetime.UTC))
    return moment.strftime("%I:%M %p").lstrip("0")


def fmt_zone(ts):
    """The hub zone's abbreviation at ``ts`` ("PST", "PDT"): push times carry it (#25)."""
    if not ts:
        return ""
    from django.utils import timezone

    return timezone.localtime(datetime.datetime.fromtimestamp(ts, datetime.UTC)).strftime("%Z")


def fmt_next(at, now):
    """A next clean: "2:00 AM" within 24 hours, else with its weekday ("Fri 2:00 AM")."""
    if not at:
        return ""
    if at - now <= 86400:
        return fmt_time(at)
    from django.utils import timezone

    return timezone.localtime(datetime.datetime.fromtimestamp(at, datetime.UTC)).strftime("%a ") + fmt_time(at)


def next_clean(conn, now):
    """The next enabled cloud Routine run within 8 days (epoch), or ``None``."""
    from . import history

    return history.cloud_run(cloud_schedule(conn), now, now + history.CHECK_DAYS * 86400)


def fmt_minutes(minutes):
    """Hub-local minutes of the day as "7:00 PM"."""
    return datetime.time(minutes // 60, minutes % 60).strftime("%I:%M %p").lstrip("0")


def ready_kept(setting):
    """What a refused save leaves in force, for the toast after "Not saved." (#25)."""
    if not setting["warn"]:
        return "Warnings are still off."
    if setting["mode"] == "fixed":
        return f"Still warning at {fmt_minutes(setting['at'])}."
    return "Still warning 3 hours before each clean."


LAST_RESULTS = {"clear": "all clear", "skipped": "skipped: robot unreachable", "missed": "missed: the app was asleep"}


def last_check_text(last, now, routines=True):
    """"Last check: Today, 8:00 AM · all clear · next clean 11:00 AM", or ``None`` before the first.

    With no Routine switched on there is no next clean to name (#25).
    """
    if not isinstance(last, dict) or last.get("result") not in ("clear", "warned", "skipped", "missed"):
        return None
    at, run = last.get("at"), last.get("run")
    if not isinstance(at, int) or isinstance(at, bool):
        return None
    from django.utils import timezone

    def local(t):
        return timezone.localtime(datetime.datetime.fromtimestamp(t, datetime.UTC))

    days = (local(now).date() - local(at).date()).days
    day = "Today" if days <= 0 else "Yesterday" if days == 1 else local(at).strftime("%a")
    head = f"Last check: {day}, {fmt_time(at)}"
    result = last["result"]
    if result == "warned":
        what, n = last.get("what") if isinstance(last.get("what"), str) else "", last.get("n")
        if isinstance(n, int) and n > 1:
            said = f"{n} dock problems"
        elif what.startswith("dock:") and what[5:] in dock._WORDS:
            said = dock._WORDS[what[5:]][0]
        elif what.startswith("error:") and what[6:].isdigit() and int(what[6:]) in ERRORS:
            said = ERRORS[int(what[6:])]
        else:
            said = "the robot needs help"
        return f"{head} · warned: {said[:1].lower() + said[1:]}"
    said = "not sent: quiet hours" if result == "missed" and last.get("what") == "quiet" else LAST_RESULTS[result]
    text = f"{head} · {said}"
    if result == "clear" and routines and isinstance(run, int) and run > now:
        text += f" · next clean {fmt_next(run, now)}"
    return text


def fmt_day(ts):
    if not ts:
        return ""
    from django.utils import timezone

    moment = timezone.localtime(datetime.datetime.fromtimestamp(ts, datetime.UTC))
    return moment.strftime("%a, %b %d, ").replace(" 0", " ") + fmt_time(ts)


def fmt_when(ts, now):
    """A time with its day when that isn't today: "11:18 PM", "yesterday 11:18 PM",
    "Sun 11:18 PM" within the week, else "Dec 1, 11:18 PM"."""
    if not ts:
        return ""
    from django.utils import timezone

    def local(t):
        return timezone.localtime(datetime.datetime.fromtimestamp(t, datetime.UTC))

    then, today = local(ts).date(), local(now).date()
    days = (today - then).days
    if days <= 0:
        return fmt_time(ts)
    if days == 1:
        return "yesterday " + fmt_time(ts)
    if days < 7:
        return local(ts).strftime("%a ") + fmt_time(ts)
    return local(ts).strftime("%b %d, ").replace(" 0", " ") + fmt_time(ts)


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
        if str(iot) == connection.PLACEHOLDER:
            continue   # the robot's own "not a room" marker (cloud-read mapping)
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


def names_for(room_names, binding):
    """Room names for the chips.

    On a fresh binding (chips can be chosen) only the robot's own names count:
    a room it gives no name becomes "Unnamed room N", never a cached or cloud
    label. Without one the chips are display-only and the cached names show.
    """
    if binding is None:
        return room_names
    return dict(binding.names or {})


def drawn_areas(conn, now=None):
    """How many "Unnamed area"s the map really shows (0 unless the drawing is verified).

    A robot "not a room" entry with no pixels on the drawing doesn't count.
    """
    now = time.time() if now is None else now
    snap, binding = conn.map_snapshot(), conn.binding
    bound = is_bound(conn, binding, now)
    view = conn.map_view(snap)
    if match(conn, snap, view, binding, bound) != "ok":
        return 0
    return len(binding.areas & set(view.rooms))


def match(conn, snap, view, binding, bound):
    """Whether map taps may select chips: ``ok``, ``unmatched`` or ``unproven``.

    * ``unproven``: no fresh local binding, or this drawing wasn't fetched
      between two reads of exactly this binding (``MapSnap.bind``), or the
      robot/map layout isn't one checked against the robot's room list. The
      map is a picture; the list works as always.
    * ``unmatched``: the drawing was fetched under this binding but doesn't
      agree with it: a drawn segment the robot doesn't list, or listed with a
      room id the mapping doesn't have. The page says so and leaves choosing
      to the list.
    * ``ok``: every drawn segment is a bound room or one of the robot's
      "not a room" areas. A bound room that isn't drawn is hidden (#29).

    Decided from robot data and the segment ids drawn, every time it is
    asked: nothing decoded from the drawing feeds back into the binding.
    """
    if not (bound and binding is not None and view is not None and snap.raw is not None):
        return "unproven"
    if snap.restored:
        # Saved at an earlier stop (#19): a picture only, until a fresh fetch replaces it.
        return "unproven"
    if snap.bind != binding.rev or snap.index != binding.flag:
        return "unproven"
    if not _tested(conn, view):
        return "unproven"
    if not _drawn_agree(view, binding):
        return "unmatched"
    # A bound room that isn't drawn is hidden (#29, :func:`hidden`), not a mismatch.
    return "ok"


def _tested(conn, view):
    model = ((conn.robot or {}).get("product") or {}).get("model")
    return (model, view.version) in masks.TESTED_LAYOUTS and not view.boxes_only


def _drawn_agree(view, binding):
    """Every drawn segment is a room the robot lists with the same id, or its "not a room" marker."""
    listed = binding.listed
    if not listed:
        return False
    for seg in view.rooms:
        if seg in binding.mapping:
            if listed.get(seg) != str(binding.mapping[seg]):
                return False
        elif listed.get(seg) != connection.PLACEHOLDER:
            return False
    return True


def hidden(conn, snap, view, binding):
    """Rooms the robot lists that this map doesn't show: hidden everywhere rooms are chosen (#29).

    A room whose every pixel the robot marks removed (an area erased in the
    Roborock app, e.g. "Outside" seen through an open door), or that has no
    pixels at all, isn't drawn, and the Roborock app won't delete it. Judged
    only on a drawing fetched under exactly ``binding`` (or the saved drawing
    of this very map at start) whose drawn rooms all agree with the robot's
    list; otherwise nothing is hidden. A partly removed room is still drawn,
    so still listed. A newly split room isn't hidden by a drawing fetched
    before it: the new binding revision has none until the poll loop fetches
    one (at start the saved drawing may hide it for the second or so before
    the first fetch).
    """
    if binding is None or view is None or snap.raw is None or not _tested(conn, view):
        return frozenset()
    if snap.index != binding.flag:
        return frozenset()
    if snap.bind != binding.rev and not (snap.restored and snap.made is not None and snap.made == binding.add_time):
        # Fetched between two reads of exactly this binding, or the drawing saved for
        # this very map shown at start (#19) until the first fetch replaces it.
        return frozenset()
    if not _drawn_agree(view, binding):
        return frozenset()
    return frozenset(set(binding.mapping) - set(view.rooms))


def choosable(conn, snap, view, binding):
    """``binding.mapping`` without the :func:`hidden` rooms."""
    gone = hidden(conn, snap, view, binding)
    return {seg: iot for seg, iot in binding.mapping.items() if seg not in gone}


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
            snap = conn.map_snapshot()
            if snap.restored and snap.raw is not None:
                # The drawing saved at the last stop (#19), display-only, until the robot answers.
                out["gen"] = conn.gen
                out["map_id"] = conn.map_id      # its saved rotation applies from the first render
                out["map_rot"] = rotation.get(conn.map_id)
                out["map"] = {"available": True, "match": "unproven", "at": fmt_when(snap.at, now),
                              "rev": map_rev(conn, snap, conn.mapping, conn.room_names, "unproven"),
                              "stale": bool(snap.at and now - snap.at > connection.MAP_FRESH) or out["reauth"]}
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
    bound = is_bound(conn, binding, now) and link != "unreachable"
    # Chips that can be chosen are labelled from the very mapping their
    # revision is derived from (binding.mapping -> binding.rev), never from a
    # separately read conn.mapping, which may belong to another binding.
    view = conn.map_view(snap)
    chips = choosable(conn, snap, view, binding) if bound else mapping
    room_names = names_for(room_names, binding if bound else None)
    room_list = rooms(conn, view, chips, room_names)
    names = {r["seg"]: r["name"] for r in room_list}
    out["rooms"] = room_list
    out["rooms_ok"] = bound
    out["rooms_off"] = None if bound else (conn.binding_error if conn.binding_error == "floors" else "unverified")
    out["rev"] = binding.rev if bound else None
    out["map_id"] = conn.map_id
    out["map_rot"] = rotation.get(conn.map_id)    # saved on the hub (#27); None: never turned here
    drawn = match(conn, snap, view, binding, bound)
    out["map"] = {
        "available": snap.raw is not None and snap.index == index,
        "rev": map_rev(conn, snap, mapping, room_names, drawn),
        "match": drawn,
        "at": fmt_when(snap.at, now),
        "stale": bool(snap.at and now - snap.at > connection.MAP_FRESH) or out["reauth"],
    }
    out["robot"] = strip(status, link, conn, names, now,
                         marker=marker(conn, snap, view, binding if bound else None, status, names, link))
    out["state"] = out["robot"].pop("ui")
    out["dock"] = dock_card(status, cloud_schedule(conn), now)
    out["job"] = job_view(status, link, conn, names)
    out["last"] = last_card(conn, status, link, snap, binding if bound else None, now)
    return out


# ---- where it stopped ------------------------------------------------------------

def marker(conn, snap, view, binding, status, names, link):
    """While in error: ``{"current", "room", "outside"}`` for the map marker and header.

    The drawn position is "where it is now" only from a drawing asked for
    after this error began, of the map the robot has now (same slot and
    creation time as the live binding). Anything else is "last known".
    """
    if not (status.get("error_code") or status.get("state") in ERROR):
        return None
    episode = conn.episode
    current = bool(link == "live" and episode is not None and view is not None and view.robot is not None
                   and snap.raw is not None and snap.asked is not None and snap.asked >= episode["start"]
                   and binding is not None and snap.index == binding.flag == connection.current_map(status)
                   and snap.made is not None and snap.made == binding.add_time)
    out = {"current": current, "room": None, "outside": False,
           "since": fmt_time(episode["start"]) if episode else None}
    if current:
        seg = view.room_at(*view.robot)
        if seg is None:
            out["outside"] = True
        else:
            out["room"] = names.get(seg)
    return out


# ---- the last clean -------------------------------------------------------------

def _clock(moment):
    return moment.strftime("%I:%M").lstrip("0"), moment.strftime("%p")


def fmt_range(begin, end, now):
    """``("Today", "2:00 – 2:59 AM")``; the day is Today, Yesterday, a weekday (6 days) or "Dec 3"."""
    from django.utils import timezone

    def local(ts):
        return timezone.localtime(datetime.datetime.fromtimestamp(ts, datetime.UTC))

    start, today = local(begin), local(now).date()
    days = (today - start.date()).days
    day = ("Today" if days == 0 else "Yesterday" if days == 1 else start.strftime("%A") if 1 < days <= 6
           else start.strftime("%b %d").replace(" 0", " "))
    a, am = _clock(start)
    if not end or end < begin:
        return day, f"{a} {am}"
    b, bm = _clock(local(end))
    return day, (f"{a} – {b} {bm}" if am == bm else f"{a} {am} – {b} {bm}")


def card_area(mm2):
    if not isinstance(mm2, int) or mm2 <= 0:
        return None
    m2 = mm2 / 1_000_000
    try:
        from bdh_sdk import units

        imperial = units.system() == units.IMPERIAL
    except Exception:  # noqa: BLE001 - metric when the hub setting can't be read
        imperial = False
    return f"{round(m2 * 10.7639):,} ft²" if imperial else f"{round(m2):,} m²"


def _unnamed(n):
    return f"{n} unnamed area" if n == 1 else f"{n} unnamed areas"


def _same_map(rec, snap, binding):
    """The run's map is the map the robot has now: room ids can be named today."""
    if binding is None or snap.raw is None or rec.get("hid") is None:
        return False
    try:
        live = masks.read_header(snap.raw)[2]
    except masks.Unsupported:
        return False
    return (live == rec["hid"] and rec.get("flag") == binding.flag == snap.index
            and snap.made is not None and snap.made == binding.add_time and rec["begin"] >= binding.add_time)


def last_card(conn, status, link, snap, binding, now):
    """The Last clean card, or ``None`` (during a run, in error, or no run on record)."""
    from . import history

    if not conn.robot or history.is_error(status) or status.get("in_cleaning") \
            or status.get("state") in CLEANING | RETURNING | {connection.PAUSED}:
        return None
    state = history.peek(store.duid_hash(conn.robot["device"]["duid"]))
    failure, last = state.get("failure"), state.get("last")
    rec = failure if failure is not None and not failure.get("acked") else last
    if rec is None:
        return None
    verdict = rec.get("verdict")
    day, span = fmt_range(rec["begin"], rec.get("end"), now)
    named = _same_map(rec, snap, binding)
    names = {}
    if named:
        for seg, iot in binding.mapping.items():
            name = (binding.names or {}).get(str(iot))
            if name:
                names[seg] = name
    error = rec.get("error") or 0
    why = history.reason(error) if verdict == history.FAILED else None
    stop = names.get(rec.get("stop")) if named and rec.get("stop") is not None else None
    if why == "stuck" and stop:
        why = f"stuck in {stop}"
    card = {"verdict": verdict, "reason": why, "day": day, "span": span, "rooms": None, "stop": None,
            "summary": None, "begin": rec["begin"],
            "seen": bool(verdict == history.FAILED and failure is not None and rec is failure
                         and not failure.get("acked") and link == "live" and history.is_healthy(status))}
    segs = rec.get("segs")
    if named and segs:
        known = [names[s] for s in segs if s in names]
        unknown = len([s for s in segs if s not in names])
        parts = sorted(known, key=str.lower) + ([_unnamed(unknown)] if unknown else [])
        card["rooms"] = "Rooms: " + join_names(parts)
        if verdict == history.FAILED and stop and not (why or "").startswith("stuck"):
            card["stop"] = f"stopped in {stop}"
    else:
        minutes = round((rec.get("duration") or 0) / 60)
        bits = [f"{minutes} min" if minutes else None, card_area(rec.get("area"))]
        card["summary"] = " · ".join(b for b in bits if b) or None
    return card


def join_names(names):
    """``A``, ``A and B``, ``A, B and C``."""
    names = list(names)
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def strip(status, link, conn, names, now, marker=None):
    state = status.get("state")
    battery = status.get("battery") if isinstance(status.get("battery"), int) else None
    error = status.get("error_code") or 0
    in_cleaning = status.get("in_cleaning") or 0
    blocked = bool(dock.blocking(status))
    job = conn.job
    r = {"batt": battery, "stale": link != "live", "unreach": link == "unreachable", "ctl": [],
         "tone": "ok", "ico": "robot"}

    def started():
        return fmt_time(job["started"]) if job else None

    nxt = []

    def ready_for():
        # The next enabled Routine run (#25): the header's one echo of the readiness state.
        if not nxt:
            nxt.append(fmt_next(next_clean(conn, now), now))
        return nxt[0]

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
        if marker is not None:
            from . import history

            room, why = marker.get("room"), history.reason(error)
            if stuck(error):
                r["t"] = (f"Stuck in {room}" if room else "Stuck, see the map" if marker.get("outside")
                          else "Stuck")
            elif why:
                r["t"] = f"Needs help in {room}: {why}" if room else f"Needs help: {why}"
            elif room:
                r["t"] = f"Needs help in {room}"
            # Each fact once (UX): the battery is in its pill, the title names the
            # trouble (no state pill then), the fix goes in the red note.
            if stuck(error) or why:
                r.pop("pill", None)
            bits = [f"Since {marker['since']}" if marker.get("since") else None,
                    "Finding where it stopped…" if not marker.get("current") and link != "unreachable" else None]
            r["sub"] = " · ".join(b for b in bits if b)
            marker["stuck"] = stuck(error)
            r["marker"] = marker
        r["note"] = (NOTE_STUCK if stuck(error)
                     # On the dock, Send home means nothing: just the fix and the power button.
                     else f"{HINTS[error]}, then press the robot's power button."
                     if error in HINTS and on_dock(status)
                     else f"{HINTS[error]}, then press the robot's power button to carry on, or tap Send home."
                     if error in HINTS else "Check the robot, then press its power button to carry on, or tap Send home.")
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
        r.update(ui="charging", t="Charging", tone="busy",
                 sub="Charging, but the dock needs attention" if blocked
                 else f"Ready for {ready_for()}" if ready_for() else "Ready to clean")
    elif state in CHARGING | CHARGED:
        r.update(ui="docked", t="Docked",
                 sub="Charged, but the dock needs attention" if blocked
                 else f"Charged and ready for {ready_for()}" if ready_for() else "Charged and ready")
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


def is_bound(conn, binding, now=None):
    """Rooms may be chosen on ``binding`` (one capture): fresh, local, robot online."""
    return (binding is not None and conn.binding_ok(now, binding)
            and (conn.status or {}).get("state") not in OFFLINE)


def map_rev(conn, snap, mapping, room_names, drawn):
    """What the page compares to decide whether to fetch the map again."""
    key = conn.map_key(snap, mapping, room_names)
    return None if key is None else f"{key}.{drawn}"


def map_json(conn, now=None):
    """The map drawing for the page, or ``{"off": reason}``.

    Built from one capture of each moving part (drawing, binding, mapping,
    names), so ``key`` names exactly the drawing returned and ``bind``/``gen``
    the binding and link it was checked against; the page drops replies whose
    key it didn't ask for and only lets a tap select a chip while ``bind`` and
    ``gen`` equal its state's ``rev`` and ``gen``. A tap only ever selects the
    same chip as the list (the send-time check is unchanged).
    """
    now = time.time() if now is None else now
    snap, binding, mapping, room_names = conn.map_snapshot(), conn.binding, conn.mapping, conn.room_names
    bound = is_bound(conn, binding, now)
    room_names = names_for(room_names, binding if bound else None)
    view = conn.map_view(snap)
    drawn = match(conn, snap, view, binding, bound)
    key = map_rev(conn, snap, mapping, room_names, drawn)
    if snap.raw is None:
        return {"off": "unavailable", "key": key}
    if view is None:
        return {"off": "unsupported", "key": key}
    try:
        data = view.as_json(commandable=set())
    except masks.Unsupported:
        return {"off": "unsupported", "key": key}
    chips = choosable(conn, snap, view, binding) if bound else mapping
    names = {r["seg"]: r["name"] for r in rooms(conn, view, chips, room_names)}
    areas = binding.areas if binding is not None and bound else frozenset()
    for room in data["rooms"]:
        seg = room["seg"]
        area = seg in areas and seg not in names
        room["kind"] = "area" if area else "room"
        room["name"] = "" if drawn == "unmatched" else "Unnamed area" if area else names.get(seg, "")
        room["color"] = colour(seg)
        room["tap"] = drawn == "ok" and not area and seg in names
    data["key"] = key
    data["match"] = drawn
    data["bind"] = binding.rev if drawn == "ok" else None
    data["gen"] = conn.gen
    if snap.restored:
        # Where the robot was at the last stop is not where it is now (#19). The page
        # still draws it on the dock once a live status says it is docked.
        data["robot"] = None
    return data


# ---- the History tab (#15) -------------------------------------------------------

NOTE_MAP_CHANGED = "The map has changed since this clean, so its rooms can't be named."
MAX_ROW_NAMES = 4


def _group_day(ts, now):
    from django.utils import timezone

    def local(t):
        return timezone.localtime(datetime.datetime.fromtimestamp(t, datetime.UTC))

    start, days = local(ts), (local(now).date() - local(ts).date()).days
    if days == 0:
        return "Today"
    if days == 1:
        return "Yesterday"
    return start.strftime("%a, %b %d").replace(" 0", " ")


def _result(run, names, named):
    """``(verdict, text)``, worded exactly as on the Last clean card."""
    from . import history

    if run.verdict == history.COMPLETED:
        return "Completed"
    if run.verdict == history.FAILED:
        why = history.reason(run.error or 0)
        stop = names.get(run.stop) if named and run.stop is not None else None
        if why == "stuck" and stop:
            why = f"stuck in {stop}"
        return f"Didn't finish: {why}" if why else "Didn't finish"
    return "Stopped early"


def _names_now(conn):
    """``(snap, binding, {seg: name})`` from what the connection already holds (no robot call)."""
    snap, binding = conn.map_snapshot(), conn.binding
    names = {}
    if binding is not None:
        for seg, iot in binding.mapping.items():
            name = (binding.names or {}).get(str(iot))
            if name:
                names[seg] = name
    return snap, binding, names


def _run_rooms(run, snap, binding, names):
    """``(named, chips)``: chips ``[{seg, name, color, area}]`` for the rooms the run covered."""
    segs = run.segs if isinstance(run.segs, list) else None
    if run.map != "kept" or not segs:
        return False, []
    rec = {"hid": run.hid, "flag": run.map_flag, "begin": run.begin}
    named = _same_map(rec, snap, binding)
    chips = []
    for seg in segs:
        if named and seg in names:
            chips.append({"seg": seg, "name": names[seg], "color": colour(seg), "area": False})
        else:
            # On the same map a segment with no name is the robot's own unnamed area;
            # on another map nothing can be named (the row says so).
            chips.append({"seg": seg, "name": "Unnamed area" if named else "", "color": colour(seg), "area": named})
    chips.sort(key=lambda c: (c["area"], c["name"].lower()))
    return named, chips


def _rooms_text(run, named, chips, running):
    """Row line 3's rooms part, and its state: names | pending | loading | failed | none."""
    if run.map == "none":
        return None, "loading" if running else "pending"
    if run.map == "failed":
        return "Rooms not recorded", "failed"
    if not chips:
        return None, "none"
    if not named:
        n = len(chips)
        return f"{n} room (names unavailable)" if n == 1 else f"{n} rooms (names unavailable)", "names"
    known = [c["name"] for c in chips if not c["area"]]
    unnamed = len(chips) - len(known)
    parts = known + ([_unnamed(unnamed)] if unnamed else [])
    if len(parts) > MAX_ROW_NAMES:
        parts = parts[:MAX_ROW_NAMES - 1] + [f"{len(parts) - MAX_ROW_NAMES + 1} more"]
    return join_names(parts), "names"


def history_data(conn, admin, now=None):
    """The History tab, from the app's own store only: no robot or cloud call (#15)."""
    from . import history, runs

    now = time.time() if now is None else now
    out = {"admin": admin, "groups": [], "count": 0}
    if not connection.lan_granted():
        return dict(out, state="notready")
    account = store.account()
    robot = store.home_data()
    if not account or not robot or not account.get("duid"):
        return dict(out, state="signedout")
    out["state"] = "ok"
    out["reauth"] = bool(account.get("revoked"))
    job = conn.history_job.view() if conn.history_job is not None else {}
    running = bool(job.get("running"))
    out["job"] = {"running": running, "result": job.get("result"),
                  "updated": runs.now_text(job.get("ok_at"), now) if job.get("ok_at") else None}
    status = conn.status or {}
    out["needs_help"] = bool(status) and history.is_error(status)
    out["dock_attention"] = bool(dock.conditions(status))
    cleaning = bool(status.get("in_cleaning")) or status.get("state") in CLEANING
    out["cleaning"] = {"since": fmt_time(conn.job["started"]) if conn.job else None} if cleaning else None
    link = account.get("link")
    try:
        saved, sent = runs.read(store.duid_hash(robot["device"]["duid"]), link, now)
    except Exception:  # noqa: BLE001 - the store is unreadable: show the error state, never a 500
        saved, sent = [], []
        out["job"]["result"] = out["job"]["result"] or "error"
    labels = runs.start_labels(saved, sent)
    snap, binding, names = _names_now(conn)
    groups = []
    for run in saved:
        named, chips = _run_rooms(run, snap, binding, names)
        rooms, rooms_state = _rooms_text(run, named, chips, running)
        day, span = fmt_range(run.begin, run.end, now)
        minutes = round((run.duration or 0) / 60)
        meta = [f"{minutes} min" if minutes else None, card_area(run.area)]
        row = {"id": run.begin, "span": span, "verdict": run.verdict, "result": _result(run, names, named),
               "start": runs.start_of(run, labels.get(run.begin)), "rooms": rooms, "rooms_state": rooms_state,
               "meta": " · ".join(m for m in meta if m), "map": run.map,
               "head": f"{_group_day(run.begin, now)} · {span}", "chips": chips if named else [],
               "note": NOTE_MAP_CHANGED if run.map == "kept" and chips and not named else None}
        label = _group_day(run.begin, now)
        if not groups or groups[-1]["day"] != label:
            groups.append({"day": label, "rows": []})
        groups[-1]["rows"].append(row)
    out["groups"] = groups
    out["count"] = len(saved)
    return out


def history_map(conn, begin, now=None):
    """One saved run's drawing for its detail, or ``{"off": reason}``. Cache only."""
    from . import history, runs

    now = time.time() if now is None else now
    account, robot = store.account(), store.home_data()
    if not connection.lan_granted() or not account or not robot:
        return {"off": "signedout"}
    run = runs.read_one(store.duid_hash(robot["device"]["duid"]), account.get("link"), begin)
    if run is None or run.begin < runs.cutoff(now):
        return {"off": "gone"}
    if run.map == "none":
        return {"off": "pending"}
    if run.map != "kept" or not isinstance(run.drawing, dict):
        return {"off": "unavailable"}
    snap, binding, names = _names_now(conn)
    named, chips = _run_rooms(run, snap, binding, names)
    label = {c["seg"]: c for c in chips}
    data = dict(run.drawing)
    data["rooms"] = []
    for room in run.drawing.get("rooms") or []:
        chip = label.get(room.get("seg"))
        data["rooms"].append(dict(room, color=colour(room["seg"]), covered=chip is not None,
                                  name=(chip["name"] if chip and named else ""),
                                  kind="area" if chip and chip["area"] else "room", tap=False))
    data["end"] = ("stopped" if run.verdict == history.FAILED else "ended" if run.verdict == history.STOPPED
                   else None)
    data["id"] = run.begin
    data["named"] = named   # same map as now: the saved turn applies
    return data