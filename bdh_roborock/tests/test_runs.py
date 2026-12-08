"""The History tab (#15): saved runs, the refresh job, start labels, the fence and the endpoints.

Synthetic data only: segment ids and placeholder names, no real map or ids.
"""

import asyncio
import json
import os
import struct
import threading
from types import SimpleNamespace
from unittest.mock import patch

from django.test import RequestFactory, TestCase, TransactionTestCase
from django.urls import reverse

from bdh_roborock import connection, history, masks, runs, schedule, signin, store, ui, views
from bdh_roborock.models import Run, Sent

from . import fakes
from .test_history import CLEANING, HEALTHY, STUCK, Clock, Reader, record, run_map

LINK = "link-1"


async def inline(fn, *args):
    return fn(*args)


class Base(fakes.Base, TransactionTestCase):
    # Not TestCase: code run under asyncio.run gets its own DB connection, whose
    # writes land outside the test's transaction; flushing after each test is exact.
    robot = "robot-hash-1"

    def setUp(self):
        super().setUp()
        # One test DB connection, no threads: the ORM runs on the loop here, which
        # Django only allows when told (the app itself always hops via history.db).
        for patcher in (patch.object(history, "db", inline),
                        patch.dict(os.environ, {"DJANGO_ALLOW_ASYNC_UNSAFE": "true"})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.reader = Reader()
        self.clock = Clock()
        self.rows = runs.Rows(self.robot, LINK)
        self.watcher = self.make()
        self.job = runs.Job(self.clock)

    def make(self):
        return history.Watcher(self.robot, self.reader, self.clock, rows=self.rows)

    def sample(self, status, step=30):
        now = self.clock.step(step)
        self.watcher.on_status(dict(status), now)
        asyncio.run(self.watcher.tick())
        return now

    def conn(self):
        return SimpleNamespace(watcher=self.watcher, _channel=object(), closed=False, _clock=self.clock,
                               _parse_lock=threading.Lock())

    def refresh(self):
        self.job.running = True
        asyncio.run(runs.run_job(self.conn(), self.job))
        return self.job.result

    def pushes(self):
        return [n for n in self.broker.phone_notifications if n["app"] == "roborock"]

    def begins(self):
        return sorted(Run.objects.values_list("begin", flat=True))


# ---- the run's path ----------------------------------------------------------------

def path_block(points, size=4):
    body = b"".join(struct.pack("<HH", x, y) for x, y in points)
    return fakes.block(3, body, struct.pack("<III", len(points), size, 0))


def path_map(*paths):
    """``run_map``'s two rooms, with these path blocks."""
    width, height = 120, 60
    px = bytearray(b"\x01" * (width * height))
    for seg, (x0, y0, x1, y1) in {16: (1, 1, 59, 59), 17: (61, 1, 119, 59)}.items():
        for y in range(y0, y1):
            px[y * width + x0:y * width + x1] = bytes([fakes.room_byte(seg)]) * (x1 - x0)
    return fakes.map_file([fakes.image_block(bytes(px), width, height), *paths], version=(1, 0),
                          index=fakes.HEADER_ID)


def mm(px, py, height=60, left=200, top=180):
    """Image point -> the robot's millimetres (the marker transform, reversed)."""
    return ((px + left) * masks.MM_PER_PIXEL, (height - py + top) * masks.MM_PER_PIXEL)


class PathTests(TestCase):
    def test_no_path_block_is_an_empty_line(self):
        self.assertEqual(masks.parse(run_map([16]), path=True).path, [])
        self.assertNotIn("path", masks.parse(run_map([16]), path=False).as_json())

    def test_a_path_is_read(self):
        view = masks.parse(path_map(path_block([mm(10, 10), mm(50, 30), mm(100, 40)])), path=True)
        self.assertEqual(len(view.path), 3)
        self.assertEqual(len(view.as_json()["path"]), 3)

    def test_an_unsound_or_doubled_path_is_left_out_not_fatal(self):
        bad = path_block([mm(10, 10), mm(20, 20)], size=2)
        self.assertEqual(masks.parse(path_map(bad), path=True).path, [])
        two = path_block([mm(10, 10), mm(20, 20)])
        view = masks.parse(path_map(two, two), path=True)
        self.assertEqual(view.path, [])
        self.assertEqual(len(view.rooms), 2, "the map itself still draws")

    def test_a_long_path_is_thinned_keeping_both_ends(self):
        points = [mm(5 + i % 100, 5 + (i // 100) % 50) for i in range(1500)]
        block = SimpleNamespace(extra_header=struct.pack("<III", 1500, 4, 0),
                                payload=b"".join(struct.pack("<HH", x, y) for x, y in points))
        got = masks.path_points(block, 200, 180, 60)
        self.assertLessEqual(len(got), masks.PATH_KEEP)
        self.assertGreater(len(got), masks.PATH_KEEP // 2)
        self.assertEqual(got[0], (5.0, 5.0))
        self.assertEqual(got[-1], (5.0 + 1499 % 100, 5.0 + 1499 // 100))
        view = masks.parse(path_map(path_block(points)), path=True)
        self.assertLessEqual(len(view.path), masks.PATH_KEEP)

# ---- the store -----------------------------------------------------------------------

class StoreTests(Base):
    def rec(self, begin, **kw):
        return history.parse_record([record(begin, **kw)])

    def test_save_then_map_once_and_kept(self):
        b = self.clock.now - 3600
        self.assertTrue(self.rows.save(self.rec(b), history.COMPLETED, now=self.clock.now))
        self.assertEqual(Run.objects.get().map, "none")
        rmap = history.parse_record_map(run_map([16, 17]))
        self.rows.map_result(b, rmap)
        row = Run.objects.get()
        self.assertEqual((row.map, row.segs), ("kept", [16, 17]))
        # A later save of the same record never drops the kept map.
        self.rows.save(self.rec(b), history.COMPLETED, now=self.clock.now)
        self.assertEqual(Run.objects.get().map, "kept")

    def test_three_timeouts_give_up(self):
        b = self.clock.now - 3600
        self.rows.save(self.rec(b), history.COMPLETED, now=self.clock.now)
        for _ in range(runs.MAP_TRIES):
            self.rows.map_result(b, timeout=True)
        self.assertEqual(Run.objects.get().map, "failed")

    def test_retention_is_two_weeks_and_capped(self):
        now = self.clock.now
        self.assertFalse(self.rows.save(self.rec(now - 15 * 86400), history.COMPLETED, now=now))
        with patch.object(runs, "MAX_RUNS", 3):
            for n in range(5):
                self.rows.save(self.rec(now - 3600 * (n + 1)), history.COMPLETED, now=now)
        self.assertEqual(self.begins(), [now - 3600 * n for n in (3, 2, 1)])
        Run.objects.filter(begin=now - 3600).update(begin=now - 20 * 86400)
        self.rows.prune(now)
        self.assertEqual(Run.objects.count(), 2)

    def test_the_fence_stops_a_writer_from_before_a_sign_out(self):
        now = self.clock.now
        self.rows.save(self.rec(now - 60), history.COMPLETED, now=now)
        runs.delete_all()
        self.assertEqual(Run.objects.count(), 0)
        self.assertFalse(self.rows.save(self.rec(now - 30), history.COMPLETED, now=now), "an old writer is fenced")
        self.assertFalse(self.rows.add_sent("hub", now))
        self.assertEqual((Run.objects.count(), Sent.objects.count()), (0, 0))

    def test_no_link_writes_nothing(self):
        rows = runs.Rows(self.robot, None)
        self.assertFalse(rows.save(self.rec(self.clock.now - 60), history.COMPLETED, now=self.clock.now))
        self.assertEqual(Run.objects.count(), 0)

    def test_sign_out_and_unlink_delete_every_row(self):
        for wipe in (store.wipe_all, store.clear_home_data):
            rows = runs.Rows(self.robot, LINK)
            rows.save(self.rec(self.clock.now - 60), history.COMPLETED, now=self.clock.now)
            rows.add_sent("hub", self.clock.now)
            wipe()
            self.assertEqual((Run.objects.count(), Sent.objects.count()), (0, 0), wipe.__name__)


# ---- the watcher saves what it judges ----------------------------------------------------

class WatcherRowTests(Base):
    def test_a_watched_run_is_saved_with_its_map_without_extra_reads(self):
        self.sample(HEALTHY)
        first = self.sample(CLEANING)
        self.reader.records[first] = record(first, error=8, complete=0, finish=34)
        self.reader.maps[first] = run_map([16, 17])
        self.sample(STUCK)
        self.sample(HEALTHY)
        self.sample(HEALTHY, step=history.RECORD_EVERY)
        row = Run.objects.get()
        self.assertEqual((row.begin, row.verdict, row.map, row.segs), (first, "failed", "kept", [16, 17]))
        self.assertEqual(len([c for c in self.reader.calls if c == ("map", first)]), 1)

    def test_a_map_read_that_fails_is_left_for_history(self):
        rid = self.clock.now - 3600
        self.reader.records[rid] = record(rid)       # no map: the read raises
        self.sample(HEALTHY)
        self.assertEqual(Run.objects.get().map, "none")

    def test_a_hub_start_leaves_a_sent_row(self):
        self.sample(HEALTHY)
        self.watcher.sent_pending = ("voice", self.clock.now)
        first = self.sample(CLEANING)
        sent = Sent.objects.get()
        self.assertEqual((sent.via, sent.ran_at), ("voice", first))

    def test_a_start_the_robot_never_began_leaves_nothing(self):
        self.sample(HEALTHY)
        self.watcher.sent_pending = ("hub", self.clock.now)
        self.sample(HEALTHY, step=runs.SENT_WITHIN + 1)
        self.sample(CLEANING)
        self.assertEqual(Sent.objects.count(), 0)


# ---- the refresh job ---------------------------------------------------------------------

class JobTests(Base):
    def test_a_missed_run_is_loaded_and_its_map_read(self):
        old = self.clock.now - 3 * 86400
        self.reader.records[old] = record(old)
        self.sample(HEALTHY)                        # the watcher knows `old`
        missed = old + 86400                        # ran while the app was asleep
        self.reader.records[missed] = record(missed, error=5, complete=0, finish=34)
        self.reader.maps[missed] = run_map([17])
        self.assertEqual(self.refresh(), "ok")
        row = Run.objects.get(begin=missed)
        self.assertEqual((row.verdict, row.map, row.segs), ("failed", "kept", [17]))
        self.assertEqual(history.peek(self.robot)["failure"]["begin"], missed, "the card sees it too")

    def test_older_runs_get_rows_then_maps_newest_first(self):
        base = self.clock.now - 5 * 86400
        for day in range(3):
            self.reader.records[base + day * 86400] = record(base + day * 86400)
            self.reader.maps[base + day * 86400] = run_map([16])
        self.sample(HEALTHY)                         # first look
        self.reader.calls.clear()
        self.assertEqual(self.refresh(), "ok")
        self.assertEqual(self.begins(), [base + d * 86400 for d in range(3)])
        maps = [c[1] for c in self.reader.calls if c[0] == "map"]
        self.assertEqual(maps, sorted(maps, reverse=True))
        self.assertTrue(all(r.map == "kept" for r in Run.objects.all()))
        self.reader.calls.clear()
        self.assertEqual(self.refresh(), "ok")
        self.assertEqual(self.reader.calls, ["summary"], "nothing read twice")

    def test_a_record_older_than_two_weeks_is_never_read(self):
        old = self.clock.now - 20 * 86400
        self.reader.records[old] = record(old)
        new = self.clock.now - 3600
        self.reader.records[new] = record(new)
        self.sample(HEALTHY)
        self.refresh()
        self.assertNotIn(("record", old), self.reader.calls[1:])
        self.assertEqual(self.begins(), [new])

    def test_robot_down_is_an_error_and_writes_nothing(self):
        self.reader.down = True
        self.assertEqual(self.refresh(), "error")
        self.assertEqual(Run.objects.count(), 0)
        self.assertIsNone(self.job.ok_at)

    def test_map_timeouts_make_it_partial(self):
        rid = self.clock.now - 3600
        self.reader.records[rid] = record(rid)
        self.sample(HEALTHY)

        async def slow(_rid):
            raise asyncio.TimeoutError

        self.reader.record_map = slow
        self.assertEqual(self.refresh(), "partial")
        self.assertEqual(Run.objects.get().map_tries, 1)

    def test_the_budget_ends_it_partial(self):
        base = self.clock.now - 5 * 86400
        for day in range(3):
            self.reader.records[base + day * 86400] = record(base + day * 86400)
            self.reader.maps[base + day * 86400] = run_map([16])
        self.sample(HEALTHY)                         # first look (reads the newest map)
        self.reader.calls.clear()
        with patch.object(runs, "JOB_BUDGET", runs.MAP_READ + 0.5):
            self.assertEqual(self.refresh(), "partial")
        self.assertFalse([c for c in self.reader.calls if c[0] == "map"])

    def test_single_flight_and_not_again_within_a_minute(self):
        self.assertTrue(self.job.due(self.clock.now))
        self.job.running = True
        self.assertFalse(self.job.due(self.clock.now))
        self.job.running, self.job.ended_at = False, self.clock.now
        self.assertFalse(self.job.due(self.clock.now + runs.JOB_AGAIN - 1))
        self.assertTrue(self.job.due(self.clock.now + runs.JOB_AGAIN))

    def test_the_watcher_gives_way_while_the_job_reads(self):
        async def both():
            await self.watcher.catch_lock.acquire()
            try:
                return await self.watcher.catch_up()
            finally:
                self.watcher.catch_lock.release()

        self.assertFalse(asyncio.run(both()))
        self.assertEqual(self.reader.calls, [], "the watcher's own catch-up read nothing")

    def test_a_failed_shared_read_is_retried_by_the_watcher(self):
        old = self.clock.now - 3 * 86400
        self.reader.records[old] = record(old)
        self.sample(HEALTHY)
        missed = old + 86400
        self.reader.records[missed] = record(missed, error=8, complete=0, finish=34)
        self.reader.missing = {missed}
        self.assertEqual(self.refresh(), "partial")
        self.assertNotIn(missed, history.peek(self.robot)["seen"], "left unseen")
        self.reader.missing = set()
        self.watcher.caught_up = False
        self.sample(HEALTHY, step=history.RECORD_EVERY + 1)
        self.assertIn(missed, history.peek(self.robot)["seen"])
        self.assertEqual(Run.objects.get(begin=missed).verdict, "failed")

    def test_a_run_the_watcher_saw_still_pushes_once_after_a_history_read(self):
        self.sample(HEALTHY)
        first = self.sample(CLEANING)
        self.sample(HEALTHY)                              # over, no live error
        self.reader.records[first] = record(first, error=5, complete=0, finish=34)
        self.refresh()                                     # History reads its record first
        self.sample(HEALTHY, step=history.RECORD_EVERY)
        self.sample(HEALTHY, step=history.RECORD_EVERY)
        self.assertEqual([p["title"] for p in self.pushes()], ["Clean didn't finish"])

    def test_a_run_the_watcher_never_saw_never_pushes(self):
        old = self.clock.now - 3 * 86400
        self.reader.records[old] = record(old)
        self.sample(HEALTHY)
        missed = old + 86400
        self.reader.records[missed] = record(missed, error=8, complete=0, finish=34)
        self.refresh()
        self.sample(HEALTHY, step=history.RECORD_EVERY)
        self.assertEqual(self.pushes(), [])


# ---- how a run started ------------------------------------------------------------------

def row(begin, start_type=2, routine=""):
    return SimpleNamespace(begin=begin, start_type=start_type, routine=routine)


def sent(pk, via, ran_at):
    return SimpleNamespace(pk=pk, via=via, ran_at=ran_at)


class LabelTests(TestCase):
    def test_one_start_one_run(self):
        self.assertEqual(runs.start_labels([row(1000)], [sent(1, "voice", 1030)]), {1000: "voice"})

    def test_a_record_that_lands_late_only_moves_a_label_to_the_safe_side(self):
        # Staggered: first only one run is on record, then its neighbour arrives.
        s = [sent(1, "hub", 1030)]
        self.assertEqual(runs.start_labels([row(1000)], s), {1000: "hub"})
        # 1050 is inside the window too (begin <= ran_at + SENT_AFTER): two runs fit, so no label.
        self.assertEqual(runs.start_labels([row(1000), row(1050)], s), {}, "two runs fit: no label")
        self.assertEqual(runs.start_labels([row(1000), row(1080)], s), {1000: "hub"}, "outside the window")

    def test_two_starts_one_run_is_no_label(self):
        self.assertEqual(runs.start_labels([row(1000)], [sent(1, "hub", 1010), sent(2, "voice", 1040)]), {})

    def test_mirror_case(self):
        runs_ = [row(1000), row(1100)]
        self.assertEqual(runs.start_labels(runs_, [sent(1, "hub", 1020), sent(2, "voice", 1120)]), {})

    def test_routine_30s_after_voice_keeps_its_routine_label(self):
        out = runs.start_labels([row(1000, start_type=101, routine="Placeholder")], [sent(1, "voice", 1030)])
        self.assertEqual(out, {})
        self.assertEqual(runs.start_of(row(1000, 101, "Placeholder"))["text"], "Routine: Placeholder")
        self.assertEqual(runs.start_of(row(1000, 101))["text"], "Roborock Routine")

    def test_unknown_codes_are_started_by_hand(self):
        self.assertEqual(runs.start_of(row(1, 2))["text"], "Started by hand")
        self.assertEqual(runs.start_of(row(1, 99))["text"], "Started by hand")
        self.assertEqual(runs.start_of(row(1, 1))["text"], "Started on the robot")
        self.assertEqual(runs.start_of(row(1, 2), "voice")["text"], "By voice")

    def test_routine_names_need_exactly_one_match(self):
        import datetime

        from django.utils import timezone

        tz = timezone.get_current_timezone()
        at = datetime.datetime(2026, 12, 7, 9, 0, tzinfo=tz)
        item = {"name": "Placeholder", "tz": None, "h": 9, "m": 0, "days": list(range(7))}
        self.assertEqual(runs.routine_name(at.timestamp() + 60, [item]), "Placeholder")
        self.assertEqual(runs.routine_name(at.timestamp() + 600, [item]), "")
        self.assertEqual(runs.routine_name(at.timestamp(), [item, dict(item, name="Other")]), "")

    def test_named_scenes(self):
        raw = {"result": [{"id": 1, "name": "Placeholder", "enabled": True, "param": json.dumps(
            {"action": {"items": [{"entityId": fakes.CANARY["duid"]}]}}),
            "triggers": [{"type": "TIMER", "param": json.dumps({"cron": "0 9 * * 1", "timeZoneId": "UTC"})}]}]}
        got = schedule.named(raw, fakes.CANARY["duid"])
        self.assertEqual(got, [{"name": "Placeholder", "tz": "UTC", "h": 9, "m": 0, "days": [0]}])


# ---- the endpoints ------------------------------------------------------------------------

class ViewTests(Base):
    def setUp(self):
        super().setUp()
        fakes.seed_account()
        account = store.account()
        store.save_account(dict(account, link=LINK))
        self.robot = store.duid_hash(store.home_data()["device"]["duid"])
        self.rows = runs.Rows(self.robot, LINK)

    def get(self, name, method="get", **params):
        rf = RequestFactory()
        request = getattr(rf, method)(reverse(name), params)
        request.user = SimpleNamespace(is_authenticated=True, is_active=True, is_staff=False)
        request._dont_enforce_csrf_checks = True
        fn = {"roborock_history_data": views.history_data, "roborock_history_map": views.history_map,
              "roborock_history_refresh": views.history_refresh}[name]
        return fn(request)

    def test_data_makes_no_robot_call(self):
        now = self.clock.now
        self.rows.save(history.parse_record([record(now - 3600)]), history.COMPLETED, now=now)
        with patch.object(connection.Connection, "ensure_started") as started:
            body = json.loads(self.get("roborock_history_data").content)
        started.assert_not_called()
        self.assertEqual(body["count"], 1)
        r = body["groups"][0]["rows"][0]
        self.assertEqual((r["result"], r["rooms_state"]), ("Completed", "pending"))
        self.assertEqual(r["start"]["text"], "Roborock Routine")

    def test_rooms_on_another_map_are_counted_not_named(self):
        now = self.clock.now
        self.rows.save(history.parse_record([record(now - 3600)]), history.COMPLETED,
                       history.parse_record_map(run_map([16, 17])), True, now)
        body = json.loads(self.get("roborock_history_data").content)
        r = body["groups"][0]["rows"][0]
        self.assertEqual(r["rooms"], "2 rooms (names unavailable)")
        self.assertEqual(r["note"], ui.NOTE_MAP_CHANGED)
        self.assertEqual(r["chips"], [])
        for name in fakes.ROOM_NAMES.values():
            self.assertNotIn(name, json.dumps(body))

    def test_map_endpoint(self):
        now = self.clock.now
        b = now - 3600
        self.rows.save(history.parse_record([record(b, error=8, complete=0, finish=34)]), history.FAILED,
                       history.parse_record_map(run_map([16])), True, now)
        body = json.loads(self.get("roborock_history_map", id=str(b)).content)
        self.assertEqual(body["end"], "stopped")
        self.assertEqual([r["covered"] for r in body["rooms"]], [True, False])
        self.assertEqual(json.loads(self.get("roborock_history_map", id="1").content), {"off": "gone"})
        self.assertEqual(self.get("roborock_history_map", id="x").status_code, 400)

    def test_a_broken_store_never_500s(self):
        with patch.object(runs, "read", side_effect=RuntimeError):
            response = self.get("roborock_history_data")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)["job"]["result"], "error")
        with patch.object(ui, "history_map", side_effect=RuntimeError):
            self.assertEqual(self.get("roborock_history_map", id="5").status_code, 200)

    def test_refresh_starts_at_most_one_job(self):
        with patch.object(connection.Connection, "ensure_started", return_value=True), \
                patch.object(connection.Connection, "history_refresh") as refresh:
            self.assertEqual(self.get("roborock_history_refresh", "post").status_code, 200)
        refresh.assert_called_once()


class LinkTests(Base):
    def test_signing_in_again_to_the_same_robot_keeps_the_link(self):
        fakes.seed_account()
        store.save_account(dict(store.account(), link=LINK))
        robot = store.home_data()
        account = dict(store.account())
        account.pop("link")
        with patch.object(runs, "delete_all") as wipe:
            signin._select(dict(account, link=LINK), robot)
        wipe.assert_not_called()
        self.assertEqual(store.account()["link"], LINK)

    def test_a_new_robot_mints_a_new_link_and_drops_the_rows(self):
        fakes.seed_account()
        robot = store.home_data()
        account = dict(store.account())
        account.pop("link", None)
        self.rows.save(history.parse_record([record(self.clock.now - 60)]), history.COMPLETED, now=self.clock.now)
        signin._select(account, robot)
        self.assertTrue(store.account()["link"])
        self.assertNotEqual(store.account()["link"], LINK)
        self.assertEqual(Run.objects.count(), 0)

    def test_an_account_from_before_0_4_gets_a_link_on_first_use(self):
        fakes.seed_account()
        self.assertIsNone(store.account().get("link"))
        link = runs.ensure_link()
        self.assertTrue(link)
        self.assertEqual(runs.ensure_link(), link)


class MigrationTests(TestCase):
    def test_models_match_the_migration(self):
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("makemigrations", "bdh_roborock", "--check", "--dry-run", stdout=out)
