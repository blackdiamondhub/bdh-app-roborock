"""The connection layer: local-only writes, the room binding, the allowlist, the LAN gate."""

import asyncio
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
        with patch.object(connection, "WRITE_DEADLINE", 2.0):
            out = self.conn.command("home")
        self.assertEqual(out, {"result": "maybe", "reason": "no_reply"})
        self.assertEqual(self.sends("app_charge"), 1)
        self.assertEqual(self.channel.mqtt_writes(), [])

    def test_reply_to_another_request_is_not_confirmation(self):
        self.robot.behaviour["app_start"] = 'reply:{"id": 1, "result": "ok"}'
        with patch.object(connection, "WRITE_DEADLINE", 2.0):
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
        with patch.object(connection, "WRITE_DEADLINE", 2.0):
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

    def test_map_is_display_only_even_when_it_matches_the_binding(self):
        # A cloud drawing with the same segment ids but another layout (an old
        # map, a re-mapped flat): nothing ties it to the robot now, so no taps.
        self.robot.map_bytes = fakes.ten_r_like(width=90, height=80)
        self.assertTrue(self.conn.call(self.conn.refresh_map(), 5))
        self.assertTrue(self.conn.binding_ok())
        for data in (ui.map_json(self.conn),):
            self.assertEqual({r["seg"] for r in data["rooms"]}, {16, 17, 18, 19, 20})
            self.assertIsNone(data["rev"])
            self.assertFalse(any(r["tap"] for r in data["rooms"]))
        self.conn.map_index = 1          # a drawing fetched while the robot was on another map
        self.assertFalse(any(r["tap"] for r in ui.map_json(self.conn)["rooms"]))
        self.assertTrue(self.build()["rooms_ok"], "the room list still works")

    def test_map_reply_is_one_snapshot_when_the_poll_drops_it_midway(self):
        # The poll loop drops or replaces the drawing between the reads of one
        # request. Every reply must still describe one drawing, without errors.
        real_bind, real_view = self.conn.binding_ok, self.conn.map_view

        def dropping_binding_ok(*a, **k):
            self.conn._drop_map("Dropped")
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
        self.assertEqual(data["key"], self.conn.map_key(first), "the key names the drawing returned")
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
            self.assertEqual(state["rev"], connection.topology(fakes.MAP_INDEX, binding_map))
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
        self.assertIsNone(self.conn.binding)
        self.assertEqual(self.conn.command("rooms", [16], rev), {"result": "not_sent", "reason": "map_changed"})
        self.assertEqual(self.robot.writes, [])

    def test_failed_map_fetch_drops_the_old_drawing(self):
        self.robot.map_bytes = b"not a map"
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


class AccountTests(LiveBase, SimpleTestCase):
    def test_unlink_during_a_write_lets_it_finish_and_admits_nothing_new(self):
        self.cleaning()
        self.robot.behaviour["app_pause"] = "silent"
        results, seen = [], []
        with patch.object(connection, "WRITE_DEADLINE", 2.0):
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
    def test_subscribe_failure_closes_and_recovers(self):
        fakes.seed_account()
        robot = fakes.FakeRobot()
        attempts, closed = [], []

        async def factory(_robot, _user_data, _hook):
            channel = fakes.FakeChannel(robot)
            attempts.append(channel)
            if len(attempts) == 1:
                async def boom(_callback):
                    raise OSError("subscribe failed")
                channel.subscribe = boom

            async def closer():
                closed.append(channel)
            return channel, closer

        async def rooms(_robot, _user_data):
            return {}

        conn = connection.Connection(channel_factory=factory, rooms_factory=rooms)
        connection.set_manager(conn)
        self.assertTrue(conn.ensure_started())
        fakes.wait_for(lambda: conn.binding is not None, what="recovered binding")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(closed, [attempts[0]], "the failed session was closed")
        self.assertIs(conn._channel, attempts[1])

    def blocking_connection(self, block_in="subscribe"):
        """A connection whose startup hangs in ``factory`` or ``subscribe`` until cancelled."""
        fakes.seed_account()
        robot = fakes.FakeRobot()
        log = {"closed": 0, "cancelled": [], "entered": threading.Event()}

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
            channel = fakes.FakeChannel(robot)

            async def subscribe(_callback):
                await hang("subscribe")
            if block_in == "subscribe":
                channel.subscribe = subscribe

            async def closer():
                log["closed"] += 1
            return channel, closer

        async def rooms(_robot, _user_data):
            return {}

        conn = connection.Connection(channel_factory=factory, rooms_factory=rooms)
        connection.set_manager(conn)
        self.assertTrue(conn.ensure_started())
        self.assertTrue(log["entered"].wait(5), "startup reached the blocking step")
        return conn, log

    def assert_stopped(self, conn, loop, thread):
        self.assertTrue(conn.quiesced)
        self.assertFalse(thread.is_alive(), "the loop thread ended")
        self.assertTrue(loop.is_closed(), "the loop was closed")
        self.assertIsNone(conn._task, "no poll loop was started")
        self.assertTrue(conn._start_task.done())
        self.assertIsNone(conn._channel)
        self.assertEqual(conn.command("whole"), {"result": "not_sent", "reason": "signedout"})

    def test_close_during_subscribe_cancels_startup_and_closes_the_transport(self):
        conn, log = self.blocking_connection("subscribe")
        loop, thread = conn._loop, conn._thread
        started = time.time()
        self.assertTrue(conn.close())
        self.assertLess(time.time() - started, 5, "close didn't wait out a timeout")
        self.assertEqual(log["cancelled"], ["subscribe"])
        self.assertEqual(log["closed"], 1, "the half-open session was closed exactly once")
        self.assert_stopped(conn, loop, thread)

    def test_close_while_building_the_channel(self):
        conn, log = self.blocking_connection("factory")
        loop, thread = conn._loop, conn._thread
        self.assertTrue(conn.close())
        self.assertEqual(log["cancelled"], ["factory"])
        self.assertEqual(log["closed"], 0, "there was no session to close")
        self.assert_stopped(conn, loop, thread)

    def test_unlink_during_subscribe(self):
        conn, log = self.blocking_connection("subscribe")
        loop, thread = conn._loop, conn._thread
        with connection.account_change():
            store.wipe_all()
        self.assertIsNot(connection.manager(), conn)
        self.assertEqual(log["cancelled"], ["subscribe"])
        self.assertEqual(log["closed"], 1)
        self.assert_stopped(conn, loop, thread)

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
            return channel, closer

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
