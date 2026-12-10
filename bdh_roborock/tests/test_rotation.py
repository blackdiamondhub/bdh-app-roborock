"""The map's rotation is saved on the hub, not per browser (#27)."""

import importlib
import json

from django.test import Client, RequestFactory, SimpleTestCase
from django.urls import reverse

from bdh_roborock import connection, rotation, store, ui, views

from . import fakes
from .test_selenium import scene   # a linked robot with a drawn map (no browser needed)
from .test_views import ADMIN, GUEST

A = "0123456789abcdef"
B = "fedcba9876543210"


class StoreTests(fakes.Base, SimpleTestCase):
    def path(self):
        return store.data_dir() / rotation.FILE

    def test_nothing_saved_is_none(self):
        self.assertIsNone(rotation.get(A))
        self.assertFalse(self.path().exists(), "reading never creates the file")

    def test_saved_turn_survives_a_restart(self):
        self.assertEqual(rotation.save(A, 90), 90)
        # A new process: the module starts from nothing and reads the file again.
        importlib.reload(rotation)
        self.assertEqual(rotation.get(A), 90)
        on_disk = json.loads(self.path().read_text())
        self.assertEqual(on_disk["v"], 1)
        self.assertEqual(on_disk["maps"][A]["rot"], 90)

    def test_another_map_starts_upright(self):
        rotation.save(A, 270)
        self.assertIsNone(rotation.get(B))

    def test_last_write_wins(self):
        rotation.save(A, 90)
        rotation.save(A, 180)
        self.assertEqual(rotation.get(A), 180)
        rotation.save(A, 0)
        self.assertEqual(rotation.get(A), 0, "back upright is a saved value, not 'none'")

    def test_only_quarter_turns_and_real_map_ids(self):
        for bad in (45, 360, -90, "90", 90.0, True, None, [90]):
            with self.subTest(rot=bad), self.assertRaises(ValueError):
                rotation.save(A, bad)
        for bad in ("ABCDEF0123456789", "0123", A + "0", "../../etc/passwd", 12, None, ""):
            with self.subTest(map_id=bad), self.assertRaises(ValueError):
                rotation.save(bad, 90)
            self.assertIsNone(rotation.get(bad))
        self.assertFalse(self.path().exists(), "nothing invalid was written")

    def test_migration_never_overwrites_the_hub(self):
        self.assertEqual(rotation.save(A, 270, only_if_unset=True), 270, "the hub had none: taken")
        self.assertEqual(rotation.save(A, 90, only_if_unset=True), 270, "the hub's value stays")
        self.assertEqual(rotation.get(A), 270)

    def test_keeps_at_most_eight_maps_dropping_the_oldest(self):
        ids = [f"{i:016x}" for i in range(rotation.MAX_MAPS + 2)]
        for n, map_id in enumerate(ids):
            rotation.save(map_id, 90, now=1_800_000_000 + n)
        self.assertIsNone(rotation.get(ids[0]))
        self.assertIsNone(rotation.get(ids[1]))
        for map_id in ids[2:]:
            self.assertEqual(rotation.get(map_id), 90)
        self.assertEqual(len(json.loads(self.path().read_text())["maps"]), rotation.MAX_MAPS)
        # Turning an old map again makes it the newest.
        rotation.save(ids[2], 180, now=1_800_000_100)
        rotation.save("aaaaaaaaaaaaaaaa", 90, now=1_800_000_101)
        self.assertEqual(rotation.get(ids[2]), 180)
        self.assertIsNone(rotation.get(ids[3]))

    def test_a_bad_file_means_nothing_saved_and_is_replaced(self):
        for text in ("{not json", "[]", '{"v": 2, "maps": {}}', '{"v": 1, "maps": []}', "x" * 5000):
            with self.subTest(text=text[:20]):
                self.path().parent.mkdir(parents=True, exist_ok=True)
                self.path().write_text(text)
                self.assertIsNone(rotation.get(A))
                rotation.save(A, 90)
                self.assertEqual(rotation.get(A), 90)
                self.path().unlink()

    def test_bad_entries_are_skipped(self):
        self.path().parent.mkdir(parents=True, exist_ok=True)
        self.path().write_text(json.dumps({"v": 1, "maps": {
            A: {"rot": 45, "at": 1}, B: {"rot": 90, "at": 1}, "nothex": {"rot": 90, "at": 1}}}))
        self.assertIsNone(rotation.get(A))
        self.assertEqual(rotation.get(B), 90)

    def test_writes_leave_no_temp_files(self):
        for turn in rotation.TURNS:
            rotation.save(A, turn)
        self.assertEqual(sorted(p.name for p in store.data_dir().iterdir()), [rotation.FILE])

    def test_a_sign_out_keeps_it(self):
        fakes.seed_account()
        rotation.save(A, 90)
        store.wipe_all()
        self.assertEqual(rotation.get(A), 90, "a hub preference, like the scheduled-cleans setting")


class EndpointTests(fakes.Base, SimpleTestCase):
    databases = {"default"}

    def setUp(self):
        super().setUp()
        fakes.seed_account()
        self.conn = scene()
        connection.set_manager(self.conn)

    def post(self, body, user=GUEST):
        request = RequestFactory().post("/", body if isinstance(body, str) else json.dumps(body),
                                        content_type="application/json")
        request.user, request.session = user, {}
        request._dont_enforce_csrf_checks = True
        response = views.save_rotation(request)
        return response.status_code, json.loads(response.content)

    def state(self, user=GUEST):
        request = RequestFactory().get("/")
        request.user, request.session = user, {}
        return json.loads(views.state(request).content)

    def test_guests_and_admins_turn_the_map_for_every_screen(self):
        map_id = self.conn.map_id
        self.assertRegex(map_id, r"^[0-9a-f]{16}$")
        self.assertIsNone(self.state()["map_rot"], "never turned on this hub")
        self.assertEqual(self.post({"map_id": map_id, "rot": 90}), (200, {"map_id": map_id, "rot": 90}))
        self.assertEqual(self.state()["map_rot"], 90)
        self.assertEqual(self.post({"map_id": map_id, "rot": 180}, user=ADMIN), (200, {"map_id": map_id, "rot": 180}))
        self.assertEqual(self.state(user=GUEST)["map_rot"], 180, "every screen gets it on its next poll")
        self.assertEqual(self.conn.commands, [], "nothing goes to the robot")

    def test_the_page_renders_turned_after_a_restart(self):
        rotation.save(self.conn.map_id, 270)
        importlib.reload(rotation)
        again = scene()
        self.assertEqual(again.map_id, self.conn.map_id)
        connection.set_manager(again)
        request = RequestFactory().get("/")
        request.user, request.session = GUEST, {}
        text = views.index(request).content.decode()
        start = text.index('id="rr-initial"')
        initial = json.loads(text[text.index(">", start) + 1:text.index("</script>", start)])
        self.assertEqual(initial["map_rot"], 270, "the first render is already turned")
        self.assertIn('data-rotation-url="', text)

    def test_another_map_is_not_turned(self):
        rotation.save(self.conn.map_id, 90)
        self.conn.map_id = B
        self.assertIsNone(self.state()["map_rot"])

    def test_bad_requests_are_refused(self):
        map_id = self.conn.map_id
        for body in ({"map_id": map_id, "rot": 45}, {"map_id": map_id, "rot": "90"}, {"map_id": map_id, "rot": True},
                     {"map_id": map_id}, {"rot": 90}, {"map_id": "ABCDEF0123456789", "rot": 90},
                     {"map_id": map_id, "rot": 90, "migrate": "yes"}, {"map_id": map_id, "rot": 90, "x": 1},
                     [map_id, 90], "not json"):
            with self.subTest(body=body):
                self.assertEqual(self.post(body), (400, {"error": "invalid"}))
        self.assertIsNone(rotation.get(map_id))

    def test_only_the_current_map(self):
        code, body = self.post({"map_id": B, "rot": 90})
        self.assertEqual((code, body), (409, {"error": "map_changed", "map_id": self.conn.map_id}))
        self.assertIsNone(rotation.get(B))
        self.conn.map_id = None
        self.assertEqual(self.post({"map_id": A, "rot": 90})[0], 409, "no map known yet")

    def test_migration_from_a_browser_only_fills_a_gap(self):
        map_id = self.conn.map_id
        self.assertEqual(self.post({"map_id": map_id, "rot": 270, "migrate": True}), (200, {"map_id": map_id, "rot": 270}))
        self.assertEqual(self.post({"map_id": map_id, "rot": 90, "migrate": True}), (200, {"map_id": map_id, "rot": 270}),
                         "a second screen's old value doesn't replace the hub's")
        self.assertEqual(self.post({"map_id": map_id, "rot": 90}), (200, {"map_id": map_id, "rot": 90}),
                         "a real turn does")

    def test_not_ready_without_the_lan_grant_or_a_robot(self):
        map_id = self.conn.map_id
        with self.settings(ROBOROCK_LAN=False):
            self.assertEqual(self.post({"map_id": map_id, "rot": 90}), (400, {"error": "notready"}))
        store.wipe_all()
        self.assertEqual(self.post({"map_id": map_id, "rot": 90}), (400, {"error": "notready"}))
        self.assertIsNone(rotation.get(map_id))

    def test_needs_csrf_and_post(self):
        csrf = Client(enforce_csrf_checks=True)
        body = json.dumps({"map_id": self.conn.map_id, "rot": 90})
        self.assertEqual(csrf.post(reverse("roborock_rotation"), body, content_type="application/json").status_code, 403)
        self.assertEqual(Client().get(reverse("roborock_rotation")).status_code, 405)
        self.assertIsNone(rotation.get(self.conn.map_id))

    def test_the_saved_map_at_startup_carries_the_turn(self):
        """Cold start (#19): the restored drawing is drawn turned before the robot answers."""
        fakes.save_a_map(age=60)
        conn = fakes.fake_connection()
        gate = fakes.gated(conn)
        self.addCleanup(conn.close)
        self.addCleanup(gate.set)
        connection.set_manager(conn)
        out = ui.build(conn, False)
        self.assertEqual(out["state"], "connecting")
        self.assertIsNone(out["map_rot"])
        rotation.save(conn.map_id, 90)
        self.assertEqual(ui.build(conn, False)["map_rot"], 90)
