"""The last clean, the overnight watch and the failure push (issue #11).

What the robot says about its runs:

* ``get_clean_summary`` lists the begin times of its last 20 runs; each one is
  also the run's record id.
* ``get_clean_record [id]`` gives one run: ``begin``, ``end``, ``complete``,
  ``error``, ``finish_reason``, ``start_type``... but no rooms.
* ``get_clean_record_map {"start_time": id}`` (over the cloud map channel)
  gives that run's map: block 11 lists the run's segment ids and block 8
  holds where the robot stopped. The header's map version says which map it
  was drawn on; it is named with today's room names only while that version
  is still the live map's.

How a run is judged (:func:`judge`): completed when ``complete=1`` and no
error; stopped early when there is no error and the finish reason is one of
the robot's "stopped by someone" codes; a failure in every other case,
unknown codes included.

Who gets told: the hub tile shows an unseen failure until someone marks it
seen or a later run completes. A phone push goes out only for a run this
process watched start from a healthy, idle robot, at most once per run
(a durable claim in /data, written before the hub is asked), and never for a
run that was already going when the app started.

Nothing here keeps room names: the state file holds ids and times only.
"""

import asyncio
import datetime
import gzip
import hashlib
import json
import logging
import os
import struct
import tempfile
import threading
import zlib
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from . import masks, schedule, store

_LOGGER = logging.getLogger(__name__)

STATE_FILE = "roborock-history.json"
SCHED_FILE = "roborock-schedule.json"   # the last Routine-list read (#14); 0.3.0 never opens it
STATE_VERSION = 1
MAX_STATE_BYTES = 64 * 1024

# start_type: 3 a timer schedule, 101 a routine in the Roborock app.
SCHEDULED = frozenset({3, 101})
TIMER_TYPES = frozenset({3})      # still learned when the Routine list is known (#14)
# finish_reason codes for "someone stopped it" (the library's manual_interrupt family).
MANUAL = frozenset({21, 29, 35, 36, 37, 43, 48, 49, 50, 60, 103})
# error codes where the robot can't move on by itself: "Stuck".
STUCK = frozenset({2, 3, 7, 8, 21})

COMPLETED, STOPPED, FAILED = "completed", "stopped", "failed"

LEARN_DAYS = 7
LEARN_MIN_DAYS = 3
LEARN_SLACK_MIN = 5
LEARN_MAX = 3
PRE_WAKE = 3 * 60            # wake this long before a learned start
CHECK_WAKE = 4 * 3600        # ...and this long after, to read the record
WATCH_AFTER = 30 * 60        # stay up this long after a learned start for it to begin
RUN_HORIZON = 4 * 3600       # no run hold past its start + this
HOLD_STEP = 15 * 60          # a run hold is moved on by this much...
HOLD_RENEW = 5 * 60          # ...on a fresh sample when less than this is left
RECORD_EVERY = 60            # after a run, look for its record this often...
RECORD_WAIT = 20 * 60        # ...for this long
RECORD_SLACK = 120           # robot clock vs hub clock when matching a run to its record
RECONCILE_EVERY = 3600
WOKEN_WITHIN = 10 * 60      # a start this soon after a due wake is logged as that wake
KEEP_IDS = 40
MAX_WAKES = 24             # learned wakes plus any whose cancel is still failing
MAX_CLAIMS = 16
SENT_WITHIN = 90           # a start the hub sent counts only if the run began this soon after (#15)

# The readiness check (#25; #23 had one fixed 8 PM check): one check per scheduled cloud run,
# at most one push per run.
DOCK_FILE = "roborock-dock.json"   # 0.4.2b1's night claim: still written, as a rollback marker only
CHECKS_FILE = "roborock-checks.json"   # per-run outcomes and claims; 0.4.2b1 never opens it
EVENING_HOUR = 20
MORNING_HOUR = 8                   # a cloud run up to this hour counts as "tonight's"
QUIET_FROM = 21                    # Automatic never checks in [21:00, 08:00): 20:00 instead
AUTO_BEFORE = 3 * 3600             # Automatic: this long before the run
CHECK_WINDOW = 30 * 60             # a check is decided in [check, check + 30 min] or recorded missed
CHECK_GRACE = 120                  # no fresh sample by check + this: skipped, robot unreachable
CHECK_DAYS = 8                     # how far ahead runs are planned
CHECK_KEEP = 2 * 86400             # an outcome is kept until its run is this far past
MAX_CHECKS = 64
OUTCOMES = ("clear", "warned", "skipped", "missed")
READY_WAKE = "ready"
EVENING_WAKE = "eve"               # 0.4.2b1's 8 PM wake: cancelled by the first reconcile
SAMPLE_FRESH = 90                  # connection.UNREACHABLE_AFTER: an older sample isn't "now"
OUTCOME_LOG = {"clear": "clear", "skipped": "skipped: robot unreachable", "missed": "missed, the app was asleep"}

_lock = threading.RLock()


async def db(fn, *args):
    """Run a database call off the loop (Django refuses sync DB access inside one)."""
    return await asyncio.to_thread(fn, *args)


# ---- records -------------------------------------------------------------------

@dataclass(frozen=True)
class Record:
    begin: int
    end: int
    duration: int
    area: int
    error: int
    complete: int
    finish: int
    start_type: int
    map_flag: int


def _int(value, default=0):
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def parse_record(result):
    """One ``get_clean_record`` reply as a :class:`Record`, or ``None``."""
    while isinstance(result, list) and result and isinstance(result[0], (list, dict)):
        result = result[0]
    if not isinstance(result, dict) or not isinstance(result.get("begin"), int):
        return None
    return Record(begin=result["begin"], end=_int(result.get("end")), duration=_int(result.get("duration")),
                  area=_int(result.get("area")), error=_int(result.get("error")),
                  complete=_int(result.get("complete")), finish=_int(result.get("finish_reason"), -1),
                  start_type=_int(result.get("start_type"), -1), map_flag=_int(result.get("map_flag"), -1))


def parse_summary(result):
    """Record ids (run begin times) from ``get_clean_summary``, oldest first."""
    if isinstance(result, list) and len(result) == 1 and isinstance(result[0], dict):
        result = result[0]
    if isinstance(result, dict):
        ids = result.get("records")
    elif isinstance(result, list) and len(result) > 3:
        ids = result[3]
    else:
        ids = None
    if not isinstance(ids, list):
        return []
    return sorted({i for i in ids if isinstance(i, int) and not isinstance(i, bool) and i > 0})


def judge(rec):
    if rec.complete == 1 and rec.error == 0:
        return COMPLETED
    if rec.error == 0 and rec.finish in MANUAL:
        return STOPPED
    return FAILED


def reason(error):
    """The app's own words for ``error`` ("main brush jammed"), or ``None``."""
    from . import ui

    if error in STUCK:
        return "stuck"
    text = ui.ERRORS.get(error)
    return text[:1].lower() + text[1:] if text else None


# ---- the record map -------------------------------------------------------------

RUN_ROOMS_BLOCK = 11


MAX_DRAWING = 96 * 1024


def parse_record_map(raw, parse_lock=None):
    """``{"segs", "hid", "stop", "drawing"}`` from a run's map, or ``None`` if unreadable.

    ``segs`` the run's segment ids (block 11), ``hid`` the map version in the
    header, ``stop`` the segment drawn where the robot stopped (or ``None``),
    ``drawing`` the run's own map as the page draws it, with its cleaning path
    (``None`` when it can't be drawn or is over :data:`MAX_DRAWING`).
    """
    if not isinstance(raw, (bytes, bytearray)):
        return None
    raw = bytes(raw)
    try:
        if raw[:2] == b"\x1f\x8b":
            raw = masks.bounded_gunzip(raw)
        header_len, _version, hid = masks.read_header(raw)
    except (masks.Unsupported, OSError, gzip.BadGzipFile, EOFError, zlib.error):
        return None
    segs, pos, count = None, header_len, 0
    while pos + 8 <= len(raw) and count < masks.LIMITS["blocks"]:
        kind, head, size = struct.unpack_from("<HHI", raw, pos)
        if head < 8 or pos + head + size > len(raw):
            break
        if kind == RUN_ROOMS_BLOCK and head >= 12:
            n, = struct.unpack_from("<I", raw, pos + 8)
            body = raw[pos + head:pos + head + size]
            if 0 < n <= 64 and n <= len(body):
                segs = sorted(set(body[:n]))
        pos += head + size
        count += 1
    stop, drawing = None, None
    try:
        if parse_lock is not None:
            with parse_lock:
                view = masks.parse(raw, path=True)
        else:
            view = masks.parse(raw, path=True)
        if view.robot is not None:
            stop = view.room_at(*view.robot)
        drawing = view.as_json()
        if len(json.dumps(drawing, separators=(",", ":"))) > MAX_DRAWING:
            drawing = None
    except masks.Unsupported:
        pass
    return {"segs": segs, "hid": hid, "stop": stop, "drawing": drawing}


# ---- the state file --------------------------------------------------------------

def _path():
    return store.data_dir() / STATE_FILE


def _empty(robot):
    # Exactly the 0.3.0 shape: 0.3.0's strict reader deletes a file with any other key,
    # so a rollback must still find this one valid (#14 A5). ``times`` are hub-local
    # minutes, kept so an older version still arms sensible wakes; the Routine
    # schedule itself lives in SCHED_FILE, which older versions never read.
    return {"v": STATE_VERSION, "robot": robot, "seen": [], "runs": {}, "last": None, "failure": None,
            "claim": None, "wakes": [], "times": []}


def _valid(value):
    if not isinstance(value, dict) or value.get("v") != STATE_VERSION or set(value) != set(_empty(None)):
        return False
    return (isinstance(value["seen"], list) and all(isinstance(i, int) for i in value["seen"])
            and isinstance(value["runs"], dict) and isinstance(value["wakes"], list)
            and all(isinstance(k, str) for k in value["wakes"]) and isinstance(value["times"], list)
            and all(isinstance(m, int) and 0 <= m < 1440 for m in value["times"])
            and (value["last"] is None or isinstance(value["last"], dict))
            and (value["failure"] is None or isinstance(value["failure"], dict))
            and (value["claim"] is None or isinstance(value["claim"], dict)))


def _read_raw():
    path = _path()
    try:
        if path.stat().st_size > MAX_STATE_BYTES:
            raise ValueError("too large")
        value = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, UnicodeDecodeError):
        _unlink()
        return None
    if not _valid(value):
        _unlink()
        return None
    return value


def _unlink():
    try:
        _path().unlink()
    except OSError:
        pass


# ---- the Routine schedule file ---------------------------------------------------

def _sched_path():
    return store.data_dir() / SCHED_FILE


def _unlink_sched():
    try:
        _sched_path().unlink()
    except OSError:
        pass


def load_sched(robot):
    """The last Routine-list read for ``robot`` (``{"at", "starts"}``), or ``None``."""
    with _lock:
        try:
            path = _sched_path()
            if path.stat().st_size > MAX_STATE_BYTES:
                raise ValueError("too large")
            value = json.loads(path.read_text("utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, UnicodeDecodeError):
            _unlink_sched()
            return None
        if not (isinstance(value, dict) and value.get("v") == 1 and isinstance(value.get("at"), int)
                and isinstance(value.get("starts"), list) and len(value["starts"]) <= schedule.MAX_TIMES
                and all(schedule.valid_start(s) for s in value["starts"])):
            _unlink_sched()
            return None
        if value.get("robot") != robot:
            return None
        return {"at": value["at"], "starts": value["starts"]}


def save_sched(robot, sched):
    _write(_sched_path(), {"v": 1, "robot": robot, "at": sched["at"], "starts": sched["starts"]})


# ---- the evening dock claim (#23) ----------------------------------------------------

CLAIM_STATES = ("open", "sent", "uncertain")


def _dock_path():
    return store.data_dir() / DOCK_FILE


def _unlink_dock():
    try:
        _dock_path().unlink()
    except OSError:
        pass


def load_dock_claim(robot):
    """The night (``YYYY-MM-DD``) a dock push was last claimed for ``robot``, or ``None``.

    Open, sent and uncertain all count: a push that may have gone out is never repeated.
    """
    with _lock:
        try:
            path = _dock_path()
            if path.stat().st_size > 4096:
                raise ValueError("too large")
            value = json.loads(path.read_text("utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, UnicodeDecodeError):
            _unlink_dock()
            return None
        if not (isinstance(value, dict) and value.get("v") == 1 and isinstance(value.get("night"), str)
                and value.get("state") in CLAIM_STATES):
            _unlink_dock()
            return None
        if value.get("robot") != robot:
            return None
        return value["night"]


def save_dock_claim(robot, night, state):
    _write(_dock_path(), {"v": 1, "robot": robot, "night": night, "state": state})


# ---- the readiness checks file (#25) -------------------------------------------------

def _checks_path():
    return store.data_dir() / CHECKS_FILE


def _unlink_checks():
    try:
        _checks_path().unlink()
    except OSError:
        pass


def link_hash(link):
    """What the checks file keeps of the History link token: a short hash, never the token."""
    return hashlib.sha256((link or "").encode()).hexdigest()[:16]


def _empty_checks(robot, link):
    return {"v": 1, "robot": robot, "link": link, "runs": {}, "last": None}


def _valid_entry(key, entry):
    return (isinstance(key, str) and key.isdigit() and isinstance(entry, dict)
            and isinstance(entry.get("check"), int) and entry.get("outcome") in OUTCOMES + (None,)
            and entry.get("claim") in CLAIM_STATES + (None,))


def load_checks(robot, link):
    """``{"v", "robot", "link", "runs", "last"}`` for this robot and link; a fresh one otherwise.

    Another robot's or another link's file (a sign-out on a version that didn't
    know this file, then a new sign-in) is ignored and replaced on the next write.
    """
    with _lock:
        try:
            path = _checks_path()
            if path.stat().st_size > MAX_STATE_BYTES:
                raise ValueError("too large")
            value = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return _empty_checks(robot, link)
    if not (isinstance(value, dict) and value.get("v") == 1 and value.get("robot") == robot
            and value.get("link") == link and isinstance(value.get("runs"), dict)
            and (value.get("last") is None or isinstance(value.get("last"), dict))):
        return _empty_checks(robot, link)
    runs = {k: {"check": e["check"], "outcome": e.get("outcome"), "claim": e.get("claim")}
            for k, e in value["runs"].items() if _valid_entry(k, e)}
    return {"v": 1, "robot": robot, "link": link, "runs": runs, "last": value.get("last")}


def prune_checks(checks, now):
    runs = {k: e for k, e in checks["runs"].items() if int(k) + CHECK_KEEP > now}
    keep = sorted(runs, key=int)[-MAX_CHECKS:]
    checks["runs"] = {k: runs[k] for k in keep}
    return checks


def save_checks(checks):
    _write(_checks_path(), checks)


def last_check(robot, link):
    """The last decided check for the Settings card, or ``None`` (any thread, read-only)."""
    return load_checks(robot, link_hash(link)).get("last")


def load(robot):
    """The state for ``robot`` (a duid hash); a fresh one when missing, corrupt or another robot's.

    Another robot's wakes are cancelled first: they would only wake the app for
    nothing. Any whose cancel fails stay listed in the new state, to be retried.
    """
    with _lock:
        value = _read_raw()
        if value is not None and value.get("robot") != robot:
            left = _cancel_all(value)
            value = _empty(robot)
            value["wakes"] = left[:MAX_WAKES]
        return value or _empty(robot)


def claims_of(state):
    """``{run id or "rec:" record id: "open" | "sent" | "uncertain"}``: what a push was claimed for."""
    claim = state.get("claim") or {}
    return {k: v for k, v in claim.items()
            if isinstance(k, str) and k.removeprefix("rec:").isdigit() and isinstance(v, str)}


def save(state):
    _write(_path(), state)


def _write(path, value):
    directory = store.data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with _lock:
        text = json.dumps(value, separators=(",", ":"), sort_keys=True)
        if len(text) > MAX_STATE_BYTES:
            raise ValueError("history state too large")
        fd, tmp = tempfile.mkstemp(prefix=".rr-hist-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def peek(robot):
    """Read-only for the tile and the page: never writes or cancels anything."""
    with _lock:
        value = _read_raw()
    return value if value is not None and value.get("robot") == robot else _empty(robot)


def _cancel_all(value):
    """Cancel every wake and hold ``value`` lists; returns the wake keys whose cancel failed."""
    from bdh_sdk import lifecycle

    left = []
    for key in list(value.get("wakes") or []):
        try:
            lifecycle.cancel_wake(key)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Roborock: couldn't cancel wake %s: %s", key, type(err).__name__)
            left.append(key)
    _release_holds()
    return left


def _release_holds():
    from bdh_sdk import lifecycle

    for key in ("run", "watch", "check"):
        try:
            lifecycle.release(key)
        except Exception:  # noqa: BLE001
            pass


def forget():
    """Sign-out, unlink or another robot: cancel every wake and hold, delete the file.

    If a cancel fails, only those wake keys are kept (no robot, no runs), so
    the next start cancels them instead of losing track of them.
    """
    with _lock:
        value = _read_raw()
        left = _cancel_all(value) if value is not None else []
        if value is None:
            _release_holds()          # a first catch-up may hold the app before any state is written
        _unlink()
        _unlink_sched()
        _unlink_dock()
        _unlink_checks()
        if left:
            tomb = _empty(None)
            tomb["wakes"] = left[:MAX_WAKES]
            try:
                save(tomb)
            except (OSError, ValueError):
                pass


def summary_of(rec, verdict, rmap=None):
    """What the state keeps about one run (ids and numbers only)."""
    return {"begin": rec.begin, "end": rec.end, "duration": rec.duration, "area": rec.area,
            "error": rec.error, "finish": rec.finish, "verdict": verdict, "flag": rec.map_flag,
            "segs": (rmap or {}).get("segs"), "stop": (rmap or {}).get("stop"), "hid": (rmap or {}).get("hid")}


def apply(state, rec, rmap=None):
    """Fold one newly seen run into ``state`` (in time order). Returns its verdict."""
    verdict = judge(rec)
    entry = summary_of(rec, verdict, rmap)
    last = state.get("last")
    if last is None or rec.begin >= last.get("begin", 0):
        state["last"] = entry
    if verdict == FAILED:
        state["failure"] = dict(entry, acked=False)
    elif verdict == COMPLETED:
        failure = state.get("failure")
        if failure is None or failure.get("begin", 0) <= rec.begin:
            state["failure"] = None
    seen = set(state["seen"]) | {rec.begin}
    state["seen"] = sorted(seen)[-KEEP_IDS:]
    _LOGGER.info("Roborock: judged the run of %s: %s (error %s, finish %s)",
                 _local(rec.begin).strftime("%Y-%m-%d %H:%M"), verdict, rec.error, rec.finish)
    return verdict


def remember_run(state, rec):
    """Keep ``start_type`` per run id for learning the schedule (last 20 only)."""
    runs = dict(state.get("runs") or {})
    runs[str(rec.begin)] = rec.start_type
    state["runs"] = {k: runs[k] for k in sorted(runs, key=int)[-20:]}


# ---- learning when the robot runs by itself -----------------------------------

def _local(ts):
    from django.utils import timezone

    return timezone.localtime(datetime.datetime.fromtimestamp(ts, datetime.UTC))


def learn_times(runs, now, types=SCHEDULED):
    """Minutes of the day (local) the robot starts by itself on ≥3 of the last 7 days (≤3)."""
    points = []
    for rid, start_type in runs.items():
        try:
            begin = int(rid)
        except ValueError:
            continue
        if start_type not in types or begin < now - LEARN_DAYS * 86400 or begin > now:
            continue
        moment = _local(begin)
        points.append((moment.hour * 60 + moment.minute, moment.date()))
    clusters = []
    for minute, day in sorted(points):
        for cluster in clusters:
            if abs(minute - cluster[0]) <= LEARN_SLACK_MIN:
                cluster[1].append((minute, day))
                break
        else:
            clusters.append((minute, [(minute, day)]))
    found = []
    for _anchor, members in clusters:
        days = {day for _, day in members}
        if len(days) >= LEARN_MIN_DAYS:
            minutes = sorted(m for m, _ in members)
            found.append((len(days), minutes[len(minutes) // 2]))
    found.sort(key=lambda f: (-f[0], f[1]))
    return sorted(m for _, m in found[:LEARN_MAX])


def _hub_zone():
    from django.utils import timezone

    return timezone.get_current_timezone()


def _start(item):
    """A start as ``{"tz", "h", "m", "days"}`` (weekdays Monday 0, in ``tz``; ``None`` = the hub's).

    A plain minute of the day is a learned start: hub-local, every day.
    """
    if isinstance(item, dict):
        return item
    return {"tz": None, "h": item // 60, "m": item % 60, "days": list(range(7))}


def _zone(name):
    if name:
        try:
            return ZoneInfo(name)
        except Exception:  # noqa: BLE001 - unknown zone: the hub's
            pass
    return _hub_zone()


def start_key(item):
    """``HHMM`` for a hub-zone start (the 0.3.0 keys), ``HHMM-<zone hash>`` for any other zone."""
    s = _start(item)
    tag = f"{s['h']:02d}{s['m']:02d}"
    if s["tz"] and s["tz"] != getattr(_hub_zone(), "key", None):
        tag += "-" + hashlib.sha1(s["tz"].encode()).hexdigest()[:6]
    return tag


def occurrences(item, now, span=(-1, 0, 1)):
    """Epoch seconds of a start on its own weekdays, in its own zone, around ``now``.

    Wake and watch offsets are added to these in **elapsed** seconds, never on
    the wall clock: on the night clocks go back, 02:00 less three minutes is the
    second 01:57, not the first one an hour earlier (#14 A4). Each start keeps
    its own zone, so a Routine in a zone that changes offset on another date
    than the hub's still lands right without a new cloud read.
    """
    s = _start(item)
    tz = _zone(s["tz"])
    today = datetime.datetime.fromtimestamp(now, tz).date()
    out = []
    for delta in span:
        day = today + datetime.timedelta(days=delta)
        if day.weekday() in s["days"]:
            out.append(datetime.datetime(day.year, day.month, day.day, s["h"], s["m"], tzinfo=tz).timestamp())
    return out


def next_at(item, offset, now):
    """The next occurrence + ``offset`` seconds after ``now`` (an aware UTC datetime), or ``None``."""
    for t in occurrences(item, now, span=range(-1, 9)):
        if t + offset > now:
            return datetime.datetime.fromtimestamp(t + offset, datetime.UTC)
    return None


WAKE_OFFSETS = (("pre", -PRE_WAKE), ("check", CHECK_WAKE))


def wake_plan(starts, now):
    """``{key: aware datetime}`` for every scheduled start: a wake before it and one after."""
    plan = {}
    for item in starts:
        for kind, offset in WAKE_OFFSETS:
            at = next_at(item, offset, now)
            if at is not None:
                plan[f"{kind}:{start_key(item)}"] = at
    return plan


def woken_by(keys, starts, now, within=WOKEN_WITHIN):
    """The wake key in ``keys`` that was due in the last ``within`` seconds, else ``None``."""
    for item in starts:
        for kind, offset in WAKE_OFFSETS:
            key = f"{kind}:{start_key(item)}"
            if key not in keys:
                continue
            at = next_at(item, offset, now - within)
            if at is not None and at.timestamp() <= now:
                return key
    return None


def watch_window(starts, now):
    """``(start, end)`` epoch seconds of the scheduled start window ``now`` is in, or ``None``."""
    for item in starts:
        for t in occurrences(item, now):
            if t - PRE_WAKE <= now < t + WATCH_AFTER:
                return t - PRE_WAKE, t + WATCH_AFTER
    return None


def effective_starts(sched, runs, now):
    """The cloud Routines when read once, plus learned robot timers; else everything learned.

    Robot timers (``start_type`` 3) aren't Routines, so they are still learned
    next to the cloud list. Starts at the same time in the same zone merge
    their weekdays.
    """
    hub = getattr(_hub_zone(), "key", None)
    learned = learn_times(runs, now, types=TIMER_TYPES if sched else SCHEDULED)
    merged = {}
    for s in list((sched or {}).get("starts") or []) + [_start(m) for m in learned]:
        tz = None if s["tz"] in (None, hub) else s["tz"]
        merged.setdefault((tz or "", s["h"], s["m"]), set()).update(s["days"])
    return [{"tz": tz or None, "h": h, "m": m, "days": sorted(days)}
            for (tz, h, m), days in sorted(merged.items())]


def hub_minutes(starts, now):
    """Hub-local minutes of the next occurrence of each start: ``times`` in the 0.3.0 file."""
    out = set()
    for item in starts:
        at = next_at(item, 0, now)
        if at is not None:
            local = at.astimezone(_hub_zone())
            out.add(local.hour * 60 + local.minute)
    return sorted(out)


# ---- the evening dock check (#23) -------------------------------------------------

def _evening_bounds(day):
    """``(20:00 on day, 08:00 the next day)`` as epoch seconds, hub time (DST-aware)."""
    tz = _hub_zone()
    nxt = day + datetime.timedelta(days=1)
    start = datetime.datetime(day.year, day.month, day.day, EVENING_HOUR, tzinfo=tz).timestamp()
    end = datetime.datetime(nxt.year, nxt.month, nxt.day, MORNING_HOUR, tzinfo=tz).timestamp()
    return start, end


def current_evening(now):
    """The evening ``now`` belongs to: ``{"night", "start", "end"}``, or ``None`` in the daytime.

    20:00–24:00 is tonight's; 00:00–08:00 is still the evening before's.
    """
    local = datetime.datetime.fromtimestamp(now, _hub_zone())
    if local.hour >= EVENING_HOUR:
        day = local.date()
    elif local.hour < MORNING_HOUR:
        day = local.date() - datetime.timedelta(days=1)
    else:
        return None
    start, end = _evening_bounds(day)
    return {"night": day.isoformat(), "start": start, "end": end}


def cloud_run(starts, after, until):
    """The first cloud occurrence ``t`` with ``after < t <= until`` (each start in its own zone), or ``None``."""
    best = None
    days = int(max(0, until - after) // 86400) + 2
    for item in starts or []:
        for t in occurrences(item, after, span=range(-1, days + 1)):
            if after < t <= until and (best is None or t < best):
                best = t
    return best


def cloud_starts(sched):
    """The Routine starts the readiness check may use: the last saved list, of any age. Never learned."""
    return list((sched or {}).get("starts") or [])


def cloud_runs(starts, now, days=CHECK_DAYS):
    """Every cloud run instant in ``(now, now + days]``, sorted, each start in its own zone."""
    out = set()
    for item in starts or []:
        for t in occurrences(item, now, span=range(-1, days + 2)):
            if now < t <= now + days * 86400:
                out.add(int(t))
    return sorted(out)


def _local_instant(day, minutes, tz):
    """``minutes`` past midnight on ``day`` in ``tz`` as epoch seconds, resolved with fold=0.

    A repeated wall time (the night clocks go back) is its first occurrence; a
    missing one (the night they go forward) is the instant just after the gap:
    2:30 on spring-forward night is 3:30 daylight time. Cloud runs are built the
    same way (:func:`occurrences`), so both sides follow one rule.
    """
    return int(datetime.datetime(day.year, day.month, day.day, minutes // 60, minutes % 60, tzinfo=tz).timestamp())


def quiet(t):
    """Automatic's quiet hours, [21:00, 08:00) hub time: no check is timed, nor any push sent, in them."""
    hour = datetime.datetime.fromtimestamp(t, _hub_zone()).hour
    return hour >= QUIET_FROM or hour < MORNING_HOUR


def check_auto(t):
    """Automatic: 3 h before the run (elapsed time); 20:00 the evening before when that is quiet.

    Quiet is [21:00, 08:00) hub time: 21:00–24:00 moves to 20:00 the same
    date, 00:00–08:00 to 20:00 the date before. 08:00 itself isn't quiet.
    """
    tz = _hub_zone()
    c = int(t) - AUTO_BEFORE
    local = datetime.datetime.fromtimestamp(c, tz)
    if local.hour >= QUIET_FROM:
        return _local_instant(local.date(), EVENING_HOUR * 60, tz)
    if local.hour < MORNING_HOUR:
        return _local_instant(local.date() - datetime.timedelta(days=1), EVENING_HOUR * 60, tz)
    return c


def check_fixed(t, minutes):
    """At a set time: the last hub-local ``minutes`` strictly before the run (so ≤ 25 h before it)."""
    tz = _hub_zone()
    day = datetime.datetime.fromtimestamp(t, tz).date()
    best = None
    for delta in range(3):
        at = _local_instant(day - datetime.timedelta(days=delta), minutes, tz)
        if at < t and (best is None or at > best):
            best = at
    return best


def check_time(t, setting):
    return check_fixed(t, setting["at"]) if setting.get("mode") == "fixed" else check_auto(t)


def plan_checks(starts, setting, now):
    """``[(check, [runs])]`` sorted: runs that share a check time are one check (and one push)."""
    groups = {}
    for t in cloud_runs(starts, now):
        groups.setdefault(check_time(t, setting), []).append(t)
    return sorted((c, sorted(runs)) for c, runs in groups.items())


# ---- push copy -------------------------------------------------------------------

def push_text(kind, at, error):
    """(title, body) for a push. ``kind`` is "live" or "record". No room names, ever."""
    from . import ui

    when = ui.fmt_time(at)
    why = reason(error)
    if kind == "live" and error in STUCK:
        return ("Robot is stuck",
                f"It stopped at {when} and needs a hand. Open the app to see where it is on the map.")
    if kind == "live":
        if why:
            return "Robot needs help", f"It stopped at {when}: {why}. Open the app for details."
        return "Robot needs help", f"It stopped at {when}. Open the app for details."
    if why:
        return "Clean didn't finish", f"It stopped at {when}: {why}. Open the app for details."
    return "Clean didn't finish", f"It stopped at {when} before finishing. Open the app for details."


PUSH_CLICK = "/?show=last"


# ---- the watcher -------------------------------------------------------------------

def is_error(status):
    from . import ui

    return bool(status.get("error_code")) or status.get("state") in ui.ERROR


def is_healthy(status):
    """At rest with no job and no error: the baseline a watched run must start from."""
    from . import connection

    return (not is_error(status) and not status.get("in_cleaning")
            and status.get("state") in connection.START_STATES)


def is_start(status):
    """A clean has begun: an open job or a cleaning state. Error, wash or return alone never is."""
    from . import connection

    return bool(status.get("in_cleaning")) or status.get("state") in connection.CLEANING_STATES


def is_over(status):
    """The run is over: back at rest, no job, no error."""
    return is_healthy(status)


class Watcher:
    """Follows runs for one connection. ``on_status`` on every sample, ``tick`` once per poll.

    ``reader`` has ``summary()``, ``record(id)`` and ``record_map(id)``
    coroutines (the connection's guarded reads). Hub calls (holds, wakes,
    the push) go through ``hub`` (``bdh_sdk.lifecycle`` and ``bdh_sdk.notify``
    by default) on a worker thread.
    """

    def __init__(self, robot, reader, clock, parse_lock=None, lifecycle=None, notify=None, rows=None, link=None):
        from bdh_sdk import lifecycle as _lifecycle
        from bdh_sdk import notify as _notify

        self.robot = robot
        self.rows = rows              # runs.Rows: the History tab's saved runs (#15), or None
        # One catch-up at a time: the watcher's own, or the History job's (which waits for it).
        self.catch_lock = asyncio.Lock()
        self.sent_pending = None      # (via, at): the robot just said yes to a start from the hub
        self.reader = reader
        self.clock = clock
        self.parse_lock = parse_lock
        self.lifecycle = lifecycle or _lifecycle
        self.notify = notify or _notify
        self.state = load(robot)
        self.baseline = False         # a healthy sample seen in this process
        self.run = None               # {"first", "eligible", "live_error"}
        self.endings = []             # runs over, each waiting for its own record: run + {"at", "next"}
        self.recent = []              # (record, verdict) read in this process, for matching endings
        self.episode = None           # {"start", "error"} while the robot is in error
        self.hold_until = None
        self.watch_until = None
        self.caught_up = False
        self.catch_next = 0
        self.catch_until = None       # an incomplete catch-up is retried until then
        self.check_held = False       # ...under a fixed lease, so an idle stop can't cut it short
        self.reconciled_at = None
        self._pending = []            # hub calls on_status queued for the next tick
        self.sched_tried = None       # last Routine-list read in this process (start, then page opens)
        self.sched_due = True         # read once at start: a scheduled wake starts the process
        self.sched = load_sched(robot)
        self.starts = effective_starts(self.sched, self.state["runs"], clock())
        self.dock_sample = None       # (status subset, at) from the last successful get_status (#23)
        self.checks = load_checks(robot, link_hash(link))   # per-run readiness outcomes and claims (#25)
        self.ready_at = None          # the instant the "ready" wake was last armed for (None = not wanted)
        # The minutes the last process armed name its wakes even before anything is relearned.
        woken = woken_by(self.state["wakes"], self.starts or self.state["times"], clock())
        if woken:
            _LOGGER.info("Roborock: started by the scheduled wake %s", woken)

    # -- samples (loop thread) --

    def on_status(self, status, now):
        from . import dock

        # Only a status the robot just sent: the evening check never acts on the cache.
        self.dock_sample = ({k: status.get(k) for k in ("state", "error_code", "charge_status") + dock.FIELDS},
                            now)
        error = is_error(status)
        if error:
            if self.episode is None:
                self.episode = {"start": now, "error": status.get("error_code") or 0}
        else:
            self.episode = None
        run = self.run
        if run is None:
            if is_start(status):
                self.run = {"first": int(now), "eligible": self.baseline, "live_error": False}
                self._pending.append(("run_start", None))
                sent, self.sent_pending = self.sent_pending, None
                if sent is not None and 0 <= now - sent[1] <= SENT_WITHIN:
                    self._pending.append(("sent", (sent[0], int(now))))
            elif is_healthy(status):
                self.baseline = True
            return
        self._pending.append(("sample", None))
        if error and not run["live_error"]:
            run["live_error"] = True
            # Tied to this run: a later run can't take its push.
            self._pending.append(("live_error", (run, self.episode["start"], self.episode["error"])))
        if is_over(status):
            run.update(at=now, next=now)
            self.endings.append(run)
            self.run = None
            self.baseline = True
            self._pending.append(("run_end", run))

    # -- the hub (worker thread) --

    async def _hub_ok(self, fn, *args, **kwargs):
        try:
            return True, await asyncio.to_thread(fn, *args, **kwargs)
        except Exception as err:  # noqa: BLE001 - the watch carries on without the hub
            _LOGGER.warning("Roborock: hub call %s failed: %s", getattr(fn, "__name__", "?"), type(err).__name__)
            return False, None

    async def _hub(self, fn, *args, **kwargs):
        return (await self._hub_ok(fn, *args, **kwargs))[1]

    def _at(self, ts):
        return datetime.datetime.fromtimestamp(ts, datetime.UTC)

    def _save(self):
        try:
            save(self.state)
            return True
        except (OSError, ValueError) as err:
            _LOGGER.warning("Roborock: couldn't save the run history: %s", type(err).__name__)
            return False

    def want_schedule(self, now):
        """A page opened: read the Routine list once if the last read is old (any thread)."""
        if self.sched_tried is None or now - self.sched_tried >= schedule.STALE_AFTER:
            self.sched_due = True

    async def _read_schedule(self, now):
        self.sched_due = False
        self.sched_tried = now
        try:
            starts = await self.reader.schedule()
        except Exception as err:  # noqa: BLE001 - keep what we have (cloud or learned)
            _LOGGER.info("Roborock: routine list unavailable (%s); keeping the %s schedule",
                         type(err).__name__, "routine" if self.sched else "learned")
            return
        before = cloud_starts(self.sched)
        self.sched = {"at": int(now), "starts": starts}
        try:
            save_sched(self.robot, self.sched)
        except (OSError, ValueError) as err:
            _LOGGER.warning("Roborock: couldn't save the routine schedule: %s", type(err).__name__)
        self._apply_times(now)
        if cloud_starts(self.sched) != before:
            # The readiness wake follows the Routine list alone (#23, #25): re-arm or cancel it now,
            # even when the merged starts didn't change (a Routine at a learned time).
            self.reconciled_at = None
        self._save()
        # Every good read says so, changed or not: counts and wake keys only, never Routine names.
        _LOGGER.info("Roborock: routine list read: %d start(s); wakes %s", len(starts),
                     ", ".join(sorted(wake_plan(self.starts, now))) or "none")

    def _apply_times(self, now):
        starts = effective_starts(self.sched, self.state["runs"], now)
        if starts != self.starts:
            self.starts = starts
            self.reconciled_at = None             # re-arm now; stale keys are cancelled
            _LOGGER.info("Roborock: schedule is now %d start(s) from the %s",
                         len(starts), "routines" if self.sched else "learned runs")
        self.state["times"] = hub_minutes(self.starts, now)

    # -- one poll (loop thread) --

    async def tick(self):
        now = self.clock()
        if self.sched_due:
            await self._read_schedule(now)
        await self._readiness(self.clock())
        pending, self._pending = self._pending, []
        for what, arg in pending:
            if what == "run_start":
                await self._run_hold(now, start=True)
                if self.watch_until is not None:
                    self.watch_until = None
                    await self._hub(self.lifecycle.release, "watch")
            elif what == "sample" and self.run is not None:
                await self._run_hold(now)
            elif what == "live_error":
                await self._push(arg[0], "live", arg[1], arg[2])
            elif what == "sent" and self.rows is not None:
                await db(self.rows.add_sent, arg[0], arg[1])
        for ending in list(self.endings):
            await self._end_hold(ending, now)     # retried every poll until the broker takes it
        if not self.caught_up and now >= self.catch_next:
            if self.catch_until is None:
                self.catch_until = now + RECORD_WAIT
            done = await self.catch_up()
            self.caught_up = (done and not self._unrecorded(now)) or now >= self.catch_until
            self.catch_next = now + RECORD_EVERY
            if not self.caught_up and not self.check_held:
                lease = min(self.catch_until + RECORD_EVERY, now + RUN_HORIZON)
                self.check_held, _ = await self._hub_ok(
                    self.lifecycle.hold, "check", self._at(lease), "reading a scheduled clean")
            elif self.caught_up and self.check_held:
                self.check_held = False
                await self._hub(self.lifecycle.release, "check")
        if self.endings and (self.recent or now >= min(e["next"] for e in self.endings)):
            await self._record_wait(now)
        if self.run is None and not self.endings:
            await self._watch(now)
        if self.reconciled_at is None or now - self.reconciled_at >= RECONCILE_EVERY:
            await self.reconcile(now)

    def _unrecorded(self, now):
        """A learned start has passed with no record from it yet: keep looking (bounded by the caller)."""
        newest = max(self.state["seen"], default=0)
        for item in self.starts:
            for t in occurrences(item, now):
                if t + WATCH_AFTER <= now <= t + CHECK_WAKE + RECORD_WAIT and newest < t - PRE_WAKE:
                    return True
        return False

    async def _hold(self, until, now, why):
        """Move the run hold on to ``until``; never shortens it. False when the broker didn't take it."""
        if until <= now or (self.hold_until is not None and until <= self.hold_until):
            return True
        ok, _ = await self._hub_ok(self.lifecycle.hold, "run", self._at(until), why)
        if ok:
            self.hold_until = until
        return ok

    async def _run_hold(self, now, start=False):
        cap = (self.run or {}).get("first", now) + RUN_HORIZON
        if start or self.hold_until is None or self.hold_until <= now:
            until = min(now + HOLD_STEP, cap)
        elif self.hold_until - now < HOLD_RENEW:
            until = min(self.hold_until + HOLD_STEP, cap)
        else:
            return
        await self._hold(until, now, "watching a clean")

    async def _end_hold(self, ending, now):
        """Keep the app up for the final record's wait, never past the run's own horizon."""
        until = min(ending["at"] + RECORD_WAIT + RECORD_EVERY, ending["first"] + RUN_HORIZON)
        await self._hold(until, now, "reading the last clean")

    async def _release_run(self):
        if self.hold_until is not None and self.run is None and not self.endings:
            self.hold_until = None
            await self._hub(self.lifecycle.release, "run")

    async def _watch(self, now):
        window = watch_window(self.starts, now)
        if window is None or self.watch_until == window[1]:
            return
        self.watch_until = window[1]
        await self._hub(self.lifecycle.hold, "watch", self._at(window[1]), "a scheduled clean is due")

    async def reconcile(self, now):
        """Arm the wakes for the learned starts and the next readiness check; cancel any the state
        lists that aren't wanted (0.4.2b1's ``eve`` among them).

        A wake whose cancel failed stays on the list and is tried again, so no
        key is ever forgotten while it can still fire.
        """
        self.reconciled_at = now
        plan = wake_plan(self.starts, now)
        ready_at = self._next_ready(now)
        self.ready_at = ready_at
        failed = []
        for key in sorted(set(self.state["wakes"]) - set(plan) - ({READY_WAKE} if ready_at else set())):
            ok, _ = await self._hub_ok(self.lifecycle.cancel_wake, key)
            if not ok:
                failed.append(key)
        for key, at in sorted(plan.items()):
            await self._hub(self.lifecycle.wake_at, key, at, "check on a scheduled clean")
        armed = []
        if ready_at is not None:
            ok, _ = await self._hub_ok(self.lifecycle.wake_at, READY_WAKE, self._at(ready_at),
                                       "check the robot can run a scheduled clean")
            # Listed even when the arm failed: a wake the broker may hold is never forgotten.
            armed = [READY_WAKE]
            if not ok:
                failed.append(READY_WAKE)
        if failed:
            self.reconciled_at = now - RECONCILE_EVERY + RECORD_EVERY    # try again soon
        # The readiness wake (and a stuck 0.4.2b1 one) first, so the cap never drops it.
        first = {READY_WAKE, EVENING_WAKE}
        wakes = sorted(set(armed) | (set(failed) & first), reverse=True)
        wakes += sorted((set(plan) | set(failed)) - first)
        wakes = wakes[:MAX_WAKES]
        if wakes != self.state["wakes"]:
            self.state["wakes"] = wakes
            self._save()

    # -- the readiness check (#25) --

    def _ready_plan(self, now):
        """``(setting, [(check, runs with no outcome yet)])``; no checks while the warning is off."""
        from . import ready

        setting = ready.load()
        if not setting["warn"]:
            return setting, []
        done = self.checks["runs"]
        out = []
        for check, runs in plan_checks(cloud_starts(self.sched), setting, now):
            pending = [t for t in runs if (done.get(str(t)) or {}).get("outcome") is None]
            if pending:
                out.append((check, pending))
        return setting, out

    def _next_ready(self, now):
        """When the "ready" wake should fire: the next check still to do, or ``None``."""
        _, plan = self._ready_plan(now)
        return next((check for check, _ in plan if check > now), None)

    async def offline_tick(self):
        """A poll with no channel: decide a due check (skipped, robot unreachable) and keep the wakes.

        It talks to the hub broker only (wakes), never the robot: no new reads.
        """
        now = self.clock()
        await self._readiness(now)
        if self.reconciled_at is None or now - self.reconciled_at >= RECONCILE_EVERY:
            await self.reconcile(now)

    async def _readiness(self, now):
        """Decide each due check once: clear, warned (one push), skipped or missed (#25).

        A check is decided at the first tick in [check, check + 30 min]: on a
        sample the robot sent at or after the check time, at most
        :data:`SAMPLE_FRESH` old; with none by check + :data:`CHECK_GRACE`, it is
        skipped (no push). A first tick after the window records it missed.
        Every outcome is kept per run, so a restart never checks a run twice.
        """
        setting, plan = self._ready_plan(now)
        for check, runs in plan:
            if check > now:
                break
            if check < setting["since"]:
                # A settings change applies to later checks only: one timed before it never was due.
                continue
            if now > check + CHECK_WINDOW:
                self._decide(check, runs, now, "missed")
                continue
            await self._check(check, runs, now, setting)
        if self._next_ready(now) != self.ready_at:
            self.reconciled_at = None             # re-arm (or cancel) "ready" in this same tick

    async def _check(self, check, runs, now, setting):
        from . import dock, ui

        sample = self.dock_sample
        if sample is None or sample[1] < check or now - sample[1] > SAMPLE_FRESH:
            if now >= check + CHECK_GRACE:
                self._decide(check, runs, now, "skipped")
            return                                 # a failed read before the grace: still pending
        status = sample[0]
        rows = dock.blocking(status)
        robot_error = is_error(status) and ui.on_dock(status)
        if not rows and not robot_error:
            self._decide(check, runs, now, "clear")
            return
        if setting.get("mode") != "fixed" and quiet(now):
            # Automatic never pushes in quiet hours, even when the check itself ran late.
            # A set time is the admin's own choice, so it sends whenever it is.
            self._decide(check, runs, now, "missed", quiet_hours=True)
            return
        await self._warn(check, runs, now, status, rows)

    def _last(self, now, run, result, n=0, what=None):
        self.checks["last"] = {"at": int(now), "run": int(run), "result": result, "n": n, "what": what}

    def _save_checks(self, now):
        try:
            save_checks(prune_checks(self.checks, now))
            return True
        except (OSError, ValueError) as err:
            _LOGGER.warning("Roborock: couldn't save the readiness checks: %s", type(err).__name__)
            return False

    def _decide(self, check, runs, now, outcome, quiet_hours=False):
        """Record an outcome with no push: clear, skipped or missed. One log line, times only."""
        from . import ui

        for t in runs:
            self.checks["runs"][str(t)] = {"check": check, "outcome": outcome, "claim": None}
        self._last(now, runs[0], outcome, what="quiet" if quiet_hours else None)
        with _lock:
            self._save_checks(now)    # a failed write: this process still won't repeat it
        _LOGGER.info("Roborock: readiness check for the %s clean: %s", ui.fmt_time(runs[0]),
                     "missed, quiet hours" if quiet_hours else OUTCOME_LOG[outcome])

    async def _warn(self, check, runs, now, status, rows):
        """The one push for these runs: every run claimed on disk before the hub is asked."""
        from . import dock, ui

        run = runs[0]
        before = ({k: self.checks["runs"].get(str(k)) for k in runs}, self.checks["last"])
        code = status.get("error_code") or 0
        what = f"dock:{rows[0]['key']}" if rows else f"error:{code}"
        with _lock:
            for t in runs:
                self.checks["runs"][str(t)] = {"check": check, "outcome": "warned", "claim": "open"}
            self._last(now, run, "warned", len(rows) or 1, what)
            if not self._save_checks(now):
                # Fail closed: no durable claim, no push. The check stays pending.
                for t, entry in before[0].items():
                    if entry is None:
                        self.checks["runs"].pop(str(t), None)
                    else:
                        self.checks["runs"][str(t)] = entry
                self.checks["last"] = before[1]
                return
        night = next((e["night"] for e in map(current_evening, runs) if e is not None), None)
        if night is not None:
            # 0.4.2b1's night claim, so a rollback doesn't push this night again. Best effort.
            try:
                save_dock_claim(self.robot, night, "open")
            except (OSError, ValueError) as err:
                _LOGGER.warning("Roborock: couldn't save the dock night marker: %s", type(err).__name__)
                night = None
        name = None if rows else ui.ERRORS.get(code)
        title, body = dock.push_text(rows, f"{ui.fmt_time(run)} {ui.fmt_zone(run)}".strip(),
                                     robot_error=name, day=ui.day_word(run, now))
        # notify.phone answers True only when the hub took it; it never raises.
        ok = bool(await self._hub(self.notify.phone, title, body, key=f"ready:{run}", priority="default",
                                  click=dock.PUSH_CLICK if rows else dock.ERROR_CLICK))
        claim = "sent" if ok else "uncertain"
        with _lock:
            for t in runs:
                self.checks["runs"][str(t)] = {"check": check, "outcome": "warned", "claim": claim}
            self._save_checks(now)
        if night is not None:
            try:
                save_dock_claim(self.robot, night, claim)
            except (OSError, ValueError):
                pass
        _LOGGER.info("Roborock: readiness check for the %s clean: warned (%d condition(s)), push %s",
                     ui.fmt_time(run), len(rows) or 1, "sent" if ok else "not confirmed")

    async def catch_up(self, ids=None, left=None, need=0.0, tried=None):
        """Read every run not seen yet, in time order. False when it couldn't read them all.

        The watcher's own call reads the summary itself and gives way (False,
        retried on its normal path) while the History job holds the lock. The
        job passes the ``ids`` from its own summary read and waits for the
        lock, so one run id is never read by both, and never out of order.

        The job also passes its deadline: ``left()`` seconds remain, and each
        run needs ``need`` of them (its record and map reads). It waits for
        the lock only while a run would still fit, and stops before a run that
        wouldn't; the runs it didn't reach stay unseen, for the next try.
        ``tried`` collects the runs whose map it asked for.
        """
        if ids is None and self.catch_lock.locked():
            return False
        if left is None:
            async with self.catch_lock:
                return await self._catch_up(ids)
        wait = left() - need
        if wait <= 0:
            return False
        try:
            await asyncio.wait_for(self.catch_lock.acquire(), wait)
        except (asyncio.TimeoutError, TimeoutError):
            return False
        try:
            return await self._catch_up(ids, lambda: left() <= need, tried)
        finally:
            self.catch_lock.release()

    async def _save_row(self, rec, verdict, rmap=None, map_read=False):
        if self.rows is not None:
            await db(self.rows.save, rec, verdict, rmap, map_read, self.clock())

    async def _catch_up(self, ids, late=None, tried=None):
        late = late or (lambda: False)
        if ids is None:
            try:
                ids = parse_summary(await self.reader.summary())
            except Exception as err:  # noqa: BLE001
                _LOGGER.info("Roborock: clean summary unavailable (%s)", type(err).__name__)
                return False
        if not ids:
            if not self.state["seen"]:
                self.state["seen"] = [0]     # no history at all: every run from now on is new
                self._save()
            return True
        changed = False
        if not self.state["seen"]:
            # First look at this robot: older runs are history (no card, no push),
            # but their start types teach the schedule straight away.
            older = ids[:-1]
            since = self.clock() - LEARN_DAYS * 86400
            for rid in older:
                if rid < since:
                    continue
                if late():
                    return False         # read again from the start next time (rows are kept)
                rec = await self._read(rid)
                if rec is None:
                    return False
                remember_run(self.state, rec)
                await self._save_row(rec, judge(rec))
            self.state["seen"] = older[-KEEP_IDS:] or [0]
            changed = True
        seen = set(self.state["seen"])
        newest_seen = max(seen)
        complete = True
        for rid in [i for i in ids if i not in seen and i > newest_seen]:
            if late():
                complete = False          # out of time: the rest wait, in order
                break
            rec = await self._read(rid)
            if rec is None:
                complete = False          # the rest wait, in order, for the next try
                break
            rmap, map_read = None, False
            if rid == ids[-1] or judge(rec) == FAILED:
                if tried is not None:
                    tried.add(rid)
                try:
                    raw = await self.reader.record_map(rid)
                    map_read = True
                    rmap = parse_record_map(raw, self.parse_lock)
                except Exception:  # noqa: BLE001 - the card falls back to time and area
                    rmap = None   # (History asks again on its next refresh)
            verdict = apply(self.state, rec, rmap)
            remember_run(self.state, rec)
            self.recent = (self.recent + [(rec, verdict)])[-10:]
            changed = True
            await self._save_row(rec, verdict, rmap, map_read)
        if changed:
            self._apply_times(self.clock())
            self._save()
        return complete

    async def _read(self, rid):
        try:
            return parse_record(await self.reader.record(rid))
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("Roborock: clean record unavailable (%s)", type(err).__name__)
            return None

    def _match(self, ending):
        """The record ``ending``'s run falls inside (slack only before its start, for clock skew).

        A neighbour that merely ended near the run's start is never taken: the
        run's own record may still be on its way. With no such record by the
        end of the wait, the run gets no push (the tile still shows the record).
        A record more than one watched run fits, by any route, is ambiguous:
        no run takes it, so it never sends a final push (a live push stands).
        """
        first, best = ending["first"], None
        others = [e["first"] for e in self.endings if e is not ending] + ([self.run["first"]] if self.run else [])
        for item in self.recent:
            rec = item[0]
            end = max(rec.end, rec.begin)
            if not rec.begin - RECORD_SLACK <= first <= end:
                continue
            gap = max(0, rec.begin - first)
            if any(rec.begin - RECORD_SLACK <= o <= end for o in others):
                continue          # another watched run fits it too: ambiguous, tile only, no push
            if best is None or gap < best[0]:
                best = (gap, item)
        return best[1] if best else None

    async def _record_wait(self, now):
        if any(now >= e["next"] for e in self.endings):
            await self.catch_up()
        for ending in list(self.endings):
            found = self._match(ending)
            if found is not None:
                self.recent.remove(found)
                self.endings.remove(ending)
                rec, verdict = found
                if verdict == FAILED:
                    await self._push(ending, "record", rec.end or int(now), rec.error, record=rec.begin)
            elif now - ending["at"] >= RECORD_WAIT:
                _LOGGER.info("Roborock: no record for a run after %d min", RECORD_WAIT // 60)
                self.endings.remove(ending)
            elif now >= ending["next"]:
                ending["next"] = now + RECORD_EVERY
        await self._release_run()

    async def _push(self, run, kind, at, error, record=None):
        """At most one push per watched run and per record: the claim is on disk before the hub is asked."""
        if not run.get("eligible"):
            return
        key = str(run["first"])
        claims = claims_of(self.state)
        rkey = None if record is None else f"rec:{record}"
        if key in claims or rkey in claims:
            if rkey is not None and rkey not in claims:
                # Its run already pushed (a live error): the record is spoken for too.
                self.state["claim"] = dict(list(claims.items())[-(MAX_CLAIMS - 1):] + [(rkey, claims[key])])
                self._save()
            return
        new = [(key, "open")] + ([(f"rec:{record}", "open")] if record is not None else [])
        self.state["claim"] = dict(list(claims.items())[-(MAX_CLAIMS - len(new)):] + new)
        if not self._save():
            self.state["claim"] = claims or None    # fail closed: no durable claim, no push
            return
        title, body = push_text(kind, at, error)
        ok = await self._hub(self.notify.phone, title, body, key=f"run:{run['first']}",
                             priority="default", click=PUSH_CLICK)
        self.state["claim"] = {**claims_of(self.state), **{k: "sent" if ok else "uncertain" for k, _ in new}}
        self._save()

    # -- marking seen (request thread) --

    def acknowledge(self):
        with _lock:
            failure = self.state.get("failure")
            if failure is None or failure.get("acked"):
                return False
            self.state["failure"] = dict(failure, acked=True)
            save(self.state)
            return True
