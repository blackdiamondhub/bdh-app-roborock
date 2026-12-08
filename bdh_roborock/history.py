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
import json
import logging
import os
import struct
import tempfile
import threading
import zlib
from dataclasses import dataclass

from . import masks, schedule, store

_LOGGER = logging.getLogger(__name__)

STATE_FILE = "roborock-history.json"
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

_lock = threading.RLock()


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


def parse_record_map(raw, parse_lock=None):
    """``{"segs", "hid", "stop"}`` from a run's map, or ``None`` if unreadable.

    ``segs`` the run's segment ids (block 11), ``hid`` the map version in the
    header, ``stop`` the segment drawn where the robot stopped (or ``None``).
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
    stop = None
    try:
        if parse_lock is not None:
            with parse_lock:
                view = masks.parse(raw)
        else:
            view = masks.parse(raw)
        if view.robot is not None:
            stop = view.room_at(*view.robot)
    except masks.Unsupported:
        pass
    return {"segs": segs, "hid": hid, "stop": stop}


# ---- the state file --------------------------------------------------------------

def _path():
    return store.data_dir() / STATE_FILE


def _empty(robot):
    return {"v": STATE_VERSION, "robot": robot, "seen": [], "runs": {}, "last": None, "failure": None,
            "claim": None, "wakes": [], "times": [], "days": {}, "sched": None}


# Added in 0.3.1 (#14); a 0.3.0 file gains them empty instead of being dropped.
_ADDED = {"days": dict, "sched": lambda: None}


def _days_ok(days):
    return isinstance(days, dict) and all(
        isinstance(k, str) and k.isdigit() and isinstance(v, list) and v
        and all(isinstance(d, int) and 0 <= d < 7 for d in v) for k, v in days.items())


def _valid(value):
    if isinstance(value, dict) and set(_empty(None)) - set(value) == set(_ADDED) - set(value):
        for key, make in _ADDED.items():
            value.setdefault(key, make())
    if not isinstance(value, dict) or value.get("v") != STATE_VERSION or set(value) != set(_empty(None)):
        return False
    sched = value["sched"]
    return (isinstance(value["seen"], list) and all(isinstance(i, int) for i in value["seen"])
            and isinstance(value["runs"], dict) and isinstance(value["wakes"], list)
            and all(isinstance(k, str) for k in value["wakes"]) and isinstance(value["times"], list)
            and all(isinstance(m, int) and 0 <= m < 1440 for m in value["times"])
            and _days_ok(value["days"])
            and (sched is None or (isinstance(sched, dict) and isinstance(sched.get("at"), int)
                                   and _days_ok(sched.get("times"))))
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
    directory = store.data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with _lock:
        text = json.dumps(state, separators=(",", ":"), sort_keys=True)
        if len(text) > MAX_STATE_BYTES:
            raise ValueError("history state too large")
        fd, tmp = tempfile.mkstemp(prefix=".rr-hist-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, _path())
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


def occurrences(minute, now, days=None, span=(-1, 0, 1)):
    """Aware datetimes of ``minute`` (local) yesterday, today and tomorrow (DST-aware).

    ``days`` (``state["days"]``) limits a start to its weekdays; a minute
    not listed there runs every day.
    """
    from django.utils import timezone

    tz = timezone.get_current_timezone()
    today = _local(now).date()
    only = (days or {}).get(str(minute))
    out = []
    for delta in span:
        day = today + datetime.timedelta(days=delta)
        if only and day.weekday() not in only:
            continue
        out.append(datetime.datetime(day.year, day.month, day.day, minute // 60, minute % 60, tzinfo=tz))
    return out


def next_at(minute, offset, now, days=None):
    """The next ``minute`` + ``offset`` seconds after ``now`` (on one of its weekdays)."""
    for moment in occurrences(minute, now, days, span=range(-1, 9)):
        at = moment + datetime.timedelta(seconds=offset)
        if at.timestamp() > now:
            return at
    return None


def wake_plan(times, now, days=None):
    """``{key: aware datetime}`` for every scheduled start: a wake before it and one after."""
    plan = {}
    for minute in times:
        tag = f"{minute // 60:02d}{minute % 60:02d}"
        for kind, offset in (("pre", -PRE_WAKE), ("check", CHECK_WAKE)):
            at = next_at(minute, offset, now, days)
            if at is not None:
                plan[f"{kind}:{tag}"] = at
    return plan


def woken_by(keys, now, days=None, within=WOKEN_WITHIN):
    """The wake key in ``keys`` that was due in the last ``within`` seconds, else ``None``."""
    for key in sorted(keys):
        kind, _, tag = key.partition(":")
        offset = {"pre": -PRE_WAKE, "check": CHECK_WAKE}.get(kind)
        if offset is None or len(tag) != 4 or not tag.isdigit():
            continue
        at = next_at(int(tag[:2]) * 60 + int(tag[2:]), offset, now - within, days)
        if at is not None and at.timestamp() <= now:
            return key
    return None


def watch_window(times, now, days=None):
    """``(start, end)`` epoch seconds of the scheduled start window ``now`` is in, or ``None``."""
    for minute in times:
        for moment in occurrences(minute, now, days):
            t = moment.timestamp()
            if t - PRE_WAKE <= now < t + WATCH_AFTER:
                return t - PRE_WAKE, t + WATCH_AFTER
    return None


def effective_times(state, now):
    """``(times, days)``: the cloud Routines when read once, plus learned robot timers; else learned.

    Robot timers (``start_type`` 3) aren't Routines, so they are still learned
    next to the cloud list. Without any cloud read everything is learned.
    """
    sched = state.get("sched")
    if sched is None:
        return learn_times(state["runs"], now), {}
    cloud = {int(m): d for m, d in sched["times"].items()}
    timers = learn_times(state["runs"], now, types=TIMER_TYPES)
    times = sorted(set(cloud) | set(timers))
    days = {str(m): sorted(d) for m, d in cloud.items() if m not in timers and len(d) < 7}
    return times, days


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

    def __init__(self, robot, reader, clock, parse_lock=None, lifecycle=None, notify=None):
        from bdh_sdk import lifecycle as _lifecycle
        from bdh_sdk import notify as _notify

        self.robot = robot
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
        woken = woken_by(self.state["wakes"], clock(), self.state["days"])
        if woken:
            _LOGGER.info("Roborock: started by the scheduled wake %s", woken)

    # -- samples (loop thread) --

    def on_status(self, status, now):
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
            times = await self.reader.schedule()
        except Exception as err:  # noqa: BLE001 - keep what we have (cloud or learned)
            _LOGGER.info("Roborock: routine list unavailable (%s); keeping the %s schedule",
                         type(err).__name__, "routine" if self.state["sched"] else "learned")
            return
        self.state["sched"] = {"at": int(now), "times": {str(m): list(d) for m, d in times.items()}}
        self._apply_times(now)
        self._save()

    def _apply_times(self, now):
        times, days = effective_times(self.state, now)
        if (times, days) != (self.state["times"], self.state["days"]):
            self.state["times"], self.state["days"] = times, days
            self.reconciled_at = None             # re-arm now; stale keys are cancelled
            _LOGGER.info("Roborock: schedule is now %d start(s) a day from the %s",
                         len(times), "routines" if self.state["sched"] else "learned runs")

    # -- one poll (loop thread) --

    async def tick(self):
        now = self.clock()
        if self.sched_due:
            await self._read_schedule(now)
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
        for minute in self.state["times"]:
            for moment in occurrences(minute, now, self.state["days"]):
                t = moment.timestamp()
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
        window = watch_window(self.state["times"], now, self.state["days"])
        if window is None or self.watch_until == window[1]:
            return
        self.watch_until = window[1]
        await self._hub(self.lifecycle.hold, "watch", self._at(window[1]), "a scheduled clean is due")

    async def reconcile(self, now):
        """Arm the wakes for the learned starts; cancel any the state lists that aren't wanted.

        A wake whose cancel failed stays on the list and is tried again, so no
        key is ever forgotten while it can still fire.
        """
        self.reconciled_at = now
        plan = wake_plan(self.state["times"], now, self.state["days"])
        failed = []
        for key in sorted(set(self.state["wakes"]) - set(plan)):
            ok, _ = await self._hub_ok(self.lifecycle.cancel_wake, key)
            if not ok:
                failed.append(key)
        for key, at in sorted(plan.items()):
            await self._hub(self.lifecycle.wake_at, key, at, "check on a scheduled clean")
        if failed:
            self.reconciled_at = now - RECONCILE_EVERY + RECORD_EVERY    # try again soon
        wakes = sorted(set(plan) | set(failed))[:MAX_WAKES]
        if wakes != self.state["wakes"]:
            self.state["wakes"] = wakes
            self._save()

    async def catch_up(self):
        """Read every run not seen yet, in time order. False when it couldn't read them all."""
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
                rec = await self._read(rid)
                if rec is None:
                    return False
                remember_run(self.state, rec)
            self.state["seen"] = older[-KEEP_IDS:] or [0]
            changed = True
        seen = set(self.state["seen"])
        newest_seen = max(seen)
        complete = True
        for rid in [i for i in ids if i not in seen and i > newest_seen]:
            rec = await self._read(rid)
            if rec is None:
                complete = False          # the rest wait, in order, for the next try
                break
            rmap = None
            if rid == ids[-1] or judge(rec) == FAILED:
                try:
                    rmap = parse_record_map(await self.reader.record_map(rid), self.parse_lock)
                except Exception:  # noqa: BLE001 - the card falls back to time and area
                    rmap = None
            verdict = apply(self.state, rec, rmap)
            remember_run(self.state, rec)
            self.recent = (self.recent + [(rec, verdict)])[-10:]
            changed = True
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
