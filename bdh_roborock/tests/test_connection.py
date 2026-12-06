"""The connection layer: local-only writes, the allowlist, map checks, LAN gate."""

import json
import os
import time
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from bdh_roborock import connection, guard, store

from . import fakes


class WriteTests(fakes.Base, SimpleTestCase):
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
        return connection.topology(connection.current_map(self.conn.status), self.conn.mapping)

    def sends(self, method):
        return self.local.sent.count(method)

    def test_room_clean_sends_once_over_local_only(self):
        out = self.conn.command("rooms", [16, 18], self.rev())
        self.assertEqual(out, {"result": "ok", "reason": None})
        self.assertEqual(self.sends("app_segment_clean"), 1)
        self.assertEqual(self.robot.writes, [("app_segment_clean", [{"segments": [16, 18]}])])
        self.assertEqual(self.channel.mqtt_writes(), [])
        # Liveness (get_status) and the mapping re-read came first, on the same session.
        before = self.local.sent[:self.local.sent.index("app_segment_clean")]
        self.assertEqual(before[-2:], ["get_status", "get_room_mapping"])

    def test_params_never_carry_suction_or_mop_settings(self):
        self.conn.command("rooms", [17], self.rev())
        (method, params), = self.robot.writes
        self.assertEqual(params, [{"segments": [17]}])
        for key in ("fan_power", "water_box_mode", "mop_mode", "clean_order_mode", "repeat"):
            self.assertNotIn(key, json.dumps(params))
        self.assertNotIn("set_custom_mode", self.local.sent)
        self.assertNotIn("set_customize_clean_mode", self.local.sent)

    def test_drop_after_delivery_is_not_confirmed_and_never_replayed(self):
        self.robot.behaviour["app_segment_clean"] = "drop"
        out = self.conn.command("rooms", [16], self.rev())
        self.assertEqual(out["result"], "maybe")
        self.assertEqual(self.sends("app_segment_clean"), 1)
        self.assertEqual(len(self.robot.writes), 1)
        self.assertEqual(self.channel.mqtt_writes(), [])
        # The local session is gone: the poll loop keeps reading over MQTT but never writes.
        self.conn.touch()
        time.sleep(1.0)
        self.assertEqual(self.sends("app_segment_clean"), 1)
        self.assertEqual(self.channel.mqtt_writes(), [])
        again = self.conn.command("rooms", [16], self.rev())
        self.assertEqual(again, {"result": "not_sent", "reason": "no_local"})
        self.assertEqual(self.sends("app_segment_clean"), 1)
        self.assertEqual(self.channel.mqtt_writes(), [])

    def test_lost_reply_is_not_confirmed(self):
        self.robot.behaviour["app_charge"] = "silent"
        with patch.object(connection, "WRITE_DEADLINE", 2.0):
            out = self.conn.command("home")
        self.assertEqual(out, {"result": "maybe", "reason": "no_reply"})
        self.assertEqual(self.sends("app_charge"), 1)
        self.assertEqual(self.channel.mqtt_writes(), [])

    def test_no_local_session_sends_nothing(self):
        self.local.is_connected = False
        for action, args in (("pause", ()), ("home", ()), ("whole", ()), ("rooms", ([16], self.rev()))):
            out = self.conn.command(action, *args)
            self.assertEqual(out, {"result": "not_sent", "reason": "no_local"}, action)
        self.assertEqual(self.robot.writes, [])
        self.assertEqual(self.channel.mqtt_writes(), [])

    def test_liveness_failure_sends_nothing(self):
        self.robot.behaviour["get_status"] = "silent"
        with patch.object(connection, "WRITE_DEADLINE", 2.0), patch.object(connection, "READ_TIMEOUT", 0.5):
            out = self.conn.command("pause")
        self.assertEqual(out["result"], "not_sent")
        self.assertEqual(self.sends("app_pause"), 0)

    def test_robot_refusal_is_not_sent(self):
        self.robot.behaviour["app_pause"] = "refuse"
        self.assertEqual(self.conn.command("pause"), {"result": "not_sent", "reason": "robot_refused"})

    def test_pause_resume_home(self):
        self.assertEqual(self.conn.command("pause")["result"], "ok")
        self.assertEqual(self.conn.command("home")["result"], "ok")
        self.robot.status.update(in_cleaning=3, state=10)
        self.conn.call(self.conn.refresh_status(), 5)
        self.assertEqual(self.conn.command("resume")["result"], "ok")
        self.assertEqual([w[0] for w in self.robot.writes], ["app_pause", "app_charge", "resume_segment_clean"])

    def test_whole_home(self):
        self.assertEqual(self.conn.command("whole")["result"], "ok")
        self.assertEqual(self.robot.writes, [("app_start", [])])

    def test_whole_home_refused_while_cleaning(self):
        self.robot.status.update(in_cleaning=1, state=5)
        self.assertEqual(self.conn.command("whole"), {"result": "not_sent", "reason": "busy_robot"})
        self.assertEqual(self.robot.writes, [])

    def test_changed_mapping_refuses(self):
        rev = self.rev()
        self.robot.mapping.append([21, "9005", 14])
        self.assertEqual(self.conn.command("rooms", [16], rev), {"result": "not_sent", "reason": "map_changed"})
        self.assertEqual(self.robot.writes, [])

    def test_unknown_segment_refuses(self):
        self.assertEqual(self.conn.command("rooms", [33], self.rev()), {"result": "not_sent", "reason": "map_changed"})
        self.assertEqual(self.robot.writes, [])

    def test_switched_map_refuses(self):
        rev = self.rev()
        self.robot.status["map_status"] = (1 << 2) | 3
        out = self.conn.command("rooms", [16], rev)
        self.assertEqual(out, {"result": "not_sent", "reason": "map_unverified"})
        self.assertEqual(self.robot.writes, [])

    def test_stale_map_refuses(self):
        self.conn.map_at = time.time() - connection.MAP_FRESH - 5
        self.assertEqual(self.conn.command("rooms", [16], self.rev())["reason"], "map_unverified")
        self.assertEqual(self.robot.writes, [])

    def test_bad_segments_refuse(self):
        for segs in (None, [], [0], [64], ["16"], [True], list(range(1, 40))):
            out = self.conn.command("rooms", segs, self.rev())
            self.assertEqual(out["result"], "not_sent", segs)
        self.assertEqual(self.robot.writes, [])

    def test_passes_hidden_behind_the_flag(self):
        self.assertEqual(self.conn.command("rooms", [16], self.rev(), passes=2), {"result": "not_sent", "reason": "passes"})
        with override_settings(ROBOROCK_PASSES=True):
            self.assertEqual(self.conn.command("rooms", [16], self.rev(), passes=2)["result"], "ok")
            self.assertEqual(self.conn.command("rooms", [16], self.rev(), passes=4)["reason"], "passes")
        self.assertEqual(self.robot.writes, [("app_segment_clean", [{"segments": [16], "repeat": 2}])])

    def test_one_write_at_a_time(self):
        self.robot.behaviour["app_pause"] = "silent"
        import threading

        results = []
        with patch.object(connection, "WRITE_DEADLINE", 2.0):
            t = threading.Thread(target=lambda: results.append(self.conn.command("pause")))
            t.start()
            fakes.wait_for(lambda: "app_pause" in self.local.sent, what="first pause sent")
            second = self.conn.command("home")
            t.join()
        self.assertEqual(second, {"result": "not_sent", "reason": "busy"})
        self.assertEqual(self.sends("app_charge"), 0)

    def test_map_is_bound_to_the_status_flag_not_the_header(self):
        # The file's header id is not the map flag; the binding comes from status.
        self.assertEqual(self.conn.map_index, fakes.MAP_INDEX)
        self.assertEqual(self.conn.map_view().map_index, fakes.HEADER_ID)
        self.assertTrue(self.conn.map_verified())
        self.assertEqual(self.conn.command("rooms", [16], self.rev())["result"], "ok")

    def test_map_fetched_across_a_floor_switch_is_discarded(self):
        self.conn.map_raw = self.conn.map_index = self.conn.map_at = None

        def switch():
            self.robot.status["map_status"] = (1 << 2) | 3
        self.robot.on_map = switch
        self.assertFalse(self.conn.call(self.conn.refresh_map(), 5))
        self.assertEqual(self.conn.map_error, "MapChanged")
        self.assertIsNone(self.conn.map_raw)
        self.assertFalse(self.conn.map_verified())
        self.assertEqual(self.conn.command("rooms", [16], self.rev()), {"result": "not_sent", "reason": "map_unverified"})
        self.assertEqual(self.robot.writes, [])

    def test_map_without_a_status_flag_is_not_fetched(self):
        self.conn.map_raw = self.conn.map_index = self.conn.map_at = None
        self.robot.status["map_status"] = (63 << 2) | 3
        sent = len(self.channel.mqtt)
        self.assertFalse(self.conn.call(self.conn.refresh_map(), 5))
        self.assertNotIn("get_map_v1", self.channel.mqtt[sent:])
        self.assertIsNone(self.conn.map_raw)

    def test_status_and_mapping_cache_is_scrubbed(self):
        text = (store.data_dir() / store.CACHE_FILE).read_text()
        for value in fakes.CANARY.values():
            self.assertNotIn(value, text)
        data = json.loads(text)
        self.assertEqual(data["v"], store.CACHE_VERSION)
        self.assertEqual(data["robot"], store.duid_hash(fakes.CANARY["duid"]))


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
