"""Every slice-1 screen in a real browser at the wall-screen and phone sizes.

The robot is a :class:`fakes.StaticConnection`: nothing connects, every state is
set directly. Each screen is checked for touch targets of at least 48 px and,
with ``RR_SHOTS=<dir>``, saved as ``<state>-<width>.png`` for the UX review.
"""

import contextlib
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
        self.wait = WebDriverWait(self.driver, 10)
        if self.driver.current_url.startswith("http"):
            self.driver.delete_all_cookies()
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

    def screens(self, name, url, root, expect, ready=None, scroll=None):
        """Load ``url`` at both sizes, wait for ``expect`` text, check and keep a shot.

        ``scroll``: a selector to bring into view before the phone-size shot.
        """
        for width, height in SIZES:
            self.size(width, height)
            self.driver.get(self.live_server_url + url)
            self.until(lambda d: expect.lower() in self.css(root).text.lower(), f"{expect!r} on {name}")
            if ready:
                self.until(lambda d: d.execute_script(ready), f"{ready} on {name}")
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

    def app(self, name, conn, expect, ready=None, scroll=None):
        if conn is not None:
            connection.set_manager(conn)
        self.screens(name, reverse("roborock_index"), "#rr", expect, ready, scroll)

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
        self.app("night-error", scene(status=status(12, 55, error_code=8, in_cleaning=2), job=job([19], now=19)),
                 "needs help", ready=drawn)
        self.app("night-map-unavailable", scene(map_raw=None, map_index=None, map_at=None), "map unavailable",
                 ready=dark)
        bg = self.driver.execute_script("return getComputedStyle(document.body).backgroundColor")
        rgb = [int(x) for x in bg[bg.index("(") + 1:bg.index(")")].split(",")[:3]]
        self.assertLess(sum(rgb), 150, f"night background should be dark, got {bg}")
        self.assertNoProblems()

    def test_docked_robot_is_drawn_on_the_dock(self):
        fakes.seed_account()
        connection.set_manager(scene())
        self.size(1920, 1080)
        self.driver.get(self.live_server_url + reverse("roborock_index"))
        self.until(lambda d: d.execute_script("return !!document.querySelector('svg.rr-map .robot')"), "robot marker")
        where = self.driver.execute_script("""
            const dock = document.querySelector('svg.rr-map rect').getBBox();
            const t = document.querySelector('svg.rr-map .robot').getAttribute('transform');
            const m = /translate\\(([-\\d.]+) ([-\\d.]+)\\)/.exec(t);
            return [dock.x + dock.width / 2, dock.y + dock.height / 2, +m[1], +m[2]];""")
        self.assertAlmostEqual(where[0], where[2], delta=0.5)
        self.assertAlmostEqual(where[1], where[3], delta=0.5)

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

    def test_map_rooms_are_not_tappable(self):
        fakes.seed_account()
        conn = scene()
        self.open_page(conn)
        self.assertEqual(self.driver.execute_script("return document.querySelectorAll('svg.rr-map [data-tap]').length"), 0)
        self.driver.execute_script("""
            document.querySelector('svg.rr-map .room[data-seg="17"]')
              .dispatchEvent(new MouseEvent('click', {bubbles: true}));""")
        time.sleep(0.3)
        self.assertEqual(self.driver.execute_script(
            "return document.querySelectorAll('.rr-room[aria-pressed=\"true\"]').length"), 0)
        self.assertIn("choose rooms first", self.css("#clean-hold").text.lower())
        self.assertNotIn("tap rooms on the map", self.css("#rr").text.lower())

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
    test_changing_passes_during_the_hold_sends_nothing = test_map_rooms_are_not_tappable = None
    test_reply_decoding = test_a_contradictory_reply_after_a_real_send_is_not_confirmed = None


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

    test_guest_screens = test_choosing_rooms = test_hold_sends_the_chosen_rooms = None
    test_unconfirmed_write_says_check_the_robot = None
    test_night_screens = test_docked_robot_is_drawn_on_the_dock = test_hold_results = None
    test_rooms_changing_during_a_hold_send_nothing = test_a_map_reply_for_an_older_drawing_is_dropped = None
    test_relink_before_the_hold_sends_nothing = test_relink_during_the_hold_sends_nothing = None
    test_relink_the_page_has_not_seen_is_refused_by_the_server = None
    test_a_tap_drawn_for_the_old_link_sends_nothing = None
    test_changing_passes_during_the_hold_sends_nothing = test_map_rooms_are_not_tappable = None
    test_reply_decoding = test_a_contradictory_reply_after_a_real_send_is_not_confirmed = None
