"""Every slice-1 screen in a real browser at the wall-screen and phone sizes.

The robot is a :class:`fakes.StaticConnection`: nothing connects, every state is
set directly. Each screen is checked for touch targets of at least 48 px and,
with ``RR_SHOTS=<dir>``, saved as ``<state>-<width>.png`` for the UX review.
"""

import contextlib
import os
import pathlib
import time

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import tag
from django.urls import reverse

from bdh_roborock import connection, store

from . import fakes

SHOTS = os.environ.get("RR_SHOTS")
SIZES = ((1920, 1080), (390, 844))
MAP_STATUS = (fakes.MAP_INDEX << 2) | 3

# Visible controls smaller than 48 px in either direction (the hub touch rule).
SMALL = r"""
const root = document.querySelector(arguments[0]);
const out = [];
for (const el of root.querySelectorAll('button, a[href], input, select, [role=button], [data-act], .rr-room')) {
  const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
  if (!r.width || !r.height || cs.visibility === 'hidden' || cs.display === 'none') continue;
  if (el.closest('[hidden]')) continue;
  // Inline links get their 48 px target from an invisible ::after box.
  const after = getComputedStyle(el, '::after');
  const aw = parseFloat(after.width) || 0, ah = parseFloat(after.height) || 0;
  if (Math.max(r.width, aw) < 47.5 || Math.max(r.height, ah) < 47.5)
    out.push((el.textContent.trim() || el.getAttribute('aria-label') || el.outerHTML.slice(0, 60))
             + ' ' + Math.round(r.width) + 'x' + Math.round(r.height));
  // ...and none may stick out of its card (cards clip, so the page itself wouldn't scroll).
  // (The phone action bar is pinned to the viewport on purpose, so it's exempt.)
  const card = el.closest('.hst-card, .rr-card');
  let pinned = false;
  for (let p = el; p && p !== card; p = p.parentElement)
    if (getComputedStyle(p).position === 'fixed') { pinned = true; break; }
  if (card && !pinned) {
    const c = card.getBoundingClientRect();
    if (r.right > c.right + 1 || r.left < c.left - 1)
      out.push((el.textContent.trim() || el.outerHTML.slice(0, 60)) + ' sticks out of its card');
  }
}
return out;
"""

# Anything wider than the viewport (sideways scrolling on a phone).
OVERFLOW = "return document.documentElement.scrollWidth - window.innerWidth;"


def status(state=8, battery=100, **extra):
    return dict({"state": state, "battery": battery, "error_code": 0, "in_cleaning": 0,
                 "map_status": MAP_STATUS, "clean_time": 0, "clean_area": 0}, **extra)


def scene(**fields):
    now = time.time()
    base = {"status": status(), "status_at": now - 2, "status_via": "local",
            "mapping": {seg: iot for seg, iot, _ in fakes.MAPPING}, "mapping_at": now - 5,
            "room_names": dict(fakes.ROOM_NAMES), "map_raw": fakes.ten_r_like(),
            "map_index": fakes.MAP_INDEX, "map_at": now - 30}
    base.update(fields)
    return fakes.StaticConnection(**base)


def job(segs, seen=(), now=None, minutes=12):
    return {"segs": list(segs) if segs is not None else None, "seen": list(seen), "now": now,
            "started": time.time() - minutes * 60}


@tag("selenium")
class ScreenTests(StaticLiveServerTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from selenium import webdriver

        options = webdriver.ChromeOptions()
        for arg in ("--headless=new", "--no-sandbox", "--disable-dev-shm-usage", "--hide-scrollbars",
                    "--force-device-scale-factor=1", "--window-size=1920,1080"):
            options.add_argument(arg)
        options.set_capability("goog:loggingPrefs", {"browser": "ALL"})
        cls.driver = webdriver.Chrome(options=options)

    @classmethod
    def tearDownClass(cls):
        cls.driver.quit()
        super().tearDownClass()

    lan = True
    passes = False

    def setUp(self):
        from bdh_sdk.testing import FakeBroker
        from selenium.webdriver.support.ui import WebDriverWait

        from bdh_roborock.plugin import spec

        self.broker = FakeBroker.for_plugin(spec, install=True).start()
        self.addCleanup(self.broker.stop)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(fakes.environment(lan=self.lan, passes=self.passes))
        self.wait = WebDriverWait(self.driver, 10)
        if self.driver.current_url.startswith("http"):
            self.driver.delete_all_cookies()
        self.problems = []

    # ---- helpers -------------------------------------------------------------

    def login_admin(self):
        from django.contrib.auth import get_user_model
        from django.test import Client

        user = get_user_model().objects.create_user("rr-admin", password="x", is_staff=True)
        client = Client()
        client.force_login(user)
        cookie = client.cookies["sessionid"]
        self.driver.get(self.live_server_url + "/favicon.ico")
        self.driver.add_cookie({"name": "sessionid", "value": cookie.value, "path": "/"})

    def css(self, selector):
        from selenium.webdriver.common.by import By

        return self.driver.find_element(By.CSS_SELECTOR, selector)

    def size(self, width, height):
        """Exactly this CSS viewport (a headless window's size includes its frame)."""
        self.driver.set_window_size(width, height + 200)
        self.driver.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 1, "mobile": width < 600})

    def tap(self, selector):
        """Click, tolerating a poll re-render between finding and clicking."""
        from selenium.common.exceptions import StaleElementReferenceException

        for _ in range(5):
            try:
                self.css(selector).click()
                return
            except StaleElementReferenceException:
                time.sleep(0.2)
        raise AssertionError(f"{selector} kept going stale")

    def until(self, cond, what):
        from selenium.common.exceptions import TimeoutException

        try:
            return self.wait.until(cond)
        except TimeoutException:
            d = self.driver
            logs = [e["message"] for e in d.get_log("browser")]
            raise AssertionError(f"timed out waiting for {what}; page says:\n"
                                 f"{d.find_element('tag name', 'body').text[:2000]}\nconsole: {logs}") from None

    def screens(self, name, url, root, expect, ready=None):
        """Load ``url`` at both sizes, wait for ``expect`` text, check and keep a shot."""
        for width, height in SIZES:
            self.size(width, height)
            self.driver.get(self.live_server_url + url)
            self.until(lambda d: expect.lower() in self.css(root).text.lower(), f"{expect!r} on {name}")
            if ready:
                self.until(lambda d: d.execute_script(ready), f"{ready} on {name}")
            time.sleep(0.4)  # let transitions settle before measuring and shooting
            self.assertEqual(self.driver.execute_script("return [innerWidth, innerHeight]"), [width, height])
            small = self.driver.execute_script(SMALL, root)
            if small:
                self.problems.append(f"{name} @{width}: controls under 48 px: {small}")
            spill = self.driver.execute_script(OVERFLOW)
            if spill > 1:
                self.problems.append(f"{name} @{width}: {spill}px wider than the screen")
            # The bare test hub has no alerts websocket or favicon; only this app's errors count.
            errors = [e["message"] for e in self.driver.get_log("browser") if e["level"] == "SEVERE"
                      and "/ws/hub/alerts/" not in e["message"] and "favicon.ico" not in e["message"]]
            if errors:
                self.problems.append(f"{name} @{width}: console errors {errors}")
            if SHOTS:
                pathlib.Path(SHOTS).mkdir(parents=True, exist_ok=True)
                self.driver.save_screenshot(str(pathlib.Path(SHOTS) / f"{name}-{width}.png"))

    def app(self, name, conn, expect, ready=None):
        if conn is not None:
            connection.set_manager(conn)
        self.screens(name, reverse("roborock_index"), "#rr", expect, ready)

    def settings(self, name, expect):
        self.screens(name, reverse("roborock_settings"), "#rrs", expect)

    def assertNoProblems(self):
        self.assertEqual(self.problems, [], "\n".join(self.problems))

    # ---- the app page ----------------------------------------------------------

    def test_guest_screens(self):
        self.app("signedout", None, "isn't connected")
        fakes.seed_account()
        self.app("connecting", scene(status=None, status_at=None, started=time.time()), "connecting")
        self.app("docked", scene(), "docked", ready="return !!document.querySelector('svg.rr-map')")
        self.app("charging", scene(status=status(battery=64)), "charging")
        self.app("cleaning", scene(status=status(5, 81, in_cleaning=2, clean_time=780, clean_area=21_400_000),
                                   job=job([16, 18, 19], seen=[16], now=18)), "cleaning")
        self.app("cleaning-whole", scene(status=status(5, 70, in_cleaning=1, clean_time=1500),
                                         job=job(None)), "whole home")
        self.app("cleaning-outside", scene(status=status(5, 70, in_cleaning=1), job=None), "outside the hub")
        self.app("paused", scene(status=status(10, 77, in_cleaning=2), job=job([16, 17], now=16)), "paused")
        self.app("returning", scene(status=status(6, 60, in_cleaning=2), job=job([16, 17], seen=[16], now=17)),
                 "going back")
        self.app("dockbusy", scene(status=status(22, 90)), "emptying")
        self.app("error", scene(status=status(12, 55, error_code=8, in_cleaning=2), job=job([19], now=19)),
                 "needs help")
        now = time.time()
        self.app("stale", scene(status_at=now - 40, map_at=now - 60), "checking")
        self.app("offline", scene(status_at=now - 600, map_at=now - 900), "reach")
        self.app("map-unavailable", scene(map_raw=None, map_index=None, map_at=None), "map unavailable")
        self.app("map-old", scene(map_at=now - connection.MAP_FRESH - 60), "docked")
        self.app("map-unsupported", scene(map_raw=b"not a map"), "map unavailable")
        self.assertNoProblems()

    def test_choosing_rooms(self):
        from selenium.webdriver.common.by import By

        fakes.seed_account()
        conn = scene()
        self.app("docked-select", conn, "docked", ready="return !!document.querySelector('svg.rr-map')")
        for width, height in SIZES:
            self.size(width, height)
            self.driver.get(self.live_server_url + reverse("roborock_index"))
            self.until(lambda d: d.find_elements(By.CSS_SELECTOR, ".rr-room[data-seg]"), "room chips")
            for seg in ("16", "18"):
                self.driver.execute_script("document.querySelector(arguments[0]).scrollIntoView({block:'center'})", f'.rr-room[data-seg="{seg}"]')
                self.tap(f'.rr-room[data-seg="{seg}"]')
            self.until(lambda d: "gallery + studio" in self.css("#clean-hold").text.lower(), "2 rooms selected")
            looks = self.driver.execute_script("""
                const bg = s => getComputedStyle(document.querySelector(s)).backgroundColor;
                const img = s => getComputedStyle(document.querySelector(s)).backgroundImage;
                return {card: bg('.rr-card'), chip: bg('.rr-room[data-seg="17"]'),
                        hold: bg('#clean-hold'), holdImg: img('#clean-hold'),
                        holdVar: getComputedStyle(document.querySelector('#clean-hold')).getPropertyValue('--bdh-hold-i-bg')};
            """)
            self.assertNotIn(looks["chip"], ("rgba(0, 0, 0, 0)", looks["card"]), f"room chips must stand out: {looks}")
            self.assertNotIn(looks["hold"], ("rgba(0, 0, 0, 0)", looks["card"]), f"the hold bar must be filled: {looks}")
            self.driver.execute_script("window.scrollTo(0, 0)")
            time.sleep(0.3)
            small = self.driver.execute_script(SMALL, "#rr")
            if small:
                self.problems.append(f"selected @{width}: controls under 48 px: {small}")
            if SHOTS:
                self.driver.save_screenshot(str(pathlib.Path(SHOTS) / f"rooms-selected-{width}.png"))
                hold = self.css("#clean-hold")
                self.driver.execute_script("arguments[0].scrollIntoView({block:'center'})", hold)
                self.driver.save_screenshot(str(pathlib.Path(SHOTS) / f"rooms-selected-hold-{width}.png"))
        self.assertNoProblems()

    def test_hold_sends_the_chosen_rooms(self):
        from selenium.webdriver.common.action_chains import ActionChains

        fakes.seed_account()
        conn = scene()
        connection.set_manager(conn)
        self.size(1920, 1080)
        self.driver.get(self.live_server_url + reverse("roborock_index"))
        self.until(lambda d: self.css('.rr-room[data-seg="17"]'), "room chips")
        self.until(lambda d: d.execute_script("return !!document.querySelector('svg.rr-map')"), "the map")
        self.tap('.rr-room[data-seg="17"]')
        hold = self.css("#clean-hold")
        # A short press sends nothing.
        ActionChains(self.driver).click_and_hold(hold).pause(0.8).release().perform()
        time.sleep(0.5)
        self.assertEqual(conn.commands, [])
        ActionChains(self.driver).click_and_hold(hold).pause(3.6).release().perform()
        self.until(lambda d: conn.commands, "a command")
        action, segments, rev, passes = conn.commands[0]
        self.assertEqual((action, segments, passes), ("rooms", [17], 1))
        self.assertEqual(rev, connection.topology(fakes.MAP_INDEX, conn.mapping))
        self.assertEqual(len(conn.commands), 1)

    def test_unconfirmed_write_says_check_the_robot(self):
        fakes.seed_account()
        conn = scene(status=status(5, 81, in_cleaning=2), job=job([16], now=16))
        conn.reply = {"result": "maybe", "reason": "no_reply"}
        connection.set_manager(conn)
        self.size(390, 844)
        self.driver.get(self.live_server_url + reverse("roborock_index"))
        self.until(lambda d: d.execute_script("return !!document.querySelector('svg.rr-map')"), "the map")
        self.tap('[data-act="pause"]')
        self.until(lambda d: "check the robot" in self.css("#rr-toast").text.lower(), "not-confirmed toast")
        if SHOTS:
            self.driver.save_screenshot(str(pathlib.Path(SHOTS) / "not-confirmed-390.png"))
        self.assertEqual([c[0] for c in conn.commands], ["pause"])

    def test_admin_screens(self):
        self.login_admin()
        self.app("admin-signedout", None, "sign in")
        fakes.seed_account(revoked=int(time.time()))
        self.app("reauth", scene(), "sign in again")
        self.assertNoProblems()


@tag("selenium")
class PassesScreenTests(ScreenTests):
    """The Passes control, only shown when the flag is on."""

    passes = True

    def test_guest_screens(self):
        fakes.seed_account()
        self.app("docked-passes", scene(), "passes")
        self.assertNoProblems()

    test_choosing_rooms = test_hold_sends_the_chosen_rooms = None
    test_unconfirmed_write_says_check_the_robot = test_admin_screens = None


@tag("selenium")
class NotReadyScreenTests(ScreenTests):
    lan = False

    def test_guest_screens(self):
        fakes.seed_account()
        self.app("notready", None, "isn't ready")
        self.assertNoProblems()

    def test_admin_screens(self):
        self.login_admin()
        self.app("admin-notready", None, "local network access")
        self.settings("settings-notready", "local network")
        self.assertNoProblems()

    test_choosing_rooms = test_hold_sends_the_chosen_rooms = None
    test_unconfirmed_write_says_check_the_robot = None


@tag("selenium")
class SettingsScreenTests(ScreenTests):
    def test_admin_screens(self):
        self.login_admin()
        self.settings("settings-signedout", "email")
        now = time.time()
        store.save_challenge({"email": fakes.CANARY["email"], "sent": now, "expires": now + 600,
                              "client_id": "synthetic-client"})
        self.settings("settings-code", "code")
        store.save_challenge({"email": fakes.CANARY["email"], "sent": now - 900, "expires": now - 300,
                              "client_id": "synthetic-client"})
        self.settings("settings-expired", "expired")
        store.clear_challenge()
        store.save_user_data(fakes.user_data())
        store.save_account({"email": fakes.CANARY["email"], "base_url": "https://api.invalid", "since": now})
        other = fakes.robot_record()
        other["device"] = dict(other["device"], duid="duid-synthetic-2", name="Upstairs robot")
        store.save_pending_robots([fakes.robot_record(), other])
        self.settings("settings-choose", "upstairs robot")
        store.clear_pending_robots()
        fakes.seed_account()
        connection.set_manager(scene())
        self.settings("settings-signedin", "sign out")
        fakes.seed_account(revoked=int(now))
        self.settings("settings-reauth", "sign in again")
        self.assertNoProblems()

    test_guest_screens = test_choosing_rooms = test_hold_sends_the_chosen_rooms = None
    test_unconfirmed_write_says_check_the_robot = None
