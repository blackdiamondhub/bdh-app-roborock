"""The schedule from the Roborock app's Routines (#14): parsing traps, when it is read, DST, rollback, the guard.

Synthetic Routine lists only (made-up ids, placeholder names).
"""

import asyncio
import datetime
import json
import logging
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from bdh_roborock import connection, guard, history, schedule, views

from . import fakes
from .test_history import HEALTHY, WatcherBase, record

DUID = fakes.CANARY["duid"]
LA_NAME = "America/Los_Angeles"
LA = ZoneInfo(LA_NAME)
EVERY = list(range(7))


def st(h, m, days=EVERY, tz=LA_NAME):
    """A start as ``schedule.parse`` returns it (weekdays Monday 0, in ``tz``)."""
    return {"tz": tz, "h": h, "m": m, "days": list(days)}


def scene(cron="0 2 * * 0,1,2,3,4,5,6", enabled=True, trigger_enabled=True, duid=DUID, nested=None,
          tz=LA_NAME, next_fire="2026-12-09T10:00:00.000+00:00", kind="TIMER", sid=1):
    """One Routine as ``/v2/user/scene/device/{duid}`` returns it (params are JSON strings)."""
    action = {"type": "S", "items": [{"id": 1, "type": "CMD", "name": "Routine A", "entityId": duid,
                                      "param": json.dumps({"method": "do_scenes_segments", "params": {}})}]}
    param = {"action": action, "matchType": "NONE"}
    if nested is not None:      # the copy inside param, which can be out of date
        param["triggers"] = [{"name": "t", "type": "TIMER",
                              "param": json.dumps({"cron": nested, "enabled": True, "timeZoneId": tz})}]
    return {"id": sid, "name": "Routine A", "type": "WORKFLOW", "enabled": enabled, "param": json.dumps(param),
            "triggers": [{"id": 10 + sid, "name": "t", "type": kind, "nextFireTime": next_fire,
                          "param": json.dumps({"cron": cron, "type": "NORMAL", "enabled": trigger_enabled,
                                               "repeated": True, "timeZoneId": tz})}]}


def parse(*scenes):
    return schedule.parse({"result": list(scenes)}, DUID)


class ParseTests(SimpleTestCase):
    def test_a_nightly_routine(self):
        self.assertEqual(parse(scene()), [st(2, 0)])

    def test_only_the_scene_flag_decides_both_ways(self):
        # A1: the trigger's own copy of the flag is ignored whichever way it disagrees.
        self.assertEqual(parse(scene(enabled=False, trigger_enabled=True)), [])
        self.assertEqual(parse(scene(enabled=True, trigger_enabled=False)), [st(2, 0)])

    def test_a_disabled_scene_with_an_old_next_fire_time_is_ignored(self):
        old = "2026-08-26T11:00:00.000+00:00"
        self.assertEqual(parse(scene(enabled=False, next_fire=old, cron="0 4 * * 1,3,5")), [])
        # nextFireTime is never what decides: an enabled one with an old value still counts by its cron.
        self.assertEqual(parse(scene(next_fire=old, cron="0 4 * * 1,3,5")), [st(4, 0, [0, 2, 4])])

    def test_only_the_top_level_triggers_count(self):
        # The nested param.triggers copy says another day; the top-level one wins.
        self.assertEqual(parse(scene(cron="0 4 * * 6", nested="0 4 * * 3,6")), [st(4, 0, [5])])
        only_nested = scene(nested="0 3 * * *")
        only_nested["triggers"] = []
        self.assertEqual(parse(only_nested), [])

    def test_other_robots_and_other_triggers_are_ignored(self):
        self.assertEqual(parse(scene(duid="another-robot")), [])
        self.assertEqual(parse(scene(kind="DEVICE_STATE")), [])
        self.assertEqual(parse(scene(enabled="true")), [], "only a real true counts")

    def test_odd_crons_are_skipped_not_guessed(self):
        for cron in ("*/5 2 * * *", "0 2 9 12 *", "0 2 * 1 *", "0 25 * * *", "0 2 * * 8", "garbage", None,
                     "0 2 * * 1-", "0 2 * * -1", "0 2 * * 1-x", "0 2 * * 3-1", "0 2 * * 1,", "0 2 * * 1--2"):
            self.assertEqual(parse(scene(cron=cron)), [], cron)
        self.assertEqual(parse(scene(cron="0 2 * * 0,1-2,7")), [st(2, 0, [0, 1, 6])])   # 0 and 7 are Sunday

    def test_each_routine_keeps_its_own_zone(self):
        self.assertEqual(parse(scene(tz="America/New_York", cron="0 5 * * *")),
                         [st(5, 0, tz="America/New_York")])
        self.assertEqual(parse(scene(tz="Not/AZone")), [st(2, 0, tz=None)], "unknown zone: the hub's")
        for s in parse(scene(), scene(tz="Europe/London", sid=2)):
            self.assertTrue(schedule.valid_start(s), s)

    def test_not_a_routine_list_raises(self):
        for bad in (None, {"result": None}, {"code": "request.error"}, "x"):
            with self.assertRaises(ValueError):
                schedule.parse(bad, DUID)


class Reader:
    """``schedule()`` for the watcher, counting every call (each one is a cloud request)."""

    def __init__(self, base):
        self.base = base
        self.times = [st(2, 0)]
        self.down = False
        self.reads = 0

    def __getattr__(self, name):
        return getattr(self.base, name)

    async def schedule(self):
        self.reads += 1
        if self.down:
            raise OSError("cloud down")
        return [dict(s) for s in self.times]


@override_settings(TIME_ZONE=LA_NAME, USE_TZ=True)
class WatcherScheduleTests(WatcherBase, SimpleTestCase):
    def make(self):
        self.cloud = Reader(self.reader)
        return history.Watcher(self.robot, self.cloud, self.clock)

    def nightly(self, minute, days=5):
        today = timezone.localtime(datetime.datetime.fromtimestamp(self.clock.now, datetime.UTC)).date()
        for n in range(1, days + 1):
            day = today - datetime.timedelta(days=n)
            at = datetime.datetime(day.year, day.month, day.day, minute // 60, minute % 60,
                                   tzinfo=timezone.get_current_timezone())
            self.reader.records[int(at.timestamp())] = record(int(at.timestamp()), start_type=101)

    def test_routines_replace_learning_and_are_read_once(self):
        self.nightly(180)                   # past runs would teach 03:00...
        for _ in range(200):                # ...a long stretch of polls: still one cloud read
            self.sample(HEALTHY)
        self.assertEqual(self.cloud.reads, 1)
        self.assertEqual(self.watcher.state["times"], [120])
        self.assertEqual(set(self.broker.wakes), {"pre:0200", "check:0200", "ready"})

    def test_every_good_read_is_logged_even_when_nothing_changed(self):
        self.cloud.times = [st(2, 0)]
        with self.assertLogs("bdh_roborock.history", logging.INFO) as logs:
            self.sample(HEALTHY)
        self.assertIn("routine list read: 1 start(s); wakes check:0200, pre:0200", "\n".join(logs.output))
        # Unchanged on the next read (a restart): still one line.
        self.watcher = self.make()
        self.cloud.times = [st(2, 0)]
        with self.assertLogs("bdh_roborock.history", logging.INFO) as again:
            self.sample(HEALTHY)
        text = "\n".join(again.output)
        self.assertIn("routine list read: 1 start(s)", text)
        self.assertNotIn("schedule is now", text)
        # A failed read logs only that it failed.
        self.watcher = self.make()
        self.cloud.down = True
        with self.assertLogs("bdh_roborock.history", logging.INFO) as down:
            self.sample(HEALTHY)
        self.assertNotIn("routine list read", "\n".join(down.output))

    def test_cloud_unreachable_falls_back_to_learning(self):
        self.nightly(180)
        self.cloud.down = True
        self.sample(HEALTHY)
        self.assertIsNone(self.watcher.sched)
        self.assertEqual(self.watcher.state["times"], [180])
        self.assertEqual(set(self.broker.wakes), {"pre:0300", "check:0300"})

    def test_a_failed_read_keeps_the_last_routine_schedule(self):
        self.sample(HEALTHY)
        self.watcher = self.make()          # restart; the cloud is down now
        self.cloud.down = True
        self.nightly(180)
        self.sample(HEALTHY)
        self.assertEqual(self.watcher.state["times"], [120], "the routines last read, not learning")

    def test_page_opens_read_again_only_when_old(self):
        self.sample(HEALTHY)
        self.watcher.want_schedule(self.clock.now + 60)
        self.sample(HEALTHY)
        self.assertEqual(self.cloud.reads, 1, "fresh: a page open doesn't ask")
        self.cloud.times = [st(3, 0, [0, 2, 4])]
        self.clock.step(schedule.STALE_AFTER)
        self.watcher.want_schedule(self.clock.now)
        self.sample(HEALTHY)
        self.assertEqual(self.cloud.reads, 2)
        self.assertEqual(set(self.broker.wakes), {"pre:0300", "check:0300", "ready"}, "re-armed, the old keys cancelled")
        self.assertEqual(history.load_sched(self.robot)["starts"], [st(3, 0, [0, 2, 4])])

    def test_a_failed_read_isnt_retried_until_the_next_trigger(self):
        self.cloud.down = True
        for _ in range(50):
            self.sample(HEALTHY)
        self.watcher.want_schedule(self.clock.now)
        self.sample(HEALTHY)
        self.assertEqual(self.cloud.reads, 1)

    def test_a_weekday_routine_only_wakes_on_its_days(self):
        self.cloud.times = [st(4, 0, [0, 2, 4])]
        self.sample(HEALTHY)
        starts = self.watcher.starts
        for _ in range(14):
            plan = history.wake_plan(starts, self.clock.now)
            pre = timezone.localtime(plan["pre:0400"]) + datetime.timedelta(seconds=history.PRE_WAKE)
            self.assertIn(pre.weekday(), (0, 2, 4))
            self.assertIn(timezone.localtime(plan["check:0400"]).weekday(), (0, 2, 4))
            self.clock.step(86400)
        tz = timezone.get_current_timezone()
        today = timezone.localtime(datetime.datetime.fromtimestamp(self.clock.now, datetime.UTC)).date()
        while today.weekday() != 1:         # a Tuesday 04:01: no watch window
            today += datetime.timedelta(days=1)
        at = datetime.datetime(today.year, today.month, today.day, 4, 1, tzinfo=tz).timestamp()
        self.assertIsNone(history.watch_window(starts, at))
        self.assertIsNotNone(history.watch_window(starts, at + 86400))

    def test_a_robot_timer_is_still_learned_next_to_routines(self):
        today = timezone.localtime(datetime.datetime.fromtimestamp(self.clock.now, datetime.UTC)).date()
        for n in range(1, 5):
            day = today - datetime.timedelta(days=n)
            at = int(datetime.datetime(day.year, day.month, day.day, 9, 0, tzinfo=timezone.get_current_timezone())
                     .timestamp())
            self.reader.records[at] = record(at, start_type=3)
        self.sample(HEALTHY)
        self.assertEqual(self.watcher.state["times"], [120, 540])


@override_settings(TIME_ZONE=LA_NAME, USE_TZ=True)
class DstTests(SimpleTestCase):
    """A4: wake offsets are elapsed seconds from the real occurrence, each start in its own zone."""

    def test_the_fall_back_night_wakes_three_minutes_before_not_an_hour(self):
        start = st(2, 0)
        before = datetime.datetime(2026, 11, 1, 0, 30, tzinfo=LA).timestamp()   # the night clocks go back
        at = datetime.datetime(2026, 11, 1, 2, 0, tzinfo=LA).timestamp()
        plan = history.wake_plan([start], before)
        self.assertEqual(plan["pre:0200"].timestamp(), at - history.PRE_WAKE)          # was at - 3780
        self.assertEqual(plan["check:0200"].timestamp(), at + history.CHECK_WAKE)
        self.assertEqual(history.watch_window([start], at - history.PRE_WAKE),
                         (at - history.PRE_WAKE, at + history.WATCH_AFTER), "the watch is on at the pre-wake")
        self.assertEqual(history.woken_by({"pre:0200"}, [start], at - history.PRE_WAKE + 20), "pre:0200")
        # A learned start (a plain hub minute) is the same start.
        self.assertEqual(history.wake_plan([120], before), plan)

    def test_spring_forward_offsets_are_elapsed_too(self):
        before = datetime.datetime(2026, 3, 8, 0, 30, tzinfo=LA).timestamp()
        for minute in (90, 180):           # 01:30 PST and 03:00 PDT around the gap
            at = history.next_at(minute, 0, before).timestamp()
            plan = history.wake_plan([minute], before)
            tag = f"{minute // 60:02d}{minute % 60:02d}"
            self.assertEqual(plan[f"pre:{tag}"].timestamp(), at - history.PRE_WAKE)
            self.assertEqual(plan[f"check:{tag}"].timestamp(), at + history.CHECK_WAKE)

    def test_a_zone_that_changes_on_another_date_needs_no_new_read(self):
        # A Routine in London; the hub in Los Angeles. The US moves on 8 March, the UK on 29 March:
        # in between, 10:00 London is 03:00 here, otherwise 02:00. One parse, three dates.
        london = ZoneInfo("Europe/London")
        start = st(10, 0, tz="Europe/London")
        key = "pre:" + history.start_key(start)
        self.assertTrue(key.startswith("pre:1000-"), "another zone gets its own key")
        for day, local in ((datetime.date(2026, 3, 2), 120), (datetime.date(2026, 3, 16), 180),
                           (datetime.date(2026, 4, 6), 120)):
            now = datetime.datetime(day.year, day.month, day.day, 0, 0, tzinfo=LA).timestamp()
            want = datetime.datetime(day.year, day.month, day.day, 10, 0, tzinfo=london).timestamp()
            self.assertEqual(history.wake_plan([start], now)[key].timestamp(), want - history.PRE_WAKE, day)
            self.assertEqual(history.hub_minutes([start], now), [local], day)

    def test_weekdays_are_the_routine_zones_own(self):
        # Friday 00:30 in New York is Thursday 21:30 here: the wake lands on the Thursday evening.
        start = st(0, 30, [4], tz="America/New_York")
        now = datetime.datetime(2026, 12, 7, 12, 0, tzinfo=LA).timestamp()      # a Monday
        at = history.next_at(start, 0, now).astimezone(LA)
        self.assertEqual((at.weekday(), at.hour, at.minute), (3, 21, 30))


# The 0.3.0 reader, frozen: it deletes a state file with any other shape (#14 A5).
def _valid_0_3_0(value):
    keys = {"v", "robot", "seen", "runs", "last", "failure", "claim", "wakes", "times"}
    if not isinstance(value, dict) or value.get("v") != 1 or set(value) != keys:
        return False
    return (isinstance(value["seen"], list) and all(isinstance(i, int) for i in value["seen"])
            and isinstance(value["runs"], dict) and isinstance(value["wakes"], list)
            and all(isinstance(k, str) for k in value["wakes"]) and isinstance(value["times"], list)
            and all(isinstance(m, int) and 0 <= m < 1440 for m in value["times"])
            and (value["last"] is None or isinstance(value["last"], dict))
            and (value["failure"] is None or isinstance(value["failure"], dict))
            and (value["claim"] is None or isinstance(value["claim"], dict)))


@override_settings(TIME_ZONE=LA_NAME, USE_TZ=True)
class RollbackTests(WatcherBase, SimpleTestCase):
    def make(self):
        self.cloud = Reader(self.reader)
        self.cloud.times = [st(4, 0, [0, 2, 4]), st(10, 0, tz="Europe/London")]
        return history.Watcher(self.robot, self.cloud, self.clock)

    def raw(self, name):
        from bdh_roborock import store

        return json.loads((store.data_dir() / name).read_text("utf-8"))

    def test_0_3_0_still_reads_the_shared_file(self):
        self.watched_run()                  # claims, wakes, a last clean: everything a rollback must keep
        self.assertEqual(self.cloud.reads, 1)
        value = self.raw(history.STATE_FILE)
        self.assertTrue(_valid_0_3_0(value), sorted(value))
        self.assertEqual(value["times"], history.hub_minutes(self.watcher.starts, self.clock.now))
        self.assertNotIn("starts", json.dumps(value), "the routine schedule lives in its own file")

    def test_the_schedule_file_survives_a_rollback_and_is_used_again(self):
        self.sample(HEALTHY)
        # 0.3.0 runs for a while: it rewrites the shared file in its own shape and never opens ours.
        older = {k: v for k, v in self.raw(history.STATE_FILE).items()}
        history.save(dict(older, times=[240]))
        self.cloud.down = True
        self.watcher = history.Watcher(self.robot, self.cloud, self.clock)
        self.sample(HEALTHY)
        self.assertEqual(self.watcher.starts, history.effective_starts(
            {"starts": [st(4, 0, [0, 2, 4]), st(10, 0, tz="Europe/London")]}, {}, self.clock.now))

    def test_the_schedule_file_is_scoped_and_checked(self):
        self.sample(HEALTHY)
        self.assertIsNone(history.load_sched("another-robot"))
        self.assertIsNotNone(history.load_sched(self.robot))
        from bdh_roborock import store

        for bad in ({"v": 1, "robot": self.robot, "at": 1, "starts": [{"tz": None, "h": 24, "m": 0, "days": [0]}]},
                    {"v": 2, "robot": self.robot, "at": 1, "starts": []}, "not json"):
            (store.data_dir() / history.SCHED_FILE).write_text(
                bad if isinstance(bad, str) else json.dumps(bad), "utf-8")
            self.assertIsNone(history.load_sched(self.robot), bad)
            self.assertFalse((store.data_dir() / history.SCHED_FILE).exists())

    def test_unlink_deletes_the_schedule_file(self):
        from bdh_roborock import store

        self.sample(HEALTHY)
        self.assertTrue((store.data_dir() / history.SCHED_FILE).exists())
        history.forget()
        self.assertFalse((store.data_dir() / history.SCHED_FILE).exists())


@override_settings(TIME_ZONE=LA_NAME, USE_TZ=True)
class PageOpenTests(WatcherBase, SimpleTestCase):
    """A2: only a navigation to the page may re-read the list; its status polls never do."""

    databases = {"default"}

    def make(self):
        self.cloud = Reader(self.reader)
        return history.Watcher(self.robot, self.cloud, self.clock)

    def request(self, name):
        request = RequestFactory().get("/")
        request.user = SimpleNamespace(is_authenticated=True, is_active=True, is_staff=False)
        request.session = {}
        self.assertEqual(getattr(views, name)(request).status_code, 200)
        self.sample(HEALTHY)

    def test_a_page_left_open_for_six_hours_reads_nothing_then_a_navigation_reads_once(self):
        fakes.seed_account()
        conn = fakes.StaticConnection(_clock=self.clock)
        conn.watcher = self.watcher
        connection.set_manager(conn)
        self.request("index")
        self.assertEqual(self.cloud.reads, 1)
        for _ in range(6 * 120 + 10):       # a status poll every 30 s for over six hours
            connection.Connection.touch(conn)    # the real touch too, not only the fake's
            self.request("state")
        self.assertEqual(self.cloud.reads, 1, "an open page is not a timer")
        self.request("index")
        self.assertEqual(self.cloud.reads, 2, "a new navigation reads once")
        self.request("index")
        self.assertEqual(self.cloud.reads, 2, "and not again while fresh")

class LogTests(WatcherBase, SimpleTestCase):
    def test_a_start_from_a_wake_and_a_verdict_are_logged(self):
        self.watcher.starts = [120]
        self.watcher.state["times"] = [120]
        asyncio.run(self.watcher.reconcile(self.clock.now))
        due = history.wake_plan([120], self.clock.now)["pre:0200"].timestamp()
        self.clock.now = int(due) + 20
        with self.assertLogs("bdh_roborock.history", logging.INFO) as logs:
            self.watcher = self.make()
            self.reader.records[self.clock.now - 5] = record(self.clock.now - 5)
            self.sample(HEALTHY)
        text = "\n".join(logs.output)
        self.assertIn("started by the scheduled wake pre:0200", text)
        self.assertIn("judged the run of", text)
        self.clock.now += history.WOKEN_WITHIN + 60
        with self.assertNoLogs("bdh_roborock.history", logging.INFO):
            history.Watcher(self.robot, self.reader, self.clock)


class CloudGuardTests(fakes.Base, SimpleTestCase):
    """The schedule read is one GET of one path, never redirected; nothing else gets through."""

    LIST = "/v2/user/scene/device/abc-123_X"
    EXECUTE = "/user/scene/1/execute"

    def get(self, routes, path=LIST, call=None):
        """Serve ``routes`` ({path: (status, json, location)}) locally; run ``call(base)`` or a
        ``cloud_get`` of ``path`` through a client signed for that server. Returns (result, hits)."""
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from roborock.web_api._request import PreparedRequest

        hits = []

        async def handler(request):
            hits.append((request.method, request.path, request.headers.get("Authorization"),
                         request.query_string, await request.read()))
            status, body, location = routes.get(request.path, (404, {}, None))
            return web.json_response(body, status=status, headers={"Location": location} if location else {})

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handler)

        async def go():
            server = TestServer(app)
            await server.start_server()
            base = str(server.make_url("/"))
            try:
                if call:
                    return await call(base)
                client = SimpleNamespace(
                    _rriot_request=lambda _ud, _p, **_k: PreparedRequest(base, None, {"Authorization": "Hawk t"}))
                return await guard.cloud_get(client, None, path)
            finally:
                await server.close()

        try:
            return asyncio.run(go()), hits
        except Exception as err:
            err.hits = hits
            raise

    def test_one_get_of_the_routine_list(self):
        out, hits = self.get({self.LIST: (200, {"result": [scene()]}, None)})
        self.assertEqual(hits, [("GET", self.LIST, "Hawk t", "", b"")])
        self.assertEqual(schedule.parse(out, DUID), [st(2, 0)])

    def test_a_redirect_is_refused_and_its_target_never_hit(self):
        for status in (301, 302, 303, 307, 308):
            routes = {self.LIST: (status, {}, self.EXECUTE), self.EXECUTE: (200, {"result": "ran"}, None)}
            with self.assertRaises(guard.Blocked, msg=status) as caught:
                self.get(routes)
            self.assertEqual([h[1] for h in caught.exception.hits], [self.LIST], f"{status}: one request only")

    def test_other_failures_are_errors_not_data(self):
        with self.assertRaises(ValueError):
            self.get({self.LIST: (500, {"result": []}, None)})

    def test_only_the_routine_list_is_read(self):
        signed = []
        client = SimpleNamespace(_rriot_request=lambda *a, **k: signed.append(a) or (_ for _ in ()).throw(
            AssertionError("must not be reached")))
        for path in (self.EXECUTE, "/v2/user/scene/device/abc/execute",
                     "/v2/user/scene/device/../../scene/1/execute", "/user/devices/abc/jobs",
                     "/v2/user/scene/device/", "/v2/user/scene/device/abc?x=1", None):
            with self.assertRaises(guard.Blocked, msg=path):
                asyncio.run(guard.cloud_get(client, None, path))
        self.assertEqual(signed, [], "nothing blocked was even signed")

    def test_the_real_reader_sends_one_get_without_body_or_params(self):
        from roborock.web_api import RoborockApiClient
        from roborock.web_api._request import PreparedRequest

        fakes.seed_account()
        path = f"/v2/user/scene/device/{DUID}"
        signed = []

        async def call(base):
            def rriot(self, user_data, p, *args, **kw):
                signed.append((p, args, kw))
                return PreparedRequest(base, None, {"Authorization": "Hawk t"})

            with patch.object(RoborockApiClient, "_rriot_request", rriot):
                return await fakes.REAL_SCENES(fakes.robot_record(), fakes.user_data())

        raw, hits = self.get({path: (200, {"result": [scene()]}, None)}, call=call)
        self.assertEqual(signed, [(path, (), {})])
        self.assertEqual(hits, [("GET", path, "Hawk t", "", b"")])
        self.assertEqual(schedule.parse(raw, DUID), [st(2, 0)])

    def test_writes_stay_blocked(self):
        from roborock.web_api import RoborockApiClient, UserWebApiClient

        guard.install()
        for name in guard.CLOUD_WRITES:
            if hasattr(RoborockApiClient, name):
                with self.assertRaises(guard.Blocked, msg=name):
                    asyncio.run(getattr(RoborockApiClient, name)(object(), None, 1))
        with self.assertRaises(guard.Blocked):
            asyncio.run(UserWebApiClient.execute_routine(object(), 1))
        with self.assertRaises(guard.Blocked):
            guard.check_rpc("app_start")
        self.assertTrue(callable(connection._real_scenes))