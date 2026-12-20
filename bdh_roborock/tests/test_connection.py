"""The connection layer: local-only writes, the room binding, the allowlist, the LAN gate."""

import asyncio
import contextlib
import dataclasses
import json
import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from bdh_roborock import connection, guard, store, ui

from . import fakes

class LiveBase(fakes.Base):
    """A real Connection on a fake robot, started and bound."""

    def setUp(self):
        super().setUp()
        fakes.seed_account()
        self.conn = fakes.fake_connection()
        connection.set_manager(self.conn)
        fakes.ready(self.conn)
        self.robot = self.conn.fake_robot
        self.channel = self.conn.fake_channels[0]
        self.local = self.channel._local_channel

    def rev(self):
        return self.conn.binding.rev

    def sends(self, method):
        return self.local.sent.count(method)

    def cleaning(self, **extra):
        self.robot.status.update(dict(state=5, in_cleaning=3), **extra)

    def poll(self):
        self.assertTrue(self.conn.call(self.conn.refresh_status(), 5))

    def build(self):
        """The page state, without waking the poll loop (which would re-read the binding)."""
        with patch.object(self.conn, "touch", lambda: None):
            return ui.build(self.conn, False)


class WriteTests(LiveBase, SimpleTestCase):
    def test_room_clean_sends_once_over_local_only(self):
        out = self.conn.command("rooms", [16, 18], self.rev())
        self.assertEqual(out, {"result": "ok", "reason": None})
        self.assertEqual(self.sends("app_segment_clean"), 1)
        self.assertEqual(self.robot.writes, [("app_segment_clean", [{"segments": [16, 18]}])])
        self.assertEqual(self.channel.mqtt_writes(), [])
        # Liveness, then the binding (status, floors, mapping, status) on the same local session.
        before = self.local.sent[:self.local.sent.index("app_segment_clean")]
        self.assertEqual(before[-5:], ["get_status", "get_status", "get_multi_maps_list",
                                       "get_room_mapping", "get_status"])

    def test_params_never_carry_suction_or_mop_settings(self):
        self.conn.command("rooms", [17], self.rev())
        (method, params), = self.robot.writes
        self.assertEqual(params, [{"segments": [17]}])
        for key in ("fan_power", "water_box_mode", "mop_mode", "clean_order_mode", "repeat"):
            self.assertNotIn(key, json.dumps(params))
        for method in ("set_custom_mode", "set_customize_clean_mode", "set_water_box_custom_mode", "set_mop_mode"):
            self.assertNotIn(method, self.local.sent)
            self.assertNotIn(method, self.channel.mqtt)

    def test_drop_after_delivery_is_not_confirmed_and_never_replayed(self):
        rev = self.rev()
        self.robot.behaviour["app_segment_clean"] = "drop"
        out = self.conn.command("rooms", [16], rev)
        self.assertEqual(out["result"], "maybe")
        self.assertEqual(self.sends("app_segment_clean"), 1)
        self.assertEqual(len(self.robot.writes), 1)
        self.assertEqual(self.channel.mqtt_writes(), [])
        # The local session is gone: the poll loop keeps reading over MQTT but never writes.
        self.conn.touch()
        fakes.wait_for(lambda: self.conn.status_via == "cloud", what="cloud status")
        self.assertIsNone(self.conn.binding)
        self.assertFalse(self.conn.binding_ok())
        self.assertEqual(self.sends("app_segment_clean"), 1)
        self.assertEqual(self.channel.mqtt_writes(), [])
        again = self.conn.command("rooms", [16], rev)
        self.assertEqual(again, {"result": "not_sent", "reason": "no_local"})
        self.assertEqual(self.sends("app_segment_clean"), 1)
        self.assertEqual(self.channel.mqtt_writes(), [])

    def test_lost_reply_is_not_confirmed(self):
        self.cleaning()
        self.robot.behaviour["app_charge"] = "silent"
        with patch.object(connection, "WRITE_DEADLINE", 3.0):
            out = self.conn.command("home")
        self.assertEqual(out, {"result": "maybe", "reason": "no_reply"})
        self.assertEqual(self.sends("app_charge"), 1)
        self.assertEqual(self.channel.mqtt_writes(), [])

    def test_reply_to_another_request_is_not_confirmation(self):
        self.robot.behaviour["app_start"] = 'reply:{"id": 1, "result": "ok"}'
        with patch.object(connection, "WRITE_DEADLINE", 3.0):
            out = self.conn.command("whole")
        self.assertEqual(out, {"result": "maybe", "reason": "no_reply"})
        self.assertEqual(self.sends("app_start"), 1)

    def test_malformed_replies_are_not_confirmed_and_never_resent(self):
        for body, reason in (('{"result": {}}', "unexpected_reply"),
                             ('{"result": "okay"}', "unexpected_reply"),
                             ('{"result": ["ok", "ok"]}', "unexpected_reply"),
                             ('{"nothing": 1}', "bad_reply"),
                             ('{"error": "x"}', "bad_reply"),
                             ('{"error": {"code": true}}', "bad_reply"),
                             ('{"result": "ok", "error": {"code": -1}}', "bad_reply")):
            self.robot.behaviour["app_start"] = "reply:" + body
            before = self.sends("app_start")
            out = self.conn.command("whole")
            self.assertEqual(out, {"result": "maybe", "reason": reason}, body)
            self.assertEqual(self.sends("app_start") - before, 1, body)
        self.assertEqual(self.channel.mqtt_writes(), [])

    def test_unknown_method_reply_is_not_sent(self):
        self.robot.behaviour["app_start"] = 'reply:{"result": "unknown_method"}'
        self.assertEqual(self.conn.command("whole"), {"result": "not_sent", "reason": "unsupported"})

    def test_deadline_spent_before_dispatch_sends_nothing(self):
        rev = self.rev()
        self.robot.on_mapping = lambda: time.sleep(1.3)
        with patch.object(connection, "WRITE_DEADLINE", 1.6):
            out = self.conn.command("rooms", [16], rev)
        self.assertEqual(out, {"result": "not_sent", "reason": "timeout"})
        self.assertEqual(self.sends("app_segment_clean"), 0)
        self.assertEqual(self.robot.writes, [])

    def test_slow_liveness_read_that_spends_the_deadline_sends_nothing(self):
        self.cleaning()
        self.robot.delay["get_status"] = 1.3
        with patch.object(connection, "WRITE_DEADLINE", 1.6):
            out = self.conn.command("pause")
        self.assertEqual(out, {"result": "not_sent", "reason": "timeout"})
        self.assertEqual(self.sends("app_pause"), 0)
        self.assertEqual(self.robot.writes, [])

    def test_no_local_session_sends_nothing(self):
        rev = self.rev()
        self.local.is_connected = False
        for action, args in (("pause", ()), ("home", ()), ("whole", ()), ("resume", ()), ("rooms", ([16], rev))):
            out = self.conn.command(action, *args)
            self.assertEqual(out, {"result": "not_sent", "reason": "no_local"}, action)
        self.assertEqual(self.robot.writes, [])
        self.assertEqual(self.channel.mqtt_writes(), [])

    def test_liveness_failure_sends_nothing(self):
        self.cleaning()
        self.robot.behaviour["get_status"] = "silent"
        with patch.object(connection, "WRITE_DEADLINE", 2.0), patch.object(connection, "READ_TIMEOUT", 0.5):
            out = self.conn.command("pause")
        self.assertEqual(out, {"result": "not_sent", "reason": "no_reply"})
        self.assertEqual(self.sends("app_pause"), 0)

    def test_liveness_error_reply_sends_nothing(self):
        self.robot.behaviour["get_status"] = "refuse"
        self.assertEqual(self.conn.command("whole"), {"result": "not_sent", "reason": "no_status"})
        self.assertEqual(self.robot.writes, [])

    def test_robot_refusal_is_not_sent(self):
        self.cleaning()
        self.robot.behaviour["app_pause"] = "refuse"
        self.assertEqual(self.conn.command("pause"), {"result": "not_sent", "reason": "robot_refused"})

    def test_pause_resume_home(self):
        self.cleaning()
        self.assertEqual(self.conn.command("pause")["result"], "ok")
        self.robot.status.update(state=10, in_cleaning=3)
        self.assertEqual(self.conn.command("resume")["result"], "ok")
        self.assertEqual(self.conn.command("home")["result"], "ok")
        self.assertEqual([w[0] for w in self.robot.writes], ["app_pause", "resume_segment_clean", "app_charge"])

    def test_resume_follows_the_paused_job(self):
        for in_cleaning, method in ((1, "app_start"), (2, "resume_zoned_clean"), (3, "resume_segment_clean")):
            self.robot.writes.clear()
            self.robot.status.update(state=10, in_cleaning=in_cleaning)
            self.assertEqual(self.conn.command("resume")["result"], "ok")
            self.assertEqual([w[0] for w in self.robot.writes], [method])

    def test_docked_resume_is_refused(self):
        # On the dock, app_start would begin a new whole-home clean.
        for status in (dict(state=8, in_cleaning=0), dict(state=8, in_cleaning=1), dict(state=100, in_cleaning=3),
                       dict(state=10, in_cleaning=0), dict(state=10, in_cleaning=3, in_returning=1)):
            self.robot.status.update(status)
            self.assertEqual(self.conn.command("resume"), {"result": "not_sent", "reason": "not_paused"}, status)
            self.robot.status.pop("in_returning", None)
        self.robot.status.update(state=10, in_cleaning=3, error_code=8)
        self.assertEqual(self.conn.command("resume")["reason"], "robot_error")
        self.assertEqual(self.robot.writes, [])

    def test_pause_needs_a_running_job(self):
        for state in (8, 100, 10, 22, 33):
            self.robot.status.update(state=state)
            self.assertEqual(self.conn.command("pause"), {"result": "not_sent", "reason": "not_running"}, state)
        for state in (5, 6, 11, 18, 34):
            self.robot.writes.clear()
            self.robot.status.update(state=state, in_cleaning=1)
            self.assertEqual(self.conn.command("pause")["result"], "ok", state)

    def test_send_home_when_already_home(self):
        for state in (8, 100, 6, 15, 22, 33):
            self.robot.status.update(state=state, in_cleaning=0)
            self.assertEqual(self.conn.command("home"), {"result": "not_sent", "reason": "already_home"}, state)
        self.assertEqual(self.robot.writes, [])
        self.robot.status.update(state=8, in_cleaning=1)  # charging mid-clean: home ends the job
        self.assertEqual(self.conn.command("home")["result"], "ok")

    def test_whole_home(self):
        self.assertEqual(self.conn.command("whole")["result"], "ok")
        self.assertEqual(self.robot.writes, [("app_start", [])])

    def test_new_cleans_only_from_rest(self):
        rev = self.rev()
        for status, reason in ((dict(state=5, in_cleaning=1), "busy_robot"),
                               (dict(state=10, in_cleaning=3), "busy_robot"),
                               (dict(state=22, in_cleaning=0), "busy_robot"),
                               (dict(state=33, in_cleaning=0), "busy_robot"),
                               (dict(state=6, in_cleaning=0), "busy_robot"),
                               (dict(state=8, in_cleaning=0, error_code=3), "robot_error"),
                               (dict(state=12, in_cleaning=0), "robot_error"),
                               (dict(state="8", in_cleaning=0), "no_status")):
            self.robot.status.update(error_code=0)
            self.robot.status.update(status)
            self.assertEqual(self.conn.command("whole"), {"result": "not_sent", "reason": reason}, status)
            self.assertEqual(self.conn.command("rooms", [16], rev), {"result": "not_sent", "reason": reason}, status)
        self.assertEqual(self.robot.writes, [])

    def test_choice_uses_fresh_status_not_the_cached_one(self):
        # The page saw "docked"; the robot has since started cleaning.
        self.robot.status.update(state=5, in_cleaning=1)
        self.assertEqual(self.conn.command("whole"), {"result": "not_sent", "reason": "busy_robot"})
        self.assertEqual(self.robot.writes, [])

    def test_changed_mapping_refuses(self):
        rev = self.rev()
        self.robot.mapping.append([21, "9005", 14])
        self.assertEqual(self.conn.command("rooms", [16], rev), {"result": "not_sent", "reason": "map_changed"})
        self.assertEqual(self.robot.writes, [])

    def test_unknown_segment_refuses(self):
        self.assertEqual(self.conn.command("rooms", [33], self.rev()), {"result": "not_sent", "reason": "map_changed"})
        self.assertEqual(self.conn.command("rooms", [16], "not-a-rev"), {"result": "not_sent", "reason": "map_changed"})
        self.assertEqual(self.robot.writes, [])

    def test_switched_map_refuses(self):
        rev = self.rev()
        self.robot.status["map_status"] = (1 << 2) | 3
        out = self.conn.command("rooms", [16], rev)
        self.assertEqual(out, {"result": "not_sent", "reason": "map_changed"})
        self.assertEqual(self.robot.writes, [])

    def test_bad_segments_refuse(self):
        for segs in (None, [], [0], [64], ["16"], [True], 16, list(range(1, 40))):
            out = self.conn.command("rooms", segs, self.rev())
            self.assertEqual(out["result"], "not_sent", segs)
        self.assertEqual(self.robot.writes, [])

    def test_passes_one_to_three_only(self):
        self.assertEqual(self.conn.command("rooms", [16], self.rev(), passes=2)["result"], "ok")
        for bad in (4, 0, "2", True):
            self.assertEqual(self.conn.command("rooms", [16], self.rev(), passes=bad)["reason"], "passes", bad)
        self.assertEqual(self.robot.writes, [("app_segment_clean", [{"segments": [16], "repeat": 2}])])

    def test_one_write_at_a_time(self):
        self.cleaning()
        self.robot.behaviour["app_pause"] = "silent"
        results = []
        with patch.object(connection, "WRITE_DEADLINE", 3.0):
            t = threading.Thread(target=lambda: results.append(self.conn.command("pause")))
            t.start()
            fakes.wait_for(lambda: "app_pause" in self.local.sent, what="first pause sent")
            second = self.conn.command("home")
            t.join()
        self.assertEqual(second, {"result": "not_sent", "reason": "busy"})
        self.assertEqual(results, [{"result": "maybe", "reason": "no_reply"}])
        self.assertEqual(self.sends("app_charge"), 0)

    def test_status_and_mapping_cache_is_scrubbed(self):
        text = (store.data_dir() / store.CACHE_FILE).read_text()
        for value in fakes.CANARY.values():
            self.assertNotIn(value, text)
        data = json.loads(text)
        self.assertEqual(data["v"], store.CACHE_VERSION)
        self.assertEqual(data["robot"], store.duid_hash(fakes.CANARY["duid"]))


class BindingTests(LiveBase, SimpleTestCase):
    def test_binding_comes_from_the_robot_over_local(self):
        b = self.conn.binding
        self.assertEqual((b.flag, b.floors), (fakes.MAP_INDEX, 1))
        self.assertEqual(b.mapping, {16: "9001", 17: "9002", 18: "9003", 19: "9004", 20: "9999"})
        self.assertTrue(self.conn.binding_ok())
        self.assertIn("get_multi_maps_list", self.local.sent)
        self.assertNotIn("get_multi_maps_list", self.channel.mqtt)

    def test_switch_during_the_mapping_read_refuses_even_with_shared_ids(self):
        # Both maps use segment ids 16-20: only the status flag around the read tells them apart.
        rev = self.rev()

        def switch():
            self.robot.status["map_status"] = (1 << 2) | 3
            self.robot.on_mapping = None
        self.robot.on_mapping = switch
        self.assertEqual(self.conn.command("rooms", [16], rev), {"result": "not_sent", "reason": "map_changed"})
        self.assertEqual(self.robot.writes, [])
        self.assertIsNone(self.conn.binding)

    def test_a_b_a_needs_a_fresh_local_read(self):
        rev = self.rev()
        self.robot.status["map_status"] = (1 << 2) | 3
        self.poll()
        self.assertIsNone(self.conn.binding)
        self.assertFalse(self.conn.binding_ok())
        self.robot.status["map_status"] = (fakes.MAP_INDEX << 2) | 3
        self.poll()
        self.assertIsNone(self.conn.binding, "a status read alone never re-binds")
        self.assertFalse(self.conn.binding_ok())
        self.assertTrue(self.conn.call(self.conn.refresh_binding(), 5))
        self.assertEqual(self.rev(), rev)
        self.assertTrue(self.build()["rooms_ok"])

    def test_map_taps_only_on_a_drawing_fetched_under_this_binding(self):
        # Another layout with the same segment ids (the robot re-made its map
        # meanwhile): what makes it tappable is being fetched between two equal
        # local binding reads, not what the drawing looks like.
        self.robot.map_bytes = fakes.ten_r_like(width=90, height=80)
        self.assertTrue(self.conn.call(self.conn.refresh_map(), 5))
        self.assertEqual(self.conn.map_snapshot().bind, self.rev())
        data = ui.map_json(self.conn)
        self.assertEqual({r["seg"] for r in data["rooms"]}, {16, 17, 18, 19, 20})
        self.assertEqual((data["match"], data["bind"], data["gen"]), ("ok", self.rev(), self.conn.gen))
        self.assertTrue(all(r["tap"] for r in data["rooms"]))
        self.conn.map_index = 1          # a drawing fetched while the robot was on another map
        data = ui.map_json(self.conn)
        self.assertEqual((data["match"], data["bind"]), ("unproven", None))
        self.assertFalse(any(r["tap"] for r in data["rooms"]))
        self.assertTrue(self.build()["rooms_ok"], "the room list still works")

    def test_map_reply_is_one_snapshot_when_the_poll_drops_it_midway(self):
        # The poll loop drops or replaces the drawing between the reads of one
        # request. Every reply must still describe one drawing, without errors.
        real_bind, real_view = self.conn.binding_ok, self.conn.map_view

        def dropping_binding_ok(*a, **k):
            self.conn._map = connection.NO_DRAWING
            return real_bind(*a, **k)
        with patch.object(self.conn, "binding_ok", dropping_binding_ok):
            self.conn.call(self.conn.refresh_map(), 5)
            state = self.build()                       # used to raise TypeError in map_key
            self.assertIn("rev", state["map"])

        self.conn.call(self.conn.refresh_map(), 5)
        first = self.conn.map_snapshot()
        other = fakes.ten_r_like(width=90, height=80)

        def replacing_view(snap=None):
            view = real_view(snap)
            self.conn._map = connection.MapSnap(other, first.index, time.time())   # the poll moved on
            return view
        with patch.object(self.conn, "map_view", replacing_view):
            data = ui.map_json(self.conn)
        self.assertEqual(data["key"].split(".")[0], self.conn.map_key(first), "the key names the drawing returned")
        self.assertEqual(data["w"], real_view(first).as_json(commandable=set())["w"])
        self.assertNotEqual(self.conn.map_key(first),
                            self.conn.map_key(connection.MapSnap(other, first.index, 0)))

    def test_state_reads_one_binding_when_the_poll_unbinds_midway(self):
        real_bind = self.conn.binding_ok

        def unbinding(*a, **k):
            ok = real_bind(*a, **k)
            self.conn._unbind("no_local")              # the poll loop, between two reads
            return ok
        with patch.object(self.conn, "binding_ok", unbinding):
            state = self.build()                       # used to raise AttributeError on binding.rev
        self.assertTrue(state["rooms_ok"])
        self.assertIsNotNone(state["rev"])

    def test_actionable_labels_come_from_the_binding_they_are_sent_with(self):
        # The poll loop publishes a new binding: same segment ids, rooms
        # swapped. Force the in-between state a request can see (one of
        # binding / mapping already new, the other still old): the chips that
        # can be chosen must be labelled from the binding whose rev they carry.
        old = dict(self.conn.binding.mapping)
        swapped = dict(old)
        swapped[16], swapped[17] = old[17], old[16]
        names = self.conn.room_names
        for binding_map, display_map in ((swapped, old), (old, swapped)):
            self.conn.binding = dataclasses.replace(self.conn.binding, mapping=binding_map)
            self.conn.mapping = dict(display_map)
            state = self.build()
            self.assertTrue(state["rooms_ok"])
            self.assertEqual(state["rev"], self.conn.binding.rev)
            chips = {r["seg"]: r["name"] for r in state["rooms"]}
            self.assertEqual(chips[16], names[binding_map[16]])
            self.assertEqual(chips[17], names[binding_map[17]])
        self.assertNotEqual(names[old[16]], names[old[17]], "the test needs two different names")

    def test_two_floors_disable_rooms_but_not_whole_home(self):
        self.robot.floors = 2
        self.assertFalse(self.conn.call(self.conn.refresh_binding(), 5))
        self.assertEqual(self.conn.binding_error, "floors")
        state = self.build()
        self.assertFalse(state["rooms_ok"])
        self.assertEqual(state["rooms_off"], "floors")
        self.assertIsNone(state["rev"])
        self.assertEqual(self.conn.command("rooms", [16], "x" * 12), {"result": "not_sent", "reason": "floors"})
        self.assertEqual(self.robot.writes, [])
        self.assertEqual(self.conn.command("whole")["result"], "ok")

    def test_malformed_floor_list_fails_closed(self):
        for body in ('{"result": [{"multi_map_count": 1, "map_info": [{"mapFlag": 9}]}]}',
                     '{"result": [{"multi_map_count": 2, "map_info": [{"mapFlag": 3}]}]}',
                     '{"result": [{"multi_map_count": "1", "map_info": [{"mapFlag": 3}]}]}',
                     '{"result": []}', '{"result": "ok"}', '{"error": {"code": -1}}'):
            self.robot.behaviour["get_multi_maps_list"] = "reply:" + body
            self.assertFalse(self.conn.call(self.conn.refresh_binding(), 5), body)
            self.assertEqual(self.conn.binding_error, "unverified", body)
            state = self.build()
            self.assertFalse(state["rooms_ok"])
            self.assertEqual(state["rooms_off"], "unverified")
        self.assertEqual(self.conn.command("rooms", [16], "x" * 12),
                         {"result": "not_sent", "reason": "map_unverified"})
        self.assertEqual(self.robot.writes, [])

    def test_malformed_mapping_fails_closed(self):
        self.robot.behaviour["get_room_mapping"] = 'reply:{"result": [[16]]}'
        self.assertFalse(self.conn.call(self.conn.refresh_binding(), 5))
        self.assertFalse(self.build()["rooms_ok"])

    def test_old_binding_stops_offering_rooms(self):
        self.conn.binding = dataclasses.replace(self.conn.binding, at=time.time() - connection.BINDING_TTL - 1)
        self.assertFalse(self.conn.binding_ok())
        self.assertFalse(self.build()["rooms_ok"])

    def test_cloud_status_never_offers_rooms(self):
        self.local.is_connected = False
        self.conn.touch()
        fakes.wait_for(lambda: self.conn.status_via == "cloud", what="cloud status")
        state = self.build()
        self.assertFalse(state["rooms_ok"])
        self.assertTrue(state["rooms"], "the list still shows, read-only")

    def test_map_is_bound_to_the_status_flag_not_the_header(self):
        self.assertEqual(self.conn.map_index, fakes.MAP_INDEX)
        self.assertEqual(self.conn.map_view().map_index, fakes.HEADER_ID)

    def test_map_fetched_across_a_floor_switch_is_discarded(self):
        rev = self.rev()

        def switch():
            self.robot.status["map_status"] = (1 << 2) | 3
        self.robot.on_map = switch
        self.assertFalse(self.conn.call(self.conn.refresh_map(), 5))
        self.assertEqual(self.conn.map_error, "MapChanged")
        self.assertIsNone(self.conn.map_raw, "the old drawing is dropped too")
        # The read after the fetch may bind the new map (a fresh local read), never the old one.
        self.assertTrue(self.conn.binding is None or self.conn.binding.flag == 1, self.conn.binding)
        self.assertEqual(self.conn.command("rooms", [16], rev), {"result": "not_sent", "reason": "map_changed"})
        self.assertEqual(self.robot.writes, [])

    def test_a_drawn_map_never_drops_to_the_placeholder_while_the_robot_is_on_it(self):
        # A voice start: the map is drawn, cleaning starts, and the cloud map
        # fetch then fails (timeout, bad reply, a flag read that disagrees).
        # The binding and LAN are fine, so the page keeps the drawing.
        self.robot.status["in_cleaning"] = 1
        self.robot.status["state"] = 5
        before = ui.build(self.conn, False)["map"]
        drawn = ui.map_json(self.conn)
        self.assertTrue(before["available"])
        self.assertNotIn("off", drawn)

        def timeout():
            raise asyncio.TimeoutError
        for reason, broken in (("TimeoutError", lambda: setattr(self.robot, "on_map", timeout)),
                               ("Unsupported", lambda: setattr(self.robot, "map_bytes", b"not a map"))):
            with self.subTest(reason):
                good = self.robot.map_bytes
                broken()
                try:
                    self.assertFalse(self.conn.call(self.conn.refresh_map(), 5))
                    self.assertEqual(self.conn.map_error, reason)
                    state = self.build()
                    self.assertTrue(state["map"]["available"], "the drawing stays")
                    self.assertTrue(state["rooms_ok"])
                    again = ui.map_json(self.conn)
                    self.assertNotIn("off", again)
                    self.assertEqual(again["key"], drawn["key"], "same drawing, nothing to refetch")
                finally:
                    self.robot.on_map, self.robot.map_bytes = None, good

    def test_failed_map_fetch_without_a_fresh_local_binding_drops_the_drawing(self):
        # The local link dropped: the old binding is still held, but it was not
        # read during this refresh, so it can't confirm the drawing.
        self.assertIsNotNone(self.conn.map_raw)
        held = self.conn.binding
        self.assertIsNotNone(held)
        self.local.is_connected = False
        self.robot.map_bytes = b"not a map"
        self.assertFalse(self.conn.call(self.conn.refresh_map(), 5))
        self.assertIsNone(self.conn.map_raw, "an old binding proves nothing")
        self.assertEqual(ui.map_json(self.conn)["off"], "unavailable")
        self.assertFalse(any(r.get("tap") for r in ui.map_json(self.conn).get("rooms", [])))

    def test_failed_map_fetch_drops_a_drawing_of_a_map_remade_in_the_same_slot(self):
        self.assertIsNotNone(self.conn.map_raw)
        self.robot.add_time += 1                  # the robot re-made its map; same slot
        self.robot.map_bytes = b"not a map"
        self.assertFalse(self.conn.call(self.conn.refresh_map(), 5))
        self.assertEqual(self.conn.binding.flag, fakes.MAP_INDEX, "same slot")
        self.assertIsNone(self.conn.map_raw, "a drawing of the old map is not kept")
        self.assertFalse(self.build()["map"]["available"])
        self.assertEqual(ui.map_json(self.conn)["off"], "unavailable")

    def test_failed_map_fetch_drops_a_drawing_of_another_map(self):
        self.robot.map_bytes = b"not a map"
        self.robot.status["map_status"] = (1 << 2) | 3     # now on another floor
        self.conn.call(self.conn.refresh_status(), 5)
        self.assertFalse(self.conn.call(self.conn.refresh_map(), 5))
        self.assertIsNone(self.conn.map_raw)
        self.assertEqual(ui.map_json(self.conn)["off"], "unavailable")

    def test_map_without_a_status_flag_is_not_fetched(self):
        self.conn.map_raw = self.conn.map_index = self.conn.map_at = None
        self.robot.status["map_status"] = (63 << 2) | 3
        sent = len(self.channel.mqtt)
        self.assertFalse(self.conn.call(self.conn.refresh_map(), 5))
        self.assertNotIn("get_map_v1", self.channel.mqtt[sent:])
        self.assertIsNone(self.conn.map_raw)

    def test_concurrent_map_views_parse_once(self):
        from bdh_roborock import masks

        self.conn._map_views = {}
        calls = []
        real = masks.parse

        def slow(raw, **kw):
            calls.append(1)
            time.sleep(0.3)
            return real(raw, **kw)
        with patch.object(masks, "parse", slow):
            threads = [threading.Thread(target=self.conn.map_view) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(len(calls), 1)


class MapTapTests(LiveBase, SimpleTestCase):
    """When the drawing may select room chips (``ui.match``), checked on a live fake robot."""

    def listed(self, **change):
        """The robot's room list, with ``{seg: (iot, name)}`` changes (None removes)."""
        rooms = {seg: (iot, fakes.ROOM_NAMES.get(iot, "")) for seg, iot, _ in fakes.MAPPING}
        for seg, value in change.items():
            seg = int(seg.lstrip("s"))
            if value is None:
                rooms.pop(seg, None)
            else:
                rooms[seg] = value
        self.robot.listed_rooms = [{"id": s, "iot_name_id": i, "iot_name": n, "tag": 14}
                                   for s, (i, n) in sorted(rooms.items())]

    def rebind_and_fetch(self):
        self.assertTrue(self.conn.call(self.conn.refresh_map(), 5))
        return ui.map_json(self.conn)

    def map_fetches(self):
        return self.channel.mqtt.count("get_map_v1")

    def test_a_binding_change_during_the_fetch_leaves_the_drawing_unproven(self):
        self.robot.on_map = lambda: self.listed(s16=("9001", "Studio B"))
        data = self.rebind_and_fetch()
        self.assertIsNone(self.conn.map_snapshot().bind)
        self.assertEqual((data["match"], data["bind"]), ("unproven", None))
        self.assertFalse(any(r["tap"] for r in data["rooms"]))
        state = self.build()
        self.assertTrue(state["rooms_ok"], "the list still works")
        self.assertIn("Studio B", [r["name"] for r in state["rooms"]], "names come from the robot")

    def test_a_binding_change_after_the_fetch_stops_taps_until_one_refetch(self):
        self.rebind_and_fetch()
        old = self.rev()
        fetched = self.map_fetches()
        self.listed(s16=("9001", "Studio B"))           # renamed in the Roborock app
        self.assertTrue(self.conn.call(self.conn.refresh_binding(), 5))
        self.assertNotEqual(self.rev(), old)
        data = ui.map_json(self.conn)
        self.assertEqual((data["match"], data["bind"]), ("unproven", None), "drawn under the old binding")
        self.assertFalse(any(r["tap"] for r in data["rooms"]))
        # The poll loop fetches a drawing under the new binding straight away, once.
        self.conn.touch()
        fakes.wait_for(lambda: self.conn.map_snapshot().bind == self.rev(), what="a drawing under the new binding")
        self.conn.touch()
        time.sleep(0.5)
        self.assertEqual(self.map_fetches(), fetched + 1)
        data = ui.map_json(self.conn)
        self.assertEqual(data["match"], "ok")
        self.assertEqual({r["seg"]: r["name"] for r in data["rooms"]}[16], "Studio B")

    def test_a_drawn_segment_with_another_room_id_is_unmatched(self):
        self.listed(s17=("9003", "Gallery"))
        data = self.rebind_and_fetch()
        self.assertEqual(data["match"], "unmatched")
        self.assertEqual(self.build()["map"]["match"], "unmatched")
        self.assertFalse(any(r["tap"] or r["name"] for r in data["rooms"]), "no labels that may be wrong")
        self.assertTrue(self.build()["rooms_ok"])

    def test_a_listed_room_with_no_pixels_is_hidden_not_a_mismatch(self):
        # #29: a room the robot lists but the map doesn't draw doesn't exist for the page.
        self.robot.mapping.append([21, "9005", 14])
        self.listed(s21=("9005", "Loft"))
        data = self.rebind_and_fetch()
        self.assertIn(21, self.conn.binding.mapping)
        self.assertEqual((data["match"], data["bind"]), ("ok", self.rev()))
        self.assertTrue(all(r["tap"] for r in data["rooms"] if r["seg"] != 20))
        state = self.build()
        self.assertTrue(state["rooms_ok"])
        self.assertEqual(state["map"]["match"], "ok")
        self.assertNotIn(21, {r["seg"] for r in state["rooms"]})
        self.assertNotIn("Loft", [r["name"] for r in state["rooms"]])

    def test_a_room_erased_after_the_map_was_drawn_is_hidden_and_the_map_tappable_again(self):
        # #29 as it happened: a drawn map, then the room's whole area is marked
        # removed in the Roborock app (block 17, bit 16). The next drawing matches.
        self.rebind_and_fetch()
        self.assertIn(19, {r["seg"] for r in self.build()["rooms"]})
        self.robot.map_bytes = fakes.ten_r_like(removed=[(61, 32, 119, 59)])   # all of room 19
        self.robot.add_time += 60                    # the robot saved the edited map
        self.assertTrue(self.conn.call(self.conn.refresh_binding(), 5))
        self.conn.touch()
        fakes.wait_for(lambda: self.conn.map_snapshot().bind == self.rev(), what="a drawing under the new binding")
        self.assertIn(19, self.conn.binding.mapping, "the robot still lists it")
        data = ui.map_json(self.conn)
        self.assertEqual(data["match"], "ok")
        self.assertNotIn(19, {r["seg"] for r in data["rooms"]})
        self.assertTrue(all(r["tap"] for r in data["rooms"] if r["seg"] != 20))
        state = self.build()
        self.assertEqual(state["map"]["match"], "ok")
        self.assertNotIn(19, {r["seg"] for r in state["rooms"]})
        self.assertNotIn("Atrium", [r["name"] for r in state["rooms"]])
        self.assertEqual(len(state["rooms"]), 4)

    def test_a_partly_removed_room_is_still_a_room(self):
        self.robot.map_bytes = fakes.ten_r_like(removed=[(61, 32, 90, 59)])   # half of room 19
        data = self.rebind_and_fetch()
        self.assertEqual(data["match"], "ok")
        room = next(r for r in data["rooms"] if r["seg"] == 19)
        self.assertEqual((room["name"], room["tap"]), ("Atrium", True))
        self.assertIn("Atrium", [r["name"] for r in self.build()["rooms"]])

    def test_a_hidden_room_is_refused_at_dispatch(self):
        # #29 review: hiding is enforced on the write path, not only in the pickers.
        # A page opened before the room was erased still holds its chip and the current rev.
        from django.test import RequestFactory

        from bdh_roborock import views

        self.robot.map_bytes = fakes.ten_r_like(removed=[(61, 32, 119, 59)])   # all of room 19
        self.rebind_and_fetch()
        self.assertIn(19, self.conn.binding.mapping)

        def page_start(segs):
            body = {"action": "rooms", "segments": segs, "rev": self.rev(), "gen": self.conn.gen}
            request = RequestFactory().post("/", json.dumps(body), content_type="application/json")
            request.user = SimpleNamespace(is_authenticated=True, is_active=True, is_staff=False)
            request._dont_enforce_csrf_checks = True
            return json.loads(views.command(request).content)
        self.assertEqual(page_start([19]), {"result": "not_sent", "reason": "room_hidden"})
        self.assertEqual(page_start([16, 19]), {"result": "not_sent", "reason": "room_hidden"})
        self.assertEqual(self.conn.command("rooms", [19], self.rev()), {"result": "not_sent", "reason": "room_hidden"})
        self.assertEqual(self.robot.writes, [])
        self.assertEqual(page_start([16])["result"], "ok")

    def test_a_partly_removed_room_still_starts(self):
        self.robot.map_bytes = fakes.ten_r_like(removed=[(61, 32, 90, 59)])   # half of room 19
        self.rebind_and_fetch()
        self.assertEqual(self.conn.command("rooms", [19], self.rev())["result"], "ok")

    def test_without_a_drawing_nothing_is_known_hidden_and_starts_as_before(self):
        self.robot.map_bytes = fakes.ten_r_like(removed=[(61, 32, 119, 59)])
        self.robot.cloud_down = True                  # no drawing can be fetched (it comes over the cloud)
        self.conn.map_raw = None                      # never drawn
        self.assertEqual(self.conn.command("rooms", [19], self.rev())["result"], "ok")

    def test_nothing_is_hidden_without_a_drawing_fetched_under_this_binding(self):
        self.robot.map_bytes = fakes.ten_r_like(removed=[(61, 32, 119, 59)])
        self.rebind_and_fetch()
        self.robot.mapping.append([21, "9005", 14])   # split in the Roborock app: a new binding
        self.listed(s21=("9005", "Loft"))
        self.assertTrue(self.conn.call(self.conn.refresh_binding(), 5))
        segs = {r["seg"] for r in self.build()["rooms"]}
        self.assertTrue({19, 21} <= segs, "unproven drawing: every listed room shows")

    def test_a_drawn_segment_the_robot_does_not_list_is_unmatched(self):
        self.listed(s20=None)
        self.robot.mapping = [m for m in self.robot.mapping if m[0] != 20]
        self.assertEqual(self.rebind_and_fetch()["match"], "unmatched")

    def test_no_room_list_from_the_robot_is_unmatched(self):
        self.robot.listed_rooms = []
        data = self.rebind_and_fetch()
        self.assertEqual(data["match"], "unmatched")
        self.assertTrue(self.build()["rooms_ok"])

    def test_a_listed_room_that_is_not_drawn_or_mapped_is_ignored_and_never_sent(self):
        self.listed(s22=("9006", "Ghost"))
        data = self.rebind_and_fetch()
        self.assertEqual(data["match"], "ok")
        self.assertNotIn(22, {r["seg"] for r in data["rooms"]})
        self.assertNotIn(22, {r["seg"] for r in self.build()["rooms"]})
        self.assertEqual(self.conn.command("rooms", [22], self.rev()), {"result": "not_sent", "reason": "map_changed"})
        self.assertEqual(self.robot.writes, [])

    def test_an_unnamed_area_is_drawn_but_is_never_a_room(self):
        self.robot.mapping = [[s, "-1" if s == 20 else i, t] for s, i, t in self.robot.mapping]
        self.listed(s20=("-1", ""))
        data = self.rebind_and_fetch()
        self.assertEqual(self.conn.binding.areas, {20})
        self.assertNotIn(20, self.conn.binding.mapping)
        self.assertEqual(data["match"], "ok")
        area = next(r for r in data["rooms"] if r["seg"] == 20)
        self.assertEqual((area["kind"], area["name"], area["tap"]), ("area", "Unnamed area", False))
        self.assertTrue(all(r["tap"] for r in data["rooms"] if r["seg"] != 20))
        state = self.build()
        self.assertNotIn(20, {r["seg"] for r in state["rooms"]})
        self.assertNotIn("Unnamed room 1", [r["name"] for r in state["rooms"]])
        self.assertEqual(self.conn.command("rooms", [20], self.rev()), {"result": "not_sent", "reason": "map_changed"})
        self.assertEqual(self.robot.writes, [])
        self.assertEqual(self.conn.command("whole")["result"], "ok")

    def test_the_drawing_never_changes_the_binding(self):
        rev = self.rev()
        self.robot.map_bytes = fakes.ten_r_like(width=90, height=80, robot=(30, 30))
        self.rebind_and_fetch()
        self.assertEqual(self.rev(), rev)

    def test_an_outline_changed_under_the_same_ids_is_a_known_limit(self):
        # Accepted limit: if the robot redraws a room boundary without changing
        # any room id, name or the map's creation time, the page keeps tapping
        # on the older drawing until the next fetch. A tap only ever selects the
        # same chip as the list, and the send is checked against the robot as always.
        self.rebind_and_fetch()
        key = ui.map_json(self.conn)["key"]
        self.robot.map_bytes = fakes.ten_r_like(width=90, height=80)
        data = ui.map_json(self.conn)
        self.assertEqual((data["match"], data["key"]), ("ok", key), "the older drawing until it is fetched again")
        self.assertEqual(self.conn.command("rooms", [16], self.rev())["result"], "ok")

    def test_a_name_the_robot_drops_is_unnamed_never_a_cached_or_cloud_one(self):
        self.rebind_and_fetch()
        self.listed(s16=("9001", ""))                    # the robot no longer names it
        self.assertTrue(self.conn.call(self.conn.refresh_binding(), 5))
        self.assertEqual(self.conn.room_names.get("9001"), "Studio", "the cache still has the old name")
        state = self.build()
        self.assertTrue(state["rooms_ok"])
        names = [r["name"] for r in state["rooms"]]
        self.assertNotIn("Studio", names)
        chip = next(r for r in state["rooms"] if r["seg"] == 16)
        self.assertEqual((chip["name"], chip["unnamed"]), ("Unnamed room 1", True))
        self.conn.touch()
        fakes.wait_for(lambda: self.conn.map_snapshot().bind == self.rev(), what="a drawing under the new binding")
        drawn = {r["seg"]: r["name"] for r in ui.map_json(self.conn)["rooms"]}
        self.assertEqual(drawn[16], "Unnamed room 1")

    def test_no_cloud_room_calls_while_the_sign_in_is_fine(self):
        self.conn.touch()
        time.sleep(0.3)
        self.assertEqual(self.conn.fake_cloud_rooms, [])

    def test_a_doubted_sign_in_is_settled_without_touching_names(self):
        from bdh_roborock import signin

        calls = []

        async def cloud(_robot, _user_data):
            calls.append(1)
            return {"9001": "Cloud only"}

        self.conn._rooms_factory = cloud
        signin.mark_checking()
        self.conn.call(self.conn._check_account({}), 5)
        self.assertEqual(len(calls), 1)
        self.assertFalse(store.account().get("checking"))
        self.assertNotIn("Cloud only", self.conn.room_names.values())
        self.assertNotIn("Cloud only", [r["name"] for r in self.build()["rooms"]])

    def test_map_id_is_cached_and_survives_a_new_connection(self):
        map_id = self.conn.map_id
        self.assertRegex(map_id, r"^[0-9a-f]{16}$")
        robot_hash = store.duid_hash(self.conn.robot["device"]["duid"])
        self.assertEqual(store.read_cache(robot_hash)["map_id"], map_id)
        self.conn.close()
        again = fakes.fake_connection()
        self.addCleanup(again.close)
        connection.set_manager(again)
        self.assertTrue(again.ensure_started())
        self.assertEqual(again.map_id, map_id, "known from the cache before the robot answers")
        fakes.ready(again)
        self.assertEqual(again.map_id, map_id)
        again.fake_robot.add_time += 1                    # the robot re-made its map
        self.assertTrue(again.call(again.refresh_binding(), 5))
        self.assertNotEqual(again.map_id, map_id)
        self.assertEqual(store.read_cache(robot_hash)["map_id"], again.map_id)


class AccountTests(LiveBase, SimpleTestCase):
    def test_unlink_during_a_write_lets_it_finish_and_admits_nothing_new(self):
        self.cleaning()
        self.robot.behaviour["app_pause"] = "silent"
        results, seen = [], []
        with patch.object(connection, "WRITE_DEADLINE", 3.0):
            first = threading.Thread(target=lambda: results.append(self.conn.command("pause")))
            first.start()
            fakes.wait_for(lambda: "app_pause" in self.local.sent, what="pause sent")
            unlink = threading.Thread(target=connection.reset)
            unlink.start()
            fakes.wait_for(lambda: not connection._admitting and self.conn.closed, what="admission closed")
            seen.append(connection.manager().command("home"))
            seen.append(self.conn.command("home"))
            first.join()
            unlink.join()
        self.assertEqual(results, [{"result": "maybe", "reason": "no_reply"}])
        self.assertEqual(seen, [{"result": "not_sent", "reason": "signedout"}] * 2)
        self.assertEqual(self.sends("app_charge"), 0)
        self.assertTrue(self.conn.closed)
        self.assertIsNot(connection.manager(), self.conn)

    def test_a_connection_never_acts_for_a_new_account(self):
        store.save_user_data(dict(fakes.user_data(), token="another-token"))
        self.assertEqual(self.conn.command("whole"), {"result": "not_sent", "reason": "signedout"})
        record = fakes.robot_record()
        record["device"]["duid"] = "another-robot"
        store.save_user_data(fakes.user_data())
        store.save_home_data(record)
        self.assertEqual(self.conn.command("whole"), {"result": "not_sent", "reason": "signedout"})
        self.assertEqual(self.robot.writes, [])

    def test_closed_connection_drops_late_results(self):
        connection.reset()
        self.assertTrue(self.conn.closed)
        self.conn._bind(connection.Binding(flag=3, mapping={16: "1"}, floors=1, at=time.time()))
        self.assertIsNone(self.conn.binding)
        self.assertFalse(self.conn.ensure_started())


class StartupTests(fakes.Base, SimpleTestCase):
    # Every attempt to open the transports ends proven clean or tainted, and a
    # taint blocks writes at the moment it happens, until the app restarts.

    REFUSED = {"result": "not_sent", "reason": "restart"}

    def retrying(self, close_fails=False):
        """The first attempt's subscribe raises (and optionally its MQTT close too); the retry works."""
        fakes.seed_account()
        robot = fakes.FakeRobot()
        attempts, closed = [], []

        async def factory(_robot, _user_data, _hook):
            channel = fakes.FakeChannel(robot)
            attempts.append(channel)
            first = len(attempts) == 1
            if first:
                async def boom(_callback):
                    raise OSError("subscribe failed")
                channel.subscribe = boom

            async def closer():
                closed.append(channel)
                if first and close_fails:
                    raise OSError("close failed")
            return channel, closer, channel.sockets

        async def rooms(_robot, _user_data):
            return {}

        conn = connection.Connection(channel_factory=factory, rooms_factory=rooms)
        conn.fake_robot = robot
        connection.set_manager(conn)
        self.assertTrue(conn.ensure_started())
        fakes.wait_for(lambda: conn.binding is not None, what="recovered binding")
        return conn, attempts, closed

    def assert_writes_refused_now(self, conn):
        """No close, no account change: the barrier is already up."""
        self.assertFalse(conn.closed)
        self.assertTrue(connection.writes_blocked())
        self.assertEqual(conn.command("whole"), self.REFUSED)
        self.assertEqual(conn.command("rooms", [16], conn.binding.rev), self.REFUSED)
        self.assertEqual(conn.fake_robot.writes, [])
        for channel in getattr(conn, "fake_channels", []):
            self.assertEqual(channel.mqtt_writes(), [])

    def test_a_failed_subscribe_taints_at_once_and_reads_recover(self):
        conn, attempts, closed = self.retrying()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(closed, [attempts[0]], "the failed session was closed")
        self.assertIs(conn._channel, attempts[1], "reads recovered on the retry")
        self.assertEqual(conn._unclean, {"open"})
        conn.fake_channels = attempts
        self.assert_writes_refused_now(conn)

    def test_a_failed_mqtt_close_during_startup_blocks_writes_at_once(self):
        # Round-5 item 2: the failed close is recorded and the retry succeeds;
        # neither Whole home nor Rooms may send, before any teardown.
        conn, attempts, closed = self.retrying(close_fails=True)
        self.assertEqual(closed, [attempts[0]])
        self.assertEqual(conn._unclean, {"open", "mqtt"})
        self.assertIs(conn._channel, attempts[1])
        conn.fake_channels = attempts
        self.assert_writes_refused_now(conn)
        time.sleep(1.0)
        self.assertEqual(conn.command("whole"), self.REFUSED, "still refused after the retry settled")
        self.assertEqual(conn.fake_robot.writes, [])

    def test_a_clean_late_close_with_a_failing_mqtt_close_blocks_writes_at_once(self):
        # subscribe worked, close() began meanwhile; the MQTT close then fails.
        fakes.seed_account()
        robot = fakes.FakeRobot()
        holder = {}

        async def factory(_robot, _user_data, _hook):
            channel = fakes.FakeChannel(robot)
            real = channel.subscribe

            async def subscribe(callback):
                unsub = await real(callback)
                holder["conn"].closed = True
                return unsub
            channel.subscribe = subscribe

            async def closer():
                raise OSError("close failed")
            return channel, closer, channel.sockets

        async def rooms(_robot, _user_data):
            return {}

        conn = connection.Connection(channel_factory=factory, rooms_factory=rooms)
        holder["conn"] = conn
        connection.set_manager(conn)
        self.assertTrue(conn.ensure_started())
        fakes.wait_for(lambda: conn._start_task is not None and conn._start_task.done(), what="startup done")
        self.assertEqual(conn._unclean, {"mqtt"})
        self.assertTrue(connection.writes_blocked(), "blocked when the close failed, not at teardown")
        self.assertFalse(conn.close())

    def blocking_connection(self, block_in="subscribe", opens_tcp=False, teardown_raises=False):
        """A connection whose startup hangs in ``factory`` or ``subscribe`` until cancelled.

        ``opens_tcp``: like the pinned library, subscribe has already opened
        the local TCP session (through the ledger) when it hangs, and has
        returned no unsubscribe. ``teardown_raises``: the library's own
        cleanup raises.
        """
        fakes.seed_account()
        robot = fakes.FakeRobot()
        log = {"closed": 0, "cancelled": [], "entered": threading.Event(), "channels": []}

        async def hang(where):
            log["entered"].set()
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                log["cancelled"].append(where)
                raise

        async def factory(_robot, _user_data, _hook):
            if block_in == "factory":
                await hang("factory")
            channel = fakes.FakeChannel(robot, local=False)
            log["channels"].append(channel)

            async def subscribe(_callback):
                if opens_tcp:
                    await channel._local_channel.connect()
                await hang("subscribe")
            if block_in == "subscribe":
                channel.subscribe = subscribe

            def teardown():
                log["teardown"] = True
                if teardown_raises:
                    raise OSError("library cleanup failed")
            channel._teardown = teardown

            async def closer():
                log["closed"] += 1
            return channel, closer, channel.sockets

        async def rooms(_robot, _user_data):
            return {}

        conn = connection.Connection(channel_factory=factory, rooms_factory=rooms)
        conn.fake_robot = robot
        connection.set_manager(conn)
        self.assertTrue(conn.ensure_started())
        self.assertTrue(log["entered"].wait(5), "startup reached the blocking step")
        return conn, log

    def assert_stopped(self, conn, loop, thread):
        """Stopped, nothing left running, and tainted: startup was cancelled part-way."""
        self.assertFalse(conn.quiesced, "a cancelled startup is never a clean teardown")
        self.assertIn("open", conn._unclean)
        self.assertTrue(connection.writes_blocked())
        self.assertFalse(thread.is_alive(), "the loop thread ended")
        self.assertTrue(loop.is_closed(), "the loop was closed")
        self.assertIsNone(conn._task, "no poll loop was started")
        self.assertTrue(conn._start_task.done())
        self.assertIsNone(conn._channel)

    def test_close_during_subscribe_cancels_startup_and_closes_the_transport(self):
        conn, log = self.blocking_connection("subscribe")
        loop, thread = conn._loop, conn._thread
        started = time.time()
        self.assertFalse(conn.close())
        self.assertLess(time.time() - started, 5, "close didn't wait out a timeout")
        self.assertEqual(log["cancelled"], ["subscribe"])
        self.assertEqual(log["closed"], 1, "the half-open session was closed exactly once")
        self.assertTrue(log.get("teardown"), "the library's own cleanup ran (no unsubscribe existed)")
        self.assert_stopped(conn, loop, thread)

    def test_cancel_mid_subscribe_after_tcp_opened_closes_it_and_blocks_writes(self):
        # Round-5 item 1: TCP is open, no unsubscribe callback exists yet.
        conn, log = self.blocking_connection("subscribe", opens_tcp=True)
        local = log["channels"][0]._local_channel
        self.assertTrue(local.is_connected, "the fake subscribe opened TCP first")
        loop, thread = conn._loop, conn._thread
        self.assertFalse(conn.close())
        self.assertFalse(local.is_connected, "the ledger closed the TCP session the library dropped")
        self.assert_stopped(conn, loop, thread)
        self.assert_blocked_until_restart(conn)

    def test_cancel_mid_subscribe_when_the_library_cleanup_raises(self):
        conn, log = self.blocking_connection("subscribe", opens_tcp=True, teardown_raises=True)
        local = log["channels"][0]._local_channel
        loop, thread = conn._loop, conn._thread
        self.assertFalse(conn.close())
        self.assertEqual(conn._unclean, {"open", "local"})
        self.assertFalse(local.is_connected, "the ledger still closed it")
        self.assertEqual(log["closed"], 1, "and MQTT was still closed")
        self.assert_stopped(conn, loop, thread)
        self.assert_blocked_until_restart(conn)

    def test_close_while_building_the_channel(self):
        conn, log = self.blocking_connection("factory")
        loop, thread = conn._loop, conn._thread
        self.assertFalse(conn.close())
        self.assertEqual(log["cancelled"], ["factory"])
        self.assertEqual(log["closed"], 0, "there was no session to close")
        self.assertEqual(conn._unclean, {"open"}, "the factory may have opened something")
        self.assert_stopped(conn, loop, thread)

    def test_unlink_during_subscribe(self):
        conn, log = self.blocking_connection("subscribe")
        loop, thread = conn._loop, conn._thread
        with connection.account_change():
            store.wipe_all()
        self.assertIsNone(store.account(), "sign-out still cleared the credentials")
        self.assertIsNot(connection.manager(), conn)
        self.assertEqual(log["cancelled"], ["subscribe"])
        self.assertEqual(log["closed"], 1)
        self.assert_stopped(conn, loop, thread)

    # ---- the local-socket ledger --------------------------------------------------

    def ledger_connection(self, orphan_closes=True):
        """A live connection whose library also opened a second local channel it no longer holds
        (as its background reconnect can), seen only by the ledger."""
        fakes.seed_account()
        conn = fakes.fake_connection()
        connection.set_manager(conn)
        fakes.ready(conn)
        channel = conn.fake_channels[0]
        orphan = fakes.FakeLocal(conn.fake_robot)
        if not orphan_closes:
            orphan.close = lambda: None
        channel.sockets.track(orphan)
        return conn, orphan

    def test_a_clean_teardown_closes_sockets_only_the_ledger_knows(self):
        conn, orphan = self.ledger_connection()
        with connection.account_change():
            store.wipe_all()
        self.assertFalse(orphan.is_connected)
        self.assertTrue(conn.quiesced)
        self.assertFalse(connection.writes_blocked())

    def test_a_socket_the_ledger_cannot_close_blocks_writes(self):
        conn, orphan = self.ledger_connection(orphan_closes=False)
        self.assert_blocked_until_restart(conn)
        self.assertEqual(conn._unclean, {"local"})

    # ---- an unproven teardown blocks writes until the app restarts ------------

    def unclean(self, kind):
        """A started connection whose teardown fails one way.

        ``raise``: the MQTT close raises. ``hang``: it times out (cooperative).
        ``stubborn``: it ignores cancellation and only returns later.
        ``unsub``: the unsubscribe (local TCP cleanup) raises; MQTT closes fine.
        """
        fakes.seed_account()
        conn = fakes.fake_connection()
        connection.set_manager(conn)
        fakes.ready(conn)
        log = {"closed": 0, "done": threading.Event()}

        async def closer():
            log["closed"] += 1
            if kind == "raise":
                raise OSError("close failed")
            if kind == "hang":
                await asyncio.sleep(3600)
            if kind == "stubborn":
                end = time.monotonic() + 2.0
                while time.monotonic() < end:
                    try:
                        await asyncio.sleep(0.05)
                    except asyncio.CancelledError:
                        continue          # ignores cancellation
                log["done"].set()
        conn._closer = closer
        if kind == "unsub":
            real = conn._unsub

            def unsub():
                raise OSError("unsubscribe failed before the TCP session closed")
            conn._unsub = unsub

            def release():
                try:
                    real()
                except Exception:  # noqa: BLE001
                    pass
            self.addCleanup(release)
        return conn, log

    def assert_blocked_until_restart(self, conn):
        """Sign-out still clears credentials; no replacement write goes out, ever."""
        with connection.account_change():
            store.wipe_all()
        self.assertIsNone(store.account(), "sign-out still cleared the credentials")
        self.assertFalse(conn.quiesced, "an unproven teardown is not quiesced")
        self.assertTrue(connection.writes_blocked())
        fakes.seed_account()
        new = fakes.fake_connection()
        connection.set_manager(new)
        fakes.ready(new)
        refused = {"result": "not_sent", "reason": "restart"}
        self.assertEqual(new.command("whole"), refused)
        self.assertEqual(new.command("rooms", [16], new.binding.rev), refused)
        time.sleep(2.5)                     # anything still running on the old loop has had its chance
        self.assertTrue(connection.writes_blocked(), "nothing unblocks writes short of a restart")
        self.assertEqual(new.command("whole"), refused)
        self.assertEqual(new.fake_robot.writes, [])
        self.assertEqual(new.fake_channels[0].mqtt_writes(), [])
        self.assertEqual(conn.fake_robot.writes, [])
        return new

    def test_a_failing_mqtt_close_blocks_writes_until_restart(self):
        conn, log = self.unclean("raise")
        self.assert_blocked_until_restart(conn)
        self.assertEqual(log["closed"], 1, "never retried")
        self.assertEqual(conn._unclean, {"mqtt"})

    def test_a_timed_out_mqtt_close_blocks_writes_until_restart(self):
        with patch.object(connection, "CLOSE_TIMEOUT", 0.3):
            conn, _log = self.unclean("hang")
            self.assert_blocked_until_restart(conn)
        self.assertEqual(conn._unclean, {"mqtt"})

    def test_a_close_that_ignores_cancellation_blocks_writes_until_restart(self):
        with patch.object(connection, "CLOSE_TIMEOUT", 0.3), patch.object(connection, "SHUTDOWN_TIMEOUT", 1.0):
            conn, log = self.unclean("stubborn")
            self.assert_blocked_until_restart(conn)
        self.assertEqual(log["closed"], 1, "never retried")

    def test_a_failing_unsubscribe_blocks_writes_even_when_mqtt_closes(self):
        conn, log = self.unclean("unsub")
        self.assert_blocked_until_restart(conn)
        self.assertEqual(log["closed"], 1, "the MQTT session did close")
        self.assertEqual(conn._unclean, {"local"}, "the local session is still unproven")

    def test_a_failing_unsubscribe_on_the_late_subscribe_path_blocks_writes(self):
        # close() began while subscribe was finishing: _connect releases what it
        # just opened itself, and that unsubscribe fails.
        fakes.seed_account()
        robot = fakes.FakeRobot()
        holder, log = {}, {"closed": 0}

        async def factory(_robot, _user_data, _hook):
            channel = fakes.FakeChannel(robot)
            real = channel.subscribe

            async def subscribe(callback):
                await real(callback)
                holder["conn"].closed = True          # close() started meanwhile

                def unsub():
                    raise OSError("unsubscribe failed")
                return unsub
            channel.subscribe = subscribe

            async def closer():
                log["closed"] += 1
            return channel, closer, channel.sockets

        async def rooms(_robot, _user_data):
            return {}

        conn = connection.Connection(channel_factory=factory, rooms_factory=rooms)
        conn.fake_robot = robot
        holder["conn"] = conn
        connection.set_manager(conn)
        self.assertTrue(conn.ensure_started())
        fakes.wait_for(lambda: conn._start_task is not None and conn._start_task.done(), what="startup done")
        self.assertEqual(conn._unclean, {"local"})
        self.assertEqual(log["closed"], 1)
        self.assertFalse(conn.close())
        self.assert_blocked_until_restart(conn)

    def test_a_clean_teardown_leaves_writes_open(self):
        conn, _log = self.unclean("none")
        with connection.account_change():
            store.wipe_all()
        self.assertTrue(conn.quiesced)
        self.assertFalse(connection.writes_blocked())
    def test_cold_start_with_the_cloud_blocked_uses_local(self):
        fakes.seed_account()
        robot = fakes.FakeRobot()
        robot.cloud_down = True
        conn = fakes.fake_connection(robot)
        connection.set_manager(conn)
        self.assertTrue(conn.ensure_started())
        fakes.wait_for(lambda: conn.binding is not None, what="local binding")
        self.assertIsNone(conn.map_raw)
        state = ui.build(conn, False)
        self.assertEqual(state["link"], "live")
        self.assertTrue(state["rooms_ok"])
        self.assertFalse(state["map"]["available"])
        self.assertEqual([r["name"] for r in state["rooms"]][:2], ["Atrium", "Gallery"], "names from the stored home")
        self.assertEqual(conn.command("rooms", [16], state["rev"])["result"], "ok")
        self.assertEqual(conn.fake_channels[0].mqtt_writes(), [])

    def test_cache_seeds_the_robot_address(self):
        robot_hash = store.duid_hash(fakes.CANARY["duid"])
        store.update_cache(robot_hash, ip="192.0.2.7")
        cache = connection._Cache(fakes.CANARY["duid"], robot_hash)
        data = asyncio.run(cache.get())
        self.assertEqual(data.device_info[fakes.CANARY["duid"]].network_info.ip, "192.0.2.7")
        data.device_info[fakes.CANARY["duid"]].network_info.ip = "192.0.2.8"
        asyncio.run(cache.set(data))
        self.assertEqual(store.read_cache(robot_hash)["ip"], "192.0.2.8")
        text = (store.data_dir() / store.CACHE_FILE).read_text()
        self.assertNotIn(fakes.CANARY["duid"], text)


class LocalSocketsTests(SimpleTestCase):
    """The ledger against real loopback sockets (no robot, no network beyond 127.0.0.1)."""

    class Handshake:
        """Like the library's LocalChannel: TCP connects, then a handshake that may hang."""

        def __init__(self, port, hang=True, gate=None, direct=False):
            self.port, self.hang, self.gate, self.direct = port, hang, gate, direct
            self._transport = None
            self.is_connected = False

        async def connect(self):
            from roborock.devices.transport import local_channel
            # Like LocalChannel, through the library's loop accessor; ``direct``
            # stands for a library version that no longer uses it.
            loop = asyncio.get_running_loop() if self.direct else local_channel.get_running_loop()
            if self.gate is not None:
                await self.gate.wait()          # e.g. still resolving, or in the SYN
            self._transport, _ = await loop.create_connection(asyncio.Protocol, "127.0.0.1", self.port)
            self.is_connected = True
            if self.hang:
                await asyncio.sleep(3600)       # cancelled here: nothing closes it

        def close(self):
            if self._transport:
                self._transport.close()
            self._transport, self.is_connected = None, False

    def run_server(self, body):
        async def main():
            peers = []

            async def handle(reader, _writer):
                peers.append(reader)
            server = await asyncio.start_server(handle, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            try:
                return await body(port, peers)
            finally:
                server.close()
        return asyncio.run(main())

    async def eof(self, peers):
        for _ in range(50):
            if peers:
                break
            await asyncio.sleep(0.02)
        return await asyncio.wait_for(peers[0].read(), 2) == b""

    def test_a_cancelled_handshake_is_aborted_and_proven_closed_at_once(self):
        async def body(port, peers):
            failed = []
            ledger = connection.LocalSockets(timeout=1.0)
            ledger.on_fail(lambda: failed.append(1))
            channel = ledger.track(self.Handshake(port))
            task = asyncio.ensure_future(channel.connect())
            for _ in range(100):
                if channel._transport is not None:
                    break
                await asyncio.sleep(0.01)
            sock = channel._transport.get_extra_info("socket")
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            self.assertEqual(sock.fileno(), -1, "released before connect() returned")
            self.assertEqual(failed, [])
            self.assertTrue(await self.eof(peers), "the robot side saw the socket close")
            self.assertTrue(await ledger.close_all(1.0))
        self.run_server(body)

    def test_a_transport_opened_past_the_hook_fails_the_ledger(self):
        # A library version whose connect no longer goes through the loop
        # accessor: the ledger didn't own that socket from birth, so it can't
        # vouch for it. It still closes it.
        async def body(port, peers):
            failed = []
            ledger = connection.LocalSockets(timeout=1.0)
            ledger.on_fail(lambda: failed.append(1))
            channel = ledger.track(self.Handshake(port, hang=False, direct=True))
            await channel.connect()
            self.assertEqual(failed, [1])
            self.assertTrue(await ledger.close_all(1.0))
            self.assertTrue(await self.eof(peers))
        self.run_server(body)

    def test_the_loop_hook_only_acts_inside_a_tracked_connect(self):
        from roborock.devices.transport import local_channel

        async def body():
            connection.LocalSockets().track(self.Handshake(0))     # installs the hook
            self.assertIs(local_channel.get_running_loop(), asyncio.get_running_loop())
        asyncio.run(body())

    def test_a_channel_that_drops_its_transport_without_closing_it(self):
        async def body(port, peers):
            ledger = connection.LocalSockets()
            channel = ledger.track(self.Handshake(port, hang=False))
            await channel.connect()
            channel._transport, channel.is_connected = None, False   # forgotten, not closed
            self.assertTrue(await ledger.close_all(1.0))
            self.assertTrue(await self.eof(peers), "the transport seen at connect was aborted")
        self.run_server(body)

    def test_a_draining_close_with_a_stalled_peer_is_forced_and_proven(self):
        # Round-6 item 1: close() starts a graceful close that waits on
        # buffered output; the peer stopped reading. is_closing() is True while
        # the socket is still open: only its release counts.
        async def body(port, peers):
            ledger = connection.LocalSockets()
            channel = ledger.track(self.Handshake(port, hang=False))
            await channel.connect()
            transport = channel._transport
            sock = transport.get_extra_info("socket")
            transport.write(b"x" * (32 << 20))             # far more than the socket buffers hold
            await asyncio.sleep(0.05)
            self.assertGreater(transport.get_write_buffer_size(), 0, "output is backed up")
            channel.close()                                  # what the library's unsubscribe does
            await asyncio.sleep(0.2)
            self.assertTrue(transport.is_closing())
            self.assertNotEqual(sock.fileno(), -1, "closing, but the socket is still open")
            self.assertTrue(await ledger.close_all(1.0))
            self.assertEqual(sock.fileno(), -1, "the socket was really released")
        self.run_server(body)

    def test_the_ledger_proof_stands_without_the_kernel_scan(self):
        # The ledger is the primary layer; the /proc scan is only a backstop
        # behind it. With an abort that can't release the socket (stalled
        # peer, graceful close draining), the ledger itself must say
        # "unproven" and keep the transport on its books.
        async def body(port, _peers):
            ledger = connection.LocalSockets()
            channel = ledger.track(self.Handshake(port, hang=False))
            await channel.connect()
            transport = channel._transport
            sock = transport.get_extra_info("socket")
            self.addCleanup(transport._sock.close)
            transport.write(b"x" * (32 << 20))
            await asyncio.sleep(0.05)
            transport.abort = lambda: None                   # an abort that doesn't
            channel.close()
            await asyncio.sleep(0.1)
            self.assertTrue(transport.is_closing())
            self.assertNotEqual(sock.fileno(), -1)
            self.assertFalse(await ledger._shut([channel], 0.3), "closing is not closed")
            self.assertTrue(any(t is transport for _c, t in ledger._transports),
                            "an unproven transport stays on the books")
            self.assertFalse(await ledger.close_all(0.3))
        self.run_server(body)

    def test_a_new_attempt_first_releases_every_earlier_socket(self):
        # The library replaces a channel by making a new one; an earlier one it
        # dropped without closing (its socket draining to a stalled peer) is
        # released before the new attempt's TCP connect starts.
        async def body(port, peers):
            failed = []
            ledger = connection.LocalSockets(timeout=1.0)
            ledger.on_fail(lambda: failed.append(1))
            old = ledger.track(self.Handshake(port, hang=False))
            await old.connect()
            transport = old._transport
            sock = transport.get_extra_info("socket")
            transport.write(b"x" * (32 << 20))
            transport.close()                                # draining, not released
            old._transport, old.is_connected = None, False   # and forgotten by its channel
            at_connect = []

            class Recording(self.Handshake):
                async def connect(inner):
                    at_connect.append(sock.fileno())         # the old socket, as TCP starts
                    await super().connect()

            new = ledger.track(Recording(port, hang=False))
            await new.connect()
            self.assertEqual(at_connect, [-1], "released before the new attempt opened TCP")
            self.assertTrue(new.is_connected)
            self.assertEqual(failed, [])
            self.assertTrue(await ledger.close_all(1.0))
        self.run_server(body)

    def test_a_connect_still_in_flight_is_unproven(self):
        # Nothing is open yet when close_all looks, but the connect would open
        # a socket right after: that can't count as closed.
        async def body(port, _peers):
            ledger = connection.LocalSockets()
            gate = asyncio.Event()
            channel = ledger.track(self.Handshake(port, hang=False, gate=gate))
            task = asyncio.ensure_future(channel.connect())
            await asyncio.sleep(0.05)
            self.assertFalse(channel.is_connected, "nothing is open yet")
            self.assertFalse(await ledger.close_all(0.2))
            gate.set()
            await task
            self.assertTrue(channel.is_connected, "which is why it had to count as unproven")
            channel.close()
        self.run_server(body)

    def test_a_socket_that_cannot_be_released_fails_the_ledger_at_once(self):
        async def body(port, _peers):
            failed = []
            ledger = connection.LocalSockets(timeout=0.2)
            ledger.on_fail(lambda: failed.append(1))
            channel = ledger.track(self.Handshake(port))
            channel.close = lambda: None                      # close() that doesn't
            task = asyncio.ensure_future(channel.connect())
            for _ in range(100):
                if channel._transport is not None:
                    break
                await asyncio.sleep(0.01)
            channel._transport.abort = lambda: None           # and nothing can close it
            transport = channel._transport
            sock = transport.get_extra_info("socket")
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            self.assertEqual(failed, [1], "failed when the attempt ended, not at teardown")
            self.assertFalse(await ledger.close_all(0.2))
            # The ledger still owns the unproven socket: once it can be
            # closed, close_all closes it.
            del transport.abort, channel.close
            self.assertNotEqual(sock.fileno(), -1)
            self.assertTrue(await ledger.close_all(1.0))
            self.assertEqual(sock.fileno(), -1)
        self.run_server(body)

    def test_sealed_after_close_all(self):
        async def body(port, peers):
            ledger = connection.LocalSockets()
            self.assertTrue(await ledger.close_all(0.1))
            late = ledger.wrap(lambda _host: self.Handshake(port, hang=False))("192.0.2.1")
            from roborock.exceptions import RoborockConnectionException
            with self.assertRaises(RoborockConnectionException):
                await late.connect()
            self.assertIsNone(late._transport)
            await asyncio.sleep(0.1)
            self.assertEqual(peers, [], "no socket was opened after the seal")
        self.run_server(body)

    def test_the_real_factory_routes_every_local_channel_through_the_ledger(self):
        async def body():
            channel, closer, sockets = await connection._real_channel(
                fakes.robot_record(), fakes.user_data(), lambda: None)
            try:
                local = channel._local_session("192.0.2.1")
                self.assertIn(local, sockets._channels)
            finally:
                await closer()
        with fakes.environment():
            asyncio.run(body())


class LibraryRetryTests(fakes.Base, SimpleTestCase):
    """The pinned library's own local connect attempts, over loopback, under the ledger.

    The channel's subscribe stands in for V1Channel's: it makes local
    channels with the real ``LocalChannel`` through the ledger, swallows a
    failed attempt (as the library's initial fallback and background loop
    do) and retries. Only the handshake is replaced.
    """

    class Peer:
        """A loopback "robot" that accepts and never answers."""

        def __init__(self):
            import socket
            self.server = socket.create_server(("127.0.0.1", 0))
            self.port = self.server.getsockname()[1]
            self.conns = []
            self.server.settimeout(0.2)
            self.stop = threading.Event()
            self.thread = threading.Thread(target=self.accept, daemon=True)
            self.thread.start()

        def accept(self):
            while not self.stop.is_set():
                try:
                    conn, _addr = self.server.accept()
                except OSError:
                    continue
                self.conns.append(conn)

        def closed(self, i, timeout=2.0):
            fakes.wait_for(lambda: len(self.conns) > i, what="the connection arrived")
            conn = self.conns[i]
            conn.settimeout(timeout)
            try:
                return conn.recv(1) == b""
            except ConnectionResetError:
                return True
            except OSError:
                return False

        def close(self):
            self.stop.set()
            self.thread.join(2)
            for conn in self.conns + [self.server]:
                conn.close()

    def setUp(self):
        super().setUp()
        from roborock.devices.transport import local_channel
        self.peer = self.Peer()
        self.addCleanup(self.peer.close)
        patcher = patch.object(local_channel, "_PORT", self.peer.port)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.hellos = []

    def connection(self, first_attempt, retry=True):
        """``first_attempt``: how the first handshake fails: ``unexpected`` (an error the
        library doesn't handle), ``stuck`` (unexpected, and its socket can't be released),
        or ``roborock`` (the library's own error; it then closes gracefully);
        ``draining`` is ``roborock`` with output backed up to the stalled peer,
        ``bypass`` is ``draining`` by a library that no longer uses the hooked
        loop accessor, ``unreachable`` has nothing listening on the robot's
        port (no socket at all)."""
        from roborock.devices.transport import local_channel
        from roborock.devices.transport.local_channel import LocalChannel, create_local_session
        from roborock.exceptions import RoborockException

        test = self
        if first_attempt == "bypass":
            for target, name, value in ((connection, "_hook_library_loop", lambda: None),
                                        (local_channel, "get_running_loop", asyncio.get_running_loop)):
                bypass = patch.object(target, name, value)
                bypass.start()
                self.addCleanup(bypass.stop)
        if first_attempt == "unreachable":
            import socket
            spare = socket.create_server(("127.0.0.1", 0))
            port = spare.getsockname()[1]
            spare.close()                                     # nothing listens there now
            moved = patch.object(local_channel, "_PORT", port)
            moved.start()
            self.addCleanup(moved.stop)

        async def hello(channel):
            test.hellos.append(channel)
            if len(test.hellos) == 2 and "first_sock" in test.__dict__:
                test.first_fd_at_retry = test.first_sock.fileno()
            if len(test.hellos) == 1:
                # Whatever is left open is closed for good after the test.
                test.addCleanup(channel._transport._sock.close)
                if first_attempt == "stuck":
                    channel._transport.abort = lambda: None
                    channel._transport.close = lambda: None
                if first_attempt in ("draining", "bypass"):
                    # Output queued to a peer that never reads; then the
                    # library's own error, which it handles with a graceful
                    # close() that drops its transport reference.
                    transport = channel._transport
                    test.first_sock = transport.get_extra_info("socket")
                    transport.write(b"x" * (32 << 20))
                    await asyncio.sleep(0.05)
                    test.backed_up = transport.get_write_buffer_size()
                    raise RoborockException("negotiation failed")
                if first_attempt == "roborock":
                    raise RoborockException("negotiation failed")
                raise RuntimeError("unexpected negotiation error")
        patcher = patch.object(LocalChannel, "_hello", hello)
        patcher.start()
        self.addCleanup(patcher.stop)
        short = patch.object(connection, "CLOSE_TIMEOUT", 0.5)   # the stuck socket's deadline
        short.start()
        self.addCleanup(short.stop)

        fakes.seed_account()
        robot = fakes.FakeRobot()
        log = {}

        async def factory(_robot, _user_data, _hook):
            channel = fakes.FakeChannel(robot)
            # Only the real attempts are on this ledger; the fake session that
            # carries the test's commands stands apart.
            channel.sockets = connection.LocalSockets()
            make = channel.sockets.wrap(create_local_session("k" * 16, "duid"))

            async def subscribe(_callback):
                for attempt in range(2 if retry else 1):
                    real = make("127.0.0.1")
                    try:
                        await real.connect()
                    except Exception as err:  # noqa: BLE001 - the library swallows these
                        log.setdefault("failed", []).append(type(err).__name__)
                        log["blocked_after_failure"] = connection.writes_blocked()
                        continue
                    log["real"] = real
                return lambda: None
            channel.subscribe = subscribe
            return channel, fakes._noop, channel.sockets

        async def rooms(_robot, _user_data):
            return {}

        conn = connection.Connection(channel_factory=factory, rooms_factory=rooms)
        conn.fake_robot = robot
        connection.set_manager(conn)
        fakes.ready(conn)
        return conn, log

    def test_a_failed_handshake_is_aborted_before_the_retry_and_writes_stay_open(self):
        conn, log = self.connection("unexpected")
        self.assertEqual(log["failed"], ["RuntimeError"])
        self.assertTrue(self.peer.closed(0), "the failed attempt's socket was released")
        self.assertTrue(log["real"].is_connected, "the retry connected")
        self.assertFalse(connection.writes_blocked())
        self.assertEqual(conn.command("whole")["result"], "ok")

    def test_a_failed_handshake_whose_socket_stays_open_taints_before_the_retry(self):
        # Round-6 item 2: the library swallows the error and retries; the
        # first socket can't be released. Writes are blocked at that moment,
        # before the retry and before any account teardown.
        conn, log = self.connection("stuck")
        self.assertTrue(log["blocked_after_failure"], "tainted when the attempt ended")
        self.assertTrue(log["real"].is_connected, "the retry connected")
        self.assertIn("local", conn._unclean)
        self.assertEqual(conn.command("whole"), {"result": "not_sent", "reason": "restart"})
        self.assertEqual(conn.command("rooms", [16], conn.binding.rev), {"result": "not_sent", "reason": "restart"})
        self.assertEqual(conn.fake_robot.writes, [])

    def test_a_handled_handshake_error_with_a_draining_close_is_released_before_the_retry(self):
        # Round-7: the library handles its own RoborockException with close():
        # a graceful drain to a stalled peer, and its transport reference is
        # gone before connect() returns. The ledger owned the transport from
        # connection_made, so the first socket is released before the retry.
        conn, log = self.connection("draining")
        self.assertGreater(self.backed_up, 0, "output was backed up to the stalled peer")
        self.assertEqual(log["failed"], ["RoborockException"])
        self.assertEqual(self.first_fd_at_retry, -1, "released before the retry's handshake")
        self.assertTrue(log["real"].is_connected, "the retry connected")
        self.assertFalse(log["blocked_after_failure"])
        self.assertFalse(connection.writes_blocked())
        self.assertEqual(conn.command("whole")["result"], "ok")

    def test_a_bypassed_hook_and_a_dropped_reference_still_taint_before_the_retry(self):
        # Round-8: a library that neither uses the hooked accessor nor keeps
        # its transport after a handled error. The ledger never sees the
        # socket; the kernel scan does, and the attempt taints at once.
        conn, log = self.connection("bypass")
        self.assertGreater(self.backed_up, 0, "output was backed up to the stalled peer")
        self.assertNotEqual(self.first_sock.fileno(), -1, "the forgotten socket is really still open")
        self.assertEqual(log["failed"], ["RoborockException"])
        self.assertTrue(log["blocked_after_failure"], "tainted when the attempt ended")
        self.assertIn("local", conn._unclean)
        self.assertEqual(conn.command("whole"), {"result": "not_sent", "reason": "restart"})
        self.assertEqual(conn.fake_robot.writes, [])

    def test_an_unreachable_robot_falls_back_to_mqtt_untainted(self):
        conn, log = self.connection("unreachable", retry=False)
        self.assertEqual(log["failed"], ["RoborockConnectionException"])
        self.assertEqual(self.hellos, [], "no socket ever opened")
        self.assertFalse(log["blocked_after_failure"])
        self.assertFalse(connection.writes_blocked(), "an unreachable robot doesn't taint")
        self.assertIsNotNone(conn._channel, "established on the fallback")

    def test_the_initial_fallback_to_mqtt_survives_when_nothing_stays_open(self):
        conn, log = self.connection("roborock", retry=False)
        self.assertEqual(log["failed"], ["RoborockException"])
        self.assertTrue(self.peer.closed(0))
        self.assertFalse(connection.writes_blocked(), "an ordinary local failure doesn't taint")
        self.assertIsNotNone(conn._channel, "established on the fallback")


class SocketScanTests(SimpleTestCase):
    """The kernel backstop (/proc/self/fd + /proc/net/tcp*): only sockets to the robot count."""

    def setUp(self):
        import socket
        self.socket = socket
        self.servers = []
        self.clients = []

    def tearDown(self):
        for s in self.clients + self.servers:
            s.close()

    def listen(self, host="127.0.0.1", port=0, family=None):
        server = self.socket.create_server((host, port), family=family or self.socket.AF_INET)
        self.servers.append(server)
        return server.getsockname()[1]

    def dial(self, host, port):
        client = self.socket.create_connection((host, port))
        self.clients.append(client)
        return client

    def test_decode(self):
        self.assertEqual(connection._decode_endpoint("0100007F:1F90", False), ("127.0.0.1", 8080))
        self.assertEqual(connection._decode_endpoint("0000000000000000FFFF00000100007F:E5B3", True),
                         ("127.0.0.1", 58803))
        self.assertEqual(connection._decode_endpoint("00000000000000000000000001000000:0050", True), ("::1", 80))

    def test_only_sockets_to_the_robot_are_counted(self):
        robot = self.listen()
        broker = self.listen()                    # stands for MQTT / the cloud
        other_host = self.listen("127.0.0.2", robot)   # the robot's port on another address
        self.dial("127.0.0.1", broker)
        self.dial("127.0.0.2", other_host)
        endpoints = {connection._endpoint("127.0.0.1", robot)}
        self.assertEqual(connection._open_sockets_to(endpoints), 0)
        mine = self.dial("127.0.0.1", robot)
        self.assertEqual(connection._open_sockets_to(endpoints), 1)
        mine.close()
        self.assertEqual(connection._open_sockets_to(endpoints), 0, "a closed socket no longer counts")

    def test_ipv6_sockets_are_seen(self):
        try:
            port = self.listen("::1", family=self.socket.AF_INET6)
        except OSError:
            self.skipTest("no IPv6 loopback")
        self.dial("::1", port)
        self.assertEqual(connection._open_sockets_to({connection._endpoint("::1", port)}), 1)

    def test_a_clean_close_all_ignores_unrelated_sockets(self):
        robot = self.listen()
        broker = self.listen()
        self.dial("127.0.0.1", broker)
        ledger = connection.LocalSockets(timeout=0.3, endpoints=[connection._endpoint("127.0.0.1", robot)])
        self.assertTrue(asyncio.run(ledger.close_all()))

    def test_an_untracked_socket_to_the_robot_fails_close_all(self):
        robot = self.listen()
        self.dial("127.0.0.1", robot)             # opened by nothing the ledger knows
        failed = []
        ledger = connection.LocalSockets(timeout=0.3, endpoints=[connection._endpoint("127.0.0.1", robot)])
        ledger.on_fail(lambda: failed.append(1))
        self.assertFalse(asyncio.run(ledger.close_all()))

    def test_a_new_attempt_with_an_untracked_robot_socket_open_fails_first(self):
        robot = self.listen()
        self.dial("127.0.0.1", robot)             # left by something the ledger never saw
        failed = []
        ledger = connection.LocalSockets(timeout=0.3, endpoints=[connection._endpoint("127.0.0.1", robot)])
        ledger.on_fail(lambda: failed.append(1))

        class Quiet:
            _transport = None
            is_connected = False

            async def connect(self):
                self.is_connected = True        # opens nothing

            def close(self):
                self.is_connected = False
        asyncio.run(ledger.track(Quiet()).connect())
        self.assertEqual(failed, [1], "failed before the new attempt")

    def test_an_unreadable_scan_is_unproven(self):
        self.assertIsNone(connection._open_sockets_to({connection._endpoint("robot.local", 58867)}))
        with patch.object(connection.os, "listdir", side_effect=PermissionError):
            self.assertIsNone(connection._open_sockets_to({("127.0.0.1", 58867)}))
        ledger = connection.LocalSockets(timeout=0.3, endpoints=[("127.0.0.1", 58867)])
        with patch.object(connection.os, "listdir", side_effect=PermissionError):
            self.assertFalse(asyncio.run(ledger.close_all()))


class LibraryContractTests(SimpleTestCase):
    """Fails CI if the pinned library changes in a way the socket ledger relies on."""

    def test_the_library_is_pinned_exactly_and_installed_at_the_pin(self):
        import importlib.metadata
        import pathlib
        import re
        # The app's installed metadata always (CI installs a wheel), plus
        # pyproject.toml when running from a source checkout.
        declared = [r.replace(" ", "") for r in importlib.metadata.requires("bdh-app-roborock") or []]
        sources = [[r.split("==", 1)[1].split(";")[0] for r in declared if r.startswith("python-roborock==")]]
        pyproject = pathlib.Path(connection.__file__).resolve().parents[1] / "pyproject.toml"
        if pyproject.exists():
            sources.append(re.findall(r'"python-roborock==([^"]+)"', pyproject.read_text()))
        installed = importlib.metadata.version("python-roborock")
        for pins in sources:
            self.assertEqual(len(pins), 1, "python-roborock is pinned with == exactly once")
            self.assertEqual(installed, pins[0])

    def test_local_connect_goes_through_the_hooked_accessor(self):
        import inspect
        from roborock.devices.transport import local_channel
        source = inspect.getsource(local_channel.LocalChannel.connect)
        self.assertIn("get_running_loop()", source)
        self.assertNotIn("asyncio.get_running_loop", source)
        self.assertIn("create_connection", source)

        async def body(port):
            ledger = connection.LocalSockets(timeout=1.0)
            failed = []
            ledger.on_fail(lambda: failed.append(1))
            with patch.object(local_channel, "_PORT", port), \
                    patch.object(local_channel.LocalChannel, "_hello", lambda _self: asyncio.sleep(0)):
                channel = ledger.wrap(local_channel.create_local_session("k" * 16, "duid"))("127.0.0.1")
                await channel.connect()
            self.assertTrue(ledger._owns(channel._transport), "acquired from connection_made")
            self.assertEqual(failed, [])
            self.assertTrue(await ledger.close_all())

        async def main():
            server = await asyncio.start_server(lambda _r, _w: None, "127.0.0.1", 0)
            try:
                await body(server.sockets[0].getsockname()[1])
            finally:
                server.close()
        asyncio.run(main())

    def test_hello_tries_a_preset_protocol_first(self):
        # The protocol memory presets this private attribute; if the pinned
        # library renames it or stops honouring it, V1 goes first again (5 s).
        from roborock.devices.transport import local_channel
        from roborock.protocols.v1_protocol import LocalProtocolVersion

        channel = local_channel.create_local_session("k" * 16, "duid")("192.0.2.1")
        self.assertTrue(hasattr(channel, "_local_protocol_version"))
        self.assertIsNone(channel._local_protocol_version)
        robot = _Robot(speaks="L01", silence=5.0)
        robot.attach(channel)
        channel._local_protocol_version = LocalProtocolVersion.L01
        started = time.monotonic()
        asyncio.run(channel._hello())
        self.assertEqual(robot.tried, ["L01"])
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(channel.protocol_version, LocalProtocolVersion.L01)


class _Robot:
    """Answers the local hello in one protocol; leaves any other unanswered for ``silence`` s."""

    def __init__(self, speaks, silence):
        self.speaks, self.silence, self.tried = speaks, silence, []

    def attach(self, channel):
        from roborock.exceptions import RoborockException

        async def send(roborock_message, request_id, response_protocol):
            version = roborock_message.version.decode()
            self.tried.append(version)
            if version == self.speaks:
                return SimpleNamespace(random=4321)
            await asyncio.sleep(self.silence)
            raise RoborockException("Command timed out")
        channel._send_message = send
        channel.connect = channel._hello      # the handshake only: no TCP here
        return channel


class ProtocolMemoryTests(fakes.Base, SimpleTestCase):
    robot_hash = store.duid_hash("duid-p")

    def session(self, robot):
        from roborock.devices.transport import local_channel
        made = local_channel.create_local_session("k" * 16, "duid-p")
        return connection._remember_protocol(lambda host: robot.attach(made(host)), self.robot_hash)

    def connect(self, robot):
        channel = self.session(robot)("192.0.2.1")
        started = time.monotonic()
        asyncio.run(channel.connect())
        return time.monotonic() - started

    def test_a_cached_l01_goes_first_with_no_wait(self):
        robot = _Robot(speaks="L01", silence=0.3)
        self.connect(robot)                               # cold: the library's own order
        self.assertEqual(robot.tried, ["1.0", "L01"])
        self.assertEqual(store.read_cache(self.robot_hash)["proto"], "L01")
        robot.tried.clear()
        self.assertLess(self.connect(robot), 0.2)         # a new channel (reconnect, restart)
        self.assertEqual(robot.tried, ["L01"])

    def test_a_wrong_cached_value_falls_back_and_is_corrected(self):
        for cached in ("1.0", "L99"):
            with self.subTest(cached=cached):
                store.update_cache(self.robot_hash, proto=cached)
                robot = _Robot(speaks="L01", silence=0.05)
                self.connect(robot)
                self.assertEqual(robot.tried, ["1.0", "L01"])
                self.assertEqual(store.read_cache(self.robot_hash)["proto"], "L01")

    def test_a_failed_connect_keeps_the_cache(self):
        from roborock.exceptions import RoborockException
        store.update_cache(self.robot_hash, proto="L01")
        robot = _Robot(speaks="none", silence=0.01)       # offline, or answering neither
        with self.assertRaises(RoborockException):
            self.connect(robot)
        self.assertEqual(robot.tried, ["L01", "1.0"])
        self.assertEqual(store.read_cache(self.robot_hash)["proto"], "L01")

    def test_an_unwritable_cache_never_fails_the_connect(self):
        robot = _Robot(speaks="L01", silence=0.01)
        with patch.object(store, "update_cache", side_effect=OSError):
            self.connect(robot)
        self.assertEqual(robot.tried, ["1.0", "L01"])


class GuardTests(SimpleTestCase):
    def frame(self, method, protocol=None):
        from roborock.protocols.v1_protocol import RequestMessage
        from roborock.roborock_message import RoborockMessageProtocol

        return RequestMessage(method, params=None).encode_message(protocol or RoborockMessageProtocol.RPC_REQUEST)

    def test_reads_pass_on_both_transports(self):
        for transport in ("local", "mqtt"):
            self.assertEqual(guard.check_publish(self.frame("get_status"), transport), "get_status")

    def test_writes_never_pass_on_mqtt(self):
        for method in guard.WRITES:
            with self.assertRaises(guard.Blocked):
                guard.check_publish(self.frame(method), "mqtt")
            with guard.permit(method), self.assertRaises(guard.Blocked):
                guard.check_publish(self.frame(method), "mqtt")

    def test_writes_on_local_need_the_exact_permit(self):
        with self.assertRaises(guard.Blocked):
            guard.check_publish(self.frame("app_start"), "local")
        with guard.permit("app_pause"), self.assertRaises(guard.Blocked):
            guard.check_publish(self.frame("app_start"), "local")
        with guard.permit("app_start"):
            self.assertEqual(guard.check_publish(self.frame("app_start"), "local"), "app_start")

    def test_unknown_and_unparseable_fail_closed(self):
        from roborock.roborock_message import RoborockMessage, RoborockMessageProtocol

        for method in ("set_custom_mode", "app_goto_target", "app_zoned_clean", "reset_consumable",
                       "set_water_box_custom_mode", "upd_timer", "app_rc_move", "Get_Status"):
            with self.assertRaises(guard.Blocked, msg=method):
                guard.check_publish(self.frame(method), "local")
        for payload in (b"", b"not json", b'{"dps":{}}', b'{"dps":{"101":"{\\"method\\":7}"}}'):
            with self.assertRaises(guard.Blocked):
                guard.check_publish(RoborockMessage(protocol=RoborockMessageProtocol.RPC_REQUEST, payload=payload), "local")
        with self.assertRaises(guard.Blocked):
            with guard.permit("set_custom_mode"):
                pass

    def test_installed_layers_block_before_the_library_runs(self):
        import asyncio
        import logging

        from roborock.devices.rpc import v1_channel
        from roborock.devices.transport.local_channel import LocalChannel
        from roborock.devices.transport.mqtt_channel import MqttChannel
        from roborock.protocols.v1_protocol import RequestMessage
        from roborock.web_api import RoborockApiClient, UserWebApiClient

        guard.install()
        guard.install()  # idempotent
        self.assertTrue(MqttChannel.publish._bdh_guarded)
        self.assertTrue(LocalChannel.publish._bdh_guarded)
        with self.assertRaises(guard.Blocked):
            asyncio.run(MqttChannel.publish(object(), self.frame("app_start")))
        with self.assertRaises(guard.Blocked):
            asyncio.run(LocalChannel.publish(object(), self.frame("app_segment_clean")))
        with self.assertRaises(guard.Blocked):
            asyncio.run(v1_channel.RpcChannel._send_rpc(None, RequestMessage("app_start", params=None), logging.getLogger("t")))
        with self.assertRaises(guard.Blocked):
            asyncio.run(UserWebApiClient.execute_routine(object(), 1))
        with self.assertRaises(guard.Blocked):
            asyncio.run(RoborockApiClient.execute_scene(object(), None, 1))


class LanTests(fakes.Base, SimpleTestCase):
    lan = False

    def test_no_lan_grant_never_connects_or_sends(self):
        fakes.seed_account()
        conn = fakes.fake_connection()
        connection.set_manager(conn)
        self.assertEqual(conn.command("pause"), {"result": "not_sent", "reason": "notready"})
        self.assertEqual(conn.fake_channels, [])
        self.assertIsNone(conn._thread)

    def test_proxy_env_means_no_lan(self):
        base = {k: v for k, v in os.environ.items() if "proxy" not in k.lower() and k != "BDH_HOST"}
        with override_settings(ROBOROCK_LAN=None):
            with patch.dict(os.environ, dict(base, HTTPS_PROXY="http://proxy:3128"), clear=True):
                self.assertFalse(connection.lan_granted())
            with patch.dict(os.environ, dict(base, BDH_HOST="10.1.2.3"), clear=True):
                self.assertFalse(connection.lan_granted())
            with patch.dict(os.environ, dict(base, BDH_HOST="127.0.0.1"), clear=True):
                self.assertTrue(connection.lan_granted())


class MappingTests(SimpleTestCase):
    def test_parse_mapping(self):
        self.assertEqual(connection.parse_mapping([[16, "9001", 14], [17, 9002]]), {16: "9001", 17: "9002"})
        for bad in (None, {}, [[0, "x"]], [[64, "x"]], [["16", "x"]], [[16]], [[True, "x"]]):
            self.assertIsNone(connection.parse_mapping(bad), bad)

    def test_topology_changes_with_map_or_ids(self):
        a = connection.topology(3, {16: "1", 17: "2"})
        self.assertNotEqual(a, connection.topology(2, {16: "1", 17: "2"}))
        self.assertNotEqual(a, connection.topology(3, {16: "1", 17: "3"}))
        self.assertEqual(a, connection.topology(3, {17: "2", 16: "1"}))

    def test_topology_changes_with_robot_names_list_and_map_time(self):
        m = {16: "1", 17: "2"}
        a = connection.topology(3, m, {"1": "Studio"}, {16: "1", 17: "2"}, 100)
        self.assertNotEqual(a, connection.topology(3, m, {"1": "Pantry"}, {16: "1", 17: "2"}, 100))
        self.assertNotEqual(a, connection.topology(3, m, {"1": "Studio"}, {16: "1", 17: "2", 18: "-1"}, 100))
        self.assertNotEqual(a, connection.topology(3, m, {"1": "Studio"}, {16: "1", 17: "2"}, 101))

    def test_parse_maps_list(self):
        def body(rooms, flag=3, add_time=1700):
            return [{"multi_map_count": 1, "map_info": [{"mapFlag": flag, "add_time": add_time, "rooms": rooms}]}]

        got = connection.parse_maps_list(body([
            {"id": 16, "iot_name_id": "9001", "iot_name": " Studio "},
            {"id": 17, "iot_name_id": 9002, "iot_name": ""},
            {"id": 21, "iot_name_id": "-1", "iot_name": "Ignored"}]), 3)
        self.assertEqual((got.count, got.listed, got.names, got.add_time),
                         (1, {16: "9001", 17: "9002", 21: "-1"}, {"9001": "Studio"}, 1700))
        # A malformed room list leaves nothing to match the drawing against (rooms still work).
        for rooms in ("x", [{"id": "16", "iot_name_id": "1"}], [{"id": 16, "iot_name_id": True}],
                      [{"id": 16, "iot_name_id": "1"}, {"id": 16, "iot_name_id": "2"}],
                      [{"id": 64, "iot_name_id": "1"}], [None], [{}] * 65):
            got = connection.parse_maps_list(body(rooms), 3)
            self.assertEqual((got.count, got.listed, got.add_time), (1, None, 1700), rooms)
        self.assertIsNone(connection.parse_maps_list(body([]), 4), "another map's list")
        self.assertIsNone(connection.parse_maps_list(body([], add_time="soon"), 4))
        self.assertIsNone(connection.parse_maps_list(body([], add_time="soon"), 3).add_time)
        self.assertEqual(connection.parse_floors(body([]), 3), 1)

    def test_map_id_is_stable_per_robot_and_map(self):
        b = connection.Binding(flag=3, mapping={16: "1"}, floors=1, at=0, listed={16: "1"}, add_time=1700)
        a = b.map_id("robot-a")
        self.assertRegex(a, r"^[0-9a-f]{16}$")
        self.assertEqual(a, dataclasses.replace(b, at=99, mapping={16: "1", 17: "2"}, names={"1": "X"}).map_id("robot-a"),
                         "renaming or merging rooms keeps the screen's rotation")
        self.assertNotEqual(a, b.map_id("robot-b"))
        self.assertNotEqual(a, dataclasses.replace(b, add_time=1701).map_id("robot-a"), "a re-made map")
        self.assertIsNone(dataclasses.replace(b, add_time=None).map_id("robot-a"))

    def test_current_map(self):
        self.assertEqual(connection.current_map({"map_status": (3 << 2) | 3}), 3)
        self.assertIsNone(connection.current_map({"map_status": (63 << 2) | 3}))
        self.assertIsNone(connection.current_map({}))

    def test_parse_floors(self):
        one = {"multi_map_count": 1, "map_info": [{"mapFlag": 0}]}
        two = {"multi_map_count": 2, "map_info": [{"mapFlag": 0}, {"mapFlag": 1}]}
        self.assertEqual(connection.parse_floors([one], 0), 1)
        self.assertEqual(connection.parse_floors(one, 0), 1)
        self.assertEqual(connection.parse_floors([two], 1), 2)
        for bad in (None, [], [one, one], "ok", {}, {"multi_map_count": 0, "map_info": []},
                    {"multi_map_count": True, "map_info": [{"mapFlag": 0}]},
                    {"multi_map_count": 2, "map_info": [{"mapFlag": 0}]},
                    {"multi_map_count": 1, "map_info": [{"mapFlag": 1}]},
                    {"multi_map_count": 1, "map_info": ["x"]}):
            self.assertIsNone(connection.parse_floors(bad, 0), bad)

    def test_parse_reply(self):
        def msg(inner, raw=None):
            if raw is not None:
                return SimpleNamespace(payload=raw)
            return SimpleNamespace(payload=json.dumps({"dps": {"102": json.dumps(inner)}}).encode())

        self.assertEqual(connection.parse_reply(msg({"id": 5, "result": "ok"})), (5, "result", "ok"))
        self.assertEqual(connection.parse_reply(msg({"id": 5, "result": ["ok"]})), (5, "result", ["ok"]))
        self.assertEqual(connection.parse_reply(msg({"id": 5, "error": {"code": -10007}})), (5, "error", -10007))
        self.assertEqual(connection.parse_reply(msg({"id": 5})), (5, "bad", None))
        self.assertEqual(connection.parse_reply(msg({"id": 5, "error": "no"})), (5, "bad", None))
        for bad in (msg(None, b""), msg(None, b"not json"), msg(None, b'{"dps": {}}'),
                    msg({"id": "5", "result": "ok"}), msg({"id": True, "result": "ok"}), msg([1, 2])):
            self.assertIsNone(connection.parse_reply(bad))
        self.assertTrue(connection.is_ack("ok"))
        self.assertTrue(connection.is_ack(["ok"]))
        for no in ({}, [], "OK", ["ok", "ok"], None, 0):
            self.assertFalse(connection.is_ack(no), no)
