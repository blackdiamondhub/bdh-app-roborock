"""Readiness (#25): a check before every scheduled clean, the setting, the tile and the header.

Synthetic data only: made-up Routines, placeholder room names from the fakes.
"""

import asyncio
import datetime
import json
import logging
import time
from unittest.mock import patch

from bdh_sdk import lifecycle, notify
from django.test import RequestFactory, SimpleTestCase, override_settings

from bdh_roborock import connection, history, homepage, ready, store, ui, views

from . import fakes
from .test_dock import BLOCKED, CLEAR, DOCKED, ahead, at
from .test_history import WatcherBase
from .test_history import scene as page
from .test_schedule import LA_NAME, _valid_0_3_0, st
from .test_schedule import Reader as CloudReader
from .test_views import ADMIN, GUEST

WED = (2026, 12, 9)
THU = (2026, 12, 10)
DUST = (CLEAR & ~(0b11 << 6)) | (1 << 6)       # attention only: the dust bag


def blocked(**extra):
    return dict(DOCKED, dss=BLOCKED, **extra)


def clear(**extra):
    return dict(DOCKED, dss=CLEAR, dock_error_status=0, **extra)


def auto():
    return {"warn": True, "mode": "auto", "at": 1140}


def fixed(h, m=0):
    return {"warn": True, "mode": "fixed", "at": h * 60 + m}


# ---- when the check runs -------------------------------------------------------------

@override_settings(TIME_ZONE=LA_NAME, USE_TZ=True)
class AutomaticTimingTests(SimpleTestCase):
    def check(self, run):
        return history.check_auto(run)

    def test_the_four_examples(self):
        # 2 AM: 11 PM is quiet, so 8 PM the evening before.
        self.assertEqual(self.check(at(*THU, 2)), at(*WED, 20))
        # 11 AM: 8 AM is not quiet.
        self.assertEqual(self.check(at(*THU, 11)), at(*THU, 8))
        # 10 AM: 7 AM is quiet, so 8 PM the evening before.
        self.assertEqual(self.check(at(*THU, 10)), at(*WED, 20))
        # 3 PM: noon.
        self.assertEqual(self.check(at(*THU, 15)), at(*THU, 12))

    def test_the_edges_of_the_quiet_hours(self):
        self.assertEqual(self.check(at(*THU, 23)), at(*THU, 20), "8 PM itself")
        self.assertEqual(self.check(at(*THU, 23, 59)), at(*THU, 20, 59), "8:59 PM isn't quiet")
        self.assertEqual(self.check(at(*THU, 0)), at(*WED, 20), "midnight: 9 PM is quiet, the same evening")
        self.assertEqual(self.check(at(*THU, 10, 59)), at(*WED, 20), "7:59 AM is quiet")
        self.assertEqual(self.check(at(*THU, 6)), at(*WED, 20))

    def test_dst(self):
        # Spring forward (2026-03-08): 11 AM PDT less 3 elapsed hours is 8 AM PDT.
        self.assertEqual(self.check(at(2026, 3, 8, 11)), at(2026, 3, 8, 8))
        # A 4 AM run: 1 AM PST is quiet: 8 PM PST the evening before.
        self.assertEqual(self.check(at(2026, 3, 8, 4)), at(2026, 3, 7, 20))
        # Fall back (2026-11-01): 11 AM PST less 3 h is 8 AM PST; a 3 AM run's check is 8 PM PDT.
        self.assertEqual(self.check(at(2026, 11, 1, 11)), at(2026, 11, 1, 8))
        self.assertEqual(self.check(at(2026, 11, 1, 3)), at(2026, 10, 31, 20))
        # 8 PM is local wall time both evenings.
        for run in (at(2026, 3, 8, 2, 30), at(2026, 11, 1, 2)):
            local = datetime.datetime.fromtimestamp(self.check(run), datetime.UTC).astimezone(history._hub_zone())
            self.assertEqual((local.hour, local.minute), (20, 0), run)

    def test_always_strictly_before_the_run(self):
        for h in range(24):
            for m in (0, 30):
                run = at(*THU, h, m)
                self.assertLess(self.check(run), run)
                self.assertGreaterEqual(run - self.check(run), 3 * 3600)


@override_settings(TIME_ZONE=LA_NAME, USE_TZ=True)
class FixedTimingTests(SimpleTestCase):
    def test_the_last_time_strictly_before_the_run(self):
        seven = 19 * 60
        self.assertEqual(history.check_fixed(at(*THU, 2), seven), at(*WED, 19))
        self.assertEqual(history.check_fixed(at(*THU, 11), seven), at(*WED, 19))
        self.assertEqual(history.check_fixed(at(*THU, 19), seven), at(*WED, 19), "never at the run itself")
        self.assertEqual(history.check_fixed(at(*THU, 19, 1), seven), at(*THU, 19))
        self.assertEqual(history.check_fixed(at(*THU, 21), seven), at(*THU, 19))
        # A fixed time is sent at night too: the user chose it.
        self.assertEqual(history.check_fixed(at(*THU, 2), 23 * 60), at(*WED, 23))

    def test_within_a_day_of_the_run(self):
        for h in range(24):
            for f in (0, 7 * 60, 19 * 60, 23 * 60 + 59):
                run = at(*THU, h)
                check = history.check_fixed(run, f)
                self.assertTrue(0 < run - check <= 86400, (h, f))

    def test_spring_forward(self):
        # 2:30 doesn't exist on 2026-03-08: it is 3:30 PDT, the instant just after the gap.
        self.assertEqual(history.check_fixed(at(2026, 3, 8, 4), 150), at(2026, 3, 8, 3, 30))
        # A 3:00 AM run comes before that: the day before's 2:30.
        self.assertEqual(history.check_fixed(at(2026, 3, 8, 3), 150), at(2026, 3, 7, 2, 30))
        # Across the gap the check can be 25 hours... no: 23 wall hours, still strictly before.
        self.assertEqual(history.check_fixed(at(2026, 3, 8, 11), 600), at(2026, 3, 8, 10))

    def test_fall_back(self):
        # 1:30 happens twice on 2026-11-01: the first one (PDT).
        first = int(datetime.datetime(2026, 11, 1, 1, 30, tzinfo=history._hub_zone()).timestamp())
        self.assertEqual(history.check_fixed(at(2026, 11, 1, 2), 90), first)
        self.assertEqual(at(2026, 11, 1, 2) - first, 90 * 60, "2:00 PST is 90 minutes after 1:30 PDT")
        # A run in the repeated hour: the check is still strictly before it.
        run = first + 15 * 60
        self.assertEqual(history.check_fixed(run, 90), first)
        self.assertLess(history.check_fixed(first, 90), first)


@override_settings(TIME_ZONE=LA_NAME, USE_TZ=True)
class PlanTests(SimpleTestCase):
    def test_runs_that_share_a_check_are_one_check(self):
        now = at(*WED, 12)
        plan = history.plan_checks([st(2, 0), st(5, 0)], auto(), now)
        self.assertEqual(plan[0], (at(*WED, 20), [at(*THU, 2), at(*THU, 5)]))
        # Two daytime runs: two checks a day.
        plan = history.plan_checks([st(11, 0), st(15, 0)], auto(), now)
        self.assertEqual(plan[:3], [(at(*WED, 12), [at(*WED, 15)]), (at(*THU, 8), [at(*THU, 11)]),
                                    (at(*THU, 12), [at(*THU, 15)])])
        # A fixed time covers everything in the next 24 hours with one check.
        plan = history.plan_checks([st(2, 0), st(11, 0)], fixed(19), now)
        self.assertEqual(plan[0], (at(*WED, 19), [at(*THU, 2), at(*THU, 11)]))

    def test_only_the_cloud_list_counts(self):
        self.assertEqual(history.plan_checks([], auto(), at(*WED, 12)), [])
        self.assertEqual(history.plan_checks([st(2, 0, [4])], auto(), at(*WED, 12)),
                         [(at(*THU, 20), [at(2026, 12, 11, 2)])], "Fridays only, within 8 days")
        self.assertEqual(len(history.plan_checks([st(2, 0, [4])], auto(), at(2026, 12, 4, 1))), 2, "this Friday and next")


# ---- the setting -------------------------------------------------------------------

class SettingTests(fakes.Base, SimpleTestCase):
    def test_defaults_and_round_trip(self):
        self.assertEqual(ready.load(), {"warn": True, "mode": "auto", "at": 1140, "since": 0})
        ready.save(False, "fixed", 450, now=1_800_000_000)
        self.assertEqual(ready.load(), {"warn": False, "mode": "fixed", "at": 450, "since": 1_800_000_000})
        raw = json.loads((store.data_dir() / ready.FILE).read_text("utf-8"))
        self.assertEqual(raw, {"v": 1, "warn": False, "mode": "fixed", "at": 450, "saved": 1_800_000_000})

    def test_strict(self):
        for bad in ((1, "auto", 0), (True, "manual", 0), (True, "fixed", 1440), (True, "fixed", -1),
                    (True, "fixed", 1.5), (True, "fixed", True), ("yes", "auto", 0)):
            self.assertFalse(ready.valid(*bad), bad)
            with self.assertRaises(ValueError):
                ready.save(*bad)

    def test_a_bad_file_reads_as_the_defaults(self):
        path = store.data_dir() / ready.FILE
        for text in ("{", "[]", json.dumps({"v": 2, "warn": False, "mode": "auto", "at": 0}),
                     json.dumps({"v": 1, "warn": "no", "mode": "auto", "at": 0})):
            path.write_text(text, "utf-8")
            self.assertEqual(ready.load()["warn"], True, text)

    def test_it_survives_a_sign_out(self):
        fakes.seed_account()
        ready.save(False, "auto", 1140)
        history.save_checks(history._empty_checks("r", "l"))
        store.wipe_all()
        self.assertFalse(ready.load()["warn"])
        self.assertFalse((store.data_dir() / history.CHECKS_FILE).exists(), "the outcomes go with the account")


class EndpointTests(fakes.Base, SimpleTestCase):
    def post(self, body, user=ADMIN):
        request = RequestFactory().post("/", json.dumps(body), content_type="application/json")
        request._dont_enforce_csrf_checks = True
        request.user, request.session = user, {}
        return views.ready_save(request)

    def setUp(self):
        super().setUp()
        fakes.seed_account()
        connection.set_manager(fakes.StaticConnection())

    def test_admin_only(self):
        from django.http import Http404

        with self.assertRaises(Http404):
            self.post({"warn": False, "mode": "auto", "at": 1140}, GUEST)
        self.assertTrue(ready.load()["warn"])

    def test_save_and_state(self):
        with self.assertLogs("bdh_roborock.views", logging.INFO) as logs:
            reply = self.post({"warn": True, "mode": "fixed", "at": 19 * 60 + 30})
        self.assertEqual(reply.status_code, 200)
        state = json.loads(reply.content)["ready"]
        self.assertEqual({k: state[k] for k in ("warn", "mode", "at", "at_value", "at_text", "kept")},
                         {"warn": True, "mode": "fixed", "at": 1170, "at_value": "19:30", "at_text": "7:30 PM",
                          "kept": "Still warning at 7:30 PM."})
        self.assertIn("warning set: on, at 7:30 PM", "\n".join(logs.output))

    def test_refused_says_what_is_kept(self):
        ready.save(False, "auto", 1140)
        for body in ({"warn": True, "mode": "auto"}, {"warn": True, "mode": "auto", "at": 1140, "x": 1},
                     {"warn": True, "mode": "fixed", "at": 1440}, {"warn": "on", "mode": "auto", "at": 0}, []):
            reply = self.post(body)
            self.assertEqual(reply.status_code, 400, body)
            self.assertEqual(json.loads(reply.content), {"error": "invalid", "kept": "Warnings are still off."})
        self.assertFalse(ready.load()["warn"])

    def test_the_last_check_line(self):
        reply = self.post({"warn": True, "mode": "auto", "at": 1140})
        self.assertIsNone(json.loads(reply.content)["ready"]["last_text"], "no check has run: no line")
        last = {"at": int(time.time()) - 60, "run": int(time.time()) + 3600, "n": 0, "what": None, "result": "clear"}
        with patch.object(history, "last_check", return_value=last):
            state = json.loads(self.post({"warn": True, "mode": "auto", "at": 1140}).content)["ready"]
        self.assertEqual(state["routines"], 0)
        self.assertTrue(state["last_text"].endswith(" · all clear"), state["last_text"])

    def test_a_failed_write(self):
        with patch.object(history, "_write", side_effect=OSError("disk full")):
            reply = self.post({"warn": False, "mode": "auto", "at": 1140})
        self.assertEqual(reply.status_code, 500)
        self.assertEqual(json.loads(reply.content)["kept"], "Still warning 3 hours before each clean.")


@override_settings(TIME_ZONE=LA_NAME, USE_TZ=True)
class LastCheckTextTests(SimpleTestCase):
    def text(self, last, now=None):
        return ui.last_check_text(last, now or at(*WED, 21))

    def test_each_result(self):
        base = {"at": at(*WED, 20), "run": at(*THU, 2), "n": 0, "what": None}
        self.assertEqual(self.text(dict(base, result="clear")),
                         "Last check: Today, 8:00 PM · all clear · next clean 2:00 AM")
        self.assertEqual(self.text(dict(base, result="skipped")),
                         "Last check: Today, 8:00 PM · skipped: robot unreachable")
        self.assertEqual(self.text(dict(base, result="missed")),
                         "Last check: Today, 8:00 PM · missed: the app was asleep")
        self.assertEqual(self.text(dict(base, result="warned", n=1, what="dock:dirty_full")),
                         "Last check: Today, 8:00 PM · warned: dirty-water tank full")
        self.assertEqual(self.text(dict(base, result="warned", n=2, what="dock:dirty_check")),
                         "Last check: Today, 8:00 PM · warned: 2 dock problems")
        self.assertEqual(self.text(dict(base, result="warned", n=1, what="error:38")),
                         "Last check: Today, 8:00 PM · warned: clean-water tank empty")
        # Yesterday, and a run that has passed isn't "next".
        self.assertEqual(self.text(dict(base, result="clear"), at(*THU, 9)),
                         "Last check: Yesterday, 8:00 PM · all clear")

    def test_no_next_clean_without_routines(self):
        last = {"at": at(*WED, 20), "run": at(*THU, 2), "n": 0, "what": None, "result": "clear"}
        self.assertEqual(ui.last_check_text(last, at(*WED, 21), routines=False), "Last check: Today, 8:00 PM · all clear")

    def test_quiet_hours(self):
        last = {"at": at(*WED, 21, 5), "run": at(*WED, 23, 45), "n": 0, "what": "quiet", "result": "missed"}
        self.assertEqual(self.text(last, at(*WED, 22)), "Last check: Today, 9:05 PM · not sent: quiet hours")

    def test_nothing_before_the_first(self):
        for last in (None, {}, {"result": "odd", "at": 1}, {"result": "clear", "at": "x"}):
            self.assertIsNone(self.text(last), last)


# ---- the check itself -------------------------------------------------------------------

@override_settings(TIME_ZONE=LA_NAME, USE_TZ=True)
class CheckTests(WatcherBase, SimpleTestCase):
    def make(self):
        self.cloud = getattr(self, "cloud", None) or CloudReader(self.reader)
        return history.Watcher(self.robot, self.cloud, self.clock, link=getattr(self, "link", None))

    def setUp(self):
        super().setUp()
        self.cloud.times = [st(2, 0)]

    def start(self, when, times=None):
        """A new process at ``when`` (epoch); ``times`` is the Routine list the cloud returns."""
        if times is not None:
            self.cloud.times = times
        self.clock.now = when
        self.watcher = self.make()

    def ready_pushes(self):
        return [p for p in self.pushes() if (p.get("key") or "").startswith("ready:")]

    def at_check(self, check, times=None, status=None, **kw):
        """A process 30 s before ``check``, then one sample at the check time."""
        self.start(check - 30, times)
        return self.sample(status or blocked(), **kw)

    def checks(self):
        return json.loads((store.data_dir() / history.CHECKS_FILE).read_text("utf-8"))

    # -- automatic timing, end to end --

    def test_2_am_warns_at_8_pm(self):
        self.at_check(at(*WED, 20), [st(2, 0)])
        pushes = self.ready_pushes()
        self.assertEqual(len(pushes), 1)
        run = at(*THU, 2)
        self.assertEqual(pushes[0], {"app": "roborock", "title": "Robot won't clean tonight",
                                     "message": "The dirty-water tank may be full or not pushed in and the "
                                                "clean-water tank may be empty or not pushed in. Sort them before "
                                                "2:00 AM PST and tonight's clean will run.",
                                     "key": f"ready:{run}", "priority": "default", "click": "/?show=dock"})
        for _ in range(40):
            self.sample(blocked())
        self.assertEqual(len(self.ready_pushes()), 1, "once per run")
        self.assertEqual(self.checks()["runs"][str(run)],
                         {"check": at(*WED, 20), "outcome": "warned", "claim": "sent"})

    def test_11_am_warns_at_8_am(self):
        self.at_check(at(*THU, 8), [st(11, 0)])
        self.assertEqual([p["title"] for p in self.ready_pushes()], ["Robot won't clean today"])
        self.assertTrue(self.ready_pushes()[0]["message"].endswith(" before 11:00 AM PST and today's clean will run."))

    def test_10_am_warns_at_8_pm_the_evening_before(self):
        self.at_check(at(*WED, 20), [st(10, 0)])
        self.assertEqual([p["title"] for p in self.ready_pushes()], ["Robot won't clean tomorrow"])
        self.assertIn("before 10:00 AM PST and tomorrow's clean will run.", self.ready_pushes()[0]["message"])
        self.at_check(at(*THU, 7), [st(10, 0)])
        self.assertEqual(len(self.ready_pushes()), 1, "nothing at 7 AM")

    def test_3_pm_warns_at_noon(self):
        self.at_check(at(*THU, 12), [st(15, 0)])
        self.assertEqual(len(self.ready_pushes()), 1)
        self.assertIn("before 3:00 PM PST and today's clean will run.", self.ready_pushes()[0]["message"])

    def test_a_sample_before_the_check_never_counts(self):
        self.start(at(*THU, 12) - 60, [st(15, 0)])
        self.sample(blocked())                       # 11:59:30
        self.assertEqual(self.ready_pushes(), [])
        self.clock.step(60)                          # 12:00:30: the read failed, only the tick runs
        asyncio.run(self.watcher.tick())
        self.assertEqual(self.ready_pushes(), [])
        self.sample(blocked())
        self.assertEqual(len(self.ready_pushes()), 1)

    # -- fixed, off, several runs --

    def test_a_fixed_time(self):
        ready.save(True, "fixed", 19 * 60, now=at(*WED, 0))
        self.assertEqual(history.check_time(at(*THU, 11), ready.load()), at(*WED, 19), "not 8 AM")
        self.at_check(at(*WED, 19), [st(11, 0)])
        self.assertEqual(len(self.ready_pushes()), 1)
        self.assertEqual(self.ready_pushes()[0]["title"], "Robot won't clean tomorrow")

    def test_warning_off(self):
        day = ahead()
        ready.save(False, "auto", 1140)
        self.at_check(at(day.year, day.month, day.day, 20), [st(2, 0)])
        self.assertEqual(self.ready_pushes(), [])
        self.assertNotIn("ready", self.broker.wakes)
        self.assertNotIn("ready", self.watcher.state["wakes"])
        self.assertFalse((store.data_dir() / history.CHECKS_FILE).exists(), "nothing checked")
        # Back on: armed at once.
        ready.save(True, "auto", 1140)
        self.watcher.reconciled_at = None
        self.sample(clear())
        self.assertIn("ready", self.broker.wakes)

    def test_several_runs_a_day(self):
        times = [st(11, 0), st(15, 0)]
        self.at_check(at(*THU, 8), times)
        self.at_check(at(*THU, 12), times)
        self.assertEqual([p["key"] for p in self.ready_pushes()], [f"ready:{at(*THU, 11)}", f"ready:{at(*THU, 15)}"])

    def test_runs_that_share_a_check_get_one_push(self):
        self.at_check(at(*WED, 20), [st(2, 0), st(5, 0)])
        self.assertEqual(len(self.ready_pushes()), 1)
        self.assertIn("before 2:00 AM PST", self.ready_pushes()[0]["message"], "the first run")
        runs = self.checks()["runs"]
        self.assertEqual({runs[str(at(*THU, h))]["outcome"] for h in (2, 5)}, {"warned"})

    # -- outcomes, restarts, the claim --

    def test_one_push_per_run_across_a_restart(self):
        self.at_check(at(*WED, 20))
        self.start(self.clock.now + 60)
        self.sample(blocked())
        self.assertEqual(len(self.ready_pushes()), 1)

    def test_a_clear_check_is_kept_across_a_restart(self):
        self.at_check(at(*WED, 20), status=clear())
        self.start(at(*WED, 20, 5))
        self.sample(blocked())
        self.assertEqual(self.ready_pushes(), [], "decided once: clear")
        self.assertEqual(self.checks()["last"]["result"], "clear")

    def test_one_log_line_per_check(self):
        with self.assertLogs("bdh_roborock.history", logging.INFO) as logs:
            self.at_check(at(*WED, 20), status=clear())
            for _ in range(20):
                self.sample(clear())
            self.start(self.clock.now)
            self.sample(clear())
        lines = [line for line in logs.output if "readiness check" in line]
        self.assertEqual(lines, ["INFO:bdh_roborock.history:Roborock: readiness check for the 2:00 AM clean: clear"])

    def test_skipped_when_the_robot_cant_be_read(self):
        self.start(at(*WED, 20) - 30)
        with self.assertLogs("bdh_roborock.history", logging.INFO) as logs:
            self.clock.now = at(*WED, 20) + 60
            asyncio.run(self.watcher.tick())         # no sample yet: still within the grace
            self.clock.now = at(*WED, 20) + history.CHECK_GRACE
            asyncio.run(self.watcher.tick())
            self.start(self.clock.now + 30)
            self.sample(blocked())
        lines = [line for line in logs.output if "readiness check" in line]
        self.assertEqual(lines, ["INFO:bdh_roborock.history:Roborock: readiness check for the 2:00 AM clean: "
                                 "skipped: robot unreachable"])
        self.assertEqual(self.ready_pushes(), [])

    def test_an_old_sample_doesnt_count(self):
        self.start(at(*WED, 20) - 30)
        self.watcher.dock_sample = (blocked(), at(*WED, 20, 0, 10))
        self.clock.now = at(*WED, 20, 0, 10) + history.SAMPLE_FRESH + 1
        asyncio.run(self.watcher.tick())
        self.assertEqual(self.ready_pushes(), [])
        self.clock.now = at(*WED, 20, 0, 10) + history.SAMPLE_FRESH
        asyncio.run(self.watcher.tick())
        self.assertEqual(len(self.ready_pushes()), 1, "at the limit it still counts")

    def test_skipped_by_the_offline_poll(self):
        history.save_sched(self.robot, {"at": 1, "starts": [st(2, 0)]})
        self.start(at(*WED, 20) + history.CHECK_GRACE)
        self.cloud.down = True
        with self.assertLogs("bdh_roborock.history", logging.INFO) as logs:
            asyncio.run(self.watcher.offline_tick())
        self.assertIn("skipped: robot unreachable", "\n".join(logs.output))
        self.assertEqual(self.cloud.reads, 0, "no reads without a channel")

    def test_missed_when_the_app_was_asleep(self):
        with self.assertLogs("bdh_roborock.history", logging.INFO) as logs:
            self.start(at(*WED, 20, 30, 1) - 30)
            self.sample(blocked())
            self.sample(blocked())
            self.start(self.clock.now)
            self.sample(blocked())
        self.assertEqual(self.ready_pushes(), [])
        self.assertEqual(sum("missed, the app was asleep" in line for line in logs.output), 1)

    def test_a_check_moved_into_the_past_by_a_setting_isnt_missed(self):
        ready.save(True, "fixed", 18 * 60, now=at(*WED, 21))
        with self.assertLogs("bdh_roborock.history", logging.INFO) as logs:
            self.start(at(*WED, 21))
            self.sample(blocked())
        self.assertFalse(any("missed" in line for line in logs.output))
        self.assertEqual(self.ready_pushes(), [])

    def test_a_new_time_never_applies_backwards(self):
        # 7:10 PM: the admin picks 7:00 PM. That check is inside its 30-minute window,
        # but it was set after the fact: tonight's 2 AM clean isn't checked now.
        ready.save(True, "fixed", 19 * 60, now=at(*WED, 19, 10))
        with self.assertLogs("bdh_roborock.history", logging.INFO) as logs:
            self.start(at(*WED, 19, 10))
            self.sample(blocked())
            self.clock.step(300)
            self.sample(blocked())
        self.assertEqual(self.ready_pushes(), [])
        self.assertFalse(any("readiness check" in line for line in logs.output), logs.output)
        self.assertFalse((store.data_dir() / history.CHECKS_FILE).exists(), "not decided, not missed")
        # A time still ahead when it was saved is checked as usual.
        ready.save(True, "fixed", 19 * 60 + 30, now=at(*WED, 19, 15))
        self.at_check(at(*WED, 19, 30))
        self.assertEqual(len(self.ready_pushes()), 1)

    def test_a_backdated_time_still_arms_the_next_check(self):
        day = ahead()
        nxt = day + datetime.timedelta(days=1)
        ready.save(True, "fixed", 19 * 60, now=at(day.year, day.month, day.day, 19, 10))
        self.start(at(day.year, day.month, day.day, 19, 10))
        self.sample(blocked())
        self.assertEqual(self.ready_pushes(), [])
        self.assertEqual(self.broker.wakes["ready"]["at"].timestamp(), at(nxt.year, nxt.month, nxt.day, 19),
                         "tomorrow's 7:00 PM check")
        self.assertEqual(self.watcher.state["wakes"][0], "ready")

    def test_saving_the_same_setting_again_keeps_a_due_check(self):
        ready.save(True, "fixed", 19 * 60, now=at(*WED, 0))
        ready.save(True, "fixed", 19 * 60, now=at(*WED, 19, 5))
        self.assertEqual(ready.load()["since"], at(*WED, 0), "nothing changed")
        self.start(at(*WED, 19, 5))
        self.sample(blocked())
        self.assertEqual(len(self.ready_pushes()), 1)

    # -- quiet hours --

    def test_automatic_never_pushes_in_quiet_hours(self):
        # The 11:45 PM clean is checked at 8:45 PM. The app was asleep until 9:05 PM,
        # still inside the check's window: it finds the problem but sends nothing.
        self.assertEqual(history.check_time(at(*WED, 23, 45), ready.load()), at(*WED, 20, 45))
        with self.assertLogs("bdh_roborock.history", logging.INFO) as logs:
            self.start(at(*WED, 21, 5), [st(23, 45)])
            self.sample(blocked())
            self.sample(blocked())
            self.start(self.clock.now + 60)
            self.sample(blocked())
        self.assertEqual(self.ready_pushes(), [])
        lines = [line for line in logs.output if "readiness check" in line]
        self.assertEqual(lines, ["INFO:bdh_roborock.history:Roborock: readiness check for the 11:45 PM clean: "
                                 "missed, quiet hours"])
        checks = self.checks()
        self.assertEqual(checks["runs"][str(at(*WED, 23, 45))]["outcome"], "missed")
        self.assertEqual((checks["last"]["result"], checks["last"]["what"]), ("missed", "quiet"))

    def test_automatic_late_but_before_9_pm_still_pushes(self):
        self.start(at(*WED, 20, 59), [st(23, 45)])
        self.sample(blocked(), step=59)                  # 8:59:59 PM
        self.assertEqual(len(self.ready_pushes()), 1)

    def test_automatic_at_9_pm_sharp_is_quiet(self):
        self.start(at(*WED, 21) - 30, [st(23, 45)])
        self.sample(blocked())                           # 9:00:00 PM
        self.assertEqual(self.ready_pushes(), [])
        self.assertEqual(self.checks()["last"]["what"], "quiet")

    def test_a_quiet_miss_keeps_the_next_check_armed(self):
        day = ahead()
        nxt = day + datetime.timedelta(days=1)
        self.start(at(day.year, day.month, day.day, 21, 5), [st(23, 45)])
        self.sample(blocked())
        self.assertEqual(self.ready_pushes(), [])
        self.assertEqual(self.broker.wakes["ready"]["at"].timestamp(), at(nxt.year, nxt.month, nxt.day, 20, 45))
        self.assertEqual(self.watcher.state["wakes"][0], "ready")

    def test_a_clear_check_in_quiet_hours_is_still_clear(self):
        self.start(at(*WED, 21, 5), [st(23, 45)])
        self.sample(clear())
        self.assertEqual(self.checks()["last"]["result"], "clear")

    def test_a_set_time_in_quiet_hours_still_pushes(self):
        ready.save(True, "fixed", 22 * 60 + 30, now=at(*WED, 0))
        self.at_check(at(*WED, 22, 30), [st(2, 0)])
        self.assertEqual(len(self.ready_pushes()), 1, "the admin chose 10:30 PM")

    def test_the_claim_is_on_disk_before_the_hub_is_asked(self):
        seen = []

        def phone(title, body, **kw):
            seen.append(self.checks()["runs"][str(at(*THU, 2))])
            return True

        with patch.object(notify, "phone", side_effect=phone):
            self.at_check(at(*WED, 20))
        self.assertEqual(seen, [{"check": at(*WED, 20), "outcome": "warned", "claim": "open"}])
        self.assertEqual(self.checks()["runs"][str(at(*THU, 2))]["claim"], "sent")

    def test_no_claim_no_push(self):
        with patch.object(history, "save_checks", side_effect=OSError("disk full")):
            self.at_check(at(*WED, 20))
            self.sample(blocked())
        self.assertEqual(self.ready_pushes(), [])
        self.assertEqual(self.watcher.checks["runs"], {}, "still pending in memory")
        self.sample(blocked())                       # the disk recovers inside the window
        self.assertEqual(len(self.ready_pushes()), 1)

    def test_a_failed_marker_still_pushes(self):
        with patch.object(history, "save_dock_claim", side_effect=OSError("disk full")):
            self.at_check(at(*WED, 20))
        self.assertEqual(len(self.ready_pushes()), 1)

    def test_an_unconfirmed_push_is_never_retried(self):
        with patch.object(notify, "phone", return_value=False) as phone:
            self.at_check(at(*WED, 20))
            self.sample(blocked())
            self.start(self.clock.now)
            self.sample(blocked())
        self.assertEqual(phone.call_count, 1)
        self.assertEqual(self.checks()["runs"][str(at(*THU, 2))]["claim"], "uncertain")

    def test_a_robot_error_on_the_dock(self):
        self.at_check(at(*WED, 20), status={"state": 12, "error_code": 38, "charge_status": 1, "battery": 90,
                                            "in_cleaning": 0})
        push = self.ready_pushes()[0]
        self.assertEqual(push["message"], "It needs help: clean-water tank empty. Fix it before 2:00 AM PST "
                                          "and tonight's clean will run.")
        self.assertEqual(push["click"], "/")
        self.assertEqual(self.checks()["last"]["what"], "error:38")

    def test_off_the_dock_or_attention_only_doesnt_push(self):
        self.at_check(at(*WED, 20), status={"state": 12, "error_code": 8, "battery": 90, "in_cleaning": 0})
        self.at_check(at(*THU, 20), status=dict(DOCKED, dss=DUST, dock_error_status=42))
        self.assertEqual(self.ready_pushes(), [])
        self.assertEqual(self.checks()["last"]["result"], "clear")

    def test_disabled_and_learned_runs_never_count(self):
        from .test_history import record

        for n in range(1, 6):
            t = at(2026, 12, 9 - n, 1)
            self.reader.records[t] = record(t, start_type=101)
        self.cloud.down = True
        self.at_check(at(*WED, 20))
        self.assertIsNone(self.watcher.sched)
        self.assertEqual(self.ready_pushes(), [])

    def test_dst_nights(self):
        # Fall back: the 2 AM run is PST, its check 8 PM PDT.
        self.at_check(at(2026, 10, 31, 20))
        self.assertIn("before 2:00 AM PST", self.ready_pushes()[-1]["message"])
        # Spring forward: the 2 AM Routine runs at 3:00 AM PDT, checked at 8 PM PST.
        self.at_check(at(2026, 3, 7, 20))
        self.assertIn("before 3:00 AM PDT", self.ready_pushes()[-1]["message"])

    def test_names_never_leave(self):
        with self.assertLogs("bdh_roborock.history", logging.INFO) as logs:
            self.at_check(at(*WED, 20))
        text = json.dumps(self.ready_pushes()) + "\n".join(logs.output) + json.dumps(self.checks())
        for name in fakes.ROOM_NAMES.values():
            self.assertNotIn(name, text)
        self.assertNotIn("Routine A", text)

    def test_another_link_starts_over(self):
        self.link = "link-a"
        self.at_check(at(*WED, 20))
        self.assertEqual(self.checks()["link"], history.link_hash("link-a"))
        self.assertNotIn("link-a", json.dumps(self.checks()), "only a hash of the token")
        self.link = "link-b"                         # signed out on an older build, then back in
        self.start(self.clock.now + 30)
        self.sample(blocked())
        self.assertEqual(len(self.ready_pushes()), 2)

    # -- the wake --

    def test_rearmed_in_the_same_tick(self):
        day = ahead()
        nxt = day + datetime.timedelta(days=1)
        self.start(at(day.year, day.month, day.day, 19, 30))
        self.sample(clear())
        self.assertEqual(self.broker.wakes["ready"]["at"].timestamp(), at(day.year, day.month, day.day, 20))
        self.clock.now = at(day.year, day.month, day.day, 20) - 30
        self.sample(clear())                         # 30 minutes on: not the hourly reconcile
        self.assertEqual(self.broker.wakes["ready"]["at"].timestamp(), at(nxt.year, nxt.month, nxt.day, 20))
        self.assertEqual(self.watcher.state["wakes"][0], "ready")

    def test_a_setting_change_moves_the_wake(self):
        day = ahead()
        self.start(at(day.year, day.month, day.day, 12))
        self.sample(clear())
        self.assertEqual(self.broker.wakes["ready"]["at"].timestamp(), at(day.year, day.month, day.day, 20))
        ready.save(True, "fixed", 18 * 60)
        self.sample(clear())
        self.assertEqual(self.broker.wakes["ready"]["at"].timestamp(), at(day.year, day.month, day.day, 18))

    def test_the_routine_going_cancels_the_wake(self):
        day = ahead()
        self.start(at(day.year, day.month, day.day, 12))
        self.sample(clear())
        self.assertIn("ready", self.broker.wakes)
        self.cloud.times = []
        self.watcher.sched_due = True
        self.sample(clear())
        self.assertNotIn("ready", self.broker.wakes)
        self.assertNotIn("ready", self.watcher.state["wakes"])

    def test_a_failed_arm_keeps_the_key_and_retries(self):
        day = ahead()
        self.start(at(day.year, day.month, day.day, 12))
        with patch.object(lifecycle, "wake_at", side_effect=OSError("broker down")):
            self.sample(clear())
        self.assertIn("ready", self.watcher.state["wakes"])
        self.sample(clear(), step=history.RECORD_EVERY)
        self.assertIn("ready", self.broker.wakes)

    def test_the_evening_wake_is_migrated(self):
        day = ahead()
        state = history._empty(self.robot)
        state["wakes"] = ["eve", "pre:0200", "check:0200"]
        history.save(state)
        when = datetime.datetime(day.year, day.month, day.day, 20, tzinfo=history._hub_zone())
        lifecycle.wake_at("eve", when, "0.4.2b1")
        self.start(at(day.year, day.month, day.day, 12))
        self.sample(clear())
        self.assertNotIn("eve", self.broker.wakes)
        self.assertIn("ready", self.broker.wakes)
        self.assertNotIn("eve", history.peek(self.robot)["wakes"])


# ---- rollback to 0.4.2b1 and forward again ---------------------------------------------

def load_dock_claim_0_4_2(robot, path):
    """0.4.2b1's reader, frozen: it deletes a file that isn't its shape."""
    value = json.loads(path.read_text("utf-8"))
    if not (isinstance(value, dict) and value.get("v") == 1 and isinstance(value.get("night"), str)
            and value.get("state") in ("open", "sent", "uncertain")):
        return "deleted"
    return value["night"] if value.get("robot") == robot else None


async def reconcile_0_4_2(w, now):
    """0.4.2b1's reconcile, frozen: it cancels any key it doesn't plan ("ready") and arms "eve"."""
    plan = history.wake_plan(w.starts, now)
    evening = history._evening_bounds(datetime.datetime.fromtimestamp(now, history._hub_zone()).date())[0]
    for key in sorted(set(w.state["wakes"]) - set(plan) - {"eve"}):
        await w._hub_ok(w.lifecycle.cancel_wake, key)
    await w._hub(w.lifecycle.wake_at, "eve", w._at(evening + (86400 if evening <= now else 0)), "dock")
    w.state["wakes"] = ["eve"] + sorted(plan)
    w._save()


@override_settings(TIME_ZONE=LA_NAME, USE_TZ=True)
class RollbackTests(WatcherBase, SimpleTestCase):
    make = CheckTests.make
    start = CheckTests.start
    ready_pushes = CheckTests.ready_pushes

    def setUp(self):
        super().setUp()
        self.cloud.times = [st(2, 0)]

    def test_an_older_build_reads_every_file(self):
        day = ahead()
        self.start(at(day.year, day.month, day.day, 20) - 30)
        self.sample(blocked())
        self.assertEqual(len(self.ready_pushes()), 1)
        dock_file = store.data_dir() / history.DOCK_FILE
        self.assertEqual(json.loads(dock_file.read_text("utf-8")),
                         {"v": 1, "robot": self.robot, "night": day.isoformat(), "state": "sent"})
        self.assertEqual(load_dock_claim_0_4_2(self.robot, dock_file), day.isoformat(),
                         "0.4.2b1 sees tonight as claimed and doesn't push it again")
        value = json.loads((store.data_dir() / history.STATE_FILE).read_text("utf-8"))
        self.assertTrue(_valid_0_3_0(value), sorted(value))
        self.assertIn("ready", value["wakes"])
        # 0.4.2b1 runs: it cancels "ready", arms "eve", and never opens the checks or settings file.
        older = self.make()
        asyncio.run(reconcile_0_4_2(older, self.clock.now))
        self.assertNotIn("ready", self.broker.wakes)
        self.assertIn("eve", self.broker.wakes)
        self.assertTrue((store.data_dir() / history.CHECKS_FILE).exists())
        # Forward again the same night: "eve" cancelled, "ready" re-armed, the run's outcome still holds.
        self.start(self.clock.now + 60)
        self.sample(blocked())
        self.assertNotIn("eve", self.broker.wakes)
        self.assertIn("ready", self.broker.wakes)
        self.assertEqual(len(self.ready_pushes()), 1)

    def test_a_0_4_2_dock_file_doesnt_stop_a_start(self):
        # Accepted across a version boundary (lead ruling): no merge of the old night claim, so this run
        # may be warned again. What must hold: a clean start, and the old file left in place.
        day = ahead()
        history.save_dock_claim(self.robot, day.isoformat(), "sent")
        self.start(at(day.year, day.month, day.day, 20) - 30)
        self.sample(blocked())
        self.assertLessEqual(len(self.ready_pushes()), 1)
        self.assertTrue((store.data_dir() / history.DOCK_FILE).exists())
        self.assertEqual(json.loads((store.data_dir() / history.DOCK_FILE).read_text("utf-8"))["v"], 1)

    def test_a_bad_checks_file_is_ignored_not_deleted(self):
        path = store.data_dir() / history.CHECKS_FILE
        path.write_text('{"v": 9}', "utf-8")
        self.start(at(*WED, 20) - 30)
        self.assertEqual(self.watcher.checks["runs"], {})
        self.assertTrue(path.exists())


# ---- the tile and the header -------------------------------------------------------------

NOW = at(*WED, 15)


@override_settings(TIME_ZONE=LA_NAME, USE_TZ=True)
class TileTests(fakes.Base, SimpleTestCase):
    def setUp(self):
        super().setUp()
        fakes.seed_account()
        self.robot = store.duid_hash(fakes.CANARY["duid"])
        clock = patch("time.time", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        history.save_sched(self.robot, {"at": 1, "starts": [st(2, 0)]})

    def tile(self, status, age=2, **fields):
        connection.set_manager(page(status, status_at=NOW - age, **fields))
        return homepage.status()

    def test_every_state(self):
        hours = 3600
        cases = (
            (clear(), 2, "Ready · Next clean\u00a02:00\u00a0AM", homepage.INFO),
            (clear(), 11 * hours, "Ready · Next clean\u00a02:00\u00a0AM", homepage.INFO),
            (clear(), 13 * hours, "Docked · checked\u00a02:00\u00a0AM", homepage.INFO),
            (dict(DOCKED, dss=DUST), 2, "Ready · Check the dust\u00a0bag", homepage.WARN),
            (dict(DOCKED, dss=DUST, dock_error_status=42), 2, "Ready · Dock needs 2\u00a0things", homepage.WARN),
            (blocked(dock_error_status=39), 2, "Not ready · 2 dock\u00a0problems", homepage.WARN),
            (dict(DOCKED, dock_error_status=39), 2, "Not ready · Dirty-water tank\u00a0full", homepage.WARN),
            (dict(DOCKED, dock_error_status=39), 3 * 86400, "Not ready · Dirty-water tank\u00a0full", homepage.WARN),
            ({"state": 3, "battery": 80, "error_code": 0}, 2, "Off the dock · 80%", homepage.INFO),
            ({"state": 3, "battery": 80, "error_code": 0}, 13 * hours, "Last seen off the dock · checked\u00a02:00\u00a0AM",
             homepage.INFO),
            ({"state": 12, "error_code": 5, "charge_status": 1}, 2, "Needs help", homepage.WARN),
            ({"state": 101}, 2, "Can't reach the robot", homepage.WARN),
            ({"state": 5, "in_cleaning": 1, "battery": 70, "error_code": 0, "dss": BLOCKED}, 2, "Cleaning · 70%",
             homepage.ON),
        )
        for status, age, text, level in cases:
            got = self.tile(status, age)
            self.assertEqual((got.text, got.level), (text, level), (status, age))

    def test_the_next_clean_a_day_or_more_away_carries_its_day(self):
        history.save_sched(self.robot, {"at": 1, "starts": [st(2, 0, [4])]})      # Fridays
        self.assertEqual(self.tile(clear()).text, "Ready · Next clean Fri\u00a02:00\u00a0AM")
        history.save_sched(self.robot, {"at": 1, "starts": []})
        self.assertEqual(self.tile(clear()).text, "Ready")
        history.save_sched(self.robot, {"at": 1, "starts": [st(2, 0)]})
        ready.save(False, "auto", 1140)
        self.assertEqual(self.tile(clear()).text, "Ready · Next clean\u00a02:00\u00a0AM", "shown with the warning off")

    def test_last_clean_didnt_finish_comes_after_not_ready(self):
        state = history._empty(self.robot)
        state["failure"] = {"at": NOW - 7200, "acked": False}
        history.save(state)
        self.assertEqual(self.tile(clear()).text, "Last clean didn't finish")
        self.assertEqual(self.tile(blocked()).text, "Not ready · 2 dock\u00a0problems")

    def test_from_the_cache_while_the_app_sleeps(self):
        writer = fakes.StaticConnection(status=None)
        writer._set_status(clear(battery=100), "local")
        connection.set_manager(fakes.StaticConnection(status=None))
        self.assertEqual(homepage.status().text, "Ready · Next clean\u00a02:00\u00a0AM")

    def test_the_header(self):
        def sub(status):
            conn = page(status, status_at=NOW - 2)
            connection.set_manager(conn)
            return ui.build(conn, False, now=NOW)["robot"]["sub"]

        self.assertEqual(sub(clear(battery=100)), "Charged and ready for 2:00 AM")
        self.assertEqual(sub(dict(clear(battery=60), state=8)), "Ready for 2:00 AM", "the title says Charging")
        history.save_sched(self.robot, {"at": 1, "starts": [st(2, 0, [4])]})
        self.assertEqual(sub(dict(clear(battery=60), state=8)), "Ready for Fri 2:00 AM")
        history.save_sched(self.robot, {"at": 1, "starts": [st(2, 0)]})
        self.assertEqual(sub(blocked()), "Charged, but the dock needs attention")
        history.save_sched(self.robot, {"at": 1, "starts": [st(2, 0, [4])]})
        self.assertEqual(sub(clear(battery=100)), "Charged and ready for Fri 2:00 AM")
        history.save_sched(self.robot, {"at": 1, "starts": []})
        self.assertEqual(sub(clear(battery=100)), "Charged and ready")
