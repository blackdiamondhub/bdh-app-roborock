"""The last clean: records, the run watcher, the one push per run, wakes and holds.

Synthetic data only: segment ids and placeholder names, no real map or ids.
"""

import asyncio
import gzip
import json
import struct
import time
from types import SimpleNamespace

from django.test import RequestFactory, SimpleTestCase, override_settings

from bdh_roborock import connection, guard, history, homepage, store, ui, views, voice

from . import fakes

HEALTHY = {"state": 8, "battery": 90, "error_code": 0, "in_cleaning": 0}
CLEANING = {"state": 5, "battery": 80, "error_code": 0, "in_cleaning": 1}
STUCK = {"state": 12, "battery": 62, "error_code": 8, "in_cleaning": 1}
BRUSH = {"state": 12, "battery": 62, "error_code": 5, "in_cleaning": 1}
GUEST = SimpleNamespace(is_authenticated=True, is_active=True, is_staff=False)


def record(begin, minutes=40, error=0, complete=1, finish=56, start_type=101, flag=fakes.MAP_INDEX):
    return {"begin": begin, "end": begin + minutes * 60, "duration": minutes * 60, "area": 28_000_000,
            "error": error, "complete": complete, "finish_reason": finish, "start_type": start_type,
            "map_flag": flag}


def run_map(segs, robot=(70, 10), hid=fakes.HEADER_ID, width=120, height=60):
    """A run's map: two rooms side by side, the robot at ``robot``, block 11 listing ``segs``."""
    px = bytearray(b"\x01" * (width * height))
    for seg, (x0, y0, x1, y1) in {16: (1, 1, 59, 59), 17: (61, 1, 119, 59)}.items():
        for y in range(y0, y1):
            px[y * width + x0:y * width + x1] = bytes([fakes.room_byte(seg)]) * (x1 - x0)
    return fakes.map_file([fakes.image_block(bytes(px), width, height),
                           fakes.position_block(8, robot[0], robot[1], width, height),
                           fakes.block(11, bytes(segs), struct.pack("<I", len(segs)))],
                          version=(1, 0), index=hid)


class Reader:
    """The robot's records as the watcher reads them; ``down`` makes every read fail."""

    def __init__(self):
        self.records = {}
        self.maps = {}
        self.listed = None      # ids get_clean_summary returns (None = all of self.records)
        self.down = False
        self.missing = set()    # ids whose body isn't readable yet (a timeout, or not written)
        self.calls = []

    async def summary(self):
        self.calls.append("summary")
        if self.down:
            raise OSError("down")
        ids = sorted(self.records) if self.listed is None else list(self.listed)
        return {"clean_time": 1, "records": list(reversed(ids))}

    async def record(self, rid):
        self.calls.append(("record", rid))
        if self.down or rid in self.missing:
            raise OSError("down")
        return [dict(self.records[rid])]

    async def record_map(self, rid):
        self.calls.append(("map", rid))
        if rid not in self.maps:
            raise OSError("no map")
        return self.maps[rid]


class Clock:
    """Whole seconds, like the robot's record ids."""

    def __init__(self):
        self.now = int(time.time())

    def __call__(self):
        return self.now

    def step(self, seconds):
        self.now += seconds
        return self.now


class WatcherBase(fakes.Base):
    robot = "robot-hash-1"

    def setUp(self):
        super().setUp()
        self.reader = Reader()
        self.clock = Clock()
        self.watcher = self.make()

    def make(self):
        return history.Watcher(self.robot, self.reader, self.clock)

    def sample(self, status, step=30):
        now = self.clock.step(step)
        self.watcher.on_status(dict(status), now)
        asyncio.run(self.watcher.tick())
        return now

    def pushes(self):
        return [n for n in self.broker.phone_notifications if n["app"] == "roborock"]

    def watched_run(self, status=STUCK):
        """Healthy, then a clean starts and goes wrong: returns the run's first-seen time."""
        self.sample(HEALTHY)
        first = self.sample(CLEANING)
        self.sample(CLEANING)
        self.sample(status)
        return first


# ---- records -------------------------------------------------------------------

class RecordTests(SimpleTestCase):
    def rec(self, **kw):
        return history.parse_record([record(1_000, **kw)])

    def test_verdicts(self):
        self.assertEqual(history.judge(self.rec()), history.COMPLETED)
        self.assertEqual(history.judge(self.rec(complete=0, finish=60)), history.STOPPED)   # sent home
        self.assertEqual(history.judge(self.rec(complete=0, error=8, finish=34)), history.FAILED)
        self.assertEqual(history.judge(self.rec(complete=1, error=5)), history.FAILED)
        # A finish code nobody has seen yet is a failure, never a quiet "stopped".
        self.assertEqual(history.judge(self.rec(complete=0, finish=999)), history.FAILED)

    def test_garbage_is_no_record(self):
        for value in (None, [], [{}], [{"begin": "x"}], "nope", [[1, 2]]):
            self.assertIsNone(history.parse_record(value), value)
        self.assertEqual(history.parse_summary({"records": [3, 1, 2, -1, True, "x"]}), [1, 2, 3])
        self.assertEqual(history.parse_summary([100, 2, 1, [5, 4]]), [4, 5])
        self.assertEqual(history.parse_summary(None), [])

    def test_reasons_come_from_the_apps_own_table(self):
        self.assertEqual(history.reason(8), "stuck")
        self.assertEqual(history.reason(5), "main brush jammed")
        self.assertIsNone(history.reason(4242))
        # The table matches the library's error codes (a push names the right part).
        from roborock.data.v1.v1_code_mappings import RoborockErrorCode as E

        for code, lib, ours in ((5, "main_brush", "main brush"), (15, "wall_sensor", "wall sensor"),
                                (16, "tilted", "tilted"), (20, "sensor_dirt", "sensor dirty"),
                                (22, "dock", "dock"), (23, "return_to_dock", "back to the dock"),
                                (29, "filter", "filter")):
            self.assertIn(lib, E(code).name, code)
            self.assertIn(ours, ui.ERRORS[code].lower(), code)

    def test_record_map_rooms_version_and_stop_room(self):
        raw = run_map([17, 16])
        out = history.parse_record_map(raw)
        self.assertEqual({k: out[k] for k in ("segs", "hid", "stop")},
                         {"segs": [16, 17], "hid": fakes.HEADER_ID, "stop": 17})
        self.assertEqual(out["drawing"]["path"], [], "no path block: an empty path, the drawing still kept")
        self.assertEqual(history.parse_record_map(gzip.compress(raw)), out)
        # Outside every room: no stop room.
        self.assertIsNone(history.parse_record_map(run_map([16], robot=(60, 30)))["stop"])

    def test_unreadable_record_maps(self):
        for raw in (None, b"", b"rr", b"\x1f\x8bnot gzip", b"x" * 100, "text"):
            self.assertIsNone(history.parse_record_map(raw), raw)


class RecordMapGuardTests(SimpleTestCase):
    """The record map is a read: it passes both guard layers; writes and unknown methods still don't."""

    def frame(self, method):
        from roborock.protocols.v1_protocol import RequestMessage
        from roborock.roborock_message import RoborockMessageProtocol

        return RequestMessage(method, params={"start_time": 1}).encode_message(RoborockMessageProtocol.RPC_REQUEST)

    def test_both_layers(self):
        self.assertEqual(guard.check_rpc("get_clean_record_map"), "get_clean_record_map")
        self.assertEqual(guard.check_publish(self.frame("get_clean_record_map"), "mqtt"), "get_clean_record_map")
        for method in ("app_start", "app_segment_clean", "del_clean_record_map", "get_clean_record_map_v2"):
            with self.assertRaises(guard.Blocked, msg=method):
                guard.check_rpc(method)
            with self.assertRaises(guard.Blocked, msg=method):
                guard.check_publish(self.frame(method), "mqtt")

    def test_installed_library_channel_lets_it_through(self):
        import logging

        from roborock.devices.rpc import v1_channel
        from roborock.protocols.v1_protocol import RequestMessage

        guard.install()
        # Past the guard, the (absent) channel fails: anything but Blocked proves the read passed.
        with self.assertRaises(Exception) as caught:
            asyncio.run(v1_channel.RpcChannel._send_rpc(
                None, RequestMessage("get_clean_record_map", params={"start_time": 1}), logging.getLogger("t")))
        self.assertNotIsInstance(caught.exception, guard.Blocked)
        with self.assertRaises(guard.Blocked):
            asyncio.run(v1_channel.RpcChannel._send_rpc(
                None, RequestMessage("app_charge", params=None), logging.getLogger("t")))


class ReaderTests(fakes.Base, SimpleTestCase):
    def test_the_record_map_goes_over_the_map_channel_as_a_read(self):
        fakes.seed_account()
        conn = fakes.fake_connection()
        connection.set_manager(conn)
        fakes.ready(conn)
        channel = conn.fake_channels[-1]
        reader = connection._Reader(conn)
        conn.call(reader.record_map(1234), 5)
        self.assertIn("get_clean_record_map", channel.mqtt)
        sent = [p for m, p in channel.map_rpc_channel.params + channel.rpc_channel.params
                if m == "get_clean_record_map"]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].get("start_time") if isinstance(sent[0], dict) else None, 1234,
                         "the record asked for is the record read")
        self.assertEqual(channel.mqtt_writes(), [])
        conn.call(reader.summary(), 5)
        self.assertEqual(conn.fake_robot.writes, [])


# ---- the run watcher ------------------------------------------------------------

class PushTests(WatcherBase, SimpleTestCase):
    def test_a_watched_run_that_gets_stuck_pushes_once(self):
        first = self.watched_run()
        self.assertEqual(len(self.pushes()), 1)
        push = self.pushes()[0]
        self.assertEqual(push["title"], "Robot is stuck")
        self.assertIn("needs a hand", push["message"])
        self.assertEqual(push["priority"], "default")
        self.assertEqual(push["click"], "/?show=last")
        # Freed, cleaning again, stuck again: the same run, no second push.
        self.sample(CLEANING)
        self.sample(STUCK)
        self.sample(BRUSH)
        # It is sent home; the record says it failed: still one push for the run.
        self.reader.records[first - 10] = record(first - 10, error=8, complete=0, finish=34)
        self.sample(HEALTHY)
        self.sample(HEALTHY, step=history.RECORD_EVERY)
        self.assertEqual(len(self.pushes()), 1)
        state = history.peek(self.robot)
        self.assertEqual(state["failure"]["verdict"], history.FAILED)
        self.assertFalse(state["failure"]["acked"])
        self.assertNotIn("run", self.broker.holds)

    def test_other_errors_name_the_reason(self):
        self.watched_run(BRUSH)
        self.assertEqual(self.pushes()[0]["title"], "Robot needs help")
        self.assertIn("main brush jammed", self.pushes()[0]["message"])

    def test_no_room_names_in_pushes(self):
        self.watched_run()
        for name in fakes.ROOM_NAMES.values():
            self.assertNotIn(name, json.dumps(self.pushes()))

    def test_restart_mid_clean_never_pushes(self):
        first = self.sample(CLEANING)         # the first sample this process sees: a run already going
        self.sample(STUCK)
        self.reader.records[first - 300] = record(first - 300, error=8, complete=0, finish=34)
        self.sample(HEALTHY)
        self.sample(HEALTHY, step=history.RECORD_EVERY)
        self.assertEqual(self.pushes(), [])
        # The card and tile still show it.
        self.assertEqual(history.peek(self.robot)["failure"]["verdict"], history.FAILED)

    def test_restart_while_stuck_never_pushes(self):
        self.sample(STUCK)
        self.sample(STUCK)
        self.assertEqual(self.pushes(), [])

    def test_a_late_start_after_a_restart_is_watched(self):
        self.sample(HEALTHY)
        self.watcher = self.make()           # restart: a new process
        self.sample(CLEANING)
        self.sample(STUCK)
        self.assertEqual(self.pushes(), [])  # no healthy sample in this process before it began
        self.sample(HEALTHY)
        self.sample(CLEANING)
        self.sample(STUCK)
        self.assertEqual(len(self.pushes()), 1)

    def test_a_manual_stop_never_pushes(self):
        self.sample(HEALTHY)
        first = self.sample(CLEANING)
        self.reader.records[first] = record(first, minutes=5, complete=0, finish=60)
        self.sample(HEALTHY)
        self.sample(HEALTHY, step=history.RECORD_EVERY)
        self.assertEqual(self.pushes(), [])
        state = history.peek(self.robot)
        self.assertEqual(state["last"]["verdict"], history.STOPPED)
        self.assertIsNone(state["failure"])

    def test_a_delayed_record_pushes_once_when_it_arrives(self):
        self.sample(HEALTHY)
        first = self.sample(CLEANING)
        self.sample(HEALTHY)                  # over, no live error seen
        for _ in range(3):
            self.sample(HEALTHY, step=history.RECORD_EVERY)
        self.assertEqual(self.pushes(), [])
        self.assertIn("run", self.broker.holds)   # still waiting for its record
        self.reader.records[first] = record(first, error=5, complete=0, finish=34)
        self.sample(HEALTHY, step=history.RECORD_EVERY)
        self.assertEqual([p["title"] for p in self.pushes()], ["Clean didn't finish"])
        self.assertIn("main brush jammed", self.pushes()[0]["message"])
        self.assertNotIn("run", self.broker.holds)

    def test_no_record_gives_up_and_releases(self):
        self.sample(HEALTHY)
        self.sample(CLEANING)
        self.sample(HEALTHY)
        self.sample(HEALTHY, step=history.RECORD_WAIT + 1)
        self.assertEqual(self.watcher.endings, [])
        self.assertNotIn("run", self.broker.holds)
        self.assertEqual(self.pushes(), [])

    def test_an_uncertain_push_is_never_retried(self):
        from unittest.mock import patch

        from bdh_sdk import notify

        with patch.object(notify, "phone", return_value=False) as phone:
            first = self.watched_run()
            self.sample(CLEANING)
            self.sample(STUCK)
            self.assertEqual(phone.call_count, 1)
        self.assertEqual(history.peek(self.robot)["claim"], {str(first): "uncertain"})
        self.sample(BRUSH)
        self.assertEqual(self.pushes(), [])

    def test_the_claim_survives_a_restart(self):
        first = self.watched_run()
        self.watcher = self.make()
        self.assertEqual(self.watcher.state["claim"], {str(first): "sent"})


class RunBindingTests(WatcherBase, SimpleTestCase):
    def test_a_failed_claim_write_sends_nothing(self):
        from unittest.mock import patch

        with patch.object(history, "save", side_effect=OSError("disk")):
            self.watched_run()
        self.assertEqual(self.pushes(), [])
        self.assertIsNone(self.watcher.state["claim"])

    def test_back_to_back_runs_keep_their_own_records(self):
        """Run 1 fails (its record late), run 2 starts at once and is stopped by hand: one push, for run 1."""
        self.sample(HEALTHY)
        first1 = self.sample(CLEANING)
        self.sample(HEALTHY)                          # run 1 over, no live error
        first2 = self.sample(CLEANING)                # run 2 right after
        self.sample(HEALTHY)                          # stopped by hand
        self.assertEqual([e["first"] for e in self.watcher.endings], [first1, first2])
        r1 = dict(record(first1 - 5, error=5, complete=0, finish=34), end=first2 - 10)
        r2 = dict(record(first2 - 5, complete=0, finish=60), end=first2 + 40)
        self.reader.records.update({first1 - 5: r1, first2 - 5: r2})
        self.sample(HEALTHY, step=history.RECORD_EVERY)
        self.assertEqual([p["title"] for p in self.pushes()], ["Clean didn't finish"])
        self.assertEqual(self.watcher.state["claim"], {str(first1): "sent", f"rec:{first1 - 5}": "sent"})
        self.assertEqual(self.watcher.endings, [])
        self.assertNotIn("run", self.broker.holds)

    def test_the_record_a_run_falls_inside_wins_over_a_neighbour(self):
        x = int(self.clock.now)
        before = history.parse_record([record(x - 200, minutes=3)])           # ends x - 20: within slack
        inside = history.parse_record([record(x - 5, error=5, complete=0, finish=34)])
        self.watcher.recent = [(before, history.COMPLETED), (inside, history.FAILED)]
        self.assertIs(self.watcher._match({"first": x})[0], inside)

    def test_an_earlier_failure_read_first_never_pushes_for_a_later_manual_stop(self):
        """Staggered: catch-up reads a just-ended failure; a new run starts and is stopped before its record exists."""
        now = int(self.clock.now)
        old = now - 3 * 86400
        self.reader.records[old] = record(old)
        self.reader.records[now - 480] = record(now - 480, minutes=8, error=8, complete=0, finish=34)  # ends at now
        self.sample(HEALTHY)                          # first look: the failure is history, silent
        first = self.sample(CLEANING)                 # 60 s after the failure's end, inside the old slack
        self.sample(HEALTHY)                          # stopped by hand; its record isn't written yet
        self.sample(HEALTHY, step=history.RECORD_EVERY)
        self.assertEqual(self.pushes(), [], "the earlier failure isn't this run's")
        self.assertEqual(len(self.watcher.endings), 1, "still waiting for its own record")
        self.reader.records[first - 5] = dict(record(first - 5, complete=0, finish=60), end=first + 40)
        self.sample(HEALTHY, step=history.RECORD_EVERY)
        self.assertEqual(self.pushes(), [])
        self.assertEqual(self.watcher.endings, [])
        self.assertIsNone(self.watcher.state["claim"])

    def test_a_manual_stop_never_pushes_for_the_next_runs_failed_record(self):
        """Reverse order: A is stopped by hand, B starts, gets stuck (one push), and B's record lands before A's."""
        self.sample(HEALTHY)
        first_a = self.sample(CLEANING)
        self.sample(HEALTHY)                          # A stopped by hand; its record is late
        first_b = self.sample(CLEANING)
        self.sample(STUCK)                            # B's live error: the one push
        self.sample(HEALTHY)                          # B sent home
        self.assertEqual(len(self.pushes()), 1)
        self.reader.records[first_b - 5] = dict(record(first_b - 5, error=8, complete=0, finish=34), end=first_b + 90)
        self.sample(HEALTHY, step=history.RECORD_EVERY)
        self.reader.records[first_a - 5] = dict(record(first_a - 5, complete=0, finish=60), end=first_a + 35)
        self.sample(HEALTHY, step=history.RECORD_WAIT)
        self.assertEqual([p["key"] for p in self.pushes()], [f"run:{first_b}"], "one push, none for A")
        self.assertNotIn(str(first_a), self.watcher.state["claim"])
        self.assertIn(f"rec:{first_b - 5}", self.watcher.state["claim"], "B's record is spoken for")

    def test_a_record_both_runs_fall_inside_never_sends_a_final_push(self):
        """Overlap: with clock skew B's record starts before A's first sample, so both runs fit it."""
        self.sample(HEALTHY)
        first_a = self.sample(CLEANING)
        self.sample(HEALTHY)                          # A stopped by hand; its record is late
        first_b = self.sample(CLEANING)
        self.sample(STUCK)                            # B's live error: the one push
        self.sample(HEALTHY)
        self.assertEqual(len(self.pushes()), 1)
        begin = first_a - 20                          # robot clock 20 s+ ahead: A and B both inside
        self.reader.records[begin] = dict(record(begin, error=8, complete=0, finish=34), end=first_b + 90)
        self.sample(HEALTHY, step=history.RECORD_EVERY)
        self.sample(HEALTHY, step=history.RECORD_WAIT)
        self.assertEqual([p["key"] for p in self.pushes()], [f"run:{first_b}"], "the live push stays the only one")
        self.assertNotIn(str(first_a), self.watcher.state["claim"])
        self.assertEqual(self.watcher.state["last"]["begin"], begin, "the tile still has the record")
        self.assertEqual(self.watcher.endings, [])

    def test_a_live_error_is_pushed_for_its_own_run(self):
        self.sample(HEALTHY)
        first1 = self.sample(CLEANING)
        self.watcher.on_status(dict(STUCK), self.clock.step(30))     # queued, not ticked yet
        self.watcher.on_status(dict(HEALTHY), self.clock.step(30))   # run 1 over
        self.watcher.on_status(dict(CLEANING), self.clock.step(30))  # run 2 begins
        asyncio.run(self.watcher.tick())
        self.assertEqual(self.watcher.state["claim"], {str(first1): "sent"})


class CatchUpTests(WatcherBase, SimpleTestCase):
    def test_a_missing_body_is_retried_in_order(self):
        old = int(self.clock.now) - 3 * 86400
        self.reader.records[old] = record(old)
        self.sample(HEALTHY)
        night, morning = old + 86400, old + 2 * 86400
        self.reader.records[night] = record(night, error=8, complete=0, finish=34)
        self.reader.records[morning] = record(morning, minutes=3, complete=0, finish=60)
        self.reader.missing = {night}                  # its body times out this time
        self.watcher = self.make()
        self.sample(HEALTHY)
        self.assertFalse(self.watcher.caught_up)
        self.assertIsNone(history.peek(self.robot)["failure"])
        self.assertNotIn(("record", morning), self.reader.calls, "nothing after the gap is read yet")
        self.reader.missing = set()
        self.sample(HEALTHY, step=history.RECORD_EVERY)
        self.assertTrue(self.watcher.caught_up)
        state = history.peek(self.robot)
        self.assertEqual(state["failure"]["begin"], night, "the manual stop after it can't hide it")
        self.assertEqual(state["last"]["begin"], morning)

    def test_an_incomplete_check_holds_the_app_up_past_the_idle_stop(self):
        from bdh_sdk import lifecycle

        held = []

        def hold(key, until, reason):
            held.append((key, until))
            return lifecycle.hold(key, until, reason)

        self.watcher.lifecycle = SimpleNamespace(cancel_wake=lifecycle.cancel_wake, wake_at=lifecycle.wake_at,
                                                 hold=hold, release=lifecycle.release)
        old = int(self.clock.now) - 3 * 86400
        self.reader.records[old] = record(old)
        self.reader.down = True                       # the check wake finds the robot's history unreadable
        start = self.sample(HEALTHY)
        checks = [until for key, until in held if key == "check"]
        self.assertEqual(len(checks), 1)
        lease = checks[0].timestamp() - start
        self.assertGreaterEqual(lease, history.RECORD_WAIT, "covers the whole retry window")
        self.assertLessEqual(lease, history.RECORD_WAIT + history.RECORD_EVERY, "a fixed, short lease")
        self.assertIn("check", self.broker.holds)
        # 12 min on (past the 10 min idle stop), the failure's record can be read.
        self.reader.down = False
        late = start + 60
        self.reader.records[late] = record(late, minutes=8, error=8, complete=0, finish=34)
        self.clock.step(12 * 60 - history.RECORD_EVERY)
        self.sample(HEALTHY, step=history.RECORD_EVERY)
        self.assertTrue(self.watcher.caught_up)
        self.assertEqual(history.peek(self.robot)["failure"]["begin"], late)
        self.assertNotIn("check", self.broker.holds, "released once caught up")
        self.assertEqual(len([k for k, _ in held if k == "check"]), 1, "taken once")

    def test_retrying_is_bounded(self):
        self.reader.down = True
        self.sample(HEALTHY)
        self.sample(HEALTHY, step=history.RECORD_WAIT + history.RECORD_EVERY)
        self.assertTrue(self.watcher.caught_up)
        self.assertNotIn("check", self.broker.holds, "the lease ends with the window")

    def test_first_look_only_takes_the_latest_run(self):
        base = int(self.clock.now) - 5 * 86400
        for day in range(3):
            self.reader.records[base + day * 86400] = record(base + day * 86400, error=5, complete=0, finish=34)
        self.sample(HEALTHY)
        state = history.peek(self.robot)
        self.assertEqual(state["last"]["begin"], base + 2 * 86400)
        self.assertEqual(state["failure"]["begin"], base + 2 * 86400, "older runs are history, not failures")
        # The older ones are read only for their start types (the schedule).
        self.assertEqual(sorted(state["runs"]), sorted(str(base + d * 86400) for d in range(3)))
        self.assertEqual(self.pushes(), [])

    def test_a_failure_then_a_manual_stop_while_asleep_keeps_the_failure(self):
        old = int(self.clock.now) - 3 * 86400
        self.reader.records[old] = record(old)
        self.sample(HEALTHY)                  # history known up to `old`
        night, morning = old + 86400, old + 2 * 86400
        self.reader.records[night] = record(night, error=8, complete=0, finish=34)
        self.reader.records[morning] = record(morning, minutes=3, complete=0, finish=60)
        self.reader.maps[night] = run_map([16, 17])
        self.watcher = self.make()            # woken later: replays both, in order
        self.sample(HEALTHY)
        state = history.peek(self.robot)
        self.assertEqual(state["failure"]["begin"], night)
        self.assertEqual(state["failure"]["segs"], [16, 17])
        self.assertEqual(state["last"]["verdict"], history.STOPPED)
        self.assertEqual(self.pushes(), [])   # not watched live: card and tile only
        # A completed run after it clears it.
        later = morning + 3600
        self.reader.records[later] = record(later)
        self.watcher.caught_up = False
        self.sample(HEALTHY, step=history.RECORD_EVERY + 1)
        self.assertIsNone(history.peek(self.robot)["failure"])

    def test_an_unreachable_robot_is_retried_later(self):
        self.reader.down = True
        self.sample(HEALTHY)
        self.assertFalse(self.watcher.caught_up)
        self.reader.down = False
        self.sample(HEALTHY, step=history.RECORD_EVERY)
        self.assertTrue(self.watcher.caught_up)

    def test_acknowledge(self):
        rid = int(self.clock.now) - 3600
        self.reader.records[rid] = record(rid, error=8, complete=0, finish=34)
        self.sample(HEALTHY)
        self.assertTrue(self.watcher.acknowledge())
        self.assertTrue(history.peek(self.robot)["failure"]["acked"])
        self.assertFalse(self.watcher.acknowledge())


class StateFileTests(WatcherBase, SimpleTestCase):
    def test_corrupt_oversized_or_another_robots_state_starts_fresh(self):
        path = store.data_dir() / history.STATE_FILE
        for text in ("{", json.dumps({"v": 99}), "x" * (history.MAX_STATE_BYTES + 1)):
            path.write_text(text, "utf-8")
            self.assertEqual(history.load(self.robot), history._empty(self.robot))
            self.assertFalse(path.exists())
        other = history._empty("robot-hash-2")
        other["wakes"] = ["pre:0157"]
        history.save(other)
        self.broker.wakes["pre:0157"] = {"at": None, "reason": ""}
        self.assertEqual(history.load(self.robot)["robot"], self.robot)
        self.assertNotIn("pre:0157", self.broker.wakes)

    def test_sign_out_forgets_everything(self):
        state = history._empty(self.robot)
        state["wakes"] = ["pre:0157", "check:0600"]
        history.save(state)
        for key in state["wakes"]:
            self.broker.wakes[key] = {"at": None, "reason": ""}
        self.broker.holds["run"] = {"until": None, "reason": ""}
        store.wipe_all()
        self.assertFalse((store.data_dir() / history.STATE_FILE).exists())
        self.assertEqual(self.broker.wakes, {})
        self.assertEqual(self.broker.holds, {})


# ---- schedule, wakes and holds ---------------------------------------------------

@override_settings(TIME_ZONE="America/Los_Angeles", USE_TZ=True)
class ScheduleTests(WatcherBase, SimpleTestCase):
    def nightly(self, days, minute=120, jitter=0):
        import datetime

        from django.utils import timezone

        runs = {}
        today = timezone.localtime().date()
        for n in range(1, days + 1):
            day = today - datetime.timedelta(days=n)
            at = datetime.datetime(day.year, day.month, day.day, minute // 60, minute % 60,
                                   tzinfo=timezone.get_current_timezone()) + datetime.timedelta(minutes=jitter * (n == 2))
            runs[str(int(at.timestamp()))] = 101
        return runs

    def test_learns_a_nightly_start(self):
        self.assertEqual(history.learn_times(self.nightly(3, jitter=2), time.time()), [120])
        self.assertEqual(history.learn_times(self.nightly(2), time.time()), [])      # too few days
        manual = {k: 1 for k in self.nightly(5)}                                     # app starts don't count
        self.assertEqual(history.learn_times(manual, time.time()), [])

    def test_wakes_follow_local_time_across_dst(self):
        import datetime
        from zoneinfo import ZoneInfo

        tz = ZoneInfo("America/Los_Angeles")
        before = datetime.datetime(2026, 11, 1, 0, 30, tzinfo=tz).timestamp()   # the night clocks go back
        plan = history.wake_plan([120], before)
        self.assertEqual(plan["pre:0200"].astimezone(tz).strftime("%H:%M"), "01:57")
        self.assertEqual(plan["check:0200"].astimezone(tz).strftime("%H:%M"), "06:00")
        after = history.next_at(120, 0, datetime.datetime(2026, 11, 2, 3, 0, tzinfo=tz).timestamp())
        self.assertEqual(after.astimezone(tz).strftime("%m-%d %H:%M"), "11-03 02:00")

    def test_reconcile_arms_and_cancels(self):
        self.watcher.starts = [120]
        asyncio.run(self.watcher.reconcile(self.clock.now))
        self.assertEqual(set(self.broker.wakes), {"pre:0200", "check:0200"})
        self.watcher.starts = [180]
        asyncio.run(self.watcher.reconcile(self.clock.now))
        self.assertEqual(set(self.broker.wakes), {"pre:0300", "check:0300"})
        self.assertEqual(history.peek(self.robot)["wakes"], ["check:0300", "pre:0300"])

    def test_an_existing_schedule_is_learned_at_install(self):
        for rid in self.nightly(5):
            self.reader.records[int(rid)] = record(int(rid), start_type=101)
        self.sample(HEALTHY)
        self.assertEqual(self.watcher.state["times"], [120])
        self.assertTrue({"pre:0200", "check:0200"} <= set(self.broker.wakes))
        self.assertEqual(self.pushes(), [])

    def test_a_late_scheduled_start_is_watched_from_the_wake(self):
        import datetime

        from django.utils import timezone

        self.watcher.starts = [120]
        tomorrow = timezone.localtime(datetime.datetime.fromtimestamp(self.clock.now, datetime.UTC)).date() \
            + datetime.timedelta(days=1)
        start = int(datetime.datetime(tomorrow.year, tomorrow.month, tomorrow.day, 2, 0,
                                      tzinfo=timezone.get_current_timezone()).timestamp())
        self.clock.now = start - history.PRE_WAKE + 10       # the pre-start wake
        self.sample(HEALTHY, step=0)
        self.assertIn("watch", self.broker.holds)
        for _ in range(40):                                   # 20 min late
            self.sample(HEALTHY)
        self.sample(CLEANING)
        self.assertNotIn("watch", self.broker.holds)
        self.assertIn("run", self.broker.holds)
        self.sample(STUCK)
        self.assertEqual([p["title"] for p in self.pushes()], ["Robot is stuck"])

    def test_a_failed_wake_cancel_is_kept_and_retried(self):
        from bdh_sdk import lifecycle

        failing = {"n": 1}

        def cancel(key):
            if failing["n"]:
                failing["n"] -= 1
                raise OSError("broker")
            return lifecycle.cancel_wake(key)

        self.watcher.lifecycle = SimpleNamespace(cancel_wake=cancel, wake_at=lifecycle.wake_at,
                                                 hold=lifecycle.hold, release=lifecycle.release)
        self.watcher.starts = [120]
        asyncio.run(self.watcher.reconcile(self.clock.now))
        self.watcher.starts = [180]
        asyncio.run(self.watcher.reconcile(self.clock.now))
        self.assertIn("check:0200", self.broker.wakes)
        self.assertIn("check:0200", history.peek(self.robot)["wakes"], "kept for the next try")
        asyncio.run(self.watcher.reconcile(self.clock.now + history.RECORD_EVERY))
        self.assertNotIn("check:0200", self.broker.wakes)
        self.assertEqual(history.peek(self.robot)["wakes"], ["check:0300", "pre:0300"])

    def test_unlink_releases_a_catch_up_lease_before_any_state(self):
        from bdh_sdk import lifecycle

        lifecycle.hold("check", self.watcher._at(self.clock.now + 600), "reading a scheduled clean")
        self.assertIsNone(history._read_raw())
        history.forget()
        self.assertNotIn("check", self.broker.holds)

    def test_unlink_keeps_only_the_wakes_it_couldnt_cancel(self):
        from unittest.mock import patch

        from bdh_sdk import lifecycle

        state = history._empty(self.robot)
        state["wakes"] = ["pre:0157"]
        state["seen"] = [1]
        history.save(state)
        self.broker.wakes["pre:0157"] = {"at": None, "reason": ""}
        with patch.object(lifecycle, "cancel_wake", side_effect=OSError("broker")):
            history.forget()
        left = json.loads((store.data_dir() / history.STATE_FILE).read_text("utf-8"))
        self.assertEqual((left["robot"], left["wakes"], left["seen"]), (None, ["pre:0157"], []))
        fresh = history.load("robot-hash-2")               # the next robot linked
        self.assertNotIn("pre:0157", self.broker.wakes)
        self.assertEqual(fresh["wakes"], [])

    def test_the_hold_outlasts_the_record_wait_despite_a_broker_blip(self):
        from bdh_sdk import lifecycle

        blip = {"n": 1}

        def hold(key, until, reason):
            if reason == "reading the last clean" and blip["n"]:
                blip["n"] -= 1
                raise OSError("broker")
            return lifecycle.hold(key, until, reason)

        self.watcher.lifecycle = SimpleNamespace(cancel_wake=lifecycle.cancel_wake, wake_at=lifecycle.wake_at,
                                                 hold=hold, release=lifecycle.release)
        self.sample(HEALTHY)
        first = self.sample(CLEANING)
        ended = self.sample(HEALTHY)
        self.assertEqual(blip["n"], 0, "the first try failed")
        self.sample(HEALTHY, step=history.RECORD_EVERY)
        self.assertGreaterEqual(self.watcher.hold_until, ended + history.RECORD_WAIT)
        self.reader.records[first] = record(first, minutes=1, error=5, complete=0, finish=34)
        self.clock.now = ended + 15 * 60
        self.sample(HEALTHY, step=0)
        self.assertEqual([p["title"] for p in self.pushes()], ["Clean didn't finish"])
        self.assertNotIn("run", self.broker.holds)

    def test_the_record_wait_hold_stays_under_the_run_horizon(self):
        self.sample(HEALTHY)
        first = self.sample(CLEANING)
        self.clock.now = first + history.RUN_HORIZON - 5 * 60
        self.sample(CLEANING, step=0)
        self.sample(HEALTHY)
        self.assertLessEqual(self.watcher.hold_until, first + history.RUN_HORIZON)

    def test_the_run_hold_is_capped(self):
        self.sample(HEALTHY)
        first = self.sample(CLEANING)
        for _ in range(40):                    # a run that never ends
            self.sample(CLEANING, step=10 * 60)
        self.assertLessEqual(self.watcher.hold_until, first + history.RUN_HORIZON)

    def test_a_watch_hold_only_inside_the_window(self):
        import datetime

        from django.utils import timezone

        self.watcher.starts = [120]
        today = timezone.localtime(datetime.datetime.fromtimestamp(self.clock.now, datetime.UTC)).date()
        start = datetime.datetime(today.year, today.month, today.day, 2, 0,
                                  tzinfo=timezone.get_current_timezone()).timestamp()
        self.assertIsNone(history.watch_window([120], start - 3600))
        self.assertEqual(history.watch_window([120], start - 60),
                         (start - history.PRE_WAKE, start + history.WATCH_AFTER))


# ---- the page, the tile, the seen button and voice ------------------------------

def scene(status, **fields):
    now = time.time()
    base = {"status": dict(status, map_status=(fakes.MAP_INDEX << 2) | 3), "status_at": now - 2,
            "status_via": "local", "mapping": {seg: iot for seg, iot, _ in fakes.MAPPING}, "mapping_at": now - 5,
            "room_names": dict(fakes.ROOM_NAMES), "map_raw": fakes.ten_r_like(),
            "map_index": fakes.MAP_INDEX, "map_at": now - 30}
    base.update(fields)
    return fakes.StaticConnection(**base)


class PageDataTests(fakes.Base, SimpleTestCase):
    def setUp(self):
        super().setUp()
        fakes.seed_account()
        self.robot = store.duid_hash(fakes.CANARY["duid"])

    def failure(self, acked=False, **rec):
        begin = int(time.time()) - 3 * 3600
        state = history._empty(self.robot)
        entry = history.summary_of(history.parse_record([record(begin, error=8, complete=0, finish=34, **rec)]),
                                   history.FAILED, {"segs": [16, 17], "hid": fakes.HEADER_ID, "stop": 17})
        state["failure"] = dict(entry, acked=acked)
        state["last"] = entry
        history.save(state)
        return entry

    def proven(self, status, episode_start, asked):
        import dataclasses

        conn = scene(status)
        conn.watcher = SimpleNamespace(episode={"start": episode_start, "error": status["error_code"]})
        conn._map = dataclasses.replace(conn._map, asked=asked, made=conn.binding.add_time)
        connection.set_manager(conn)
        return conn

    def test_stuck_header_names_the_room_only_from_a_drawing_after_the_error(self):
        start = time.time() - 120
        conn = self.proven(STUCK, start, asked=start + 5)
        out = ui.build(conn, False)
        self.assertTrue(out["robot"]["marker"]["current"])
        self.assertEqual(out["robot"]["t"], "Stuck in " + fakes.ROOM_NAMES["9003"])  # robot drawn in 18
        self.assertTrue(out["robot"]["sub"].startswith("Since "))
        # A drawing asked for before the error began: last known, no room.
        conn = self.proven(STUCK, start, asked=start - 5)
        out = ui.build(conn, False)
        self.assertFalse(out["robot"]["marker"]["current"])
        self.assertEqual(out["robot"]["t"], "Stuck")
        self.assertRegex(out["robot"]["sub"], r"^Since .+ · Finding where it stopped…$")

    def test_each_fact_once_in_the_error_header(self):
        start = time.time() - 120
        out = ui.build(self.proven(STUCK, start, asked=start + 5), False)["robot"]
        self.assertNotIn("pill", out, "the title says Stuck")
        self.assertNotIn("battery", out["sub"].lower(), "the battery has its own pill")
        self.assertEqual(out["batt"], 62)
        self.assertIsNone(out.get("facts2"))
        self.assertEqual(out["note"], ui.NOTE_STUCK)
        self.assertTrue(out["marker"]["stuck"])

    def test_a_stale_sample_never_makes_the_marker_current(self):
        start = time.time() - 300
        conn = self.proven(STUCK, start, asked=start + 5)
        conn.status_at = time.time() - connection.STALE_AFTER - 5
        out = ui.build(conn, False)
        self.assertEqual(out["link"], "stale")
        self.assertFalse(out["robot"]["marker"]["current"])

    def test_a_replaced_map_in_the_same_slot_is_not_current(self):
        import dataclasses

        start = time.time() - 120
        conn = self.proven(STUCK, start, asked=start + 5)
        conn._map = dataclasses.replace(conn._map, made=conn.binding.add_time + 1)
        self.assertFalse(ui.build(conn, False)["robot"]["marker"]["current"])

    def test_outside_every_room(self):
        import dataclasses

        start = time.time() - 120
        conn = self.proven(STUCK, start, asked=start + 5)
        # On the wall between two rooms.
        conn._map = dataclasses.replace(conn._map, raw=fakes.ten_r_like(robot=(60, 10)))
        self.assertEqual(ui.build(conn, False)["robot"]["t"], "Stuck, see the map")

    def test_other_errors(self):
        start = time.time() - 120
        conn = self.proven(BRUSH, start, asked=start - 5)
        out = ui.build(conn, False)
        self.assertEqual(out["robot"]["t"], "Needs help: main brush jammed")
        self.assertNotIn("pill", out["robot"])
        self.assertFalse(out["robot"]["marker"]["stuck"])
        self.assertEqual(out["robot"]["note"], "Clear hair or string from the main brush, then press the robot's "
                                               "power button to carry on, or tap Send home.")
        self.assertNotIn("main brush", out["robot"]["sub"].lower())

    def test_card_failure_then_seen(self):
        self.failure()
        conn = scene(HEALTHY)
        connection.set_manager(conn)
        card = ui.build(conn, False)["last"]
        self.assertEqual(card["verdict"], history.FAILED)
        self.assertTrue(card["reason"].startswith("stuck"))
        self.assertTrue(card["seen"])
        self.assertIn("Last clean didn't finish", homepage.status().text)
        # Marked as seen: the card shows the same run without the button; the tile goes back.
        state = history.peek(self.robot)
        state["failure"]["acked"] = True
        history.save(state)
        card = ui.build(conn, False)["last"]
        self.assertFalse(card["seen"])
        self.assertNotIn("didn't finish", homepage.status().text)

    def test_card_room_names_only_on_the_same_map(self):
        import dataclasses

        self.failure()
        conn = scene(HEALTHY)
        conn._map = dataclasses.replace(conn._map, made=conn.binding.add_time)
        connection.set_manager(conn)
        card = ui.build(conn, False)["last"]
        a, b = sorted([fakes.ROOM_NAMES["9001"], fakes.ROOM_NAMES["9002"]])
        self.assertEqual(card["rooms"], f"Rooms: {a} and {b}")
        self.assertEqual(card["reason"], "stuck in " + fakes.ROOM_NAMES["9002"])
        # The drawing can't be shown to be that map (unknown creation time): time and area only.
        conn._map = dataclasses.replace(conn._map, made=None)
        card = ui.build(conn, False)["last"]
        self.assertIsNone(card["rooms"])
        self.assertEqual(card["reason"], "stuck")
        self.assertEqual(card["summary"], "40 min · 28 m²")
        # A run from before today's map was made never gets today's names.
        conn._map = dataclasses.replace(conn._map, made=conn.binding.add_time)
        state = history.peek(self.robot)
        state["failure"]["begin"] = conn.binding.add_time - 10
        history.save(state)
        self.assertIsNone(ui.build(conn, False)["last"]["rooms"])
        # Another map version in the same slot: no names either.
        state["failure"]["begin"] = int(time.time()) - 3600
        state["failure"]["hid"] = fakes.HEADER_ID + 1
        history.save(state)
        self.assertIsNone(ui.build(conn, False)["last"]["rooms"])

    def test_card_hidden_during_a_run_and_in_error(self):
        self.failure()
        for status in (CLEANING, STUCK, {"state": 10, "error_code": 0, "in_cleaning": 1}, {"state": 6, "error_code": 0}):
            conn = scene(status)
            connection.set_manager(conn)
            self.assertIsNone(ui.build(conn, False)["last"], status)

    def test_tile_precedence(self):
        self.failure()
        for status, words in ((STUCK, "Needs help"), (CLEANING, "Cleaning"), (HEALTHY, "Last clean didn't finish")):
            connection.set_manager(scene(status))
            self.assertIn(words, homepage.status().text, status)

    def seen(self, conn):
        connection.set_manager(conn)
        request = RequestFactory().post("/", "{}", content_type="application/json")
        request.user = GUEST
        request._dont_enforce_csrf_checks = True
        return views.seen(request)

    def test_seen_endpoint(self):
        self.failure()
        busy = scene(CLEANING)
        busy.watcher = history.Watcher(self.robot, Reader(), time.time)
        self.assertEqual(self.seen(busy).status_code, 409)
        self.assertFalse(history.peek(self.robot)["failure"]["acked"])
        docked = scene(HEALTHY)
        docked.watcher = history.Watcher(self.robot, Reader(), time.time)
        reply = self.seen(docked)
        self.assertEqual(reply.status_code, 200)
        self.assertTrue(json.loads(reply.content)["ok"])
        self.assertTrue(history.peek(self.robot)["failure"]["acked"])
        # GET is refused (POST only, CSRF enforced by the hub's middleware).
        request = RequestFactory().get("/")
        request.user = GUEST
        self.assertEqual(views.seen(request).status_code, 405)

    def test_voice_status_names_the_stuck_room_only_when_current(self):
        start = time.time() - 120
        conn = self.proven(STUCK, start, asked=start + 5)
        say = voice.status({})["say"]
        self.assertEqual(say, f"The robot is stuck in {fakes.ROOM_NAMES['9003']}.")
        conn = self.proven(STUCK, start, asked=start - 5)
        self.assertEqual(voice.status({})["say"], "The robot is stuck.")
