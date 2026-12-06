import json
from types import SimpleNamespace
from unittest.mock import patch

from bdh_sdk import ADMIN, GUEST
from bdh_sdk.testing import FakeBroker, assert_plugin_importable
from bdh_sdk.tools import ToolError
from django.test import Client, RequestFactory, SimpleTestCase
from django.urls import reverse

from bdh_roborock import assistant, homepage, service, views
from bdh_roborock.plugin import spec


class AppTests(SimpleTestCase):
    def setUp(self):
        self.broker = FakeBroker.for_plugin(spec, install=True).start()
        self.addCleanup(self.broker.stop)
        self.factory = RequestFactory()

    def test_plugin_import_and_tile_status(self):
        assert_plugin_importable("bdh_roborock.plugin")
        self.assertIn("off", homepage.status().text)

    def test_page_and_public_state_do_not_expose_secrets(self):
        self.broker.secrets[("roborock", "api_token")] = "never-serialize-this"
        response = self.client.get(reverse("roborock_state"))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["can_control"])
        self.assertNotIn("never-serialize-this", response.content.decode())
        self.assertEqual(self.client.get(reverse("roborock_index")).status_code, 200)

    def test_guest_cannot_bypass_hidden_control(self):
        response = self.client.post(reverse("roborock_control"),
                                    {"enabled": True}, content_type="application/json")
        self.assertEqual(response.status_code, 403)
        self.assertFalse(service.snapshot()["enabled"])
        with self.assertRaises(ToolError):
            assistant.run_tool("set_device", {"enabled": True}, mode=GUEST)

    def test_admin_http_and_voice_share_operation(self):
        request = self.factory.post("/", {"enabled": True}, content_type="application/json")
        request.user = SimpleNamespace(is_authenticated=True, is_active=True, is_staff=True)
        self.assertEqual(views.control(request).status_code, 200)
        self.assertTrue(service.snapshot()["enabled"])
        assistant.run_tool("set_device", {"enabled": False}, mode=ADMIN)
        self.assertFalse(service.snapshot()["enabled"])

    def test_guest_permission_applies_to_both_entry_points(self):
        self.broker.settings[("roborock", "guest_control")] = True
        response = self.client.post(reverse("roborock_control"),
                                    {"enabled": True}, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        assistant.run_tool("set_device", {"enabled": False}, mode=GUEST)
        self.assertFalse(service.snapshot()["enabled"])

    def test_mutation_requires_post_csrf_and_a_boolean(self):
        url = reverse("roborock_control")
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(Client(enforce_csrf_checks=True).post(
            url, {"enabled": True}, content_type="application/json").status_code, 403)
        self.broker.settings[("roborock", "guest_control")] = True
        for invalid in ([], {"enabled": "false"}, {"enabled": True, "extra": 1}):
            self.assertEqual(self.client.post(url, json.dumps(invalid),
                                             content_type="application/json").status_code, 400)
        self.assertFalse(service.snapshot()["enabled"])

    def test_voice_readonly_and_confirmation_contract(self):
        tools = {tool.id: tool for tool in assistant.tools()}
        self.assertTrue(tools["device_status"].readonly)
        self.assertTrue(tools["set_device"].confirm)
        self.assertNotIn(GUEST, tools["set_device"].modes)
        self.assertIn("off", assistant.run_tool("device_status", {}, mode=GUEST))

    def test_unavailable_state_is_reported_as_an_error(self):
        with patch.object(service, "snapshot", side_effect=service.AppError("Device offline.")):
            response = self.client.get(reverse("roborock_state"))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"error": "Device offline."})
