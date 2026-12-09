"""The last drawing kept in /data so a cold start shows it at once (#19)."""

import gzip
import json
import time
from unittest.mock import patch

from django.test import RequestFactory, SimpleTestCase

from bdh_roborock import connection, signin, store, ui, views

from . import fakes
from .test_views import GUEST


class SavedMapTests(fakes.Base, SimpleTestCase):
    def setUp(self):
        super().setUp()
        fakes.seed_account()

    def path(self):
        return store.data_dir() / store.MAP_FILE

    def cold(self):
        """A new process's connection whose robot hasn't answered yet."""
        conn = fakes.fake_connection()
        gate = fakes.gated(conn)
        self.addCleanup(conn.close)
        self.addCleanup(gate.set)          # (runs first: never cancel a connect half-way)
        connection.set_manager(conn)
        return conn, gate

    def page(self):
        request = RequestFactory().get("/")
        request.user, request.session = GUEST, {}
        response = views.index(request)
        self.assertEqual(response.status_code, 200)
        text = response.content.decode()
        start = text.index('id="rr-initial"')
        body = text[text.index(">", start) + 1:text.index("</script>", start)]
        return json.loads(body)

    def map_calls(self, conn):
        return sum(channel.mqtt.count("get_map_v1") for channel in conn.fake_channels)

    # ---- the saved copy is shown before anything is asked ---------------------------

    def test_a_cold_start_shows_the_saved_map_before_any_fetch(self):
        head, raw = fakes.save_a_map(age=3600)
        self.assertLess(self.path().stat().st_size, len(raw), "kept compressed")
        conn, gate = self.cold()
        initial = self.page()
        self.assertEqual(initial["state"], "connecting")
        self.assertTrue(initial["map"]["available"])
        self.assertTrue(initial["map"]["stale"], "an hour old: the 'Map from' marker")
        self.assertEqual(initial["map"]["at"], ui.fmt_time(head["at"]))
        self.assertEqual(self.map_calls(conn), 0, "nothing asked before the first render")
        self.assertEqual(conn.fake_channels, [], "not even connected yet")
        drawn = ui.map_json(conn)
        self.assertNotIn("off", drawn)
        self.assertEqual(drawn["key"], initial["map"]["rev"])
        self.assertLessEqual(set(fakes.ROOM_NAMES.values()), {r["name"] for r in drawn["rooms"]},
                             "the saved drawing is labelled with today's room names")
        self.assertFalse(any(r["tap"] for r in drawn["rooms"]), "display-only until the robot is read")
        # Then the poll loop fetches straight away, as before.
        gate.set()
        fakes.wait_for(lambda: not conn.map_snapshot().restored, what="a fresh drawing")
        self.assertEqual(self.map_calls(conn), 1)

    def test_a_fresh_saved_map_has_no_marker(self):
        fakes.save_a_map()
        conn, _gate = self.cold()
        initial = self.page()
        self.assertTrue(initial["map"]["available"])
        self.assertFalse(initial["map"]["stale"])

    def test_after_the_robot_answers_the_saved_map_shows_until_the_new_one(self):
        fakes.save_a_map(age=3600)
        conn, gate = self.cold()
        self.assertTrue(conn.ensure_started())
        conn.fake_robot.cloud_down = True               # the map channel times out now and then
        gate.set()
        fakes.wait_for(lambda: conn.binding is not None and conn.map_error, what="a failed fetch")
        self.assertTrue(conn.map_snapshot().restored, "same slot, same map: kept")
        state = ui.build(conn, False)
        self.assertTrue(state["map"]["available"])
        self.assertTrue(state["map"]["stale"])

    # ---- only for this account, robot and map ----------------------------------------

    def resave(self, **changes):
        head, raw = store.read_map()
        self.assertTrue(store.save_map(dict(head, **changes), raw))

    def assert_not_shown(self):
        conn, _gate = self.cold()
        initial = self.page()
        self.assertEqual(initial["state"], "connecting")
        self.assertNotIn("map", initial)
        self.assertIsNone(conn.map_raw)
        self.assertEqual(conn.mapping, {}, "no room ids from it either")

    def test_another_account_is_ignored(self):
        fakes.save_a_map()
        self.resave(acct=store.account_key("another-link", store.duid_hash(fakes.CANARY["duid"])))
        self.assert_not_shown()

    def test_another_robot_is_ignored(self):
        fakes.save_a_map()
        self.resave(robot=store.duid_hash("another-robot"))
        self.assert_not_shown()

    def test_another_map_is_ignored(self):
        fakes.save_a_map()
        self.resave(map_id="0123456789abcdef")
        self.assert_not_shown()

    def test_a_map_the_cache_no_longer_names_is_ignored(self):
        fakes.save_a_map()
        store.update_cache(store.duid_hash(fakes.CANARY["duid"]), map_id="0123456789abcdef")
        self.assert_not_shown()

    def test_a_re_made_map_drops_the_saved_one_once_the_robot_is_read(self):
        fakes.save_a_map(age=3600)
        conn, gate = self.cold()
        self.assertTrue(conn.ensure_started())
        self.assertTrue(conn.map_snapshot().restored)
        conn.fake_robot.add_time += 1                   # re-made while the app was stopped
        conn.fake_robot.cloud_down = True
        gate.set()
        fakes.wait_for(lambda: conn.binding is not None, what="the binding")
        self.assertIsNone(conn.map_raw)
        self.assertFalse(ui.build(conn, False)["map"]["available"])

    def test_another_active_map_hides_it_once_the_status_says_so(self):
        fakes.save_a_map()
        conn, gate = self.cold()
        self.assertTrue(conn.ensure_started())
        conn.fake_robot.status["map_status"] = (1 << 2) | 3
        conn.fake_robot.cloud_down = True
        gate.set()
        fakes.wait_for(lambda: conn.status is not None, what="a status")
        self.assertFalse(ui.build(conn, False)["map"]["available"])

    # ---- wiped with the account -----------------------------------------------------------

    def test_sign_out_and_unlink_delete_it(self):
        fakes.save_a_map()
        self.assertTrue(self.path().exists())
        with connection.account_change():
            signin.sign_out()
        self.assertFalse(self.path().exists())

    def test_forgetting_the_robot_deletes_it(self):
        fakes.save_a_map()
        store.clear_home_data()
        self.assertFalse(self.path().exists())

    def test_another_robot_chosen_deletes_it(self):
        fakes.save_a_map()
        other = fakes.robot_record()
        other["device"] = dict(other["device"], duid="duid-other-robot")
        with connection.account_change():
            signin._select(dict(store.account(), link=None), other)
        self.assertFalse(self.path().exists())

    def test_a_closed_connection_never_writes_it_back(self):
        head, raw = fakes.save_a_map()
        store.wipe_all()
        self.assertFalse(store.save_map(head, raw, still=lambda: False))
        self.assertFalse(self.path().exists())

    # ---- a bad file never breaks the page ---------------------------------------------------

    def assert_ignored(self, blob):
        fakes.save_a_map()
        self.path().write_bytes(blob)
        with self.assertLogs("bdh_roborock.store", "WARNING"):
            conn, gate = self.cold()
            initial = self.page()
        self.assertEqual(initial["state"], "connecting")
        self.assertNotIn("map", initial)
        self.assertFalse(self.path().exists(), "thrown away")
        gate.set()
        fakes.ready(conn)                               # fetched as before
        fakes.wait_for(self.path().exists, what="a new saved map")

    def test_garbage_is_ignored(self):
        self.assert_ignored(b"\x00not gzip at all")

    def test_a_truncated_file_is_ignored(self):
        self.assert_ignored(gzip.compress(b"x" * 5000)[:40])

    def test_a_bad_header_is_ignored(self):
        self.assert_ignored(gzip.compress(b'{"v": 1, "acct": 7}\n' + fakes.ten_r_like()))

    def test_another_version_is_ignored(self):
        head, raw = fakes.save_a_map()
        self.assert_ignored(gzip.compress(json.dumps(dict(head, v=99)).encode() + b"\n" + raw))

    def test_a_gzip_bomb_is_ignored(self):
        self.assert_ignored(gzip.compress(b"{" + b" " * (store.MAX_MAP_RAW + 10)))

    def test_an_oversized_file_is_ignored(self):
        self.assert_ignored(b"\x1f\x8b" + b"\x00" * (store.MAX_MAP_FILE + 1))

    def test_an_undrawable_map_is_ignored(self):
        head, _raw = fakes.save_a_map()
        self.path().write_bytes(gzip.compress(json.dumps(head).encode() + b"\nnot a map"))
        with self.assertLogs("bdh_roborock.connection", "WARNING"):
            conn, gate = self.cold()
            self.assertNotIn("map", self.page())
        self.assertFalse(self.path().exists())

    def test_an_unreadable_file_never_fails_the_start(self):
        fakes.save_a_map()
        conn, _gate = self.cold()
        with patch.object(store, "read_map", side_effect=PermissionError("denied")), \
                self.assertLogs("bdh_roborock.connection", "WARNING"):
            self.assertEqual(self.page()["state"], "connecting")

    # ---- upgrading from 0.4.0 (no file) ------------------------------------------------------

    def test_no_file_works_as_before_and_one_is_written(self):
        self.assertFalse(self.path().exists())
        conn, gate = self.cold()
        initial = self.page()
        self.assertEqual(initial["state"], "connecting")
        self.assertNotIn("map", initial)
        gate.set()
        fakes.ready(conn)
        fakes.wait_for(self.path().exists, what="the saved map")
        head, raw = store.read_map()
        self.assertEqual(raw, conn.map_raw)
        self.assertEqual(head["map_id"], conn.map_id)
        self.assertEqual(set(head["mapping"].values()), {iot for _seg, iot, _ in fakes.MAPPING})
        text = self.path().read_bytes()
        for value in fakes.CANARY.values():
            self.assertNotIn(value.encode(), gzip.decompress(text))
        for name in fakes.ROOM_NAMES.values():
            self.assertNotIn(name.encode(), gzip.decompress(text), "names live in the cache, not here")

    def test_a_drawing_with_no_map_proof_is_not_saved(self):
        conn = fakes.fake_connection(local=False)
        self.addCleanup(conn.close)
        connection.set_manager(conn)
        fakes.ready(conn)
        time.sleep(0.2)
        self.assertFalse(self.path().exists(), "without the robot's binding it isn't known which map it is")
