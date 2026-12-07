"""Plugin, tile, pages and endpoints: who may do what, and nothing secret leaves."""

import json
import time
from types import SimpleNamespace
from unittest.mock import patch

from bdh_sdk.testing import assert_plugin_importable
from django.http import Http404
from django.test import Client, RequestFactory, SimpleTestCase
from django.urls import reverse

from bdh_roborock import connection, homepage, store, ui, views
from bdh_roborock.plugin import spec

from . import fakes

ADMIN = SimpleNamespace(is_authenticated=True, is_active=True, is_staff=True)
GUEST = SimpleNamespace(is_authenticated=True, is_active=True, is_staff=False)


def no_secrets(test, text):
    for name, value in fakes.CANARY.items():
        test.assertNotIn(value, text, name)


class PluginTests(SimpleTestCase):
    def test_plugin_spec(self):
        assert_plugin_importable("bdh_roborock.plugin")
        self.assertEqual(spec.id, "roborock")
        self.assertEqual(spec.memory_mb, 192)
        self.assertEqual(spec.network, "lan")
        self.assertEqual(spec.lifecycle, "on_demand")
        # Slice 2: assistant tools and hub quick actions, for guests too.
        self.assertEqual(spec.tools, "bdh_roborock.voice.tools")
        self.assertEqual(spec.run_tool, "bdh_roborock.voice.run_tool")
        self.assertEqual(spec.shortcuts, "bdh_roborock.homepage.shortcuts")
        self.assertEqual(spec.run_shortcut, "bdh_roborock.homepage.run_shortcut")


class RoleTests(fakes.Base, SimpleTestCase):
    """Guests (the app is shared with them) use the robot; only admins touch the account.

    Every route the app serves is checked, so a new one (a maintenance reset,
    a schedule) that forgets its admin gate fails here.
    """

    GUEST_ROUTES = {"roborock_index", "roborock_voice", "roborock_state", "roborock_map", "roborock_command"}

    def call(self, view, method, user, body=None):
        factory = RequestFactory()
        if method == "get":
            request = factory.get("/")
        else:
            request = factory.post("/", json.dumps(body or {}), content_type="application/json")
            request._dont_enforce_csrf_checks = True
        request.user = user
        request.session = {}
        return view(request)

    def routes(self):
        from bdh_roborock import urls
        return {p.name: p.callback for p in urls.urlpatterns}

    def test_the_tile_is_offered_to_guests(self):
        from bdh_sdk.plugins import ADMIN as ADMIN_MODE, GUEST as GUEST_MODE
        for tile in spec.tiles:
            self.assertIn(GUEST_MODE, tile.modes)
            self.assertIn(ADMIN_MODE, tile.modes)

    def test_every_other_route_is_admin_only(self):
        fakes.seed_account()
        connection.set_manager(fakes.StaticConnection())
        routes = self.routes()
        self.assertLessEqual(self.GUEST_ROUTES, set(routes))
        for name, view in routes.items():
            if name in self.GUEST_ROUTES:
                continue
            for method in ("get", "post"):
                with self.subTest(route=name, method=method):
                    try:
                        response = self.call(view, method, GUEST)
                    except Http404:
                        continue
                    self.assertEqual(response.status_code, 405, "a guest got past the admin gate")
        self.assertIsNotNone(store.user_data(), "nothing was wiped by a guest")
        self.assertIsNotNone(store.account())
        # And an admin does get in.
        for name in ("roborock_settings", "roborock_settings_state"):
            self.assertEqual(self.call(routes[name], "get", ADMIN).status_code, 200, name)

    def test_guests_and_admins_use_the_robot_alike(self):
        fakes.seed_account()
        conn = fakes.StaticConnection()
        connection.set_manager(conn)
        routes = self.routes()
        for user in (GUEST, ADMIN):
            for name in ("roborock_index", "roborock_state", "roborock_map"):
                self.assertEqual(self.call(routes[name], "get", user).status_code, 200, name)
            for body in ({"action": "whole"}, {"action": "home"}, {"action": "pause"}, {"action": "resume"},
                         {"action": "rooms", "segments": [16], "rev": "abc", "passes": 2}):
                reply = self.call(routes["roborock_command"], "post", user, dict(body, gen=conn.gen))
                self.assertEqual(reply.status_code, 200, body)
                self.assertNotEqual(json.loads(reply.content)["reason"], "bad_request", body)
        self.assertEqual([c[0] for c in conn.commands], ["whole", "home", "pause", "resume", "rooms"] * 2)

    def test_a_guest_sees_no_account_details(self):
        fakes.seed_account()
        conn = fakes.fake_connection()
        connection.set_manager(conn)
        fakes.ready(conn)
        page = self.call(self.routes()["roborock_index"], "get", GUEST).content.decode()
        state = self.call(self.routes()["roborock_state"], "get", GUEST).content.decode()
        for text in (page, state):
            self.assertNotIn(fakes.CANARY["email"], text)
            no_secrets(self, text)
        self.assertFalse(json.loads(state)["admin"])


class PageTests(fakes.Base, SimpleTestCase):
    databases = {"default"}  # the test client's session
    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()

    def get(self, name, user=GUEST):
        request = self.factory.get("/")
        request.user = user
        request.session = {}
        return getattr(views, name)(request)

    def post(self, name, body=None, user=ADMIN):
        request = self.factory.post("/", json.dumps(body or {}), content_type="application/json")
        request.user = user
        request._dont_enforce_csrf_checks = True
        return getattr(views, name)(request)

    def test_signed_out(self):
        self.assertEqual(json.loads(self.get("state").content)["state"], "signedout")
        self.assertEqual(self.client.get(reverse("roborock_index")).status_code, 200)
        self.assertIn("Not set up", homepage.status().text)

    def test_live_state_has_rooms_map_and_no_secrets(self):
        fakes.seed_account()
        conn = fakes.fake_connection()
        connection.set_manager(conn)
        fakes.ready(conn)
        fakes.wait_for(lambda: conn.room_names.get("9004") == "Atrium", what="room names")
        state = json.loads(self.get("state").content)
        self.assertIn(state["state"], ("charging", "charged", "docked"))
        self.assertEqual(state["link"], "live")
        self.assertTrue(state["rooms_ok"])
        self.assertEqual(state["rev"], conn.binding.rev)
        self.assertRegex(state["map_id"], r"^[0-9a-f]{16}$")
        names = [r["name"] for r in state["rooms"]]
        self.assertEqual(names, ["Atrium", "Gallery", "Pantry", "Studio", "Unnamed room 1"])
        mp = json.loads(self.get("map_data").content)
        self.assertEqual({r["seg"] for r in mp["rooms"]}, {16, 17, 18, 19, 20})
        # Fetched between two equal local bindings and every drawn room agrees: taps select chips.
        self.assertEqual((mp["match"], mp["bind"], mp["gen"]), ("ok", state["rev"], state["gen"]))
        self.assertEqual(state["map"]["match"], "ok")
        self.assertTrue(all(r["tap"] for r in mp["rooms"]))
        page = self.get("index").content.decode()
        for text in (json.dumps(state), json.dumps(mp), page, homepage.status().text):
            no_secrets(self, text)
        self.assertNotIn("192.0.2", json.dumps(state))

    def test_unverified_binding_disables_rooms_but_not_whole_home(self):
        fakes.seed_account()
        conn = fakes.fake_connection()
        connection.set_manager(conn)
        fakes.ready(conn)
        conn._unbind("unverified")
        state = ui.build(conn, False)
        self.assertFalse(state["rooms_ok"])
        self.assertEqual(state["rooms_off"], "unverified")
        self.assertIsNone(state["rev"])
        self.assertTrue(state["rooms"], "the list stays visible")
        mp = json.loads(self.get("map_data").content)
        self.assertFalse(any(r["tap"] for r in mp["rooms"]))
        self.assertEqual((mp["match"], mp["bind"]), ("unproven", None))
        self.assertEqual(conn.command("whole")["result"], "ok")

    def test_stale_drawing_does_not_block_rooms(self):
        fakes.seed_account()
        conn = fakes.fake_connection()
        connection.set_manager(conn)
        fakes.ready(conn)
        conn.map_at = time.time() - connection.MAP_FRESH - 1
        state = ui.build(conn, False)
        self.assertTrue(state["rooms_ok"])
        self.assertTrue(state["map"]["stale"])

    def test_untested_robot_layout_draws_but_is_not_tappable(self):
        fakes.seed_account()
        record = fakes.robot_record()
        record["product"]["model"] = "roborock.vacuum.zz99"
        store.save_home_data(record)
        conn = fakes.fake_connection()
        connection.set_manager(conn)
        fakes.ready(conn)
        mp = json.loads(self.get("map_data").content)
        self.assertNotIn("off", mp)
        self.assertEqual((mp["match"], mp["bind"]), ("unproven", None))
        self.assertFalse(any(r["tap"] for r in mp["rooms"]))
        self.assertTrue(ui.build(conn, False)["rooms_ok"], "rooms are chosen from the list")

    def test_unsupported_map_falls_back_to_the_list(self):
        fakes.seed_account()
        robot = fakes.FakeRobot(map_bytes=fakes.ten_r_like(version=(9, 9)))
        conn = fakes.fake_connection(robot)
        connection.set_manager(conn)
        fakes.ready(conn)
        self.assertEqual(json.loads(self.get("map_data").content)["off"], "unsupported")
        state = ui.build(conn, False)
        self.assertTrue(state["rooms_ok"])
        self.assertEqual(conn.command("rooms", [16], state["rev"])["result"], "ok")

    def test_docked_robot_offers_no_resume_or_pause(self):
        conn = fakes.StaticConnection(status={"state": 8, "battery": 100, "in_cleaning": 1, "map_status": 15},
                                      status_at=time.time(), status_via="local", mapping={16: "9001"})
        fakes.seed_account()
        r = ui.build(conn, False)["robot"]
        self.assertEqual(r["ctl"], [])
        self.assertTrue(r["docked"])
        paused = fakes.StaticConnection(status={"state": 10, "in_cleaning": 0, "map_status": 15},
                                        status_at=time.time(), status_via="local", mapping={16: "9001"})
        self.assertEqual(ui.build(paused, False)["robot"]["ctl"], ["home"])

    def test_settings_are_admin_only(self):
        for name in ("settings_page", "settings_state"):
            with self.assertRaises(Http404):
                self.get(name, user=GUEST)
        for name in ("signin_send", "signin_verify", "signin_choose", "signin_cancel", "signout"):
            with self.assertRaises(Http404):
                self.post(name, user=GUEST)
        fakes.seed_account()
        for name in ("signout",):
            with self.assertRaises(Http404):
                self.post(name, user=SimpleNamespace(is_authenticated=False, is_active=True, is_staff=True))
        self.assertIsNotNone(store.user_data(), "nothing was wiped by a guest")

    def test_forms_need_csrf(self):
        csrf = Client(enforce_csrf_checks=True)
        for name in ("roborock_command", "roborock_signin_send", "roborock_signin_verify",
                     "roborock_signout", "roborock_signin_choose", "roborock_signin_cancel"):
            response = csrf.post(reverse(name), "{}", content_type="application/json")
            self.assertEqual(response.status_code, 403, name)
        for name in ("roborock_command", "roborock_signout"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 405, name)

    def test_admin_sign_out_view_wipes(self):
        fakes.seed_account()
        store.update_cache(store.duid_hash(fakes.CANARY["duid"]), ip="192.0.2.5")
        conn = fakes.fake_connection()
        connection.set_manager(conn)
        out = json.loads(self.post("signout").content)
        self.assertEqual(out["step"], "signedout")
        self.assertEqual(self.secrets(), {})
        self.assertFalse((store.data_dir() / store.CACHE_FILE).exists())

    def test_settings_state_signed_in(self):
        fakes.seed_account(revoked=None)
        conn = fakes.fake_connection()
        connection.set_manager(conn)
        fakes.ready(conn)
        out = json.loads(self.get("settings_state", user=ADMIN).content)
        self.assertEqual(out["step"], "signedin")
        self.assertEqual(out["link"], "local")
        self.assertEqual(out["email"], fakes.CANARY["email"], "the admin sees which account")
        for name in ("token", "rruid", "u", "s", "h", "k", "duid", "local_key"):
            self.assertNotIn(fakes.CANARY[name], json.dumps(out))
        self.assertEqual((out["rooms"], out["areas"]), (5, 0))

    def test_settings_counts_unnamed_areas_apart_from_rooms(self):
        fakes.seed_account(revoked=None)
        robot = fakes.FakeRobot()
        robot.mapping = [[s, "-1" if s == 20 else i, t] for s, i, t in robot.mapping]
        robot.listed_rooms = [{"id": s, "iot_name_id": i, "iot_name": fakes.ROOM_NAMES.get(i, ""), "tag": t}
                              for s, i, t in robot.mapping]
        conn = fakes.fake_connection(robot)
        connection.set_manager(conn)
        fakes.ready(conn)
        fakes.wait_for(lambda: conn.binding is not None, what="the binding")
        fakes.wait_for(lambda: conn.map_snapshot().bind == conn.binding.rev, what="a drawing under the binding")
        out = json.loads(self.get("settings_state", user=ADMIN).content)
        self.assertEqual((out["rooms"], out["areas"]), (4, 1))

    def test_settings_ignores_a_not_a_room_entry_with_nothing_drawn(self):
        # The robot can list a "-1" (not a room) entry with no pixels on the
        # map: Settings must not say a grey area is shown.
        fakes.seed_account(revoked=None)
        robot = fakes.FakeRobot()
        robot.mapping.append([30, "-1", 14])
        robot.listed_rooms = [{"id": s, "iot_name_id": i, "iot_name": fakes.ROOM_NAMES.get(i, ""), "tag": t}
                              for s, i, t in robot.mapping]
        conn = fakes.fake_connection(robot)
        connection.set_manager(conn)
        fakes.ready(conn)
        fakes.wait_for(lambda: conn.binding is not None, what="the binding")
        fakes.wait_for(lambda: conn.map_snapshot().bind == conn.binding.rev, what="a drawing under the binding")
        self.assertEqual(conn.binding.areas, {30})
        self.assertEqual(ui.map_json(conn)["match"], "ok")
        out = json.loads(self.get("settings_state", user=ADMIN).content)
        self.assertEqual((out["rooms"], out["areas"]), (5, 0))

    def test_settings_makes_no_area_claim_without_a_verified_drawing(self):
        fakes.seed_account(revoked=None)
        now = time.time()
        conn = fakes.StaticConnection(
            proven=False, status={"state": 8, "battery": 100, "error_code": 0, "in_cleaning": 0,
                                  "map_status": (fakes.MAP_INDEX << 2) | 3},
            status_at=now - 2, status_via="local", mapping={seg: iot for seg, iot, _ in fakes.MAPPING if seg != 20},
            mapping_at=now - 5, room_names=dict(fakes.ROOM_NAMES), areas_listed={20: "-1"},
            map_raw=fakes.ten_r_like(), map_index=fakes.MAP_INDEX, map_at=now - 30)
        connection.set_manager(conn)
        self.assertEqual(conn.binding.areas, {20})
        self.assertEqual(ui.map_json(conn)["match"], "unproven")
        self.assertEqual(json.loads(self.get("settings_state", user=ADMIN).content)["areas"], 0)

    def test_revoked_sign_in_shows_reauth_and_keeps_working(self):
        from roborock.exceptions import RoborockInvalidCredentials

        fakes.seed_account(revoked=int(time.time()))
        conn = fakes.fake_connection()

        async def revoked(_robot, _user_data):
            raise RoborockInvalidCredentials("revoked")

        conn._rooms_factory = revoked
        connection.set_manager(conn)
        fakes.ready(conn)
        self.assertEqual(json.loads(self.get("settings_state", user=ADMIN).content)["step"], "reauth")
        state = json.loads(self.get("state").content)
        self.assertTrue(state["reauth"])
        self.assertEqual(conn.command("whole")["result"], "ok")

    def test_command_validation(self):
        fakes.seed_account()
        conn = fakes.StaticConnection()
        connection.set_manager(conn)
        gen = conn.gen
        for body in ({}, {"action": "app_start", "gen": gen}, {"action": "rooms", "passes": "2", "gen": gen},
                     {"action": "rooms", "passes": True, "gen": gen}, {"action": "rooms", "rev": 5, "gen": gen},
                     {"action": "pause"}, {"action": "pause", "gen": 7}, {"action": "pause", "gen": ""}):
            response = self.post("command", body, user=GUEST)
            self.assertEqual(response.status_code, 400, body)
        self.assertEqual(conn.commands, [])
        response = self.post("command", {"action": "rooms", "segments": [16], "rev": "abc", "gen": gen}, user=GUEST)
        self.assertEqual(json.loads(response.content)["result"], "ok")
        self.assertEqual(conn.commands, [("rooms", [16], "abc", 1)])

    def test_voice_page_is_for_guests_and_checks_the_job_id(self):
        fakes.seed_account()
        connection.set_manager(fakes.StaticConnection())
        request = self.factory.get("/")
        request.user, request.session = GUEST, {}
        page = views.voice(request, "Ab3_x-9").content.decode()
        self.assertIn('data-voice-job="Ab3_x-9"', page)
        for bad in ("a.b", "x" * 33, "a b", "é"):
            with self.assertRaises(Http404, msg=bad):
                views.voice(request, bad)

    def test_state_for_a_voice_popup(self):
        fakes.seed_account()
        connection.set_manager(fakes.StaticConnection())
        request = self.factory.get("/", {"job": "bad id!"})
        request.user, request.session = GUEST, {}
        self.assertEqual(views.state(request).status_code, 400)
        request = self.factory.get("/", {"job": "gone1"})
        request.user, request.session = GUEST, {}
        self.assertEqual(json.loads(views.state(request).content)["voice"], {"phase": "ended"})
        self.assertNotIn("voice", json.loads(self.get("state").content))

    def test_a_popups_command_names_its_job(self):
        fakes.seed_account()
        conn = fakes.StaticConnection()
        connection.set_manager(conn)
        gen = conn.gen
        for body in ({"action": "whole", "gen": gen, "job": "j1"},
                     {"action": "rooms", "segments": [16], "rev": "abc", "gen": gen, "job": "j1"},
                     {"action": "pause", "gen": gen, "job": "bad id"}, {"action": "pause", "gen": gen, "job": 5}):
            self.assertEqual(self.post("command", body, user=GUEST).status_code, 400, body)
        self.assertEqual(conn.commands, [])
        for action in ("pause", "resume", "home"):
            response = self.post("command", {"action": action, "gen": gen, "job": "j1"}, user=GUEST)
            self.assertEqual(json.loads(response.content)["result"], "ok")
            self.assertEqual(conn.command_kw[-1], {"job": "j1"})

    def test_a_page_from_before_a_relink_sends_nothing(self):
        """Relinked to another robot with the very same room ids: the old page's intent is refused."""
        fakes.seed_account()
        old = fakes.fake_connection()
        connection.set_manager(old)
        fakes.ready(old)
        page = json.loads(self.get("state").content)
        self.assertTrue(page["rooms_ok"])
        # The admin links another robot (same floor flag, same mapping) while the page stays open.
        with connection.account_change():
            record = fakes.robot_record()
            record["device"].update(duid="duid-canary-other", local_key="lk-canary-other")
            store.save_home_data(record)
        new = fakes.fake_connection()
        connection.set_manager(new)
        fakes.ready(new)
        fresh = json.loads(self.get("state").content)
        self.assertEqual(fresh["rev"], page["rev"], "the room binding looks identical")
        self.assertNotEqual(fresh["gen"], page["gen"])
        for body in ({"action": "rooms", "segments": [16], "rev": page["rev"]}, {"action": "whole"},
                     {"action": "home"}, {"action": "pause"}):
            reply = json.loads(self.post("command", dict(body, gen=page["gen"]), user=GUEST).content)
            self.assertEqual(reply, {"result": "not_sent", "reason": "relinked"}, body)
        self.assertEqual(new.fake_robot.writes, [])
        self.assertEqual(old.fake_robot.writes, [])
        # The fresh page works.
        reply = json.loads(self.post("command", {"action": "rooms", "segments": [16], "rev": fresh["rev"],
                                                 "gen": fresh["gen"]}, user=GUEST).content)
        self.assertEqual(reply["result"], "ok")
        self.assertEqual([w[0] for w in new.fake_robot.writes], ["app_segment_clean"])

    def test_unlink_and_relink_with_identical_credentials_mints_a_new_link(self):
        """Same account, same robot, same keys: a page from before the unlink still can't act."""
        fakes.seed_account()
        old = fakes.fake_connection()
        connection.set_manager(old)
        fakes.ready(old)
        page = json.loads(self.get("state").content)
        self.assertTrue(page["rooms_ok"])
        with connection.account_change():          # unlink: everything wiped
            store.wipe_all()
        with connection.account_change():          # relink: byte-identical credentials
            fakes.seed_account()
        new = fakes.fake_connection()
        connection.set_manager(new)
        fakes.ready(new)
        fresh = json.loads(self.get("state").content)
        self.assertEqual(fresh["rev"], page["rev"], "the room binding is identical")
        self.assertNotEqual(fresh["gen"], page["gen"], "a new link gets a new generation")
        for body in ({"action": "rooms", "segments": [16], "rev": page["rev"], "passes": 1},
                     {"action": "whole"}, {"action": "home"}, {"action": "pause"}):
            reply = json.loads(self.post("command", dict(body, gen=page["gen"]), user=GUEST).content)
            self.assertEqual(reply, {"result": "not_sent", "reason": "relinked"}, body)
        self.assertEqual(new.fake_robot.writes, [])
        self.assertEqual(old.fake_robot.writes, [])
        self.assertEqual(new.fake_channels[0].mqtt_writes(), [])
        reply = json.loads(self.post("command", {"action": "rooms", "segments": [16], "rev": fresh["rev"],
                                                 "gen": fresh["gen"]}, user=GUEST).content)
        self.assertEqual(reply["result"], "ok")
        self.assertEqual([w[0] for w in new.fake_robot.writes], ["app_segment_clean"])

    def test_writes_wait_for_an_unproven_teardown(self):
        """Sign-out with a transport close that fails: credentials go, writes stay refused."""
        fakes.seed_account()
        old = fakes.fake_connection()
        connection.set_manager(old)
        fakes.ready(old)

        async def failing():
            raise OSError("close failed")
        old._closer = failing
        with connection.account_change():
            store.wipe_all()
        self.assertIsNone(store.account(), "sign-out still wiped the credentials")
        self.assertFalse(old.quiesced)
        self.assertTrue(connection.writes_blocked())
        fakes.seed_account()
        new = fakes.fake_connection()
        connection.set_manager(new)
        fakes.ready(new)
        state = json.loads(self.get("state").content)
        self.assertTrue(state["rooms_ok"], "reads still work")
        for body in ({"action": "rooms", "segments": [16], "rev": state["rev"]}, {"action": "whole"}):
            reply = json.loads(self.post("command", dict(body, gen=state["gen"]), user=GUEST).content)
            self.assertEqual(reply, {"result": "not_sent", "reason": "restart"}, body)
        self.assertEqual(new.fake_robot.writes, [])
        self.assertEqual(new.fake_channels[0].mqtt_writes(), [])

    def test_counter_names_the_next_room_when_stopped_between_rooms(self):
        fakes.seed_account()
        conn = fakes.StaticConnection(status={"state": 3, "battery": 60, "in_cleaning": 3, "map_status": 15},
                                      status_at=time.time(), status_via="local",
                                      mapping={16: "9001", 17: "9002"})
        conn.job = {"segs": [16, 17], "seen": [16], "started": time.time() - 600, "now": None}
        out = ui.build(conn, False)
        self.assertEqual(out["robot"]["t"], "Stopped mid-clean")
        self.assertTrue(out["robot"]["sub"].startswith("Room 2 of 2"), out["robot"]["sub"])
        self.assertTrue(out["robot"]["noresume"])
        self.assertEqual(out["robot"]["ctl"], ["home"])
        tags = [c["tag"] for c in out["job"]["rooms"]]
        self.assertEqual(tags, ["done", "next"])
        # In a room: that room's number. Nothing done yet: room 1.
        conn.status = {"state": 10, "in_cleaning": 3, "map_status": 15}
        conn.job = {"segs": [16, 17, 18], "seen": [16], "started": time.time(), "now": 17}
        self.assertTrue(ui.build(conn, False)["robot"]["sub"].startswith("Room 2 of 3"))
        conn.job = {"segs": [16, 17], "seen": [], "started": time.time(), "now": None}
        self.assertTrue(ui.build(conn, False)["robot"]["sub"].startswith("Room 1 of 2"))


class NotReadyTests(fakes.Base, SimpleTestCase):
    databases = {"default"}
    lan = False

    def test_no_lan_grant(self):
        fakes.seed_account()
        conn = fakes.fake_connection()
        connection.set_manager(conn)
        self.assertEqual(ui.build(conn, True)["state"], "notready")
        self.assertEqual(json.loads(self.client.get(reverse("roborock_map")).content), {"off": "unavailable"})
        response = self.client.post(reverse("roborock_command"), json.dumps({"action": "pause", "gen": "g"}),
                                    content_type="application/json")
        self.assertEqual(json.loads(response.content), {"result": "not_sent", "reason": "notready"})
        self.assertEqual(conn.fake_channels, [], "never connected")
        self.assertIn("Not ready", homepage.status().text)

    def test_no_lan_grant_blocks_sign_in_without_calling_roborock(self):
        from bdh_roborock import signin

        with patch.object(signin, "send_code", side_effect=AssertionError("called")), \
                patch.object(signin, "verify", side_effect=AssertionError("called")):
            for name, body in (("signin_send", {"email": "a@example.invalid"}),
                               ("signin_verify", {"code": "123456"}), ("signin_choose", {"robot": 0})):
                request = RequestFactory().post("/", json.dumps(body), content_type="application/json")
                request.user = ADMIN
                request._dont_enforce_csrf_checks = True
                response = getattr(views, name)(request)
                self.assertEqual((response.status_code, json.loads(response.content)),
                                 (400, {"error": "notready"}), name)
        request = RequestFactory().get("/")
        request.user = ADMIN
        self.assertEqual(json.loads(views.settings_state(request).content)["step"], "notready")
