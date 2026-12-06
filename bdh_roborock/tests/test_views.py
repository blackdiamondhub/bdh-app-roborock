"""Plugin, tile, pages and endpoints: who may do what, and nothing secret leaves."""

import json
import time
from types import SimpleNamespace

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
        self.assertFalse(getattr(spec, "tools", None))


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
        self.assertEqual(state["rev"], connection.topology(3, conn.mapping))
        names = [r["name"] for r in state["rooms"]]
        self.assertEqual(names, ["Atrium", "Gallery", "Pantry", "Studio", "Unnamed room 1"])
        mp = json.loads(self.get("map_data").content)
        self.assertEqual({r["seg"] for r in mp["rooms"]}, {16, 17, 18, 19, 20})
        self.assertTrue(all(r["tap"] for r in mp["rooms"]))
        page = self.get("index").content.decode()
        for text in (json.dumps(state), json.dumps(mp), page, homepage.status().text):
            no_secrets(self, text)
        self.assertNotIn("192.0.2", json.dumps(state))

    def test_unverified_map_disables_rooms_but_not_whole_home(self):
        fakes.seed_account()
        conn = fakes.fake_connection()
        connection.set_manager(conn)
        fakes.ready(conn)
        conn.map_at = time.time() - connection.MAP_FRESH - 1
        state = ui.build(conn, False)
        self.assertFalse(state["rooms_ok"])
        self.assertIsNone(state["rev"])
        self.assertEqual(conn.command("whole")["result"], "ok")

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
        self.assertEqual(conn.command("pause")["result"], "ok")

    def test_command_validation(self):
        fakes.seed_account()
        conn = fakes.StaticConnection()
        connection.set_manager(conn)
        for body in ({}, {"action": "app_start"}, {"action": "rooms", "passes": "2"},
                     {"action": "rooms", "passes": True}, {"action": "rooms", "rev": 5}):
            response = self.post("command", body, user=GUEST)
            self.assertEqual(response.status_code, 400, body)
        self.assertEqual(conn.commands, [])
        response = self.post("command", {"action": "rooms", "segments": [16], "rev": "abc"}, user=GUEST)
        self.assertEqual(json.loads(response.content)["result"], "ok")
        self.assertEqual(conn.commands, [("rooms", [16], "abc", 1)])


class NotReadyTests(fakes.Base, SimpleTestCase):
    databases = {"default"}
    lan = False

    def test_no_lan_grant(self):
        fakes.seed_account()
        conn = fakes.fake_connection()
        connection.set_manager(conn)
        self.assertEqual(ui.build(conn, True)["state"], "notready")
        self.assertEqual(json.loads(self.client.get(reverse("roborock_map")).content), {"off": "unavailable"})
        response = self.client.post(reverse("roborock_command"), json.dumps({"action": "pause"}),
                                    content_type="application/json")
        self.assertEqual(json.loads(response.content), {"result": "not_sent", "reason": "notready"})
        self.assertEqual(conn.fake_channels, [], "never connected")
        self.assertIn("Not ready", homepage.status().text)
