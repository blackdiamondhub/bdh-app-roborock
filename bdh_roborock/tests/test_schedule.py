"""The schedule from the Roborock app's Routines (#14): parsing traps, when it is read, the guard.

Synthetic Routine lists only (made-up ids, placeholder names).
"""

import asyncio
import datetime
import json
import logging
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase
from django.utils import timezone

from bdh_roborock import connection, guard, history, schedule

from . import fakes
from .test_history import HEALTHY, WatcherBase, record

DUID = fakes.CANARY["duid"]
LA = ZoneInfo("America/Los_Angeles")


def scene(cron="0 2 * * 0,1,2,3,4,5,6", enabled=True, trigger_enabled=True, duid=DUID, nested=None,
          tz="America/Los_Angeles", next_fire="2026-12-09T10:00:00.000+00:00", kind="TIMER", sid=1):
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


def parse(*scenes, now=None):
    now = now or datetime.datetime(2026, 12, 8, 12, 0, tzinfo=LA).timestamp()
    return schedule.parse({"result": list(scenes)}, DUID, now, LA)


class ParseTests(SimpleTestCase):
    def test_a_nightly_routine(self):
        self.assertEqual(parse(scene()), {120: [0, 1, 2, 3, 4, 5, 6]})

    def test_scene_off_but_trigger_on_is_ignored(self):
        self.assertEqual(parse(scene(enabled=False, trigger_enabled=True)), {})

    def test_a_disabled_scene_with_an_old_next_fire_time_is_ignored(self):
        old = "2026-08-26T11:00:00.000+00:00"
        self.assertEqual(parse(scene(enabled=False, next_fire=old, cron="0 4 * * 1,3,5")), {})
        # nextFireTime is never what decides: an enabled one with an old value still counts by its cron.
        self.assertEqual(parse(scene(next_fire=old, cron="0 4 * * 1,3,5")), {240: [0, 2, 4]})

    def test_only_the_top_level_triggers_count(self):
        # The nested param.triggers copy says another day; the top-level one wins.
        self.assertEqual(parse(scene(cron="0 4 * * 6", nested="0 4 * * 3,6")), {240: [5]})
        only_nested = scene(nested="0 3 * * *")
        only_nested["triggers"] = []
        self.assertEqual(parse(only_nested), {})

    def test_other_robots_and_other_triggers_are_ignored(self):
        self.assertEqual(parse(scene(duid="another-robot")), {})
        self.assertEqual(parse(scene(trigger_enabled=False)), {})
        self.assertEqual(parse(scene(kind="DEVICE_STATE")), {})
        self.assertEqual(parse(scene(enabled="true")), {}, "only a real true counts")

    def test_odd_crons_are_skipped_not_guessed(self):
        for cron in ("*/5 2 * * *", "0 2 9 12 *", "0 2 * 1 *", "0 25 * * *", "0 2 * * 8", "garbage", None):
            self.assertEqual(parse(scene(cron=cron)), {}, cron)
        self.assertEqual(parse(scene(cron="0 2 * * 0,1-2,7")), {120: [0, 1, 6]})   # 0 and 7 are Sunday

    def test_the_routine_zone_is_converted_to_the_hub_zone(self):
        # 05:00 in New York is 02:00 here; a Friday 00:30 there is Thursday 21:30 here.
        self.assertEqual(parse(scene(tz="America/New_York", cron="0 5 * * *")), {120: list(range(7))})
        self.assertEqual(parse(scene(tz="America/New_York", cron="30 0 * * 5")), {21 * 60 + 30: [3]})
        self.assertEqual(parse(scene(tz="Not/AZone")), {120: list(range(7))}, "unknown zone: the hub's")

    def test_not_a_routine_list_raises(self):
        for bad in (None, {"result": None}, {"code": "request.error"}, "x"):
            with self.assertRaises(ValueError):
                schedule.parse(bad, DUID, 0, LA)


class Reader:
    """``schedule()`` for the watcher, counting every call (each one is a cloud request)."""

    def __init__(self, base):
        self.base = base
        self.times = {120: list(range(7))}
        self.down = False
        self.reads = 0

    def __getattr__(self, name):
        return getattr(self.base, name)

    async def schedule(self):
        self.reads += 1
        if self.down:
            raise OSError("cloud down")
        return dict(self.times)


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
        self.cloud.times = {120: list(range(7))}
        for _ in range(200):                # ...a long stretch of polls: still one cloud read
            self.sample(HEALTHY)
        self.assertEqual(self.cloud.reads, 1)
        self.assertEqual(self.watcher.state["times"], [120])
        self.assertEqual(set(self.broker.wakes), {"pre:0200", "check:0200"})

    def test_cloud_unreachable_falls_back_to_learning(self):
        self.nightly(180)
        self.cloud.down = True
        self.sample(HEALTHY)
        self.assertIsNone(self.watcher.state["sched"])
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
        self.cloud.times = {180: [0, 2, 4]}
        self.clock.step(schedule.STALE_AFTER)
        self.watcher.want_schedule(self.clock.now)
        self.sample(HEALTHY)
        self.assertEqual(self.cloud.reads, 2)
        self.assertEqual(set(self.broker.wakes), {"pre:0300", "check:0300"}, "re-armed, the old keys cancelled")
        self.assertEqual(history.peek(self.robot)["days"], {"180": [0, 2, 4]})

    def test_a_failed_read_isnt_retried_until_the_next_trigger(self):
        self.cloud.down = True
        for _ in range(50):
            self.sample(HEALTHY)
        self.watcher.want_schedule(self.clock.now)
        self.sample(HEALTHY)
        self.assertEqual(self.cloud.reads, 1)

    def test_a_weekday_routine_only_wakes_on_its_days(self):
        self.cloud.times = {240: [0, 2, 4]}
        self.sample(HEALTHY)
        days = self.watcher.state["days"]
        for _ in range(14):
            plan = history.wake_plan([240], self.clock.now, days)
            for key in ("pre:0400", "check:0400"):
                self.assertIn(timezone.localtime(plan[key]).weekday() if key == "check:0400"
                              else (timezone.localtime(plan[key]) + datetime.timedelta(minutes=3)).weekday(),
                              (0, 2, 4), key)
            self.clock.step(86400)
        tz = timezone.get_current_timezone()
        today = timezone.localtime(datetime.datetime.fromtimestamp(self.clock.now, datetime.UTC)).date()
        while today.weekday() != 1:         # a Tuesday 04:01: no watch window
            today += datetime.timedelta(days=1)
        at = datetime.datetime(today.year, today.month, today.day, 4, 1, tzinfo=tz).timestamp()
        self.assertIsNone(history.watch_window([240], at, days))
        self.assertIsNotNone(history.watch_window([240], at + 86400, days))

    def test_a_robot_timer_is_still_learned_next_to_routines(self):
        today = timezone.localtime(datetime.datetime.fromtimestamp(self.clock.now, datetime.UTC)).date()
        for n in range(1, 5):
            day = today - datetime.timedelta(days=n)
            at = int(datetime.datetime(day.year, day.month, day.day, 9, 0, tzinfo=timezone.get_current_timezone())
                     .timestamp())
            self.reader.records[at] = record(at, start_type=3)
        self.sample(HEALTHY)
        self.assertEqual(self.watcher.state["times"], [120, 540])

    def test_a_0_3_0_state_file_is_kept(self):
        self.sample(HEALTHY)
        old = dict(history.peek(self.robot), last={"begin": 1, "verdict": "completed"})
        del old["days"], old["sched"]
        history.save(old)
        kept = history.peek(self.robot)
        self.assertEqual(kept["last"], {"begin": 1, "verdict": "completed"})
        self.assertEqual((kept["days"], kept["sched"]), ({}, None))
        history.save(dict(old, days={"120": [9]}, sched=None))
        self.assertIsNone(history._read_raw(), "a bad weekday is a corrupt file")


class LogTests(WatcherBase, SimpleTestCase):
    def test_a_start_from_a_wake_and_a_verdict_are_logged(self):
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
    """The schedule read is one GET of one path; nothing else gets through."""

    class Client:
        def __init__(self):
            self.sent = []

        def _rriot_request(self, _user_data, path):
            client = self

            class Prepared:
                async def request(self, method, url, **_kw):
                    client.sent.append((method, url))
                    return {"result": []}

            return Prepared()

    def test_only_the_routine_list_is_read(self):
        client = self.Client()
        asyncio.run(guard.cloud_get(client, None, "/v2/user/scene/device/abc-123_X"))
        self.assertEqual(client.sent, [("get", "/v2/user/scene/device/abc-123_X")])
        for path in ("/user/scene/1/execute", "/v2/user/scene/device/abc/execute",
                     "/v2/user/scene/device/../../scene/1/execute", "/user/devices/abc/jobs",
                     "/v2/user/scene/device/", "/v2/user/scene/device/abc?x=1", None):
            with self.assertRaises(guard.Blocked, msg=path):
                asyncio.run(guard.cloud_get(client, None, path))
        self.assertEqual(len(client.sent), 1, "nothing blocked reached the client")

    def test_the_real_reader_sends_one_get(self):
        from roborock.web_api._request import PreparedRequest

        sent = []

        async def request(self, method, url, **kw):
            sent.append((method.lower(), url, kw.get("json"), kw.get("data")))
            return {"result": [scene()]}

        fakes.seed_account()
        with patch.object(PreparedRequest, "request", request):
            raw = asyncio.run(fakes.REAL_SCENES(fakes.robot_record(), fakes.user_data()))
        self.assertEqual(sent, [("get", f"/v2/user/scene/device/{DUID}", None, None)])
        self.assertEqual(schedule.parse(raw, DUID, 0, LA), {120: list(range(7))})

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
