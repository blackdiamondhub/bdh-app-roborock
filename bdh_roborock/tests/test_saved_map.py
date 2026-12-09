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
        self.assertEqual(initial["map"]["at"], ui.fmt_when(head["at"], time.time()))
        self.assertEqual(initial["map_id"], conn.map_id, "its saved rotation applies at once")
        self.assertEqual(self.map_calls(conn), 0, "nothing asked before the first render")
        self.assertEqual(conn.fake_channels, [], "not even connected yet")
        drawn = ui.map_json(conn)
        self.assertNotIn("off", drawn)
        self.assertEqual(drawn["key"], initial["map"]["rev"])
        self.assertLessEqual(set(fakes.ROOM_NAMES.values()), {r["name"] for r in drawn["rooms"]},
                             "the saved drawing is labelled with today's room names")
        self.assertFalse(any(r["tap"] for r in drawn["rooms"]), "display-only until the robot is read")
        self.assertIsNone(drawn["robot"], "where it was at the last stop is not where it is now")
        self.assertIsNotNone(drawn["dock"], "the dock doesn't move")
        # Then the poll loop fetches straight away, as before.
        gate.set()
        fakes.wait_for(lambda: not conn.map_snapshot().restored, what="a fresh drawing")
        self.assertEqual(self.map_calls(conn), 1)
        fresh = ui.map_json(conn)
        self.assertNotEqual(fresh["key"], drawn["key"], "the page fetches the fresh drawing, robot and all")
        self.assertIsNotNone(fresh["robot"])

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

    def test_a_saved_map_is_never_tappable_until_a_fresh_fetch_replaces_it(self):
        fakes.save_a_map(age=3600)
        conn, gate = self.cold()
        self.assertTrue(conn.ensure_started())
        conn.fake_robot.cloud_down = True               # the live binding is read; the map fetch fails
        gate.set()
        fakes.wait_for(lambda: conn.binding is not None and conn.map_error, what="a failed fetch")
        snap = conn.map_snapshot()
        self.assertTrue(snap.restored)
        self.assertIsNone(snap.bind, "a saved drawing is never proof for taps")
        state = ui.build(conn, False)
        self.assertTrue(state["rooms_ok"], "the live room chips work as always")
        self.assertIsNotNone(state["rev"])
        self.assertEqual(state["map"]["match"], "unproven")
        drawn = ui.map_json(conn)
        self.assertEqual(drawn["match"], "unproven")
        self.assertFalse(any(r["tap"] for r in drawn["rooms"]))
        self.assertIsNone(drawn["bind"])
        self.assertIsNone(drawn["robot"])
        # The cloud answers again: the fresh, proven drawing is tappable as before.
        conn.fake_robot.cloud_down = False
        fakes.wait_for(lambda: not conn.map_snapshot().restored, timeout=45, what="a fresh drawing")   # retry: 20 s
        fresh = ui.map_json(conn)
        self.assertEqual(fresh["match"], "ok")
        self.assertTrue(any(r["tap"] for r in fresh["rooms"]))
        self.assertEqual(fresh["bind"], conn.binding.rev)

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
        robot = store.duid_hash(fakes.CANARY["duid"])
        self.resave(acct=store.account_key("another-account", store.account()["link"], robot))
        self.assert_not_shown()

    def test_another_history_link_is_ignored(self):
        fakes.save_a_map()
        robot = store.duid_hash(fakes.CANARY["duid"])
        self.resave(acct=store.account_key(store.account_id(store.user_data()), "another-link", robot))
        self.assert_not_shown()

    def test_another_account_sharing_the_robot_never_sees_it(self):
        # A shared robot keeps the History link on sign-in; the account itself is part of the key.
        fakes.save_a_map()
        store.save_user_data(dict(fakes.user_data(), rruid="rruid-someone-else", uid=777))
        self.assert_not_shown()

    def sign_in_again(self, user_data):
        from .test_signin import NOW, FakeApi

        FakeApi(self)
        store.save_account(dict(store.account(), revoked=int(time.time())))   # Roborock signed the hub out
        signin.send_code(fakes.CANARY["email"], now=NOW)
        with patch.object(fakes, "user_data", user_data):
            signin.verify(fakes.CANARY["code"], now=NOW + 1)
        self.assertEqual(store.home_data()["device"]["duid"], fakes.CANARY["duid"], "the same robot")

    def test_signing_in_with_another_account_to_the_same_robot_deletes_it(self):
        fakes.save_a_map()
        link = store.account()["link"]
        real = fakes.user_data
        self.sign_in_again(lambda: dict(real(), rruid="rruid-someone-else", uid=777))
        self.assertEqual(store.account()["link"], link, "History carries over for the robot (#15)")
        self.assertFalse(self.path().exists())
        self.assert_not_shown()

    def test_signing_in_again_with_the_same_account_keeps_it(self):
        fakes.save_a_map()
        self.sign_in_again(fakes.user_data)
        self.assertTrue(self.path().exists())
        conn, _gate = self.cold()
        self.assertTrue(self.page()["map"]["available"])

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

    def test_a_map_header_with_no_drawing_is_ignored(self):
        from bdh_roborock import masks

        head, raw = fakes.save_a_map()
        header_len = masks.read_header(raw)[0]
        for cut in (raw[:header_len], raw[:header_len + 16]):
            with self.subTest(length=len(cut)):
                self.path().write_bytes(gzip.compress(json.dumps(head).encode() + b"\n" + cut))
                with self.assertLogs("bdh_roborock.connection", "WARNING"):
                    conn, gate = self.cold()
                    initial = self.page()
                self.assertNotIn("map", initial, "never advertised as available")
                self.assertIsNone(conn.map_raw)
                self.assertFalse(self.path().exists())
                gate.set()
                conn.close()

    def test_bad_timestamps_are_ignored(self):
        head, raw = fakes.save_a_map()
        now = time.time()
        bad = [("at", float("nan")), ("at", float("inf")), ("at", -1), ("at", 0), ("at", 1e30),
               ("at", now + 3600), ("at", "11:18"), ("at", None), ("at", True),
               ("made", now + 3600), ("made", 0), ("made", 1.5), ("made", None), ("index", -1), ("index", 1 << 40)]
        for key, value in bad:
            with self.subTest(key=key, value=value):
                text = json.dumps(dict(head, **{key: value}))     # NaN and Infinity as Python writes them
                self.path().write_bytes(gzip.compress(text.encode() + b"\n" + raw))
                with self.assertLogs("bdh_roborock.store", "WARNING"):
                    self.assertIsNone(store.read_map())
                self.assertFalse(self.path().exists())
        with self.assertRaises(ValueError):
            store.save_map(dict(head, at=float("nan")), raw)

    def test_a_bad_timestamp_never_reaches_the_page(self):
        head, raw = fakes.save_a_map()
        self.path().write_bytes(gzip.compress(json.dumps(dict(head, at=1e30)).encode() + b"\n" + raw))
        with self.assertLogs("bdh_roborock.store", "WARNING"):
            conn, gate = self.cold()
            initial = self.page()
        self.assertEqual(initial["state"], "connecting")
        self.assertNotIn("map", initial)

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


class WhenTests(SimpleTestCase):
    """"Map from ..." says the day when it isn't today (#19: a saved map can be days old)."""

    def test_the_day_is_named_when_it_isnt_today(self):
        import datetime

        from django.utils import timezone

        def at(days, hour, minute):
            base = timezone.localtime().replace(hour=hour, minute=minute, second=0, microsecond=0)
            return (base - datetime.timedelta(days=days)).timestamp()

        now = at(0, 12, 0)
        self.assertEqual(ui.fmt_when(at(0, 9, 5), now), "9:05 AM")
        self.assertEqual(ui.fmt_when(at(1, 23, 18), now), "yesterday 11:18 PM")
        three = timezone.localtime(datetime.datetime.fromtimestamp(at(3, 23, 18), datetime.UTC))
        self.assertEqual(ui.fmt_when(at(3, 23, 18), now), three.strftime("%a") + " 11:18 PM")
        ten = timezone.localtime(datetime.datetime.fromtimestamp(at(10, 23, 18), datetime.UTC))
        self.assertEqual(ui.fmt_when(at(10, 23, 18), now),
                         f"{ten.strftime('%b')} {ten.day}, 11:18 PM")
        self.assertEqual(ui.fmt_when(None, now), "")