"""The History tab (#15): saved runs, who started them, and the job that fills them in.

Rows are written in two places, both on the connection's loop (through a
worker thread for the database):

* the watcher, when it judges a run (the same record and map reads #11
  already makes), so a new run costs no extra request;
* the History job, when someone opens the tab or taps Refresh: one summary,
  then any run the watcher hasn't seen (through the watcher's own judging
  code, under its lock), older records it never stored, and the maps still
  missing, one at a time, newest first. Nothing runs on a timer.

What a row says about how a run started is worked out on every read (see
:func:`start_labels`), never stored, so a record that lands late can only
move a label to the safe side.

Every write checks a fence: a sign-out, unlink or another robot bumps it and
deletes every row, so a writer that was already running can't bring one back.
"""

import asyncio
import datetime
import logging
import secrets
import time

from . import history, store

_LOGGER = logging.getLogger(__name__)

KEEP_DAYS = 14
MAX_RUNS = 200
MAX_SENT = 50
SENT_BEFORE = 120      # the record's begin may be this long before the watcher saw the run start...
SENT_AFTER = 30        # ...or this long after it (the robot's clock against the hub's)
SENT_WITHIN = 90       # a start counts as ours only if the run began this soon after the robot said yes
ROUTINE_SLACK = 120    # a 101 run is "that" Routine when it began this close to its start time
MAP_TRIES = 3          # failed map reads (one per refresh at most) before a run's map is given up on
MAX_MAPS = 20          # maps one job reads
JOB_BUDGET = 120.0
JOB_AGAIN = 60.0       # a tab flick within this long of the last job asks nothing
CHANNEL_WAIT = 20.0
RECORD_READ = 6.0       # connection.READ_TIMEOUT
MAP_READ = 20.0         # the map channel's own timeout

ROUTINE, SCHEDULE = 101, 3

_epoch = 0


def epoch():
    return _epoch


def _models():
    from .models import Run, Sent

    return Run, Sent


def delete_all():
    """Sign-out, unlink or another robot: every row goes, and no writer from before may add one."""
    global _epoch
    with history._lock:
        _epoch += 1
        try:
            Run, Sent = _models()
            Run.objects.all().delete()
            Sent.objects.all().delete()
        except Exception as err:  # noqa: BLE001 - rows of an old link are never shown and age out
            _LOGGER.warning("Roborock: couldn't delete the run history: %s", type(err).__name__)


def ensure_link():
    """The current link token, minted once for an account from before 0.4 (``None`` when signed out)."""
    account = store.account()
    if not account or not account.get("duid"):
        return None
    if not account.get("link"):
        account = dict(account, link=secrets.token_hex(8))
        store.save_account(account)
    return account["link"]


def cutoff(now):
    return int(now) - KEEP_DAYS * 86400


# ---- Routine names (memory only) --------------------------------------------------

def routine_name(begin, routines):
    """The name of the one Routine whose start ``begin`` matches, or ``""``.

    Counted by Routine (``scene``), not by name: two Routines with the same
    name that both fit are two, and get the generic label. One Routine with
    two fitting triggers is still one.
    """
    if not routines:
        return ""
    hits = {}
    for item in routines:
        for at in history.occurrences(item, begin):
            if abs(begin - at) <= ROUTINE_SLACK:
                hits[item.get("scene")] = item.get("name") or ""
    if len(hits) != 1:
        return ""
    return next(iter(hits.values()))[:64]


# ---- the store (sync; called on a worker thread or a request thread) -----------------

def _record_fields(rec, verdict):
    return {"end": rec.end, "duration": rec.duration, "area": rec.area, "error": rec.error,
            "complete": rec.complete, "finish": rec.finish, "start_type": rec.start_type,
            "map_flag": rec.map_flag, "verdict": verdict}


def _map_fields(rmap):
    if rmap is None:
        return {"map": "failed"}
    return {"map": "kept", "segs": rmap.get("segs"), "stop": rmap.get("stop"), "hid": rmap.get("hid"),
            "drawing": rmap.get("drawing")}


class Rows:
    """One link's rows. ``link`` ``None`` (an account from before 0.4 not opened yet) writes nothing."""

    def __init__(self, robot, link):
        self.robot = robot
        self.link = link
        self.epoch = _epoch
        self.routines = None      # [{"name", "tz", "h", "m", "days"}] from the last Routine read

    def _ok(self):
        return bool(self.link) and self.epoch == _epoch

    def _write(self, fn):
        with history._lock:
            if not self._ok():
                return False
            try:
                fn()
                return True
            except Exception as err:  # noqa: BLE001 - history is a nice-to-have; the watch carries on
                _LOGGER.warning("Roborock: couldn't save the run history: %s", type(err).__name__)
                return False

    def _runs(self):
        Run, _ = _models()
        return Run.objects.filter(robot=self.robot, link=self.link)

    def save(self, rec, verdict, rmap=None, map_read=False, now=None):
        """Save one judged run. ``map_read``: its map was asked for (``rmap`` ``None`` = none to be had)."""
        Run, _ = _models()
        now = time.time() if now is None else now
        if rec.begin < cutoff(now):
            return False
        fields = _record_fields(rec, verdict)
        if rec.start_type == ROUTINE:
            fields["routine"] = routine_name(rec.begin, self.routines)
        if map_read:
            fields.update(_map_fields(rmap))

        def go():
            row, made = Run.objects.get_or_create(robot=self.robot, link=self.link, begin=rec.begin,
                                                  defaults=fields)
            if not made:
                keep = {k: v for k, v in fields.items()
                        if not (k in ("map", "segs", "stop", "hid", "drawing") and row.map == "kept")}
                if keep.get("routine") == "" and row.routine:
                    keep.pop("routine")
                Run.objects.filter(pk=row.pk).update(**keep)
            self._prune(now)

        return self._write(go)

    def map_result(self, begin, rmap=None, timeout=False):
        """A map read for ``begin``: kept, none in the reply (given up on), or one more failed
        read (``timeout``; given up on at :data:`MAP_TRIES`)."""
        def go():
            rows = self._runs().filter(begin=begin, map="none")
            if rmap is not None:
                rows.update(**_map_fields(rmap))
            elif timeout:
                row = rows.first()
                if row is not None:
                    tries = row.map_tries + 1
                    rows.update(map_tries=tries, map="failed" if tries >= MAP_TRIES else "none")
            else:
                rows.update(map="failed")

        return self._write(go)

    def known(self, now):
        if not self.link:
            return set()
        return set(self._runs().filter(begin__gte=cutoff(now)).values_list("begin", flat=True))

    def pending_maps(self, now, limit=MAX_MAPS):
        if not self.link:
            return []
        return list(self._runs().filter(map="none", begin__gte=cutoff(now))
                    .order_by("-begin").values_list("begin", flat=True)[:limit])

    def add_sent(self, via, ran_at, now=None):
        _, Sent = _models()
        now = time.time() if now is None else now

        def go():
            Sent.objects.create(robot=self.robot, link=self.link, via=via, ran_at=int(ran_at))
            self._prune(now)

        return self._write(go)

    def _prune(self, now):
        Run, Sent = _models()
        old = cutoff(now)
        # Rows of any other link (e.g. left by an unlink under 0.3.x, then a new link) go now.
        Run.objects.exclude(robot=self.robot, link=self.link).delete()
        Sent.objects.exclude(robot=self.robot, link=self.link).delete()
        Run.objects.filter(begin__lt=old).delete()
        Sent.objects.filter(ran_at__lt=old).delete()
        runs = self._runs()
        keep = list(runs.order_by("-begin").values_list("pk", flat=True)[:MAX_RUNS])
        runs.exclude(pk__in=keep).delete()
        sent = Sent.objects.filter(robot=self.robot, link=self.link)
        keep = list(sent.order_by("-ran_at").values_list("pk", flat=True)[:MAX_SENT])
        sent.exclude(pk__in=keep).delete()

    def prune(self, now=None):
        return self._write(lambda: self._prune(time.time() if now is None else now))


def read(robot, link, now):
    """The saved runs (newest first) and Sent rows of one link, last 14 days. Never writes."""
    Run, Sent = _models()
    if not link:
        return [], []
    runs = list(Run.objects.filter(robot=robot, link=link, begin__gte=cutoff(now)).order_by("-begin")[:MAX_RUNS])
    sent = list(Sent.objects.filter(robot=robot, link=link, ran_at__gte=cutoff(now) - SENT_AFTER))
    return runs, sent


def read_one(robot, link, begin):
    Run, _ = _models()
    if not link:
        return None
    return Run.objects.filter(robot=robot, link=link, begin=begin).first()


# ---- how a run started (worked out on every read) ----------------------------------

def start_labels(runs, sent):
    """``{run begin: "voice" | "hub"}``: only where one start and one run fit each other, both ways.

    A run that fits two of our starts, or a start that fits two runs, gets no
    label from us at all; it shows the robot's own start type instead. A
    Routine or robot-schedule run always keeps its own label.
    """
    fits = {}
    for s in sent:
        fits[s.pk] = [r.begin for r in runs if s.ran_at - SENT_BEFORE <= r.begin <= s.ran_at + SENT_AFTER]
    by_run = {}
    for pk, begins in fits.items():
        for b in begins:
            by_run.setdefault(b, []).append(pk)
    vias = {s.pk: s.via for s in sent}
    types = {r.begin: r.start_type for r in runs}
    out = {}
    for pk, begins in fits.items():
        if len(begins) == 1 and len(by_run[begins[0]]) == 1 and types[begins[0]] not in (ROUTINE, SCHEDULE):
            out[begins[0]] = vias[pk]
    return out


def start_of(run, via=None):
    """``{"icon", "text"}`` for row line 2."""
    if run.start_type == ROUTINE:
        name = run.routine
        return {"icon": "routine", "text": f"Routine: {name}" if name else "Roborock Routine"}
    if run.start_type == SCHEDULE:
        return {"icon": "routine", "text": "Scheduled on the robot"}
    if via == "voice":
        return {"icon": "voice", "text": "By voice"}
    if via == "hub":
        return {"icon": "hub", "text": "From the hub"}
    # 2 ("app") is also what the robot logs for our own local starts: it can't be told apart.
    # 1 and any other code: no proof of what it means, so the plain fallback.
    return {"icon": "hand", "text": "Started by hand"}


# ---- the job (connection loop) --------------------------------------------------------

class Job:
    """One History refresh at a time, never more often than :data:`JOB_AGAIN`."""

    def __init__(self, clock):
        self.clock = clock
        self.running = False
        self.result = None       # "ok" | "partial" | "error"
        self.ended_at = None
        self.ok_at = None        # the last job that reached the robot (ok or partial)
        self.future = None

    def due(self, now):
        return not self.running and (self.ended_at is None or now - self.ended_at >= JOB_AGAIN)

    def view(self):
        return {"running": self.running, "result": self.result, "ended_at": self.ended_at, "ok_at": self.ok_at}


async def _thread(fn, *args, **kwargs):
    return await history.db(lambda: fn(*args, **kwargs))


async def run_job(conn, job):
    """Fill in the History rows: see the module docstring. Sets ``job.result``."""
    start = time.monotonic()

    def left():
        return JOB_BUDGET - (time.monotonic() - start)

    result = "error"
    try:
        result = await _job_steps(conn, left)
    except asyncio.CancelledError:
        raise
    except Exception as err:  # noqa: BLE001 - the tab shows "couldn't reach the robot"
        _LOGGER.warning("Roborock: history refresh failed: %s", type(err).__name__)
        result = "error"
    finally:
        now = job.clock()
        job.running, job.result, job.ended_at = False, result, now
        if result in ("ok", "partial"):
            job.ok_at = now
        _LOGGER.info("Roborock: history refresh %s in %.0f s", result, JOB_BUDGET - left())


async def _job_steps(conn, left):
    """Every wait and read fits in what is ``left`` of :data:`JOB_BUDGET` (each step keeps room for
    its own timeout), so the job always ends inside it; what it didn't reach waits, in order, for
    the next refresh or the watcher."""
    watcher = conn.watcher
    rows = watcher.rows if watcher is not None else None
    if watcher is None or rows is None or not rows.link:
        return "error"
    # Connecting and the summary share one CHANNEL_WAIT deadline from the job's start: past it
    # the tab shows its error, and nothing retries until the next open or Refresh.
    def first_left():
        return min(left(), CHANNEL_WAIT - (JOB_BUDGET - left()))   # CHANNEL_WAIT less the time spent

    while conn._channel is None:
        if first_left() <= 0 or conn.closed:
            return "error"
        await asyncio.sleep(min(0.5, max(first_left(), 0.01)))
    reader = watcher.reader
    if first_left() <= 0:
        return "error"
    try:
        ids = history.parse_summary(await asyncio.wait_for(reader.summary(), first_left()))
    except asyncio.CancelledError:
        raise
    except Exception as err:  # noqa: BLE001
        _LOGGER.info("Roborock: clean summary unavailable for history (%s)", type(err).__name__)
        return "error"
    complete = True
    tried = set()          # maps asked for in this job: none is asked for twice
    # 1. Runs the watcher hasn't judged: through its own code, under its lock, in order.
    #    It stops before a read that might not fit (the rest stay unseen, for the watcher).
    if not await watcher.catch_up(ids=ids, left=left, need=RECORD_READ + MAP_READ + 1, tried=tried):
        complete = False
    now = conn._clock()
    await _thread(rows.prune, now)
    # 2. Older runs in the last two weeks with no row (at or below the watcher's
    #    watermark, so nothing newer is ever read ahead of its turn): the record only.
    known = await _thread(rows.known, now)
    mark = max(watcher.state["seen"], default=0)
    for rid in sorted((i for i in ids if cutoff(now) <= i <= mark and i not in known), reverse=True):
        if left() <= RECORD_READ + 1:
            return "partial"
        rec = await watcher._read(rid)
        if rec is None:
            complete = False
            break
        await _thread(rows.save, rec, history.judge(rec), now=now)
    # 3. Maps still missing, newest first, one at a time. Only a reply that holds no map
    #    gives one up at once; a failed read (timeout, robot or cloud unavailable) is one
    #    of MAP_TRIES, and with no channel at all nothing is asked.
    for rid in await _thread(rows.pending_maps, now):
        if rid in tried:
            complete = False
            continue
        if left() <= MAP_READ + 1:
            return "partial"
        if conn._channel is None:
            return "partial"
        tried.add(rid)
        try:
            raw = await reader.record_map(rid)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - kept pending, up to MAP_TRIES
            _LOGGER.info("Roborock: a past run's map unavailable (%s)", type(err).__name__)
            await _thread(rows.map_result, rid, timeout=True)
            complete = False
            continue
        rmap = await asyncio.to_thread(history.parse_record_map, raw, conn._parse_lock)
        await _thread(rows.map_result, rid, rmap)
    return "ok" if complete else "partial"


def now_text(ts, now):
    """"8:14 AM", or "yesterday 9:02 PM" / "Dec 3, 9:02 PM" when older."""
    from django.utils import timezone

    from . import ui

    if not ts:
        return None

    def day(t):
        return timezone.localtime(datetime.datetime.fromtimestamp(t, datetime.UTC)).date()

    days = (day(now) - day(ts)).days
    if days == 0:
        return ui.fmt_time(ts)
    if days == 1:
        return "yesterday " + ui.fmt_time(ts)
    return ui.fmt_day(ts)
