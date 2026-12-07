"""Admin sign-in, the persistent throttle, the secret store, the cache and redaction."""

import json
import logging
import os
import subprocess
import sys
import threading
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from bdh_roborock import redact, signin, store, throttle

from . import fakes

NOW = 1_800_000_000.0


def home(devices, products=None):
    from roborock.data import RoborockCategory

    products = products or [SimpleNamespace(id="p1", name="Saros 10R", model="roborock.vacuum.test",
                                            category=RoborockCategory.VACUUM)]
    return SimpleNamespace(id=1234, products=products, devices=devices, received_devices=[],
                           rooms=[SimpleNamespace(id=9001, name="Studio")])


def device(duid, pv="1.0", product="p1", name="Robot"):
    return SimpleNamespace(duid=duid, name=name, local_key="lk-" + duid, product_id=product, pv=pv, fv="1")


class FakeApi:
    """Patches the four web API calls sign-in uses; records the client ids."""

    def __init__(self, test, home_data=None):
        self.ids = {"send": [], "verify": []}
        self.calls = {"send": 0, "verify": 0}
        self.home = home_data or home([device(fakes.CANARY["duid"])])
        self.send_error = None
        self.verify_error = None
        from roborock.web_api import IotLoginInfo, RoborockApiClient

        api = self

        async def request_code_v4(client):
            api.calls["send"] += 1
            api.ids["send"].append(client._device_identifier)
            if api.send_error:
                raise api.send_error

        async def get_iot(client):
            return client._iot_login_info or IotLoginInfo(base_url="https://euiot.invalid", country="X",
                                                           country_code="1")

        async def code_login_v4(client, code, country, country_code):
            api.calls["verify"] += 1
            api.ids["verify"].append((client._device_identifier, client._base_urls, country, country_code))
            if api.verify_error:
                raise api.verify_error
            return SimpleNamespace(as_dict=fakes.user_data)

        async def get_home(client, user_data):
            return api.home

        stack = ExitStack()
        for name, fn in (("request_code_v4", request_code_v4), ("_get_iot_login_info", get_iot),
                         ("code_login_v4", code_login_v4), ("get_home_data_v3", get_home)):
            stack.enter_context(patch.object(RoborockApiClient, name, fn))
        test.addCleanup(stack.close)


class SignInTests(fakes.Base, SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.api = FakeApi(self)

    def test_code_is_verified_with_the_client_id_that_requested_it(self):
        signin.send_code(fakes.CANARY["email"], now=NOW)
        challenge = json.loads(self.secrets()["signin_challenge"])
        self.assertNotIn("code", challenge)
        # A different worker/process: nothing in memory survives, only the secret store.
        out = signin.verify(fakes.CANARY["code"], now=NOW + 60)
        self.assertEqual(out["robot"]["name"], "Robot")
        (sent_id,), ((verify_id, base_urls, country, cc),) = self.api.ids["send"], self.api.ids["verify"]
        self.assertEqual(sent_id, verify_id)
        self.assertEqual(base_urls, ["https://euiot.invalid"])
        self.assertEqual((country, cc), ("X", "1"))
        s = self.secrets()
        self.assertNotIn("signin_challenge", s)
        self.assertIn("user_data", s)
        self.assertEqual(json.loads(s["home_data"])["device"]["duid"], fakes.CANARY["duid"])
        self.assertEqual(json.loads(s["account"])["email"], fakes.CANARY["email"])

    def test_cache_never_holds_credentials(self):
        signin.send_code(fakes.CANARY["email"], now=NOW)
        signin.verify(fakes.CANARY["code"], now=NOW + 1)
        text = (store.data_dir() / store.CACHE_FILE).read_text()
        for value in fakes.CANARY.values():
            self.assertNotIn(value, text)
        self.assertNotIn("lk-", text)

    def test_three_codes_an_hour_and_eight_a_day(self):
        t = NOW
        for _ in range(3):
            signin.send_code(fakes.CANARY["email"], now=t)
        with self.assertRaises(signin.SignInError) as err:
            signin.send_code(fakes.CANARY["email"], now=t + 10)
        self.assertEqual(err.exception.code, "wait")
        self.assertEqual(err.exception.retry_at, t + 3600)
        self.assertEqual(self.api.calls["send"], 3, "the refused request never went out")
        sent = 3
        t += 3601
        while sent < 8:
            for _ in range(min(3, 8 - sent)):
                signin.send_code(fakes.CANARY["email"], now=t)
                sent += 1
            t += 3601
        with self.assertRaises(signin.SignInError):
            signin.send_code(fakes.CANARY["email"], now=t)
        self.assertEqual(self.api.calls["send"], 8)
        with self.assertRaises(signin.SignInError):
            signin.send_code(fakes.CANARY["email"], now=NOW + 86000)
        signin.send_code(fakes.CANARY["email"], now=NOW + 86401)

    def test_a_failed_request_still_counts(self):
        from roborock.exceptions import RoborockException

        self.api.send_error = RoborockException("boom")
        for _ in range(3):
            with self.assertRaises(signin.SignInError) as err:
                signin.send_code(fakes.CANARY["email"], now=NOW)
            self.assertEqual(err.exception.code, "unreachable")
        with self.assertRaises(signin.SignInError) as err:
            signin.send_code(fakes.CANARY["email"], now=NOW)
        self.assertEqual(err.exception.code, "wait")
        self.assertEqual(self.api.calls["send"], 3)

    def test_roborock_too_frequent_blocks_for_an_hour(self):
        from roborock.exceptions import RoborockTooFrequentCodeRequests

        self.api.send_error = RoborockTooFrequentCodeRequests("slow down")
        with self.assertRaises(signin.SignInError):
            signin.send_code(fakes.CANARY["email"], now=NOW)
        self.api.send_error = None
        with self.assertRaises(signin.SignInError) as err:
            signin.send_code(fakes.CANARY["email"], now=NOW + 1800)
        self.assertEqual(err.exception.code, "wait")

    def test_five_verify_attempts_per_code(self):
        from roborock.exceptions import RoborockInvalidCode

        signin.send_code(fakes.CANARY["email"], now=NOW)
        self.api.verify_error = RoborockInvalidCode("no")
        for _ in range(5):
            with self.assertRaises(signin.SignInError) as err:
                signin.verify("111111", now=NOW + 5)
            self.assertEqual(err.exception.code, "wrong")
        with self.assertRaises(signin.SignInError) as err:
            signin.verify("111111", now=NOW + 5)
        self.assertEqual(err.exception.code, "attempts")
        self.assertEqual(self.api.calls["verify"], 5)
        self.assertIsNone(store.challenge(), "a used-up code is forgotten")

    def test_expired_code(self):
        signin.send_code(fakes.CANARY["email"], now=NOW)
        with self.assertRaises(signin.SignInError) as err:
            signin.verify(fakes.CANARY["code"], now=NOW + throttle.CODE_TTL + 1)
        self.assertEqual(err.exception.code, "expired")
        self.assertEqual(self.api.calls["verify"], 0)

    def test_bad_input_never_calls_roborock(self):
        for email in ("", "no-at", "@x", "a b@c.d", "x" * 251 + "@a.b"):
            with self.assertRaises(signin.SignInError):
                signin.send_code(email, now=NOW)
        for code in ("", "abc", "12", "1234567890", "12 34"):
            with self.assertRaises(signin.SignInError):
                signin.verify(code, now=NOW)
        self.assertEqual(self.api.calls, {"send": 0, "verify": 0})

    def test_several_robots_are_offered(self):
        self.api.home = home([device("duid-a", name="Upstairs"), device("duid-b", name="Downstairs")])
        signin.send_code(fakes.CANARY["email"], now=NOW)
        out = signin.verify(fakes.CANARY["code"], now=NOW + 1)
        self.assertEqual([r["name"] for r in out["robots"]], ["Upstairs", "Downstairs"])
        self.assertIsNone(store.home_data())
        picked = signin.choose(out["robots"][1]["id"])
        self.assertEqual(picked["name"], "Downstairs")
        self.assertEqual(store.home_data()["device"]["duid"], "duid-b")
        self.assertIsNone(store.pending_robots())
        for robot in out["robots"]:
            self.assertNotIn("duid", json.dumps(robot))

    def test_relink_to_another_account_never_keeps_the_old_robot(self):
        # The old robot (and its local key) must not survive next to the new account's tokens.
        for devices, expect in (([], None), ([device("duid-a"), device("duid-b")], None),
                                ([device("duid-c")], "duid-c")):
            with self.subTest(robots=len(devices)):
                fakes.seed_account()
                account = store.account()
                account["duid"] = "duid-old"
                store.save_account(account)
                self.api.home = home(devices)
                signin.send_code(fakes.CANARY["email"], now=NOW)
                try:
                    signin.verify(fakes.CANARY["code"], now=NOW + 1)
                except signin.SignInError:
                    pass
                stored = store.home_data()
                self.assertEqual(stored and stored["device"]["duid"], expect)
                self.assertNotIn(fakes.CANARY["local_key"], json.dumps(self.secrets()))
                signin.sign_out()
                throttle.reset()

    def test_unsupported_robots_say_so(self):
        from roborock.data import RoborockCategory

        products = [SimpleNamespace(id="p1", name="Q7", model="roborock.vacuum.b01", category=RoborockCategory.VACUUM),
                    SimpleNamespace(id="p2", name="Dyad", model="roborock.wetdryvac.a01",
                                    category=RoborockCategory.WET_DRY_VAC)]
        self.api.home = home([device("d1", pv="B01"), device("d2", pv="A01", product="p2")], products)
        robots, unsupported = signin.candidates(self.api.home)
        self.assertEqual(robots, [])
        self.assertTrue(unsupported)
        signin.send_code(fakes.CANARY["email"], now=NOW)
        with self.assertRaises(signin.SignInError) as err:
            signin.verify(fakes.CANARY["code"], now=NOW + 1)
        self.assertEqual(err.exception.code, "unsupported")
        self.assertIsNone(store.home_data())

    def test_sign_out_wipes_everything(self):
        signin.send_code(fakes.CANARY["email"], now=NOW)
        signin.verify(fakes.CANARY["code"], now=NOW + 1)
        store.update_cache(store.duid_hash(fakes.CANARY["duid"]), rooms={"9001": "Studio"}, ip="192.0.2.5")
        signin.sign_out()
        self.assertEqual(self.secrets(), {})
        self.assertFalse((store.data_dir() / store.CACHE_FILE).exists())
        self.assertEqual(store.read_cache(), {})

    def test_revoked_sign_in_keeps_local_credentials(self):
        fakes.seed_account()
        signin.mark_checking(now=NOW)
        self.assertTrue(store.account()["checking"])
        signin.mark_revoked(now=NOW)
        account = store.account()
        self.assertTrue(account["revoked"])
        self.assertIsNotNone(store.user_data())
        self.assertEqual(store.home_data()["device"]["local_key"], fakes.CANARY["local_key"])
        signin.mark_ok()
        self.assertIsNone(store.account()["revoked"])


class ThrottleTests(fakes.Base, SimpleTestCase):
    def test_parallel_threads_get_exactly_three(self):
        ok, refused = [], []
        barrier = threading.Barrier(12)

        def go():
            barrier.wait()
            try:
                throttle.reserve_send(NOW)
                ok.append(1)
            except throttle.Throttled:
                refused.append(1)

        threads = [threading.Thread(target=go) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((len(ok), len(refused)), (3, 9))

    def test_separate_processes_share_the_allowance(self):
        script = (
            "import sys, django\n"
            "from django.conf import settings\n"
            "settings.configure(ROBOROCK_DATA_DIR=sys.argv[1])\n"
            "django.setup()\n"
            "from bdh_roborock import throttle\n"
            "n = 0\n"
            "for _ in range(3):\n"
            "    try:\n"
            "        throttle.reserve_send(float(sys.argv[2])); n += 1\n"
            "    except throttle.Throttled:\n"
            "        pass\n"
            "print(n)\n"
        )
        procs = [subprocess.Popen([sys.executable, "-c", script, self.data, str(NOW)], stdout=subprocess.PIPE,
                                  env=dict(os.environ, DJANGO_SETTINGS_MODULE=""), text=True) for _ in range(3)]
        counts = [int(p.communicate(timeout=60)[0].strip()) for p in procs]
        self.assertEqual(sum(counts), 3, counts)
        with self.assertRaises(throttle.Throttled):
            throttle.reserve_send(NOW)

    def test_corrupt_state_blocks_for_an_hour(self):
        (store.data_dir()).mkdir(parents=True, exist_ok=True)
        (store.data_dir() / throttle.FILE).write_text("{not json")
        with self.assertRaises(throttle.Throttled) as err:
            throttle.reserve_send(NOW)
        self.assertGreater(err.exception.retry_at, NOW)

    def test_state_survives_a_restart(self):
        for _ in range(3):
            throttle.reserve_send(NOW)
        # Nothing is kept in memory between calls: a new process reads the same file.
        state = json.loads((store.data_dir() / throttle.FILE).read_text())
        self.assertEqual(len(state["sends"]), 3)
        with self.assertRaises(throttle.Throttled):
            throttle.reserve_send(NOW + 60)


class CacheTests(fakes.Base, SimpleTestCase):
    robot = store.duid_hash("duid-x")

    def path(self):
        return store.data_dir() / store.CACHE_FILE

    def test_cold(self):
        self.assertEqual(store.read_cache(self.robot), {})

    def test_warm(self):
        store.update_cache(self.robot, ip="192.0.2.9", rooms={"1": "Studio"})
        got = store.read_cache(self.robot)
        self.assertEqual((got["ip"], got["rooms"]), ("192.0.2.9", {"1": "Studio"}))
        self.assertEqual(store.read_cache(store.duid_hash("other")), {}, "another robot's cache is ignored")
        self.assertEqual([p.name for p in store.data_dir().iterdir() if p.name.startswith(".rr-cache-")], [])

    def test_corrupt_versions_and_shapes_are_discarded(self):
        store.data_dir().mkdir(parents=True, exist_ok=True)
        bad = [b"\x80\x04pickle", b"{not json", b"[]", json.dumps({"v": 999, "robot": self.robot}).encode(),
               json.dumps({"v": 1, "robot": self.robot, "token": "x"}).encode(),
               json.dumps({"v": 1, "robot": self.robot, "rooms": {"1": 2}}).encode(),
               json.dumps({"v": 1, "robot": self.robot, "proto": 1}).encode(),
               json.dumps({"v": 1, "robot": self.robot, "proto": "x" * 9}).encode(),
               json.dumps({"v": 1, "robot": self.robot, "map_id": "../../etc/passwd"}).encode(),
               json.dumps({"v": 1, "robot": self.robot, "map_id": "ABCDEF0123456789"}).encode(),
               json.dumps({"v": 1, "robot": self.robot, "map_id": 12}).encode(),
               b"{" + b" " * (store.MAX_CACHE_BYTES + 1) + b"}"]
        for raw in bad:
            self.path().write_bytes(raw)
            self.assertEqual(store.read_cache(self.robot), {}, raw[:30])
            self.assertFalse(self.path().exists(), raw[:30])
        store.update_cache(self.robot, ip="192.0.2.1")
        self.assertEqual(store.read_cache(self.robot)["ip"], "192.0.2.1")

    def test_write_never_keeps_unknown_keys(self):
        store.write_cache({"robot": self.robot, "token": "secret", "local_key": "k"})
        text = self.path().read_text()
        self.assertNotIn("secret", text)
        self.assertNotIn("local_key", text)


class RedactionTests(fakes.Base, SimpleTestCase):
    def setUp(self):
        super().setUp()
        redact.install()
        self.stream = __import__("io").StringIO()
        self.handler = logging.StreamHandler(self.stream)
        self.handler.setFormatter(logging.Formatter("%(name)s %(message)s"))
        root = logging.getLogger()
        root.addHandler(self.handler)
        self.addCleanup(root.removeHandler, self.handler)
        redact.install()  # attaches the filter to the new root handler too

    def assert_clean(self):
        text = self.stream.getvalue()
        self.assertTrue(text, "something was logged")
        for name, value in fakes.CANARY.items():
            self.assertNotIn(value, text, name)
        return text

    def test_factory_is_installed_by_app_ready(self):
        self.assertTrue(getattr(logging.getLogRecordFactory(), "bdh_roborock", False))

    def test_remembered_values_and_shapes_are_masked(self):
        fakes.seed_account()
        store.user_data(), store.home_data(), store.account()
        log = logging.getLogger("roborock.web_api.auth")
        log.warning("Request code failed for %s with %s", fakes.CANARY["email"],
                    {"token": fakes.CANARY["token"], "rriot": {"h": fakes.CANARY["h"], "k": fakes.CANARY["k"]}})
        log.warning("login %s code %s duid %s key %s", fakes.CANARY["rruid"], fakes.CANARY["code"],
                    fakes.CANARY["duid"], fakes.CANARY["local_key"])
        logging.getLogger("bdh_roborock.x").warning("u=%s s=%s", fakes.CANARY["u"], fakes.CANARY["s"])
        self.assertIn(redact.MASK, self.assert_clean())

    def test_unregistered_email_and_code_shapes(self):
        redact.forget_all()
        logging.getLogger("roborock").warning("sent code: 731946 to canary.owner@example.invalid")
        self.assert_clean()

    def test_tracebacks_are_scrubbed(self):
        redact.remember(fakes.CANARY["token"])
        try:
            raise RuntimeError("auth failed with " + fakes.CANARY["token"])
        except RuntimeError:
            logging.getLogger("roborock.mqtt").exception("MQTT error")
        text = self.assert_clean()
        self.assertIn("RuntimeError", text)

    def test_sign_in_failure_logs_nothing_secret(self):
        api = FakeApi(self)
        api.send_error = ValueError("weird reply for " + fakes.CANARY["email"])
        with self.assertRaises(signin.SignInError):
            signin.send_code(fakes.CANARY["email"], now=NOW)
        self.assert_clean()
