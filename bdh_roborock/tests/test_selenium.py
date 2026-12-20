"""Every slice-1 screen in a real browser at the wall-screen and phone sizes.

The robot is a :class:`fakes.StaticConnection`: nothing connects, every state is
set directly. Each screen is checked for touch targets of at least 48 px and,
with ``RR_SHOTS=<dir>``, saved as ``<state>-<width>.png`` for the UX review.
"""

import contextlib
import dataclasses
import os
import pathlib
import time
from unittest.mock import patch

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import tag
from django.urls import reverse

from bdh_roborock import connection, store, ui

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

    def setUp(self):
        from bdh_sdk.testing import FakeBroker
        from selenium.webdriver.support.ui import WebDriverWait

        from bdh_roborock.plugin import spec

        self.broker = FakeBroker.for_plugin(spec, install=True).start()
        self.addCleanup(self.broker.stop)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(fakes.environment(lan=self.lan))
        from selenium.common.exceptions import StaleElementReferenceException

        # The page re-renders on each poll, so an element found in a
        # condition can go stale before it is read; retry instead.
        self.wait = WebDriverWait(self.driver, 10, ignored_exceptions=(StaleElementReferenceException,))
        if self.driver.current_url.startswith("http"):
            self.driver.delete_all_cookies()
            # No test inherits another's browser storage (an old turn there moves to the hub, #27).
            self.driver.execute_script("try { localStorage.clear(); } catch (e) {}")
        self.problems = []
        self.clock(12)  # day theme unless a test says otherwise; the builder's own clock varies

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

    def screens(self, name, url, root, expect, ready=None, scroll=None, sizes=SIZES, after=None):
        """Load ``url`` at each size, wait for ``expect`` text, check and keep a shot.

        ``scroll``: a selector to bring into view before the phone-size shot.
        """
        for width, height in sizes:
            self.size(width, height)
            if "#" in url:
                self.driver.get("about:blank")   # the same URL with a hash would only scroll, not load
            self.driver.get(self.live_server_url + url)
            self.until(lambda d: expect.lower() in self.css(root).text.lower(), f"{expect!r} on {name}")
            if ready:
                self.until(lambda d: d.execute_script(ready), f"{ready} on {name}")
            if after:
                after(width)
            if scroll and width < 600:
                self.driver.execute_script("document.querySelector(arguments[0]).scrollIntoView({block:'start'})", scroll)
            time.sleep(0.4)  # let transitions settle before measuring and shooting
            if self.driver.execute_script("return !!window.bdhRoborock || !!document.getElementById('rr')"):
                night = self.driver.execute_script("return document.body.classList.contains('theme-night')")
                self.assertEqual(night, name.startswith("night-"), f"{name}: wrong theme (night={night})")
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

    def app(self, name, conn, expect, ready=None, scroll=None, sizes=SIZES):
        if conn is not None:
            connection.set_manager(conn)
        self.screens(name, reverse("roborock_index"), "#rr", expect, ready, scroll, sizes)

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
        self.app("error", scene(status=status(12, 55, error_code=5, in_cleaning=2), job=job([19], now=19)),
                 "needs help")
        now = time.time()
        self.app("stale", scene(status_at=now - 40, map_at=now - 60), "checking")
        self.app("offline", scene(status_at=now - 600, map_at=now - 900), "reach")
        self.app("map-unavailable", scene(map_raw=None, map_index=None, map_at=None), "map unavailable")
        self.app("map-old", scene(map_at=now - connection.MAP_FRESH - 60), "docked",
                 ready="return !!document.querySelector('svg.rr-map')", scroll=".rr-mapcard")
        self.app("map-unsupported", scene(map_raw=b"not a map"), "can't be drawn here", scroll=".rr-mapcard")
        self.app("stopped-midclean", scene(status=status(3, 60, in_cleaning=3), job=job([16, 17], seen=[16])),
                 "can't be resumed from the hub")
        text = self.css("#rr").text.lower()
        self.assertIn("room 2 of 2", text, "one room done: the counter names the next one")
        self.assertNotIn("room 1 of 2", text)
        self.app("charging-midclean", scene(status=status(8, 40, in_cleaning=3), job=job([16, 17], seen=[16])),
                 "carries on by itself once charged")
        self.app("rooms-off-floors", scene(binding=None, binding_error="floors"), "more than one saved floor")
        self.app("rooms-off-unverified", scene(binding=None, binding_error="unverified"), "rooms unavailable")
        fakes.seed_account(revoked=int(now))
        self.app("reauth-guest", scene(), "an admin needs to sign in")
        self.assertNotIn("sign in again", self.css("#rr").text.lower(), "guests get no sign-in link")
        self.assertNoProblems()

    def test_a_cold_start_shows_the_saved_map_at_once(self):
        """#19: an app that has just started draws the last saved map, marked with its age,
        while the robot hasn't answered yet; nothing on it can be tapped."""
        fakes.seed_account()
        fakes.save_a_map(age=connection.MAP_FRESH + 3600)
        conn = fakes.fake_connection()
        gate = fakes.gated(conn)
        self.addCleanup(conn.close)
        self.addCleanup(gate.set)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(connection, "CONNECT_GRACE", 600))
        self.app("connecting-saved-map", conn, "connecting",
                 ready="return !!document.querySelector('svg.rr-map')", scroll=".rr-mapcard")
        text = self.css("#rr").text
        self.assertIn("Map from", text)
        self.assertEqual(conn.status, None, "the robot never answered: the drawing is the saved one")
        self.assertEqual(sum(c.mqtt.count("get_map_v1") for c in conn.fake_channels), 0)
        self.assertFalse(self.driver.execute_script("return window.bdhRoborock.tapOK()"),
                         "a saved drawing is not proven against the robot, so it can't be tapped")
        # Where the robot stopped last time isn't where it is now: no marker until a live status.
        self.assertFalse(self.driver.execute_script("return !!document.querySelector('svg.rr-map g.robot, svg.rr-map g.stuck')"))
        self.assertTrue(self.driver.execute_script("return !!document.querySelector('svg.rr-map g.dock')"))
        legend = self.css(".rr-legend").text
        self.assertIn("Dock", legend)
        self.assertNotIn("Robot", legend)
        # A tap on the drawing (before the room list has arrived) chooses nothing.
        box = self.driver.execute_script(
            "const b = document.querySelector('svg.rr-map').getBoundingClientRect();"
            "return [b.left + b.width / 2, b.top + b.height / 2, b.left + b.width / 3, b.top + b.height / 3];")
        self.click_at(box[0], box[1])
        self.click_at(box[2], box[3])
        self.assertEqual(self.pressed(), set())
        self.assertNoProblems()

    def test_a_saved_map_from_yesterday_names_the_day(self):
        """#19: "Map from" says the day when the drawing isn't from today."""
        fakes.seed_account()
        fakes.save_a_map(age=24 * 3600)
        conn = fakes.fake_connection()
        gate = fakes.gated(conn)
        self.addCleanup(conn.close)
        self.addCleanup(gate.set)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(connection, "CONNECT_GRACE", 600))
        self.app("connecting-saved-map-yesterday", conn, "connecting",
                 ready="return !!document.querySelector('.rr-mapstale')", scroll=".rr-mapcard")
        self.assertIn("Map from yesterday", self.css(".rr-mapstale").text)
        self.assertNoProblems()

    def night(self):
        """Every page loaded from now on thinks it is 10 PM (the hub's night theme starts at 18:00)."""
        self.clock(22)

    def clock(self, hour):
        """Pages loaded from now on see this local hour; a later call wins."""
        added = self.driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
            "source": f"Date.prototype.getHours = function () {{ return {hour}; }};"})
        self.addCleanup(self.driver.execute_cdp_cmd, "Page.removeScriptToEvaluateOnNewDocument",
                        {"identifier": added["identifier"]})

    def test_night_screens(self):
        fakes.seed_account()
        self.night()
        dark = "return document.body.classList.contains('theme-night')"
        drawn = dark + " && !!document.querySelector('svg.rr-map')"
        self.app("night-docked", scene(), "docked", ready=drawn)
        self.app("night-cleaning", scene(status=status(5, 81, in_cleaning=2, clean_time=780, clean_area=21_400_000),
                                         job=job([16, 18, 19], seen=[16], now=18)), "cleaning", ready=drawn)
        self.app("night-error", scene(status=status(12, 55, error_code=5, in_cleaning=2), job=job([19], now=19)),
                 "needs help", ready=drawn)
        self.app("night-map-unavailable", scene(map_raw=None, map_index=None, map_at=None), "map unavailable",
                 ready=dark)
        bg = self.driver.execute_script("return getComputedStyle(document.body).backgroundColor")
        rgb = [int(x) for x in bg[bg.index("(") + 1:bg.index(")")].split(",")[:3]]
        self.assertLess(sum(rgb), 150, f"night background should be dark, got {bg}")
        self.assertNoProblems()

    def test_docked_robot_is_drawn_on_the_dock(self):
        # The dock is drawn as the legend shows it (dark fill, white outline),
        # at the same screen size and upright at every turn; a docked robot
        # sits right above it, so both stay visible.
        fakes.seed_account()
        connection.set_manager(scene())
        for width, height in SIZES:
            sizes = []
            for turn in (0, 90, 180, 270):
                self.size(width, height)
                self.driver.get(self.live_server_url + reverse("roborock_index") + f"?rot={turn}")
                self.until(lambda d: d.execute_script("return !!document.querySelector('svg.rr-map .robot')"),
                           "robot marker")
                dock, robot, fill, stroke = self.driver.execute_script("""
                    const box = e => { const b = e.getBoundingClientRect(); return [b.left, b.top, b.right, b.bottom]; };
                    const r = document.querySelector('svg.rr-map .dock rect');
                    const c = document.querySelector('svg.rr-map .robot circle[r="7.5"]');
                    return [box(r), box(c), r.getAttribute('fill'), r.getAttribute('stroke')];""")
                w, h = dock[2] - dock[0], dock[3] - dock[1]
                self.assertGreater(w, h * 1.3, f"the dock stays upright (landscape) at {turn}° @{width}")
                self.assertGreaterEqual(w, 24, f"the dock is big enough to see @{width}")
                sizes.append((w, h))
                self.assertEqual((fill.lower(), stroke.lower()), ("#0b0d10", "#fff"))
                self.assertAlmostEqual((dock[0] + dock[2]) / 2, (robot[0] + robot[2]) / 2, delta=1)
                self.assertLessEqual(robot[3], dock[1] + 1, f"the robot sits above the dock, not on top @{turn}°")
                self.assertGreater(robot[3], dock[1] - 6, "right above it")
            ws, hs = [s[0] for s in sizes], [s[1] for s in sizes]
            self.assertLessEqual(max(ws) - min(ws) + max(hs) - min(hs), 2, f"one size at every turn @{width}: {sizes}")
        legend = self.driver.execute_script(
            "const r = [...document.querySelectorAll('.rr-legend span')].find(s => /Dock/.test(s.textContent)).querySelector('rect');"
            "return [r.getAttribute('fill'), r.getAttribute('stroke')];")
        self.assertEqual([v.lower() for v in legend], ["#0b0d10", "#fff"], "the legend shows the same marker")

    def test_choosing_rooms(self):
        from selenium.webdriver.common.by import By

        fakes.seed_account()
        conn = scene()
        connection.set_manager(conn)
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
                self.driver.save_screenshot(str(pathlib.Path(SHOTS) / f"docked-select-{width}.png"))
        self.assertNoProblems()

    def press(self, selector):
        from selenium.webdriver.common.action_chains import ActionChains

        el = self.css(selector)
        self.driver.execute_script("arguments[0].scrollIntoView({block:'center'})", el)
        ActionChains(self.driver).click_and_hold(el).perform()
        return el

    def release(self):
        from selenium.webdriver.common.action_chains import ActionChains

        ActionChains(self.driver).release().perform()

    def choose(self, *segs):
        self.until(lambda d: d.execute_script("return !!document.querySelector('svg.rr-map')"), "the map")
        for seg in segs:
            self.driver.execute_script("document.querySelector(arguments[0]).scrollIntoView({block:'center'})",
                                       f'.rr-room[data-seg="{seg}"]')
            self.tap(f'.rr-room[data-seg="{seg}"]')

    def test_hold_results(self):
        """The hold in progress, then each result: Started, Not confirmed (amber) and Not sent."""
        fakes.seed_account()
        for reply, word, name in (({"result": "ok", "reason": None}, "started", "hold-sent"),
                                  ({"result": "maybe", "reason": "no_reply"}, "not confirmed", "hold-maybe"),
                                  ({"result": "not_sent", "reason": "busy_robot"}, "not sent", "hold-notsent")):
            for width, height in SIZES:
                conn = scene()
                conn.reply = reply
                connection.set_manager(conn)
                self.size(width, height)
                self.driver.get(self.live_server_url + reverse("roborock_index"))
                self.choose(16, 18)
                self.press("#clean-hold")
                time.sleep(1.4)
                if name == "hold-sent" and SHOTS:
                    self.driver.save_screenshot(str(pathlib.Path(SHOTS) / f"rooms-selected-hold-{width}.png"))
                time.sleep(2.2)
                self.release()
                self.until(lambda d: word in self.css("#clean-hold").text.lower(), f"{word} on the hold")
                time.sleep(0.6)
                # The result is on the button; a toast repeating it would only cover things.
                self.assertTrue(self.driver.execute_script("return document.getElementById('rr-toast').hidden"),
                                f"{name} @{width}: a toast repeats the hold result: "
                                f"{self.css('#rr-toast').get_attribute('textContent')!r}")
                if word == "not confirmed":
                    self.assertIn("check the robot", self.css("#clean-hold").text.lower())
                    colour = self.driver.execute_script("""
                        const b = document.querySelector('#clean-hold');
                        return [getComputedStyle(b).backgroundColor, getComputedStyle(b).color, b.dataset.hold];""")
                    for c in colour[:2]:
                        r, g, b = [int(x) for x in c[c.index("(") + 1:c.index(")")].split(",")[:3]]
                        self.assertFalse(g < r * 0.35 and b < r * 0.35, f"not confirmed must not be red: {colour}")
                if SHOTS:
                    self.driver.save_screenshot(str(pathlib.Path(SHOTS) / f"{name}-{width}.png"))
                self.assertEqual(len(conn.commands), 1, name)
                self.assertEqual((conn.commands[0][0], sorted(conn.commands[0][1])), ("rooms", [16, 18]))

    def test_rooms_changing_during_a_hold_send_nothing(self):
        fakes.seed_account()
        conn = scene()
        connection.set_manager(conn)
        self.size(1920, 1080)
        self.driver.get(self.live_server_url + reverse("roborock_index"))
        self.choose(17)
        self.press("#clean-hold")
        time.sleep(0.5)
        # The robot's rooms change (another map, a merge, a split): the binding moves on.
        mapping = {**conn.mapping, 21: "9005"}
        conn.mapping = mapping
        conn.binding = connection.Binding(flag=fakes.MAP_INDEX, mapping=mapping, floors=1, at=time.time())
        self.driver.execute_script("document.dispatchEvent(new Event('visibilitychange'))")
        self.until(lambda d: "rooms changed" in self.css("#rr-toast").text.lower(), "rooms-changed toast")
        time.sleep(3.2)
        self.release()
        time.sleep(0.5)
        self.assertEqual(conn.commands, [])
        pressed = self.driver.execute_script(
            "return [...document.querySelectorAll('.rr-room[aria-pressed=\"true\"]')].length")
        self.assertEqual(pressed, 0)
        self.assertIn("choose rooms first", self.css("#clean-hold").text.lower())

    def test_a_map_reply_for_an_older_drawing_is_dropped(self):
        fakes.seed_account()
        connection.set_manager(scene())
        real, calls = ui.map_json, []

        def first_one_is_old(conn):
            data = real(conn)
            calls.append(1)
            if len(calls) == 1:
                data = dict(data, key="an-older-drawing",
                            rooms=[dict(r, name="STALE") for r in data["rooms"]])
            return data

        with patch.object(ui, "map_json", first_one_is_old):
            self.size(1920, 1080)
            self.driver.get(self.live_server_url + reverse("roborock_index"))
            self.until(lambda d: d.execute_script("return !!document.querySelector('svg.rr-map')"), "the map")
        self.assertGreaterEqual(len(calls), 2)
        self.assertNotIn("STALE", self.css("#rr").get_attribute("innerHTML"))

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
        self.tap('[data-pass="2"]')
        hold = self.css("#clean-hold")
        ActionChains(self.driver).click_and_hold(hold).pause(3.6).release().perform()
        self.until(lambda d: conn.commands, "a command")
        action, segments, rev, passes = conn.commands[0]
        self.assertEqual((action, segments, passes), ("rooms", [17], 2))
        self.assertEqual(rev, conn.binding.rev)
        self.assertEqual(len(conn.commands), 1)

    def test_unconfirmed_write_says_check_the_robot(self):
        fakes.seed_account()
        for width, height in SIZES:
            conn = scene(status=status(5, 81, in_cleaning=2), job=job([16], now=16))
            conn.reply = {"result": "maybe", "reason": "no_reply"}
            connection.set_manager(conn)
            self.size(width, height)
            self.driver.get(self.live_server_url + reverse("roborock_index"))
            self.until(lambda d: d.execute_script("return !!document.querySelector('svg.rr-map')"), "the map")
            self.tap('[data-act="pause"]')
            self.until(lambda d: "check the robot" in self.css("#rr-toast").text.lower(), "not-confirmed toast")
            seen = self.driver.execute_script("""
                const t = document.querySelector('#rr-toast'), r = t.getBoundingClientRect();
                t.style.pointerEvents = 'auto';  // elementFromPoint skips pointer-events:none
                const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                const c = getComputedStyle(t).backgroundColor;
                return [r.top >= 0 && r.bottom <= innerHeight && r.left >= 0 && r.right <= innerWidth,
                        !!top && t.contains(top), c, top && (top.tagName + '.' + top.className + '#' + top.id),
                        [r.left, r.top, r.width, r.height]];""")
            self.assertTrue(seen[0] and seen[1], f"the toast must be on screen and on top @{width}: {seen}")
            r, g, b = [int(x) for x in seen[2][seen[2].index("(") + 1:seen[2].index(")")].split(",")[:3]]
            self.assertFalse(g < r * 0.35 and b < r * 0.35, f"not confirmed must not be red: {seen[2]}")
            if SHOTS:
                self.driver.save_screenshot(str(pathlib.Path(SHOTS) / f"not-confirmed-{width}.png"))
            self.assertEqual([c[0] for c in conn.commands], ["pause"])

    # ---- held intent is bound to what was chosen, on which robot --------------

    def open_page(self, conn):
        connection.set_manager(conn)
        self.size(1920, 1080)
        self.driver.get(self.live_server_url + reverse("roborock_index"))
        self.until(lambda d: d.execute_script("return !!document.querySelector('svg.rr-map')"), "the map")

    def relink(self, old):
        """The admin links another robot that has the very same room ids."""
        new = scene()
        new._identity = "static-link-2"
        self.assertEqual(new.binding.rev, old.binding.rev, "the new robot's rooms look identical")
        self.assertNotEqual(new.gen, old.gen)
        connection.set_manager(new)
        return new

    def without_sdk_cancel(self):
        """Take the SDK's own hold cancelling away, so the page's last check is what's tested."""
        self.driver.execute_script("window.bdh.hold.cancel = function () {}; window.bdh.hold.label = function () {};")

    def test_relink_before_the_hold_sends_nothing(self):
        fakes.seed_account()
        for choice in ("rooms", "whole"):
            old = scene()
            self.open_page(old)
            if choice == "whole":
                self.tap("[data-whole]")
            else:
                self.choose(17)
            new = self.relink(old)
            self.driver.execute_script("document.dispatchEvent(new Event('visibilitychange'))")
            self.until(lambda d: "robot changed" in self.css("#rr-toast").text.lower(), "robot-changed toast")
            self.press("#clean-hold")
            time.sleep(3.6)
            self.release()
            time.sleep(0.5)
            self.assertEqual((old.commands, new.commands), ([], []), choice)
            self.assertIn("choose rooms first", self.css("#clean-hold").text.lower())

    def test_relink_during_the_hold_sends_nothing(self):
        fakes.seed_account()
        for choice in ("rooms", "whole"):
            old = scene()
            self.open_page(old)
            self.without_sdk_cancel()
            if choice == "whole":
                self.tap("[data-whole]")
            else:
                self.choose(17)
            self.press("#clean-hold")
            time.sleep(0.5)
            new = self.relink(old)
            self.driver.execute_script("document.dispatchEvent(new Event('visibilitychange'))")
            time.sleep(3.2)
            self.release()
            self.until(lambda d: "not sent" in self.css("#clean-hold").text.lower(), "not sent on the hold")
            self.assertEqual((old.commands, new.commands), ([], []), choice)

    def test_a_tap_drawn_for_the_old_link_sends_nothing(self):
        # A hold in progress keeps the page from re-rendering, so the Send
        # home button on screen is still the old link's even after the poll
        # has seen the relink. Tapping it must act for the link it was drawn
        # for, which the server refuses.
        fakes.seed_account()
        old = scene(status=status(3, 80))
        self.open_page(old)
        self.assertTrue(self.driver.find_elements("css selector", '[data-act="home"]'), "Send home is offered")
        self.without_sdk_cancel()
        self.choose(17)
        self.press("#clean-hold")
        time.sleep(0.5)
        new = self.relink(old)
        new.status = status(3, 80)
        self.driver.execute_script("document.dispatchEvent(new Event('visibilitychange'))")
        self.until(lambda d: "robot changed" in self.css("#rr-toast").text.lower(), "robot-changed toast")
        self.driver.execute_script("document.querySelector('[data-act=\"home\"]').click()")
        self.until(lambda d: "robot changed" in self.css("#rr-toast").text.lower()
                   and "sending" not in self.css("#rr-toast").text.lower(), "the tap's answer")
        time.sleep(0.5)
        self.release()
        time.sleep(0.5)
        self.assertEqual((old.commands, new.commands), ([], []))

    def test_relink_the_page_has_not_seen_is_refused_by_the_server(self):
        fakes.seed_account()
        old = scene()
        self.open_page(old)
        # No poll reaches the page: it still carries the old link's gen.
        self.driver.execute_script("""
            const real = window.fetch;
            window.fetch = (url, opts) => /api\\/state/.test(String(url)) ? new Promise(() => {}) : real(url, opts);""")
        self.choose(17)
        new = self.relink(old)
        self.press("#clean-hold")
        time.sleep(3.6)
        self.release()
        self.until(lambda d: "robot changed" in self.css("#clean-hold").text.lower(), "relinked on the hold")
        self.assertEqual((old.commands, new.commands), ([], []))

    def test_changing_passes_during_the_hold_sends_nothing(self):
        fakes.seed_account()
        conn = scene()
        self.open_page(conn)
        self.without_sdk_cancel()
        self.choose(17)
        self.press("#clean-hold")
        time.sleep(0.5)
        self.driver.execute_script("document.querySelector('[data-pass=\"3\"]').click()")
        time.sleep(3.2)
        self.release()
        self.until(lambda d: "not sent" in self.css("#clean-hold").text.lower(), "not sent on the hold")
        self.assertIn("choice changed", self.css("#clean-hold").text.lower())
        self.assertEqual(conn.commands, [])

    # ---- the map: taps and rotation --------------------------------------------

    # Screen points for drawing points, through the drawing's own transform.
    TO_SCREEN = """
        const g = document.querySelector('svg.rr-map .rr-draw'), svg = g.ownerSVGElement;
        const m = g.getScreenCTM();
        return arguments[0].map(([x, y]) => { const p = svg.createSVGPoint(); p.x = x; p.y = y;
                                              const q = p.matrixTransform(m); return [q.x, q.y]; });"""
    # Each drawn room's largest rectangle: [seg, x, y, w, h] in drawing units.
    RECTS = """
        return [...document.querySelectorAll('svg.rr-map .rr-draw path.room')].map(p => {
          const re = /M(-?[\\d.]+) (-?[\\d.]+)h(-?[\\d.]+)v(-?[\\d.]+)h-?[\\d.]+z/g; let m, best = null;
          while ((m = re.exec(p.getAttribute('d')))) { const r = [+m[1], +m[2], +m[3], +m[4]];
            if (!best || r[2] * r[3] > best[2] * best[3]) best = r; }
          return [+p.dataset.seg].concat(best); });"""

    def map_page(self, conn, width=1920, height=1080, query="", clear=False):
        """Open the app page on ``conn`` and bring the map into view (``clear``: forget saved turns first)."""
        connection.set_manager(conn)
        self.size(width, height)
        if clear:
            # Before the page loads: it would move an old screen's turn to the hub (#27).
            self.driver.get(self.live_server_url + "/favicon.ico")
            self.driver.execute_script("localStorage.clear()")
        self.driver.get(self.live_server_url + reverse("roborock_index") + query)
        self.until(lambda d: d.execute_script("return !!document.querySelector('svg.rr-map .rr-draw')"), "the map")
        self.show_map()

    def show_map(self):
        self.driver.execute_script("document.querySelector('svg.rr-map').scrollIntoView({block:'center'})")
        time.sleep(0.3)

    def to_screen(self, points):
        return self.driver.execute_script(self.TO_SCREEN, [list(p) for p in points])

    def rects(self):
        return {r[0]: r[1:] for r in self.driver.execute_script(self.RECTS)}

    def click_at(self, x, y):
        """A real mouse click at viewport point (x, y)."""
        for kind in ("mousePressed", "mouseReleased"):
            self.driver.execute_cdp_cmd("Input.dispatchMouseEvent", {
                "type": kind, "x": x, "y": y, "button": "left", "clickCount": 1})
        time.sleep(0.15)

    def pressed(self):
        return set(self.driver.execute_script(
            "return [...document.querySelectorAll('.rr-room[aria-pressed=\"true\"]')].map(e => +e.dataset.seg)"))

    def hit(self, x, y):
        return self.driver.execute_script("return window.bdhRoborock.hitAt(arguments[0], arguments[1]);", x, y)

    def rotation(self):
        return self.driver.execute_script("return +document.querySelector('svg.rr-map').dataset.rot")

    def rotate(self, saved=True):
        before = self.rotation()
        self.tap("[data-rotate]")
        self.until(lambda d: self.rotation() == (before + 90) % 360, "a quarter turn")
        if saved:
            self.until(lambda d: d.execute_script("return window.bdhRoborock.rotSaving()") == 0, "saved on the hub")
        time.sleep(0.2)

    def centre_of(self, seg):
        x, y, w, h = self.rects()[seg]
        return self.to_screen([(x + w / 2, y + h / 2)])[0]

    def shared_edge(self, a, b):
        """A point on the edge rooms ``a`` and ``b`` share, and one a unit inside ``a``.

        The drawing may be the plan turned upright (portrait), so the edge can
        run either way."""
        ax, ay, aw, ah = a
        bx, by, bw, bh = b
        def mid(lo1, len1, lo2, len2):
            lo, hi = max(lo1, lo2), min(lo1 + len1, lo2 + len2)
            self.assertLess(lo, hi, "the rooms overlap along their shared edge")
            return (lo + hi) / 2
        if ay + ah == by:
            m = mid(ax, aw, bx, bw); return (m, by), (m, by - 1)
        if by + bh == ay:
            m = mid(ax, aw, bx, bw); return (m, ay), (m, ay + 1)
        if ax + aw == bx:
            m = mid(ay, ah, by, bh); return (bx, m), (bx - 1, m)
        self.assertEqual(bx + bw, ax, f"rooms share an edge: {a} {b}")
        m = mid(ay, ah, by, bh); return (ax, m), (ax + 1, m)

    def test_map_taps_select_the_same_chip_at_every_rotation(self):
        fakes.seed_account()
        conn = scene()
        for width, height in SIZES:
            self.map_page(conn, width, height, clear=True)
            for turn in (0, 90, 180, 270):
                self.assertEqual(self.rotation(), turn)
                self.assertTrue(self.driver.execute_script("return window.bdhRoborock.tapOK()"))
                for seg in (16, 17, 18, 19, 20):
                    self.show_map()
                    x, y = self.centre_of(seg)
                    self.click_at(x, y)
                    self.assertEqual(self.pressed(), {seg}, f"tap on {seg} at {turn}° @{width}")
                    self.click_at(x, y)
                    self.assertEqual(self.pressed(), set(), f"second tap clears {seg}")
                # Either side of the 16 | 20 edge, one screen pixel away from it.
                edge, inside = self.shared_edge(self.rects()[16], self.rects()[20])
                (ex, ey), (ux, uy) = self.to_screen([edge, inside])
                n = ((ux - ex) ** 2 + (uy - ey) ** 2) ** 0.5
                dx, dy = (ux - ex) / n, (uy - ey) / n
                self.assertEqual(self.hit(ex + dx, ey + dy), 16)
                self.assertEqual(self.hit(ex - dx, ey - dy), 20)
                # 20 is a thin strip with a 48 px disc reaching into 16: inside 16 the shape wins.
                disc = self.driver.execute_script(
                    "const c = document.querySelector('svg.rr-map circle.hit[data-seg=\"20\"]');"
                    "if (!c) return null; const b = c.getBoundingClientRect();"
                    "return [b.x + b.width / 2, b.y + b.height / 2, b.width / 2];")
                if disc:
                    # From the disc's centre: 18 px across the edge into 16 and 8 px along it, away from 17.
                    wx, wy = ex - disc[0], ey - disc[1]
                    along = wx * dx + wy * dy
                    fx, fy = wx - along * dx, wy - along * dy
                    fn = (fx ** 2 + fy ** 2) ** 0.5 or 1
                    px, py = disc[0] + 18 * dx + 8 * fx / fn, disc[1] + 18 * dy + 8 * fy / fn
                    self.assertLess(((px - disc[0]) ** 2 + (py - disc[1]) ** 2) ** 0.5, disc[2], "inside 20's disc")
                    self.assertEqual(self.hit(px, py), 16, "the shape under the finger beats a neighbour's disc")
                self.rotate()
            self.assertEqual(self.rotation(), 0, "four quarter turns")
        self.assertEqual(conn.commands, [], "a tap only chooses")

    def test_overlapping_discs_choose_nothing(self):
        fakes.seed_account()
        tiny = fakes.plan({16: (1, 1, 60, 58), 17: (70, 10, 73, 13), 18: (76, 10, 79, 13), 19: (90, 30, 118, 58)})
        conn = scene(map_raw=tiny, mapping={16: "9001", 17: "9002", 18: "9003", 19: "9004"})
        for width, height in SIZES:
            self.map_page(conn, width, height, clear=True)
            discs = self.driver.execute_script(
                "return [...document.querySelectorAll('svg.rr-map circle.hit')].map(c => +c.dataset.seg)")
            self.assertEqual(sorted(discs), [17, 18])
            small = self.driver.execute_script(
                "return [...document.querySelectorAll('svg.rr-map circle.hit')].map(c => c.getBoundingClientRect().width)")
            self.assertTrue(all(w >= 47.5 for w in small), small)
            # The plan may be drawn turned upright: work from the drawn rectangles.
            rs = self.rects()
            r17, r18 = rs[17], rs[18]
            c17 = (r17[0] + r17[2] / 2, r17[1] + r17[3] / 2)
            c18 = (r18[0] + r18[2] / 2, r18[1] + r18[3] / 2)
            mid = ((c17[0] + c18[0]) / 2, (c17[1] + c18[1]) / 2)
            away = (2 * c17[0] - mid[0], 2 * c17[1] - mid[1])   # past 17, on the side away from 18
            (mx, my), (lx, ly), (cx, cy) = self.to_screen([mid, away, c17])
            self.assertIsNone(self.hit(mx, my), "between two small rooms whose discs overlap")
            self.click_at(mx, my)
            self.assertEqual(self.pressed(), set())
            self.assertEqual(self.hit(lx, ly), 17, "off every shape, inside one disc")
            self.assertEqual(self.hit(cx, cy), 17)
            self.click_at(cx, cy)
            self.assertEqual(self.pressed(), {17})

    def browser(self):
        """A second, separate browser (a fresh profile: empty storage, no cookies), like another screen."""
        from selenium import webdriver

        options = webdriver.ChromeOptions()
        for arg in ("--headless=new", "--no-sandbox", "--disable-dev-shm-usage", "--hide-scrollbars",
                    "--force-device-scale-factor=1", "--window-size=1920,1080"):
            options.add_argument(arg)
        other = webdriver.Chrome(options=options)
        self.addCleanup(other.quit)
        return other

    @staticmethod
    def turn_in(driver):
        return driver.execute_script("return window.bdhRoborock ? window.bdhRoborock.rotation() : null")

    def test_rotation_is_saved_on_the_hub_for_every_screen_and_a_preview_is_not(self):
        from bdh_roborock import rotation

        fakes.seed_account()
        conn = scene()
        self.map_page(conn, clear=True)
        self.assertEqual(self.rotation(), 0)
        self.rotate()
        self.assertEqual(self.rotation(), 90)
        self.assertEqual(self.driver.execute_script("return document.activeElement.hasAttribute('data-rotate')"), True)
        self.assertIn("90", self.css("#rot-live").get_attribute("textContent"))
        self.assertEqual(rotation.get(conn.map_id), 90, "saved on the hub")
        key = "roborock.rot." + conn.map_id
        self.assertEqual(self.driver.execute_script("return localStorage.getItem(arguments[0])", key), "90",
                         "mirrored for an older version after a rollback")
        # The kiosk loses its storage (#27): the turn comes back from the hub.
        self.driver.execute_script("localStorage.clear()")
        self.map_page(conn)
        self.assertEqual(self.rotation(), 90, "after a reload with cleared storage")
        self.assertIn("land", self.css(".rr-mapcard").get_attribute("class"))
        # The app restarts or idle-stops: a new connection, the same robot map, the same turn.
        again = scene()
        self.assertEqual(again.map_id, conn.map_id)
        self.map_page(again)
        self.assertEqual(self.rotation(), 90)
        # Another screen: a separate browser with empty storage is turned from its first render.
        other = self.browser()
        other.get(self.live_server_url + reverse("roborock_index"))
        self.assertEqual(self.turn_in(other), 90, "turned before the drawing even arrives")
        self.wait.until(lambda d: other.execute_script(
            "return !!document.querySelector('svg.rr-map .rr-draw')"), "the map on the other screen")
        self.assertEqual(other.execute_script("return +document.querySelector('svg.rr-map').dataset.rot"), 90)
        # Turned on the other screen: this one follows on its next poll (last write wins).
        other.execute_script("document.querySelector('[data-rotate]').click()")
        self.until(lambda d: rotation.get(conn.map_id) == 180, "saved from the other screen")
        self.until(lambda d: self.rotation() == 180, "picked up on the next poll")
        self.assertEqual(self.turn_in(other), 180)
        # Another robot map starts upright.
        other_map = scene()
        other_map.map_id = "0123456789abcdef"
        self.map_page(other_map)
        self.assertEqual(self.rotation(), 0)
        # ?rot= previews a turn and never saves it.
        self.map_page(conn, query="?rot=270")
        self.assertEqual(self.rotation(), 270)
        self.rotate(saved=False)
        self.assertEqual(self.rotation(), 0)
        time.sleep(0.5)
        self.assertEqual(rotation.get(conn.map_id), 180, "a preview never saves")
        self.assertEqual(self.driver.execute_script("return localStorage.getItem(arguments[0])", key), "180")
        self.map_page(conn)
        self.assertEqual(self.rotation(), 180)

    def test_a_turn_kept_in_the_browser_moves_to_the_hub_once(self):
        from bdh_roborock import rotation

        fakes.seed_account()
        conn = scene()
        key = "roborock.rot." + conn.map_id
        # An older version kept this screen's turn in the browser; the hub has none.
        self.map_page(conn, clear=True)
        self.driver.execute_script("localStorage.setItem(arguments[0], '270')", key)
        self.map_page(conn)
        self.assertEqual(self.rotation(), 270)
        self.until(lambda d: rotation.get(conn.map_id) == 270, "moved to the hub")
        self.assertEqual(self.rotation(), 270)
        # A second screen with another old value doesn't overwrite the hub's: it shows the hub's.
        other = self.browser()
        other.get(self.live_server_url + "/favicon.ico")
        other.execute_script("localStorage.setItem(arguments[0], '90')", key)
        other.get(self.live_server_url + reverse("roborock_index"))
        self.assertEqual(self.turn_in(other), 270)
        time.sleep(1)
        self.assertEqual(rotation.get(conn.map_id), 270)
        self.assertEqual(other.execute_script("return localStorage.getItem(arguments[0])", key), "270")
        # Upright in the browser is nothing to move.
        fresh = scene()
        fresh.map_id = "0123456789abcdef"
        self.driver.execute_script("localStorage.setItem('roborock.rot.0123456789abcdef', '0')")
        self.map_page(fresh)
        time.sleep(0.5)
        self.assertIsNone(rotation.get(fresh.map_id))

    ROT_FETCH = """
        const url = arguments[0], mode = arguments[1], real = window.fetch;
        window.__rotSent = 0; window.__rotRelease = null;
        window.fetch = function (u, opts) {
          if (String(u).indexOf(url) < 0) return real.apply(this, arguments);
          window.__rotSent++;
          if (mode === 'offline') return Promise.reject(new TypeError('offline'));
          if (mode === 'error') return Promise.resolve(new Response('{"error":"save"}', {status: 500}));
          if (mode === 'hold-first' && window.__rotSent === 1)
            return new Promise(r => { window.__rotRelease = () => r(real(u, opts)); });
          return real.apply(this, arguments);
        };"""

    def rot_fetch(self, mode):
        """Make this page's rotation saves fail (``offline``/``error``) or hold the first one (``hold-first``)."""
        self.driver.execute_script(self.ROT_FETCH, reverse("roborock_rotation"), mode)

    def saving(self):
        return self.driver.execute_script("return window.bdhRoborock.rotSaving()")

    def test_a_turn_the_hub_did_not_save_goes_back_and_is_never_moved_up_later(self):
        from bdh_roborock import rotation

        fakes.seed_account()
        conn = scene()
        key = "roborock.rot." + conn.map_id
        local = lambda: self.driver.execute_script("return localStorage.getItem(arguments[0])", key)  # noqa: E731
        # Never turned (the hub has none), and the save is lost: back to upright.
        self.map_page(conn, clear=True)
        self.rot_fetch("offline")
        self.tap("[data-rotate]")
        self.until(lambda d: self.saving() == 0 and self.rotation() == 0, "back to upright")
        self.assertIsNone(rotation.get(conn.map_id))
        self.assertIsNone(local(), "a turn the hub didn't confirm is not kept in the browser")
        time.sleep(3.5)   # a state poll (map_rot null) keeps it upright
        self.assertEqual(self.rotation(), 0)
        # A reload doesn't move a failed turn up as an older screen's turn.
        self.map_page(conn)
        time.sleep(0.5)
        self.assertEqual(self.rotation(), 0)
        self.assertIsNone(rotation.get(conn.map_id))
        # The hub has a turn and refuses the next one: back to the hub's.
        rotation.save(conn.map_id, 90)
        self.map_page(conn)
        self.assertEqual(self.rotation(), 90)
        self.rot_fetch("error")
        self.tap("[data-rotate]")
        self.until(lambda d: self.saving() == 0 and self.rotation() == 90, "back to the hub's turn")
        self.assertEqual(local(), "90")
        time.sleep(3.5)
        self.assertEqual(self.rotation(), 90)
        self.assertEqual(rotation.get(conn.map_id), 90)

    def test_quick_turns_are_saved_in_order_when_the_first_save_is_slow(self):
        from bdh_roborock import rotation

        fakes.seed_account()
        conn = scene()
        self.map_page(conn, clear=True)
        self.rot_fetch("hold-first")
        self.tap("[data-rotate]")
        self.until(lambda d: self.rotation() == 90, "the first turn")
        self.tap("[data-rotate]")
        self.until(lambda d: self.rotation() == 180, "the second turn")
        time.sleep(0.5)   # an unordered second save would land now, before the first
        self.assertEqual(self.driver.execute_script("return window.__rotSent"), 1, "one save at a time")
        self.driver.execute_script("window.__rotRelease()")
        self.until(lambda d: self.saving() == 0, "both saved")
        time.sleep(0.3)
        self.assertEqual(self.driver.execute_script("return window.__rotSent"), 2)
        self.assertEqual(self.rotation(), 180, "the last tap shows")
        self.assertEqual(rotation.get(conn.map_id), 180, "the last tap is saved")
        time.sleep(3.5)   # and a state poll agrees
        self.assertEqual(self.rotation(), 180)
        self.assertEqual(self.driver.execute_script(
            "return localStorage.getItem(arguments[0])", "roborock.rot." + conn.map_id), "180")

    def test_rotate_and_taps_work_when_storage_throws(self):
        fakes.seed_account()
        added = self.driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": """
            Storage.prototype.getItem = function () { throw new Error('denied'); };
            Storage.prototype.setItem = function () { throw new Error('denied'); };"""})
        self.addCleanup(self.driver.execute_cdp_cmd, "Page.removeScriptToEvaluateOnNewDocument",
                        {"identifier": added["identifier"]})
        from bdh_roborock import rotation

        conn = scene()
        self.map_page(conn)
        self.assertEqual(self.rotation(), 0)
        self.rotate()
        self.assertEqual(self.rotation(), 90)
        self.assertEqual(rotation.get(conn.map_id), 90, "saved on the hub without browser storage")
        x, y = self.centre_of(17)
        self.click_at(x, y)
        self.assertEqual(self.pressed(), {17})
        errors = [e["message"] for e in self.driver.get_log("browser") if e["level"] == "SEVERE"
                  and "/ws/hub/alerts/" not in e["message"] and "favicon.ico" not in e["message"]]
        self.assertEqual(errors, [])

    def test_unproven_map_is_not_tappable(self):
        fakes.seed_account()
        self.map_page(scene(proven=False))
        self.assertFalse(self.driver.execute_script("return window.bdhRoborock.tapOK()"))
        self.assertEqual(self.driver.execute_script("return document.querySelectorAll('svg.rr-map circle.hit').length"), 0)
        x, y = self.centre_of(17)
        self.click_at(x, y)
        self.assertEqual(self.pressed(), set())
        self.assertNotIn("tap rooms", self.css("#rr").text.lower())
        self.tap('.rr-room[data-seg="17"]')
        self.assertEqual(self.pressed(), {17}, "the list still works")

    def test_a_map_reply_checked_against_another_binding_gives_no_taps(self):
        # The drawing's reply names the binding it was proven against; the
        # page's state has moved on (a rename): the map is a picture until a
        # drawing proven for the page's binding arrives.
        fakes.seed_account()
        real = ui.map_json

        def older_binding(conn, now=None):
            return dict(real(conn, now), bind="0" * 12)
        with patch.object(ui, "map_json", older_binding):
            self.map_page(scene())
            self.assertFalse(self.driver.execute_script("return window.bdhRoborock.tapOK()"))
            x, y = self.centre_of(17)
            self.click_at(x, y)
            self.assertEqual(self.pressed(), set())
            self.assertNotIn("tap rooms", self.css("#rr").text.lower())

    def test_an_unnamed_area_says_why_it_cannot_be_chosen(self):
        fakes.seed_account()
        mapping = {seg: iot for seg, iot, _ in fakes.MAPPING if seg != 20}
        conn = scene(mapping=mapping, areas_listed={20: "-1"})
        for width, height in SIZES:
            self.map_page(conn, width, height)
            self.assertIn("not a room", self.css(".rr-legend").text.lower())
            self.assertFalse(self.driver.find_elements("css selector", '.rr-room[data-seg="20"]'))
            x, y = self.centre_of(20)
            self.click_at(x, y)
            self.until(lambda d: "unnamed area can't be chosen" in self.css("#rr-toast").text.lower(), "area toast")
            self.assertEqual(self.pressed(), set())
            self.tap("[data-whole]")
            classes = self.driver.execute_script(
                "return document.querySelector('svg.rr-map path.room[data-seg=\"20\"]').getAttribute('class')")
            self.assertNotIn("sel", classes.split(), "Whole home outlines rooms, not unnamed areas")
            self.assertIn("starts the robot's full clean", self.css("#rr").text.lower())
            self.tap("[data-whole]")

    def test_an_unmatched_map_says_so_and_the_list_still_works(self):
        fakes.seed_account()
        conn = scene(areas_listed={17: "9003"})   # the robot lists drawn 17 under another room id
        self.map_page(conn)
        self.assertIn("doesn't match the robot's rooms", self.css(".rr-mapcard").text)
        self.assertEqual(self.driver.execute_script("return document.querySelectorAll('svg.rr-map text').length"), 0)
        x, y = self.centre_of(17)
        self.click_at(x, y)
        self.until(lambda d: "choose rooms from the list" in self.css("#rr-toast").text.lower(), "unmatched toast")
        self.assertEqual(self.pressed(), set())
        self.tap('.rr-room[data-seg="17"]')
        self.assertEqual(self.pressed(), {17})

    def test_a_room_erased_from_the_map_is_not_listed_and_the_map_taps(self):
        # #29: the robot still lists "Outside" but every pixel of it is marked removed.
        fakes.seed_account()
        conn = scene(map_raw=fakes.ten_r_like(removed=[(61, 32, 119, 59)]),
                     room_names={**fakes.ROOM_NAMES, "9004": "Outside"})
        drawn = "return !!document.querySelector('svg.rr-map .rr-draw')"
        connection.set_manager(conn)
        self.screens("map-erased-room", reverse("roborock_index"), "#rr", "docked", ready=drawn)
        self.map_page(conn)
        names = [b.text for b in self.driver.find_elements("css selector", ".rr-core .rr-room")]
        self.assertTrue(any("Studio" in n for n in names), names)
        self.assertFalse(any("Outside" in n for n in names), names)
        self.assertNotIn("doesn't match", self.css(".rr-mapcard").text)
        x, y = self.centre_of(17)
        self.click_at(x, y)
        self.until(lambda d: self.pressed() == {17}, "a map tap selects the chip")

    # ---- replies that arrive late, and what is drawn ---------------------------

    HOLD_STATE = """
        window.__held = []; window.__hold = false;
        const real = window.fetch;
        window.fetch = (url, opts) => {
          if (!window.__hold || !/api\\/state/.test(String(url))) return real(url, opts);
          return real(url, opts).then(r => r.text()).then(t => new Promise(done => window.__held.push(
            () => done(new Response(t, {status: 200, headers: {'Content-Type': 'application/json'}})))));
        };"""

    def poll_now(self):
        self.driver.execute_script("document.dispatchEvent(new Event('visibilitychange'))")

    def tap_ok(self):
        return self.driver.execute_script("return window.bdhRoborock.tapOK()")

    def test_a_late_state_reply_never_brings_taps_back(self):
        # A poll is still out when the page polls again (back from the
        # background). The newer reply loses the binding; the older one,
        # arriving after it, must not bring the old tap targets back.
        fakes.seed_account()
        conn = scene()
        self.map_page(conn)
        self.assertTrue(self.tap_ok())
        self.driver.execute_script(self.HOLD_STATE + "window.__hold = true;")
        self.poll_now()
        self.until(lambda d: d.execute_script("return window.__held.length") == 1, "the older reply held back")
        self.driver.execute_script("window.__hold = false;")
        conn.binding = None                               # the newer reply: rooms can't be checked,
        conn.status = status(battery=41)                  # and the battery has dropped
        self.poll_now()
        self.until(lambda d: not self.tap_ok(), "the newer reply turns taps off")
        self.until(lambda d: "41%" in self.css(".rr-batt").text, "the newer battery")
        self.driver.execute_script("window.__held[0]()")  # the older reply lands last
        time.sleep(0.6)
        self.assertIn("41%", self.css(".rr-batt").text, "a late reply must not overwrite a newer one")
        self.assertFalse(self.tap_ok(), "a late reply must not turn taps back on")
        x, y = self.centre_of(17)
        self.click_at(x, y)
        self.assertEqual(self.pressed(), set())

    def test_a_restart_with_the_same_drawing_fetches_it_again_and_taps_come_back(self):
        # An idle-stop or restart mints a new link for the very same drawing
        # (same key): the page must fetch it again for the new link.
        fakes.seed_account()
        old = scene()
        self.map_page(old)
        self.assertTrue(self.tap_ok())
        again = scene()
        self.assertNotEqual(again.gen, old.gen)
        self.assertEqual(ui.map_json(again)["key"], ui.map_json(old)["key"], "the same drawing, the same key")
        connection.set_manager(again)
        self.poll_now()
        self.until(lambda d: self.tap_ok(), "taps back on the new link")
        self.show_map()
        x, y = self.centre_of(17)
        self.click_at(x, y)
        self.assertEqual(self.pressed(), {17})

    def test_a_map_that_arrives_during_a_hold_is_not_hit_tested_until_drawn(self):
        # A hold keeps the page from redrawing. A new drawing that arrives
        # meanwhile (rooms 16 and 18 swapped places) must not be used for taps
        # while the old one is still on screen.
        fakes.seed_account()
        conn = scene()
        self.map_page(conn)
        self.choose(17)
        self.press("#clean-hold")
        time.sleep(0.2)
        before = self.rects()
        x16, y16 = self.centre_of(16)
        self.assertEqual(self.hit(x16, y16), 16)
        conn.map_raw = fakes.plan({18: (1, 1, 60, 28), 17: (61, 1, 119, 28), 16: (1, 32, 60, 59),
                                   19: (61, 32, 119, 59), 20: (1, 28, 119, 32)})
        self.poll_now()
        self.until(lambda d: d.execute_script("return window.bdhRoborock.mapCurrent()") is False,
                   "the new drawing in, not yet drawn")
        self.assertEqual(self.rects(), before, "still the old drawing on screen")
        self.assertIn(self.hit(x16, y16), (16, None), "never the room the new drawing puts there")
        self.assertFalse(self.tap_ok(), "no taps until the new drawing is on screen")
        self.release()                                    # let go early: nothing is sent
        self.until(lambda d: d.execute_script("return window.bdhRoborock.mapCurrent()") is True, "redrawn")
        self.until(lambda d: self.rects() != before, "the new drawing on screen")
        self.show_map()
        x, y = self.centre_of(16)
        self.assertEqual(self.hit(x, y), 16)

    def ring_pixel(self, seg=16, other=20, out=1.5):
        """The screen colour just outside ``seg``'s edge with ``other``."""
        import io

        from PIL import Image

        edge, inside = self.shared_edge(self.rects()[seg], self.rects()[other])
        (ex, ey), (ux, uy) = self.to_screen([edge, inside])
        n = ((ux - ex) ** 2 + (uy - ey) ** 2) ** 0.5
        px, py = ex - (ux - ex) / n * out, ey - (uy - ey) / n * out
        # Labels and markers may sit on the edge: hide them for the sample.
        self.driver.execute_script(
            "const s = document.createElement('style'); s.id = 'rr-sample';"
            "s.textContent = '.rr-map text, .rr-map .robot, .rr-map .dock { visibility: hidden }';"
            "document.head.appendChild(s);")
        shot = Image.open(io.BytesIO(self.driver.get_screenshot_as_png())).convert("RGB")
        self.driver.execute_script("document.getElementById('rr-sample').remove()")
        return shot.getpixel((int(round(px)), int(round(py))))

    def test_the_chosen_room_has_a_white_ring_at_every_rotation(self):
        fakes.seed_account()
        conn = scene()
        for night, ring in ((False, (255, 255, 255)), (True, (255, 243, 224))):
            if night:
                self.night()
            for width, height in SIZES:
                for turn in (0, 90, 180, 270):
                    self.map_page(conn, width, height, query=f"?rot={turn}")
                    self.assertEqual(self.driver.execute_script(
                        "return document.body.classList.contains('theme-night')"), night)
                    plain = self.ring_pixel()
                    self.assertGreater(max(abs(a - b) for a, b in zip(plain, ring)), 40, f"not white unchosen: {plain}")
                    self.tap('.rr-room[data-seg="16"]')
                    time.sleep(0.25)
                    got = self.ring_pixel()
                    where = f"{'night' if night else 'day'} {turn}° @{width}"
                    self.assertLessEqual(max(abs(a - b) for a, b in zip(got, ring)), 14, f"ring at {where}: {got}")
                    self.tap('.rr-room[data-seg="16"]')
                    time.sleep(0.25)
                    self.assertGreater(max(abs(a - b) for a, b in zip(self.ring_pixel(), ring)), 40, "gone when cleared")

    def test_unnamed_room_chips_are_full_contrast(self):
        fakes.seed_account()
        names = {k: v for k, v in fakes.ROOM_NAMES.items() if k != "9002"}
        self.map_page(scene(room_names=names))
        named, unnamed = self.driver.execute_script("""
            const st = s => { const c = getComputedStyle(document.querySelector(s)); return [c.color, c.fontStyle]; };
            return [st('.rr-room[data-seg="16"] .nm'), st('.rr-room[data-seg="17"] .nm')];""")
        self.assertIn("un", self.css('.rr-room[data-seg="17"]').get_attribute("class").split())
        self.assertRegex(self.css('.rr-room[data-seg="17"] .nm').get_attribute("textContent"), r"^Unnamed room\u00a0\d+$")
        self.assertEqual(unnamed[0], named[0], "the same full-contrast text as a named room")
        self.assertEqual(unnamed[1], "italic")
        self.tap('.rr-room[data-seg="17"]')
        self.assertEqual(self.pressed(), {17}, "and it can be chosen")

    def test_a_state_that_unproves_the_drawing_stops_taps_before_the_new_map_arrives(self):
        # The binding stays; only the drawing loses its proof (say the map
        # refresh ran across a Wi-Fi drop). The map reply is held back: taps
        # and the tap hint stop with the state reply, the list still works,
        # and taps come back only when a proven drawing is on screen.
        fakes.seed_account()
        conn = scene()
        self.map_page(conn)
        self.assertTrue(self.tap_ok())
        self.assertTrue(self.driver.find_elements("css selector", ".rr-mapcard .hint"))
        self.driver.execute_script("""
            window.__held = []; const real = window.fetch;
            window.fetch = (url, opts) => /api\\/map/.test(String(url)) && window.__holdMap
              ? new Promise(done => window.__held.push(() => real(url, opts).then(done))) : real(url, opts);
            window.__holdMap = true;""")
        proven = conn._map
        conn._map = dataclasses.replace(proven, bind=None)
        self.poll_now()
        self.until(lambda d: not self.tap_ok(), "taps off with the state reply")
        self.until(lambda d: d.execute_script("return window.__held.length") >= 1, "the new map held back")
        self.assertTrue(self.driver.execute_script("return window.bdhRoborock.mapCurrent()"), "the old drawing still shown")
        self.assertFalse(self.driver.find_elements("css selector", ".rr-mapcard .hint"))
        self.show_map()
        x, y = self.centre_of(17)
        self.click_at(x, y)
        self.assertEqual(self.pressed(), set(), "a tap on the old drawing chooses nothing")
        self.tap('.rr-room[data-seg="16"]')
        self.assertEqual(self.pressed(), {16}, "the list still works")
        self.tap('.rr-room[data-seg="16"]')
        # The unproven drawing arrives: still no taps.
        self.driver.execute_script("window.__holdMap = false; window.__held.forEach(f => f());")
        time.sleep(0.6)
        self.assertFalse(self.tap_ok())
        # Proven again: taps are back once that drawing is the one on screen.
        conn._map = proven
        self.poll_now()
        self.until(lambda d: self.tap_ok(), "taps back on a proven drawing")
        self.show_map()
        x, y = self.centre_of(17)
        self.click_at(x, y)
        self.assertEqual(self.pressed(), {17})

    # The voice "show" page opens inside the hub's alert overlay: an iframe
    # min(78vw, 1100px) wide at 16:9, so about 1098x618 on the 1920x1080
    # screen. Room chips must fit there as well as on the full screen.
    REAL_SIZES = ((1098, 618), (1280, 800), (1920, 1080), (390, 844))
    LONG_NAMES = {"9001": "Studio North Annex", "9002": "Pantry Corner area",
                  "9003": "Gallery Reading Nook", "9004": "Atrium"}

    CHIP_FIT = r"""
    const hit = (a, b) => a.left < b.right - 1 && a.right > b.left + 1 && a.top < b.bottom - 1 && a.bottom > b.top + 1;
    const out = [];
    for (const chip of document.querySelectorAll('.rr-room')) {
      const nm = chip.querySelector('.nm'); if (!nm) continue;
      const name = nm.textContent.trim(), c = chip.getBoundingClientRect(), n = nm.getBoundingClientRect();
      const lines = Math.round(n.height / parseFloat(getComputedStyle(nm).lineHeight));
      if (nm.scrollWidth > nm.clientWidth + 1 || nm.scrollHeight > nm.clientHeight + 1) out.push(name + ': name clipped');
      if (n.width < 40) out.push(name + ': name squeezed to ' + Math.round(n.width) + 'px');
      if (lines > 2) out.push(name + ': ' + lines + ' lines');
      if (n.left < c.left - 1 || n.right > c.right + 1) out.push(name + ': name outside its chip');
      for (const o of chip.querySelectorAll('.tag, .ck, .sw'))
        if (hit(n, o.getBoundingClientRect())) out.push(name + ': name under ' + (o.textContent.trim() || o.className));
      const card = chip.closest('.rr-card');
      if (card) { const k = card.getBoundingClientRect(); if (c.right > k.right + 1 || c.left < k.left - 1) out.push(name + ': chip outside its card'); }
    }
    const h = document.querySelector('.rr-core .rr-h h2');
    if (h && (h.scrollWidth > h.clientWidth + 1 || h.scrollHeight > h.clientHeight + 1)) out.push('heading clipped: ' + h.textContent);
    return out;
    """

    def test_room_chips_fit_at_real_widths_including_the_voice_popup(self):
        if not self.lan:
            self.skipTest("needs a configured app with the LAN grant")
        fakes.seed_account()
        names = dict(self.LONG_NAMES)
        cases = (
            ("cleaning", scene(status=status(5, 70, in_cleaning=1), room_names=names,
                               job=job([16, 17, 18, 19], seen=[16], now=17)), ".rr-room.job .tag.next"),
            ("paused", scene(status=status(10, 77, in_cleaning=2), room_names=names,
                             job=job([17, 18], now=17)), ".rr-room.job"),
            ("docked", scene(room_names=names), ".rr-room"),
        )
        for label, conn, ready in cases:
            connection.set_manager(conn)
            for width, height in self.REAL_SIZES:
                if label == "docked" and width < 600:
                    continue   # the approved 2-column phone picker: see the existing wrap test
                self.size(width, height)
                self.driver.get(self.live_server_url + reverse("roborock_index"))
                self.until(lambda d: d.execute_script("return !!document.querySelector(arguments[0])", ready),
                           f"{ready} for {label} @{width}")
                time.sleep(0.3)
                bad = self.driver.execute_script(self.CHIP_FIT)
                self.assertEqual(bad, [], f"{label} @{width}x{height}")
                if SHOTS and label == "cleaning" and width in (1098, 1920):
                    pathlib.Path(SHOTS).mkdir(parents=True, exist_ok=True)
                    self.driver.save_screenshot(str(pathlib.Path(SHOTS) / f"voice-start-{width}.png"))

    def test_room_names_wrap_without_an_ellipsis_or_a_lone_number(self):
        fakes.seed_account()
        names = {k: v for k, v in fakes.ROOM_NAMES.items() if k != "9002"}
        conn = scene(room_names=names)
        for width, height in ((390, 844), (1280, 800), (1440, 900), (1680, 1050), (1920, 1080)):
            self.map_page(conn, width, height)
            rows = self.driver.execute_script("""
                return [...document.querySelectorAll('.rr-room .nm')].map(el => {
                  const node = el.firstChild, text = node.textContent, r = document.createRange();
                  const tops = [];
                  for (let i = 0; i < text.length; i++) {
                    if (/\\s/.test(text[i])) continue;
                    r.setStart(node, i); r.setEnd(node, i + 1);
                    const top = Math.round(r.getClientRects()[0].top);
                    if (!tops.length || Math.abs(tops[tops.length - 1][0] - top) > 3) tops.push([top, '']);
                    tops[tops.length - 1][1] += text[i];
                  }
                  const cs = getComputedStyle(el);
                  return {name: text, lines: tops.map(t => t[1]), clipped: el.scrollHeight > el.clientHeight + 1,
                          overflow: cs.textOverflow, clamp: cs.webkitLineClamp};
                });""")
            self.assertTrue(any(r["name"].startswith("Unnamed") for r in rows))
            for row in rows:
                where = f"{row['name']!r} @{width}: {row['lines']}"
                self.assertLessEqual(len(row["lines"]), 2, where)
                self.assertFalse(row["clipped"], where)
                self.assertNotEqual(row["overflow"], "ellipsis", where)
                self.assertIn(row["clamp"], ("none", "", None), where)
                self.assertFalse(any(line.isdigit() for line in row["lines"]), f"a line with only the number: {where}")

    def label_boxes(self):
        return self.driver.execute_script("""
            const out = {};
            for (const t of document.querySelectorAll('svg.rr-map text')) {
              const seg = t.dataset.seg, b = t.getBoundingClientRect();
              let room = null;
              for (const p of document.querySelectorAll('svg.rr-map .rr-draw path.room[data-seg="' + seg + '"]')) {
                const q = p.getBoundingClientRect();
                room = room ? [Math.min(room[0], q.left), Math.min(room[1], q.top), Math.max(room[2], q.right), Math.max(room[3], q.bottom)]
                            : [q.left, q.top, q.right, q.bottom];
              }
              out[seg] = {text: t.textContent, lines: t.querySelectorAll('tspan').length || 1,
                          box: [b.left, b.top, b.right, b.bottom], room: room};
            }
            return out;""")

    def test_map_labels_fit_their_room_or_yield(self):
        fakes.seed_account()
        names = {k: v for k, v in fakes.ROOM_NAMES.items() if k != "9002"}
        conn = scene(room_names=names)
        wrapped = []
        for width, height in SIZES:
            for turn in (0, 90):
                self.map_page(conn, width, height, query=f"?rot={turn}")
                labels = self.label_boxes()
                self.assertTrue(labels, "some labels drawn")
                for seg, lab in labels.items():
                    where = f"{lab['text']!r} at {turn}° @{width}"
                    self.assertGreaterEqual(lab["box"][0], lab["room"][0] - 1, f"runs out of its room on the left: {where}")
                    self.assertLessEqual(lab["box"][2], lab["room"][2] + 1, f"runs out of its room on the right: {where}")
                    if lab["lines"] > 1:
                        wrapped.append(where)
                        lines = self.driver.execute_script(
                            "return [...document.querySelectorAll('svg.rr-map text[data-seg=\"' + arguments[0] + '\"] tspan')]"
                            ".map(t => t.textContent)", seg)
                        self.assertEqual(len(lines), 2, where)
                        self.assertFalse(any(line.isdigit() for line in lines), f"a lone number: {where}")
                        self.assertTrue(lines[1].endswith("\u00a02") or not lines[1].startswith("2"), where)
                    boxes = [l["box"] for s, l in labels.items() if s != seg]
                    for o in boxes:
                        b = lab["box"]
                        self.assertFalse(b[0] < o[2] - 1 and b[2] > o[0] + 1 and b[1] < o[3] - 1 and b[3] > o[1] + 1,
                                         f"labels overlap: {where}")
        self.assertTrue(wrapped, "a label too wide for its room wraps somewhere")

    # ---- 0.3: stuck marker and the last clean (issue #11) ------------------------

    WALL_OVERLAY_PHONE = ((1920, 1080), (1098, 618), (390, 844))

    def stuck_scene(self, current=True, error=8, **extra):
        """In error since 5 min ago; the drawing was asked for after (current) or before it began."""
        import dataclasses
        from types import SimpleNamespace

        start = time.time() - 300
        conn = scene(status=status(12, 62, error_code=error, in_cleaning=1), job=None, **extra)
        conn.watcher = SimpleNamespace(episode={"start": start, "error": error})
        conn._map = dataclasses.replace(conn._map, asked=start + (5 if current else -5), made=conn.binding.add_time)
        return conn

    MARKER = """
        const g = document.querySelector('svg.rr-map g.stuck');
        if (!g) return null;
        const d = el => el ? Math.round(el.getBoundingClientRect().width * 10) / 10 : null;
        const anim = el => el ? getComputedStyle(el).animationName : null;
        const map = document.getElementById('map'), core = document.querySelector('.rr-col');
        return {cls: g.getAttribute('class'), edge: d(g.querySelector('.edge-w')), hollow: d(g.querySelector('.hollow')),
                pulse: anim(g.querySelector('.pulse')), core: anim(g.querySelector('.core')),
                legend: [...document.querySelectorAll('.rr-legend span')].map(s => s.textContent.trim()),
                mapAbove: !!(map && core && map.getBoundingClientRect().top < core.getBoundingClientRect().top),
                noteAbove: (() => { const n = document.querySelector('.rr-note.bad');
                  return !!(n && map && n.getBoundingClientRect().bottom <= map.getBoundingClientRect().top); })(),
                note: (document.querySelector('.rr-note.bad') || {}).textContent || '',
                pills: [...document.querySelectorAll('.rr-stitle .rr-pill')].map(s => s.textContent.trim()),
                facts: (document.querySelector('.rr-strip .rr-facts') || {}).textContent || ''};"""

    def test_stuck_marker_screens(self):
        fakes.seed_account()
        drawn = "return !!document.querySelector('svg.rr-map g.stuck')"
        here = fakes.ROOM_NAMES["9003"]          # the synthetic robot is drawn in segment 18
        self.app("stuck", self.stuck_scene(), "stuck in " + here, ready=drawn, sizes=self.WALL_OVERLAY_PHONE)
        for width, height in self.WALL_OVERLAY_PHONE:
            self.size(width, height)
            self.driver.get(self.live_server_url + reverse("roborock_index"))
            self.until(lambda d: d.execute_script(drawn), f"marker @{width}")
            m = self.driver.execute_script(self.MARKER)
            self.assertIn("current", m["cls"], width)
            self.assertAlmostEqual(m["edge"], 26 if width < 600 else 32, delta=1, msg=f"marker size @{width}")
            self.assertEqual((m["pulse"], m["core"]), ("rr-pulse", "rr-core"), f"animated @{width}")
            self.assertIn("Stuck here", m["legend"])
            self.assertEqual(m["mapAbove"], width <= 1100, f"the map sits high @{width}")
            self.assertTrue(m["noteAbove"], f"header, then the red note, then the map @{width}")
            self.assertTrue(m["note"].startswith("Once the robot is free"), m["note"])
            self.assertEqual(m["pills"], [], "the title says Stuck: no state pill")
            self.assertNotIn("battery", m["facts"].lower(), "the battery is in its own pill")
        # Last known: the drawing was asked for before the error began.
        self.app("stuck-lastknown", self.stuck_scene(current=False), "finding where it stopped", ready=drawn,
                 sizes=self.WALL_OVERLAY_PHONE)
        m = self.driver.execute_script(self.MARKER)
        self.assertIn("lastknown", m["cls"])
        self.assertIn("Last known position", m["legend"])
        self.assertNotIn("stuck in", self.css("#rr").text.lower(), "no room named from an old drawing")
        # Another error: "Needs help: <reason>", same marker.
        self.app("needshelp", self.stuck_scene(error=5), "needs help in " + here, ready=drawn,
                 sizes=self.WALL_OVERLAY_PHONE)
        m = self.driver.execute_script(self.MARKER)
        self.assertIn("Stopped here", m["legend"])
        self.assertTrue(m["note"].startswith("Clear hair or string from the main brush, then press"), m["note"])
        self.assertEqual(m["pills"], [])
        self.assertNotIn("main brush", m["facts"].lower(), "the fix hint is in the note, not the facts")
        # Reduced motion: no animation, a static ring.
        self.driver.execute_cdp_cmd("Emulation.setEmulatedMedia",
                                    {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]})
        self.addCleanup(self.driver.execute_cdp_cmd, "Emulation.setEmulatedMedia", {"features": []})
        self.app("stuck-reduced", self.stuck_scene(), "stuck in " + here, ready=drawn, sizes=self.WALL_OVERLAY_PHONE)
        m = self.driver.execute_script(self.MARKER)
        self.assertEqual((m["pulse"], m["core"]), ("none", "none"), "reduced motion stops both animations")
        self.driver.execute_cdp_cmd("Emulation.setEmulatedMedia", {"features": []})
        # Night.
        self.night()
        dark = "return document.body.classList.contains('theme-night') && " + drawn[7:]
        self.app("night-stuck", self.stuck_scene(), "stuck in " + here, ready=dark, sizes=self.WALL_OVERLAY_PHONE)
        self.assertEqual(self.driver.execute_script(self.MARKER)["pulse"], "rr-pulse-night")
        self.assertNoProblems()

    HOLD_MAP = """
        if (!window.__rrHeld) {
          const real = window.fetch;
          window.__rrHeld = []; window.__rrHold = true;
          window.fetch = function (u, o) {
            if (window.__rrHold && String(u).indexOf('/api/map') >= 0)
              return new Promise(res => window.__rrHeld.push(() => res(real(u, o))));
            return real(u, o);
          };
        }"""

    def test_a_new_error_drawing_on_its_way_never_marks_the_old_one_stuck_here(self):
        fakes.seed_account()
        marker = "const g = document.querySelector('svg.rr-map g.stuck'); return g && g.getAttribute('class');"
        self.size(1920, 1080)
        connection.set_manager(self.stuck_scene(current=False))
        self.driver.get(self.live_server_url + reverse("roborock_index"))
        self.until(lambda d: "lastknown" in (d.execute_script(marker) or ""), "the last-known marker")
        self.driver.execute_script(self.HOLD_MAP)
        # The robot reports a fresh drawing made after the error (other bytes, so a new key).
        connection.set_manager(self.stuck_scene(map_raw=fakes.ten_r_like(robot=(80, 10))))
        self.until(lambda d: d.execute_script("return window.__rrHeld.length > 0"), "the new map request")
        self.until(lambda d: "stuck in" in self.css("#rr").text.lower(), "the new state")
        time.sleep(0.5)
        self.assertIn("lastknown", self.driver.execute_script(marker), "old drawing, new state: not 'Stuck here'")
        self.assertNotIn("Stuck here", self.css(".rr-legend").text)
        self.driver.execute_script("window.__rrHold = false; window.__rrHeld.forEach(f => f());")
        self.until(lambda d: "current" in (d.execute_script(marker) or ""), "the current marker on the new drawing")
        self.assertIn("Stuck here", self.css(".rr-legend").text)

    def save_last(self, verdict="failed", acked=False):
        from bdh_roborock import history

        begin = int(time.time()) - 3 * 3600
        error, complete, finish = {"failed": (8, 0, 34), "stopped": (0, 0, 60), "completed": (0, 1, 56)}[verdict]
        rec = history.parse_record([{"begin": begin, "end": begin + 59 * 60, "duration": 3300, "area": 28_000_000,
                                     "error": error, "complete": complete, "finish_reason": finish,
                                     "start_type": 101, "map_flag": fakes.MAP_INDEX}])
        robot = store.duid_hash(fakes.CANARY["duid"])
        state = history._empty(robot)
        history.apply(state, rec, {"segs": [16, 17, 18], "hid": fakes.HEADER_ID, "stop": 17})
        if acked and state["failure"]:
            state["failure"]["acked"] = True
        history.save(state)
        return robot

    def last_scene(self, robot):
        import dataclasses

        from bdh_roborock import history

        conn = scene()
        conn._map = dataclasses.replace(conn._map, made=conn.binding.add_time)
        conn.watcher = history.Watcher(robot, None, time.time)
        return conn

    def test_last_clean_card_and_mark_as_seen(self):
        fakes.seed_account()
        robot = self.save_last()
        conn = self.last_scene(robot)
        self.app("last-failed", conn, "didn't finish: stuck in", sizes=self.WALL_OVERLAY_PHONE, scroll="#last")
        for verdict in ("completed", "stopped"):
            robot = self.save_last(verdict)
            self.app(f"last-{verdict}", self.last_scene(robot), {"completed": "completed", "stopped": "stopped early"}[verdict],
                     scroll="#last")
        self.night()
        robot = self.save_last()
        self.app("night-last-failed", self.last_scene(robot), "mark as seen", scroll="#last")
        self.assertNoProblems()
        # Mark as seen: one tap, the button goes and the hub tile goes back to normal.
        from bdh_roborock import history, homepage

        self.size(390, 844)
        connection.set_manager(self.last_scene(robot))
        self.driver.get(self.live_server_url + reverse("roborock_index") + "?show=last")
        self.until(lambda d: d.execute_script("return !!document.querySelector('[data-seen]')"), "Mark as seen")
        box = self.driver.execute_script("const b = document.querySelector('[data-seen]').getBoundingClientRect();"
                                         "return [b.width, b.height, b.top, innerHeight];")
        self.assertGreaterEqual(box[1], 48)
        self.assertLess(box[2], box[3], "?show=last brings the card into view")
        self.assertIn("didn't finish", homepage.status().text)
        self.tap("[data-seen]")
        self.until(lambda d: not d.execute_script("return !!document.querySelector('[data-seen]')"), "button gone")
        self.assertTrue(history.peek(robot)["failure"]["acked"])
        self.assertNotIn("didn't finish", homepage.status().text)
        self.assertIn("didn't finish", self.css("#last").text.lower(), "the card still says what happened")

    def test_map_screens(self):
        """Shots for the UX review: 0° and 90°, a tap selection, an unnamed area, an unmatched map."""
        fakes.seed_account()
        drawn = "return !!document.querySelector('svg.rr-map .rr-draw')"
        url = reverse("roborock_index")
        connection.set_manager(scene())
        self.screens("map-rot0", url + "?rot=0", "#rr", "docked", ready=drawn, scroll=".rr-mapcard")
        self.screens("map-rot90", url + "?rot=90", "#rr", "docked", ready=drawn, scroll=".rr-mapcard")
        mapping = {seg: iot for seg, iot, _ in fakes.MAPPING if seg != 20}
        connection.set_manager(scene(mapping=mapping, areas_listed={20: "-1"}))
        self.screens("map-area", url, "#rr", "not a room", ready=drawn, scroll=".rr-mapcard")
        connection.set_manager(scene(areas_listed={17: "9003"}))
        self.screens("map-unmatched", url, "#rr", "doesn't match", ready=drawn, scroll=".rr-mapcard")
        conn = scene()
        for width, height in SIZES:
            for turn in (0, 90):
                self.map_page(conn, width, height, query=f"?rot={turn}")
                x, y = self.centre_of(17)
                self.click_at(x, y)
                self.assertEqual(self.pressed(), {17})
                small = self.driver.execute_script(SMALL, "#rr")
                if small:
                    self.problems.append(f"map-tap @{width}: controls under 48 px: {small}")
                if SHOTS:
                    self.driver.save_screenshot(str(pathlib.Path(SHOTS) / f"map-tap{turn}-{width}.png"))
        # An unnamed room's chip (full-contrast italic), chosen on the map.
        names = {k: v for k, v in fakes.ROOM_NAMES.items() if k != "9002"}
        unnamed = scene(room_names=names)
        for width, height in SIZES + ((1440, 900),):
            self.map_page(unnamed, width, height, query="?rot=0")
            x, y = self.centre_of(17)
            self.click_at(x, y)
            self.assertEqual(self.pressed(), {17})
            if SHOTS:
                self.driver.save_screenshot(str(pathlib.Path(SHOTS) / f"map-unnamed-{width}.png"))
        self.map_page(scene(), 1440, 900, query="?rot=90")
        if SHOTS:
            self.driver.save_screenshot(str(pathlib.Path(SHOTS) / "map-rot90-1440.png"))
        # Night: a room chosen on the map (warm-white ring).
        self.night()
        for width, height in SIZES:
            self.map_page(conn, width, height, query="?rot=0")
            self.assertTrue(self.driver.execute_script("return document.body.classList.contains('theme-night')"))
            x, y = self.centre_of(17)
            self.click_at(x, y)
            self.assertEqual(self.pressed(), {17})
            if SHOTS:
                self.driver.save_screenshot(str(pathlib.Path(SHOTS) / f"night-map-sel-{width}.png"))
        self.assertNoProblems()

    # ---- only documented replies count ----------------------------------------

    def test_reply_decoding(self):
        fakes.seed_account()
        self.open_page(scene())
        cases = [
            (200, {"result": "ok", "reason": None}, "ok"),
            (200, {"result": "maybe", "reason": "no_reply"}, "maybe"),
            (200, {"result": "not_sent", "reason": "busy"}, "not_sent"),
            (400, {"result": "not_sent", "reason": "bad_request"}, "not_sent"),
            (500, {"result": "ok", "reason": None}, "maybe"),
            (502, {"result": "ok"}, "maybe"),
            (200, {"result": "ok", "reason": "busy"}, "maybe"),
            (200, {"result": "ok"}, "maybe"),
            (200, {"result": "done", "reason": None}, "maybe"),
            (200, {"result": "not_sent"}, "maybe"),
            (200, {"result": "not_sent", "reason": ""}, "maybe"),
            (200, {"result": "maybe", "reason": 5}, "maybe"),
            (403, {"result": "not_sent", "reason": "csrf"}, "maybe"),
            (400, {"result": "ok", "reason": None}, "maybe"),
            (400, {"result": "maybe", "reason": "x"}, "maybe"),
            (200, ["ok"], "maybe"),
            (200, None, "maybe"),
            (200, "ok", "maybe"),
        ]
        for status_code, body, want in cases:
            got = self.driver.execute_script(
                "const r = window.bdhRoborock.decode(arguments[0], arguments[1]);"
                "return [r.result, window.bdhRoborock.outcome(r, '').state];", status_code, body)
            self.assertEqual(got[0], want, (status_code, body))
            self.assertEqual(got[1], {"ok": "ok", "maybe": "maybe", "not_sent": "err"}[want], (status_code, body))
        for result in ("done", None, "", "OK"):
            state = self.driver.execute_script("return window.bdhRoborock.outcome({result: arguments[0]}, '').state",
                                               result)
            self.assertEqual(state, "maybe", result)

    def test_a_contradictory_reply_after_a_real_send_is_not_confirmed(self):
        fakes.seed_account()
        conn = scene()
        self.open_page(conn)
        # The request reaches the server (and the robot); the answer that comes
        # back is a 502 claiming success.
        self.driver.execute_script("""
            const real = window.fetch;
            window.fetch = (url, opts) => /api\\/command/.test(String(url))
              ? real(url, opts).then(() => new Response('{"result": "ok"}', {status: 502,
                  headers: {'Content-Type': 'application/json'}}))
              : real(url, opts);""")
        self.choose(17)
        self.press("#clean-hold")
        time.sleep(3.6)
        self.release()
        self.until(lambda d: "not confirmed" in self.css("#clean-hold").text.lower(), "not confirmed on the hold")
        self.assertEqual(len(conn.commands), 1)

    def test_admin_screens(self):
        self.login_admin()
        self.app("admin-signedout", None, "sign in")
        fakes.seed_account(revoked=int(time.time()))
        self.app("reauth", scene(), "sign in again")
        self.assertNoProblems()

    # ---- 0.4: History (issue #15) -----------------------------------------------

    def history_map(self, segs, robot):
        """A run's own map: today's plan, the rooms it covered and a path ending at ``robot``."""
        import struct

        from bdh_roborock import history, masks

        def mm(px, py, height=60, left=200, top=180):
            return ((px + left) * masks.MM_PER_PIXEL, (height - py + top) * masks.MM_PER_PIXEL)

        points = [mm(12, 10), mm(50, 10), mm(50, 20), mm(80, 20), mm(80, 45), mm(30, 45), robot and mm(*robot)]
        points = [p for p in points if p]
        path = fakes.block(3, b"".join(struct.pack("<HH", x, y) for x, y in points),
                           struct.pack("<III", len(points), 4, 0))
        rooms = fakes.block(11, bytes(segs), struct.pack("<I", len(segs)))
        raw = fakes.ten_r_like(robot=robot or (12, 10), extra=[rooms, path])
        return history.parse_record_map(raw)

    def seed_runs(self, failed_begin=None):
        """Runs on today's map over three days: failed, by Routine, by voice, by hand, an old map, no map.

        The failed run is the same run as :meth:`save_last`'s card (times, area, stuck in segment 17).
        """
        from bdh_roborock import history, runs
        from bdh_roborock.models import Run, Sent

        link, robot, now = runs.ensure_link(), store.duid_hash(fakes.CANARY["duid"]), int(time.time())
        failed_begin = failed_begin or now - 3 * 3600

        def run(begin, verdict, start_type, segs, minutes=40, error=0, robot_at=None, **extra):
            rmap = self.history_map(segs, robot_at) if segs else None
            fields = {"end": begin + minutes * 60, "duration": minutes * 60 - 120, "area": minutes * 700_000}
            if rmap:
                fields.update(segs=rmap["segs"], stop=rmap["stop"], hid=rmap["hid"], drawing=rmap["drawing"], map="kept")
            fields.update(extra)
            Run.objects.create(robot=robot, link=link, begin=begin, error=error,
                               complete=int(verdict == history.COMPLETED), start_type=start_type,
                               map_flag=fakes.MAP_INDEX, verdict=verdict, **fields)

        run(failed_begin, history.FAILED, 101, [16, 17, 18], minutes=59, duration=3300, area=28_000_000, error=8,
            robot_at=(90, 15), routine="Morning clean")
        run(now - 26 * 3600, history.COMPLETED, 2, [16, 17, 18, 19, 20], minutes=62)
        Sent.objects.create(robot=robot, link=link, via=Sent.VOICE, ran_at=now - 26 * 3600 + 20)
        run(now - 30 * 3600, history.STOPPED, 2, [19], minutes=9, robot_at=(90, 45))
        run(now - 50 * 3600, history.COMPLETED, 101, [16, 17], hid=fakes.HEADER_ID + 1, routine="Morning clean")
        run(now - 54 * 3600, history.COMPLETED, 2, None, map="failed")
        return failed_begin

    def history_scene(self, **extra):
        import dataclasses

        from types import SimpleNamespace

        conn = scene(**extra)
        conn._map = dataclasses.replace(conn._map, made=conn.binding.add_time)   # the runs' map is today's
        ok_at = time.time() - 120                                                # the last refresh
        conn.history_job = SimpleNamespace(view=lambda: {"running": False, "result": "ok", "ok_at": ok_at})
        return conn

    def open_history(self, width, height, query=""):
        self.size(width, height)
        self.driver.get("about:blank")
        self.driver.get(self.live_server_url + reverse("roborock_index") + query + "#history")

    ROWS = "return [...document.querySelectorAll('#rr-hist .rr-hrow:not(.sk)')].map(r => r.innerText.replace(/\\s+/g, ' '))"

    def test_history_screens(self):
        """Shots for the UX review: list, detail with the map, states, night; tabs at every size."""
        fakes.seed_account()
        listed = "return document.querySelectorAll('#rr-hist .rr-hrow:not(.sk)').length >= 5"
        url = reverse("roborock_index") + "#history"
        connection.set_manager(self.history_scene())
        self.seed_runs()
        widths = ((1920, 1080), (1440, 900), (1280, 800), (390, 844))   # desktop widths in between too
        self.screens("history", url, "#rr-hist", "last 2 weeks", ready=listed, sizes=widths)
        rows = self.driver.execute_script(self.ROWS)
        self.assertEqual(len(rows), 5, rows)
        self.assertIn("Didn't finish: stuck in " + fakes.ROOM_NAMES["9002"], rows[0])
        self.assertIn("Morning clean", rows[0])
        self.assertIn("By voice", rows[1])
        self.assertIn("Started by hand", rows[2])
        self.assertIn("names unavailable", rows[3])
        self.assertIn("Rooms not recorded", rows[4])
        self.assertNotIn("Studio", " ".join(rows[3:]), "an old map names nothing")
        upd = self.driver.execute_script("const u = document.querySelector('.rr-hsub .upd'); return u && [u.textContent, u.className]")
        self.assertTrue(upd and upd[0].startswith("Updated "), upd)
        self.assertNotIn("warn", upd[1], "muted when the last refresh worked")
        # The failed run open: side by side on the wall, inline on a phone; the map has the path and the end.
        drawn = "return !!document.querySelector('#rr-hist svg.rr-hmap .rr-path')"

        def open_first(width):
            # Wide: the newest run is open already (side by side); a phone opens nothing by itself.
            self.until(lambda d: d.execute_script("return document.querySelectorAll('#rr-hist .rr-hrow').length > 0"),
                       f"rows @{width}")
            opened = self.driver.execute_script("return !!document.querySelector('#rr-hist .rr-hrow.open.failed')")
            self.assertEqual(opened, width >= 1280, f"newest run open by default only side by side @{width}")
            self.tap("#rr-hist .rr-hrow.failed")
            self.until(lambda d: d.execute_script(drawn), f"the run's map @{width}")
            self.assertTrue(self.driver.execute_script("return !!document.querySelector('#rr-hist .rr-hrow.open.failed')"),
                            f"tapping the open run keeps it open @{width}")
            mark = self.driver.execute_script(
                "const w = el => el ? Math.round(el.getBoundingClientRect().width * 10) / 10 : null;"
                "return [w(document.querySelector('.rr-hmap .rr-end .ew')), w(document.querySelector('.rr-hmap .dock rect'))]")
            self.assertAlmostEqual(mark[0], 26 if width < 600 else 32, delta=1, msg=f"run-map marker size @{width}")
            self.assertAlmostEqual(mark[1], 27, delta=1, msg=f"dock as on Clean @{width}")
            side = self.driver.execute_script("return !!document.querySelector('.rr-hdet.side')")
            self.assertEqual(side, width >= 1280, f"detail beside the list only on a wide screen @{width}")
            swatch = self.driver.execute_script(
                "const l = document.querySelector('.rr-chips li'), b = l.getBoundingClientRect(),"
                " s = l.querySelector('i').getBoundingClientRect(); return [s.height, s.top >= b.top, s.right < b.left + 40];")
            self.assertEqual(swatch, [24, True, True], f"a chip is a pill with its swatch beside the name @{width}")
            self.driver.execute_script("document.querySelector('.rr-hdet').scrollIntoView({block:'start'})")

        self.screens("history-failed", url, "#rr-hist", "last 2 weeks", ready=listed, after=open_first, sizes=widths)
        self.assertIn("Stopped here", self.css(".rr-hdet").text)
        # Tabs: on the wall and the phone, never in the voice pop-up.
        for width, height in SIZES:
            self.open_history(width, height)
            self.until(lambda d: d.execute_script(listed), f"history @{width}")
            tab = self.driver.execute_script(
                "const t = document.querySelector('.rr-tab[data-tab=history]'), b = t.getBoundingClientRect();"
                "return [t.getAttribute('aria-current'), b.width, b.height, document.getElementById('rr-main').hidden];")
            self.assertEqual(tab[0], "page")
            self.assertGreaterEqual(min(tab[1], tab[2]), 48)
            self.assertTrue(tab[3], "the Clean view is hidden on History")
        self.screens("history-overlay", reverse("roborock_index") + "?view=overlay#history", "#rr", "docked",
                     sizes=((1098, 618),))
        self.assertFalse(self.driver.execute_script("return !!document.querySelector('.rr-tabs, #rr-hist')"),
                         "no tabs or History in the pop-up")
        # States.
        from types import SimpleNamespace

        from bdh_roborock.models import Run, Sent

        Run.objects.all().delete()
        Sent.objects.all().delete()   # else the next seed's voice start fits twice and is left unlabelled
        self.screens("history-empty", url, "#rr-hist", "no cleans in the last 2 weeks")
        conn = self.history_scene()
        conn.history_job = SimpleNamespace(view=lambda: {"running": True, "result": None, "ok_at": None})
        connection.set_manager(conn)
        self.screens("history-loading", url, "#rr-hist", "getting runs from the robot",
                     ready="return !!document.querySelector('.rr-hrefresh[disabled][aria-label=\"Checking for new runs\"]')")
        conn.history_job = SimpleNamespace(view=lambda: {"running": False, "result": "error", "ok_at": None})
        self.screens("history-error", url, "#rr-hist", "couldn't get the run history")
        retry = self.driver.execute_script("const b = document.querySelector('#rr-hist .rr-retry'); return b && b.getBoundingClientRect().height")
        self.assertGreaterEqual(retry or 0, 48, "Try again is a 48 px button")
        self.seed_runs()
        conn.history_job = SimpleNamespace(view=lambda: {"running": False, "result": "error",
                                                         "ok_at": time.time() - 5400})
        self.screens("history-error-runs", url, "#rr-hist", "newer runs may be missing", ready=listed)
        self.assertIn("By voice", self.driver.execute_script(self.ROWS)[1])
        self.assertIn("warn", self.driver.execute_script("return document.querySelector('.rr-hsub .upd').className"))
        # The robot needs help: the Clean tab carries the red dot.
        connection.set_manager(self.history_scene(status=status(12, 55, error_code=8)))
        self.screens("history-needs-help", url, "#rr-hist", "last 2 weeks", ready=listed,
                     sizes=((1920, 1080), (390, 844)))
        self.assertTrue(self.driver.execute_script(
            "const d = document.querySelector('.rr-tab[data-tab=clean] .rr-dot'); return !!d && !d.hidden"))
        self.night()
        connection.set_manager(self.history_scene())
        self.screens("night-history-failed", url, "#rr-hist", "last 2 weeks", ready=listed, after=open_first)
        self.assertNoProblems()

    def test_history_link_on_the_last_clean_card_opens_that_run(self):
        fakes.seed_account()
        robot = self.save_last()
        conn = self.last_scene(robot)
        conn._map = self.history_scene()._map
        connection.set_manager(conn)
        from bdh_roborock import history

        self.seed_runs(failed_begin=history.peek(robot)["last"]["begin"])
        for width, height in ((1920, 1080), (390, 844)):
            self.size(width, height)
            self.driver.get(self.live_server_url + reverse("roborock_index"))
            self.until(lambda d: d.find_elements("css selector", ".rr-tohist"), f"History › @{width}")
            heights = self.driver.execute_script(
                "return ['.rr-tohist', '[data-seen]'].map(q => document.querySelector(q).getBoundingClientRect().height)")
            self.assertEqual(heights[0], heights[1], f"History › matches Mark as seen @{width}")
            self.driver.execute_script("document.querySelector('.rr-tohist').scrollIntoView({block:'center'})")
            self.tap(".rr-tohist")
            self.until(lambda d: d.execute_script("return location.hash") == "#history", "the History tab")
            self.until(lambda d: d.execute_script(
                "const r = document.querySelector('#rr-hist .rr-hrow.open'); return r && r.classList.contains('failed')"),
                f"the failed run open @{width}")
            # Back to Clean: the poll runs again and the card is there.
            self.tap(".rr-tab[data-tab=clean]")
            self.until(lambda d: not d.execute_script("return document.getElementById('rr-main').hidden"), "Clean")
        # The voice pop-up has the card but no way to History.
        self.size(1098, 618)
        self.driver.get(self.live_server_url + reverse("roborock_index") + "?view=overlay")
        self.until(lambda d: d.find_elements("css selector", "#last"), "the card in the pop-up")
        self.assertFalse(self.driver.execute_script(
            "const a = document.querySelector('.rr-tohist'); return !!a && a.offsetParent !== null"))

    # ---- 0.4.2: the dock needs attention (#23) -----------------------------------

    DOCK = """
        const c = document.getElementById('dock'), d = document.querySelector('.rr-tab[data-tab="clean"] .rr-dot');
        if (!c) return null;
        const r = c.getBoundingClientRect();
        return {rows: [...c.querySelectorAll('.rr-dlist li b')].map(b => b.textContent.trim()),
                foot: (c.querySelector('.rr-dfoot') || {}).textContent || '',
                buttons: c.querySelectorAll('button, a, [data-act]').length,
                dot: !!d && !d.hidden, amber: !!d && d.classList.contains('amber'),
                sub: (document.querySelector('.rr-strip') || {}).textContent || '',
                indent: Math.max(0, ...[...c.querySelectorAll('.rr-dlist li')].map(li =>
                    li.querySelector('b').getBoundingClientRect().left - li.parentNode.getBoundingClientRect().left)),
                scrolled: Math.max(scrollY, ...[...document.querySelectorAll('.rr-pg')].map(p => p.scrollTop)),
                head: (document.querySelector('.rr-strip') || c).getBoundingClientRect().bottom,
                top: r.top, bottom: r.bottom, right: r.right, width: innerWidth, height: innerHeight};"""

    def dock_scene(self, state=100, battery=100, status_at=None, **extra):
        """Docked, with dock fields; tonight's 1 AM Routine saved (any age counts)."""
        from bdh_roborock import history

        history.save_sched(store.duid_hash(fakes.CANARY["duid"]), {
            "at": int(time.time()), "starts": [{"tz": None, "h": 1, "m": 0, "days": list(range(7))}]})
        if status_at is None:
            return scene(status=status(state, battery, **extra))
        return scene(status=status(state, battery, **extra), status_at=status_at)

    def test_dock_screens(self):
        fakes.seed_account()
        card = "return !!document.getElementById('dock')"
        sizes = self.WALL_OVERLAY_PHONE
        self.app("dock-1", self.dock_scene(dss=2216, dock_error_status=39), "dock needs attention",
                 ready=card, sizes=sizes)
        d = self.driver.execute_script(self.DOCK)
        self.assertEqual(d["rows"], ["Dirty-water tank full"])
        self.assertIn("clean at 1:00 AM won't start until this is fixed.", d["foot"])
        self.assertIn("Charged, but the dock needs attention", d["sub"])
        self.assertEqual(d["buttons"], 0, "nothing to press on the card")
        self.assertTrue(d["dot"] and d["amber"], "the Clean tab's dot is amber")
        self.app("dock-2", self.dock_scene(dss=2196), "dock needs attention", ready=card, sizes=sizes)
        d = self.driver.execute_script(self.DOCK)
        self.assertEqual(d["rows"], ["Check the dirty-water tank", "Check the clean-water tank"])
        self.assertLessEqual(d["indent"], 1, "rows start at the card's left edge on the phone")
        # A normal open isn't scrolled (only ?show=dock scrolls): the header, then the card right under it.
        self.assertEqual(d["scrolled"], 0, "the page opens at the top")
        self.assertGreaterEqual(d["top"], d["head"])
        self.assertLess(d["top"] - d["head"], 40, "the card sits directly under the header")
        # Three rows, one attention-only (a long card on the phone).
        bag = (2196 & ~(0b11 << 6)) | (1 << 6)
        self.app("dock-3", self.dock_scene(8, 64, dss=bag, dock_error_status=39), "dock needs attention",
                 ready=card, sizes=sizes)
        self.assertEqual(self.driver.execute_script(self.DOCK)["rows"],
                         ["Dirty-water tank full", "Check the clean-water tank", "Check the dust bag"])
        self.assertIn("Charging, but the dock needs attention", self.driver.execute_script(self.DOCK)["sub"])
        # Attention-only: the footer says it clears by itself, the header stays "ready".
        self.app("dock-attention", self.dock_scene(dss=(2216 & ~(0b11 << 6)) | (1 << 6)), "dock needs attention",
                 ready=card, sizes=sizes)
        d = self.driver.execute_script(self.DOCK)
        self.assertEqual(d["foot"], ui.DOCK_FOOTER_CLEARS)
        self.assertIn("Charged and ready", d["sub"])
        # In error on the dock: red wins the dot, the dock card waits under the red note.
        self.app("dock-error", self.dock_scene(12, 90, error_code=5, charge_status=1, dss=2196), "needs help",
                 ready=card, sizes=sizes)
        d = self.driver.execute_script(self.DOCK)
        self.assertTrue(d["dot"])
        self.assertFalse(d["amber"], "red wins")
        self.assertNotIn("Send home", self.css(".rr-note.bad").text, "on the dock, Send home means nothing")
        # The voice pop-up: the footer only when it names a time.
        url = reverse("roborock_index") + "?view=overlay"
        connection.set_manager(self.dock_scene(dss=2196))
        self.screens("dock-2-overlay", url, "#rr", "dock needs attention", ready=card, sizes=((1098, 618),))
        d = self.driver.execute_script(self.DOCK)
        self.assertLessEqual(d["bottom"], d["height"], "the card fits the pop-up without scrolling")
        connection.set_manager(self.dock_scene(dss=(2216 & ~(0b11 << 6)) | (1 << 6)))
        self.screens("dock-attention-overlay", url, "#rr", "dock needs attention", ready=card, sizes=((1098, 618),))
        self.assertEqual(self.driver.execute_script(self.DOCK)["foot"], "", "no untimed footer in the pop-up")
        # Night.
        self.night()
        dark = "return document.body.classList.contains('theme-night') && !!document.getElementById('dock')"
        self.app("night-dock-2", self.dock_scene(dss=2196), "dock needs attention", ready=dark,
                 sizes=sizes)
        self.app("night-dock-error", self.dock_scene(12, 90, error_code=5, charge_status=1, dss=2196), "needs help",
                 ready=dark, sizes=sizes)
        self.assertNoProblems()

    def test_dock_card_fits_every_width_and_clears_by_itself(self):
        fakes.seed_account()
        connection.set_manager(self.dock_scene(8, 64, dss=(2196 & ~(0b11 << 6)) | (1 << 6), dock_error_status=39))
        self.driver.get(self.live_server_url + reverse("roborock_index"))
        self.until(lambda d: d.execute_script("return !!document.getElementById('dock')"), "the dock card")
        for width in range(601, 1921, 53):
            self.size(width, 900)
            time.sleep(0.15)
            spill = self.driver.execute_script(OVERFLOW)
            d = self.driver.execute_script(self.DOCK)
            self.assertLessEqual(spill, 1, f"{width}px: {spill}px too wide")
            self.assertLessEqual(d["right"], width + 1, f"the card fits @{width}")
            self.assertLessEqual(d["indent"], 1, f"rows start at the card's left edge @{width}")
        # The dock sees the fix: the next poll drops the card and the dot, the header is "ready" again.
        self.size(1920, 1080)
        connection.set_manager(self.dock_scene(dss=2216, dock_error_status=0))
        self.until(lambda d: not d.execute_script("return !!document.getElementById('dock')"), "the card gone")
        self.until(lambda d: "charged and ready" in self.css(".rr-strip").text.lower(), "the header ready again")
        self.assertTrue(self.driver.execute_script(
            "return document.querySelector('.rr-tab[data-tab=\"clean\"] .rr-dot').hidden"))

    def test_show_dock_brings_the_card_into_view(self):
        fakes.seed_account()
        self.save_last()                    # a Last clean card above, so the dock card starts lower down
        connection.set_manager(self.dock_scene(dss=2196))
        self.size(390, 844)
        self.driver.get(self.live_server_url + reverse("roborock_index") + "?show=dock")
        self.until(lambda d: d.execute_script("return !!document.getElementById('dock')"), "the dock card")
        time.sleep(0.4)
        d = self.driver.execute_script(self.DOCK)
        self.assertGreaterEqual(d["top"], -1)
        self.assertLess(d["top"], d["height"] / 2, "?show=dock scrolls the card into view")

    def test_hub_tile(self):
        """The hub's own home page tile in every readiness state (#25; the hub draws it, from homepage.status)."""
        from django.core.cache import cache

        from bdh_roborock import history, homepage

        fakes.seed_account()
        self.login_admin()
        # The hub's quick bar reads its own setting, which the app's fake broker can't answer.
        try:
            from hub import quick
        except ImportError:
            self.skipTest("no hub home page here")
        bar = patch.object(quick, "prefs", return_value=quick.clean({}))
        bar.start()
        self.addCleanup(bar.stop)
        robot = store.duid_hash(fakes.CANARY["duid"])
        old = time.time() - 13 * 3600
        tile = "[data-plugin='roborock']"
        failed = history._empty(robot)
        failed["failure"] = {"at": int(time.time()) - 7200, "verdict": "failed", "acked": False}
        states = (
            ("tile-ready-next", lambda: self.dock_scene(dss=2216, dock_error_status=0), "Ready · Next clean\u00a0"),
            ("tile-ready-attention", lambda: self.dock_scene(dss=(2216 & ~(0b11 << 6)) | (1 << 6)),
             "Ready · Check the dust\u00a0bag"),
            ("tile-ready-attention-2",
             lambda: self.dock_scene(dss=(2216 & ~(0b11 << 6)) | (1 << 6), dock_error_status=42),
             "Ready · Dock needs 2\u00a0things"),
            ("tile-not-ready-1", lambda: self.dock_scene(dss=2216, dock_error_status=39),
             "Not ready · Dirty-water tank\u00a0full"),
            ("tile-not-ready-2", lambda: self.dock_scene(dss=2196), "Not ready · 2 dock\u00a0problems"),
            ("tile-help", lambda: self.dock_scene(12, 90, error_code=5, charge_status=1), "Needs help"),
            ("tile-off-dock", lambda: self.dock_scene(3, 80, dss=2216), "Off the dock · 80%"),
            ("tile-stale-docked", lambda: self.dock_scene(dss=2216, status_at=old), "Docked · checked\u00a0"),
            ("tile-stale-off", lambda: self.dock_scene(3, 80, dss=2216, status_at=old),
             "Last seen off the dock · checked\u00a0"),
            ("tile-last-failed", lambda: (history.save(failed), self.dock_scene(dss=2216))[1],
             "Last clean didn't finish"),
            ("tile-ready-plain", lambda: (history.save(history._empty(robot)),
                                          history.save_sched(robot, {"at": int(time.time()), "starts": []}),
                                          scene(status=status(100, 100, dss=2216)))[2], "Ready"),
        )
        for name, build, want in states:
            connection.set_manager(build())
            text = homepage.status().text
            self.assertTrue(text == want or (want.endswith("\u00a0") and text.startswith(want)), (name, text))
            cache.clear()                           # the hub keeps each tile's line for a minute
            self.size(1920, 1080)
            self.driver.get(self.live_server_url + "/")
            # textContent, not .text: WebDriver folds the no-break space that keeps "1:00 AM" on one line.
            self.until(lambda d, w=text: w in d.execute_script(
                "return Array.from(document.querySelectorAll(arguments[0])).map(e => e.textContent).join(' ')", tile),
                f"{text!r} on the hub tile")
            time.sleep(0.4)
            if SHOTS:
                pathlib.Path(SHOTS).mkdir(parents=True, exist_ok=True)
                if name in ("tile-ready-next", "tile-not-ready-2"):
                    self.driver.save_screenshot(str(pathlib.Path(SHOTS) / f"{name}-home-1920.png"))
                self.driver.find_element("css selector", tile).screenshot(str(pathlib.Path(SHOTS) / f"{name}.png"))
        # Night theme on the hub home page.
        self.night()
        connection.set_manager(self.dock_scene(dss=2196))
        cache.clear()
        self.driver.get(self.live_server_url + "/")
        self.until(lambda d: "Not ready" in " ".join(e.text for e in d.find_elements("css selector", tile)),
                   "the night tile")
        time.sleep(0.4)
        if SHOTS:
            self.driver.find_element("css selector", tile).screenshot(str(pathlib.Path(SHOTS) / "night-tile-not-ready-2.png"))


    def test_ready_header(self):
        """#25: the header's one echo of readiness, the next clean's time, charged and charging, day and night."""
        fakes.seed_account()
        sub = "return (document.querySelector('.rr-strip') || {}).innerText || ''"
        sizes = self.WALL_OVERLAY_PHONE
        self.app("header-ready", self.dock_scene(dss=2216, dock_error_status=0), "charged and ready for", sizes=sizes)
        self.assertIn("Charged and ready for 1:00 AM", self.driver.execute_script(sub))
        self.app("header-charging-ready", self.dock_scene(8, 64, dss=2216, dock_error_status=0), "ready for",
                 sizes=sizes)
        self.assertIn("Ready for 1:00 AM", self.driver.execute_script(sub))
        self.assertNotIn("Charging ·", self.driver.execute_script(sub), "the title already says it")
        self.night()
        self.app("night-header-ready", self.dock_scene(dss=2216, dock_error_status=0), "charged and ready for",
                 ready="return document.body.classList.contains('theme-night')", sizes=sizes)
        self.assertNoProblems()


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
    test_night_screens = test_docked_robot_is_drawn_on_the_dock = test_hold_results = None
    test_rooms_changing_during_a_hold_send_nothing = test_a_map_reply_for_an_older_drawing_is_dropped = None
    test_sign_out_asks_first = None
    test_relink_before_the_hold_sends_nothing = test_relink_during_the_hold_sends_nothing = None
    test_relink_the_page_has_not_seen_is_refused_by_the_server = None
    test_a_tap_drawn_for_the_old_link_sends_nothing = None
    test_changing_passes_during_the_hold_sends_nothing = None
    test_map_taps_select_the_same_chip_at_every_rotation = test_overlapping_discs_choose_nothing = None
    test_rotation_is_saved_on_the_hub_for_every_screen_and_a_preview_is_not = test_rotate_and_taps_work_when_storage_throws = None
    test_a_turn_kept_in_the_browser_moves_to_the_hub_once = None
    test_a_turn_the_hub_did_not_save_goes_back_and_is_never_moved_up_later = None
    test_quick_turns_are_saved_in_order_when_the_first_save_is_slow = None
    test_unproven_map_is_not_tappable = test_a_map_reply_checked_against_another_binding_gives_no_taps = None
    test_an_unnamed_area_says_why_it_cannot_be_chosen = test_an_unmatched_map_says_so_and_the_list_still_works = None
    test_a_room_erased_from_the_map_is_not_listed_and_the_map_taps = None
    test_map_screens = None
    test_a_state_that_unproves_the_drawing_stops_taps_before_the_new_map_arrives = None
    test_room_names_wrap_without_an_ellipsis_or_a_lone_number = test_map_labels_fit_their_room_or_yield = None
    test_a_late_state_reply_never_brings_taps_back = None
    test_a_restart_with_the_same_drawing_fetches_it_again_and_taps_come_back = None
    test_a_map_that_arrives_during_a_hold_is_not_hit_tested_until_drawn = None
    test_a_cold_start_shows_the_saved_map_at_once = None
    test_a_saved_map_from_yesterday_names_the_day = None
    test_the_chosen_room_has_a_white_ring_at_every_rotation = test_unnamed_room_chips_are_full_contrast = None
    test_reply_decoding = test_a_contradictory_reply_after_a_real_send_is_not_confirmed = None
    test_room_chips_fit_at_real_widths_including_the_voice_popup = None
    test_stuck_marker_screens = test_last_clean_card_and_mark_as_seen = None
    test_a_new_error_drawing_on_its_way_never_marks_the_old_one_stuck_here = None
    test_history_screens = test_history_link_on_the_last_clean_card_opens_that_run = None
    test_dock_screens = test_dock_card_fits_every_width_and_clears_by_itself = None
    test_show_dock_brings_the_card_into_view = test_hub_tile = test_ready_header = None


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

    def test_sign_out_asks_first(self):
        self.login_admin()
        fakes.seed_account()
        connection.set_manager(scene())
        for width, height in SIZES:
            self.size(width, height)
            self.driver.get(self.live_server_url + reverse("roborock_settings"))
            self.until(lambda d: d.find_elements("css selector", "#signout"), "sign out button")
            self.tap("#signout")
            self.until(lambda d: d.find_elements("css selector", ".bdh-sheet"), "the confirm sheet")
            time.sleep(0.4)
            if SHOTS:
                self.driver.save_screenshot(str(pathlib.Path(SHOTS) / f"settings-signout-confirm-{width}.png"))
            self.tap(".bdh-sheet-btns button:first-child")   # Cancel
            time.sleep(0.5)
            self.assertIsNotNone(store.user_data(), "Cancel keeps the sign-in")
        self.tap("#signout")
        self.until(lambda d: d.find_elements("css selector", ".bdh-sheet"), "the confirm sheet")
        self.tap(".bdh-sheet-btns button:last-child")       # Sign out
        self.until(lambda d: store.user_data() is None, "signed out")

    READY = """const c = document.querySelector('.rrs-ready'); if (!c) return null;
        const sw = c.querySelector('#rrs-warn'), seg = c.querySelector('.rrs-seg');
        const swr = sw && sw.closest('.hst-tog').getBoundingClientRect(), lr = c.querySelector('.rrs-sw .lbl');
        return {text: c.innerText, warn: sw ? sw.checked : null,
                on: [...c.querySelectorAll('.rrs-seg button.on')].map(b => b.dataset.mode),
                disabled: [...c.querySelectorAll('.rrs-seg button')].map(b => b.disabled),
                time: (c.querySelector('#rrs-at') || {}).value || null,
                switchRight: swr ? swr.right : 0, switchTop: swr ? swr.top : 0,
                labelTop: lr ? lr.getBoundingClientRect().top : 0, cardRight: c.getBoundingClientRect().right,
                segH: seg ? Math.min(...[...seg.querySelectorAll('button')].map(b => b.getBoundingClientRect().height)) : 0};"""

    def ready_screens(self, name, sizes):
        card = "return !!document.querySelector('.rrs-ready')"
        self.screens(name, reverse("roborock_settings"), "#rrs", "scheduled cleans", ready=card, sizes=sizes,
                     after=lambda w: self.driver.execute_script(
                         "document.querySelector('.rrs-ready').scrollIntoView({block: 'start'})"))
        return self.driver.execute_script(self.READY)

    def test_scheduled_cleans_card(self):
        """#25: the setting's four looks at the wall, the voice pop-up and phone widths, and it saves."""
        from bdh_roborock import history, ready

        self.login_admin()
        fakes.seed_account()
        robot = store.duid_hash(fakes.CANARY["duid"])
        nightly = {"tz": None, "h": 2, "m": 0, "days": list(range(7))}
        history.save_sched(robot, {"at": int(time.time()), "starts": [nightly]})
        now = int(time.time())
        history.save_checks(dict(history._empty_checks(robot, history.link_hash(store.account().get("link"))),
                                 last={"at": now - 60, "run": now + 6 * 3600, "result": "clear", "n": 0,
                                       "what": None}))
        connection.set_manager(scene())
        sizes = ((1920, 1080), (1098, 618), (390, 844))
        d = self.ready_screens("settings-ready-auto", sizes)
        self.assertTrue(d["warn"])
        self.assertEqual(d["on"], ["auto"])
        self.assertIn("3 hours before each clean", d["text"])
        self.assertIn("Last check: Today", d["text"])
        self.assertIn("all clear", d["text"])
        self.assertGreaterEqual(d["segH"], 47.5)
        self.assertGreater(d["switchRight"], d["cardRight"] - 60, "the switch sits on the right at 390 too")
        ready.save(True, "fixed", 19 * 60 + 30)
        d = self.ready_screens("settings-ready-fixed", sizes)
        self.assertEqual((d["on"], d["time"]), (["fixed"], "19:30"))
        self.assertIn("Once a day at this time", d["text"])
        ready.save(False, "fixed", 19 * 60 + 30)
        d = self.ready_screens("settings-ready-off", sizes)
        self.assertFalse(d["warn"])
        self.assertEqual(d["disabled"], [True, True])
        self.assertIn("Turn on the warning to choose when.", d["text"])
        history.save_sched(robot, {"at": int(time.time()), "starts": []})
        d = self.ready_screens("settings-ready-none", sizes)
        self.assertIn("No Roborock Routines are switched on", d["text"])
        self.assertNotIn("next clean", d["text"], "no Routine, no next clean")
        self.assertIsNone(d["warn"])
        # Night.
        history.save_sched(robot, {"at": int(time.time()), "starts": [nightly]})
        ready.save(True, "auto", 19 * 60 + 30)
        self.night()
        self.ready_screens("night-settings-ready-auto", sizes)
        self.assertNoProblems()

    def test_scheduled_cleans_saves(self):
        from bdh_roborock import history, ready

        self.login_admin()
        fakes.seed_account()
        history.save_sched(store.duid_hash(fakes.CANARY["duid"]), {
            "at": int(time.time()), "starts": [{"tz": None, "h": 2, "m": 0, "days": list(range(7))}]})
        connection.set_manager(scene())
        self.size(390, 844)
        self.driver.get(self.live_server_url + reverse("roborock_settings"))
        self.until(lambda d: d.find_elements("css selector", ".rrs-seg"), "the card")
        self.tap('.rrs-seg [data-mode="fixed"]')
        self.until(lambda d: ready.load()["mode"] == "fixed", "fixed saved")
        self.until(lambda d: d.find_elements("css selector", "#rrs-at"), "the time")
        self.driver.execute_script("const i = document.getElementById('rrs-at'); i.value = '06:45';"
                                   "i.dispatchEvent(new Event('change'))")
        self.until(lambda d: ready.load()["at"] == 6 * 60 + 45, "the time saved")
        self.tap(".rrs-sw .hst-tog")
        self.until(lambda d: ready.load()["warn"] is False, "off saved")
        self.until(lambda d: all(d.execute_script(self.READY)["disabled"]), "the choice dims")
        # A refused save puts the switch back and says what is kept.
        with patch.object(ready, "save", side_effect=OSError("disk full")):
            self.tap(".rrs-sw .hst-tog")
            self.until(lambda d: "Not saved. Warnings are still off." in d.find_element("tag name", "body").text,
                       "the toast")
            if SHOTS:
                self.driver.save_screenshot(str(pathlib.Path(SHOTS) / "settings-ready-refused-390.png"))
        self.until(lambda d: d.execute_script(self.READY)["warn"] is False, "the switch back off")

    def test_quick_taps_the_last_one_wins(self):
        """#25: saves go one at a time, so a slow first answer never undoes a later tap, on screen or on disk."""
        from bdh_roborock import history, ready

        self.login_admin()
        fakes.seed_account()
        history.save_sched(store.duid_hash(fakes.CANARY["duid"]), {
            "at": int(time.time()), "starts": [{"tz": None, "h": 2, "m": 0, "days": list(range(7))}]})
        connection.set_manager(scene())
        real, calls = ready.save, []

        def slow(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                time.sleep(1.5)                     # the first answer comes back last
            return real(*args, **kwargs)

        self.size(390, 844)
        self.driver.get(self.live_server_url + reverse("roborock_settings"))
        self.until(lambda d: d.find_elements("css selector", ".rrs-seg"), "the card")
        with patch.object(ready, "save", side_effect=slow):
            self.tap('.rrs-seg [data-mode="fixed"]')
            self.tap('.rrs-seg [data-mode="auto"]')
            self.tap('.rrs-seg [data-mode="fixed"]')
            self.tap(".rrs-sw .hst-tog")            # off
            d = self.driver.execute_script(self.READY)
            self.assertEqual((d["warn"], d["on"]), (False, ["fixed"]), "the last tap shows at once")
            self.until(lambda d: len(calls) == 2, "the first save, then one for the latest taps")
            self.until(lambda d: ready.load()["warn"] is False, "saved")
            time.sleep(0.5)
        self.assertEqual([c[:2] for c in calls], [(True, "fixed"), (False, "fixed")])
        self.assertEqual({k: ready.load()[k] for k in ("warn", "mode")}, {"warn": False, "mode": "fixed"})
        d = self.driver.execute_script(self.READY)
        self.assertEqual((d["warn"], d["on"]), (False, ["fixed"]), "still the last tap once both answers are in")
        self.driver.refresh()
        self.until(lambda d: d.find_elements("css selector", ".rrs-seg"), "the card again")
        d = self.driver.execute_script(self.READY)
        self.assertEqual((d["warn"], d["on"]), (False, ["fixed"]), "and after a reload")
        self.assertNoProblems()

    test_guest_screens = test_choosing_rooms = test_hold_sends_the_chosen_rooms = None
    test_unconfirmed_write_says_check_the_robot = None
    test_night_screens = test_docked_robot_is_drawn_on_the_dock = test_hold_results = None
    test_rooms_changing_during_a_hold_send_nothing = test_a_map_reply_for_an_older_drawing_is_dropped = None
    test_relink_before_the_hold_sends_nothing = test_relink_during_the_hold_sends_nothing = None
    test_relink_the_page_has_not_seen_is_refused_by_the_server = None
    test_a_tap_drawn_for_the_old_link_sends_nothing = None
    test_changing_passes_during_the_hold_sends_nothing = None
    test_map_taps_select_the_same_chip_at_every_rotation = test_overlapping_discs_choose_nothing = None
    test_rotation_is_saved_on_the_hub_for_every_screen_and_a_preview_is_not = test_rotate_and_taps_work_when_storage_throws = None
    test_a_turn_kept_in_the_browser_moves_to_the_hub_once = None
    test_a_turn_the_hub_did_not_save_goes_back_and_is_never_moved_up_later = None
    test_quick_turns_are_saved_in_order_when_the_first_save_is_slow = None
    test_unproven_map_is_not_tappable = test_a_map_reply_checked_against_another_binding_gives_no_taps = None
    test_an_unnamed_area_says_why_it_cannot_be_chosen = test_an_unmatched_map_says_so_and_the_list_still_works = None
    test_a_room_erased_from_the_map_is_not_listed_and_the_map_taps = None
    test_map_screens = None
    test_a_state_that_unproves_the_drawing_stops_taps_before_the_new_map_arrives = None
    test_room_names_wrap_without_an_ellipsis_or_a_lone_number = test_map_labels_fit_their_room_or_yield = None
    test_a_late_state_reply_never_brings_taps_back = None
    test_a_restart_with_the_same_drawing_fetches_it_again_and_taps_come_back = None
    test_a_map_that_arrives_during_a_hold_is_not_hit_tested_until_drawn = None
    test_a_cold_start_shows_the_saved_map_at_once = None
    test_a_saved_map_from_yesterday_names_the_day = None
    test_the_chosen_room_has_a_white_ring_at_every_rotation = test_unnamed_room_chips_are_full_contrast = None
    test_reply_decoding = test_a_contradictory_reply_after_a_real_send_is_not_confirmed = None
    test_room_chips_fit_at_real_widths_including_the_voice_popup = None
    test_stuck_marker_screens = test_last_clean_card_and_mark_as_seen = None
    test_a_new_error_drawing_on_its_way_never_marks_the_old_one_stuck_here = None
    test_history_screens = test_history_link_on_the_last_clean_card_opens_that_run = None
    test_dock_screens = test_dock_card_fits_every_width_and_clears_by_itself = None
    test_show_dock_brings_the_card_into_view = test_hub_tile = test_ready_header = None
