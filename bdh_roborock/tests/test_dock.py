"""The dock needs attention (#23): the dss decode, the card, the tile, voice and the evening push.

Synthetic data only: made-up Routines, placeholder room names from the fakes.
"""

import asyncio
import datetime
import json
import logging
from unittest.mock import patch

from bdh_sdk import notify
from django.test import SimpleTestCase, override_settings

from bdh_roborock import connection, dock, history, homepage, schedule, store, ui, voice

from . import fakes
from .test_connection import LiveBase
from .test_history import HEALTHY, WatcherBase, record
from .test_history import scene as page
from .test_schedule import LA, LA_NAME, _valid_0_3_0, st
from .test_schedule import Reader as CloudReader
from .test_schedule import parse as parse_routines
from .test_schedule import scene as routine

BLOCKED = 2196          # a real sample: clean and dirty tanks flagged
CLEAR = 2216            # a real sample: all clear
BAG = (BLOCKED & ~(0b11 << 6)) | (1 << 6)     # 2196 with the dust bag flagged too
DOCKED = dict(HEALTHY, state=100)
CHARGING = dict(HEALTHY)                      # state 8


def at(y, mo, d, h, mi=0, s=0):
    return int(datetime.datetime(y, mo, d, h, mi, s, tzinfo=LA).timestamp())


def ahead(weekday=None):
    """A day a week or more after the real today (the fake broker drops wakes in the past).

    With ``weekday`` (Monday 0), the first such day that is that weekday.
    """
    day = datetime.date.today() + datetime.timedelta(days=7)
    if weekday is not None:
        day += datetime.timedelta(days=(weekday - day.weekday()) % 7)
    return day


def keys(status):
    return [r["key"] for r in dock.conditions(status)]


# ---- the decode -----------------------------------------------------------------

class DecodeTests(SimpleTestCase):
    def test_the_real_samples(self):
        self.assertEqual(dock.dss_flags(BLOCKED), ["clean", "dirty"])
        self.assertEqual(keys({"dss": BLOCKED}), ["dirty_check", "clean_check"])
        self.assertEqual(dock.dss_flags(CLEAR), [])
        self.assertEqual(dock.conditions({"dss": CLEAR, "dock_error_status": 0}), [])

    def test_only_a_field_of_one_flags(self):
        for name, (shift, mask) in dock.DSS_FIELDS.items():
            self.assertEqual(dock.dss_flags(1 << shift), [name], name)
            for value in (0, 2, 3):
                if value <= mask:
                    self.assertEqual(dock.dss_flags(value << shift), [], (name, value))
        self.assertEqual(dock.dss_flags(0b1 << 12 | 0b100 << 12), [], "hatch is three bits: 5 isn't 1")

    def test_garbage_flags_nothing(self):
        for bad in (-1, -BLOCKED, dock.DSS_LIMIT, dock.DSS_LIMIT + BLOCKED, True, "2196", 2196.0, None, [1]):
            self.assertEqual(dock.dss_flags(bad), [], bad)
            self.assertEqual(dock.conditions({"dss": bad}), [], bad)
        for bad in (True, "39", 39.0, -39, 0):
            self.assertEqual(dock.conditions({"dock_error_status": bad}), [], bad)
        self.assertEqual(dock.conditions(None), [])

    def test_a_dock_code_beats_dss_in_its_group(self):
        rows = dock.conditions({"dss": BLOCKED, "dock_error_status": 39})
        self.assertEqual([r["name"] for r in rows], ["Dirty-water tank full", "Check the clean-water tank"])
        self.assertTrue(all(r["blocking"] for r in rows))
        rows = dock.conditions({"dss": 1 << 2, "dock_error_status": 38})
        self.assertEqual([r["name"] for r in rows], ["Clean-water tank empty"])

    def test_blocking_set(self):
        for code in (38, 39, 44, 53):
            self.assertTrue(dock.blocking({"dock_error_status": code}), code)
        for code in (32, 33, 34, 35, 42, 46):
            rows = dock.conditions({"dock_error_status": code})
            self.assertEqual(len(rows), 1, code)
            self.assertFalse(rows[0]["blocking"], code)
        for name in ("bag", "filter", "fluid", "hatch", "fan"):
            shift = dock.DSS_FIELDS[name][0]
            self.assertEqual(dock.blocking({"dss": 1 << shift}), [], name)
            self.assertEqual(len(dock.conditions({"dss": 1 << shift})), 1, name)

    def test_an_unknown_code_is_a_blocking_dock_problem(self):
        rows = dock.conditions({"dock_error_status": 77})
        self.assertEqual([(r["name"], r["blocking"]) for r in rows], [("Dock problem", True)])

    def test_tray_code_42_alone_is_attention_only_and_53_upgrades_it(self):
        self.assertFalse(dock.conditions({"dock_error_status": 42})[0]["blocking"])
        self.assertTrue(dock.conditions({"dock_error_status": 53})[0]["blocking"])

    def test_blocking_rows_come_first(self):
        status = {"dss": (1 << 6) | (1 << 4) | (1 << 10), "dock_error_status": 0}
        rows = dock.conditions(status)
        self.assertEqual([r["key"] for r in rows], ["dirty_check", "bag_check", "fluid"])
        self.assertEqual([r["blocking"] for r in rows], [True, False, False])

    def test_robot_and_dock_codes_are_separate_namespaces(self):
        self.assertEqual(dock.conditions({"error_code": 38, "state": 12}), [])
        self.assertEqual(dock.conditions({"error_code": 39, "dock_error_status": 0}), [])

    def test_tile_text(self):
        self.assertIsNone(dock.tile_text([]))
        self.assertEqual(dock.tile_text(dock.conditions({"dock_error_status": 39})), "Dirty-water tank full")
        self.assertEqual(dock.tile_text(dock.conditions({"dss": BLOCKED})),
                         "2 dock problems · Check the dirty-water tank")
        # Every card row counts, attention-only ones too.
        self.assertEqual(dock.tile_text(dock.conditions({"dss": BAG})),
                         "3 dock problems · Check the dirty-water tank")

    def test_voice_lines(self):
        self.assertIsNone(dock.heads_up({"dss": 1 << 6}), "attention-only adds nothing")
        self.assertIsNone(dock.refused_note({"dock_error_status": 42}))
        self.assertEqual(dock.heads_up({"dock_error_status": 39}),
                         "Heads-up: the dirty-water tank is full, so it may not run.")
        self.assertEqual(dock.heads_up({"dss": BLOCKED}),
                         "Heads-up: the dock needs 2 things, so it may not run. They're on the screen.")
        self.assertEqual(dock.refused_note({"dock_error_status": 39}), "The dirty-water tank is full.")
        self.assertEqual(dock.refused_note({"dss": BLOCKED}), "The dock needs 2 things; they're on the screen.")

    def test_push_copy(self):
        tanks = dock.conditions({"dock_error_status": 44})
        self.assertEqual([(r["name"], r["action"], r["blocking"]) for r in tanks], [(
            "Check the water tanks", "Push both water tanks in until they click, and make sure their lids are shut.",
            True)])
        self.assertEqual(dock.push_text(dock.blocking({"dock_error_status": 44}), "1:00 AM")[1],
                         "A water tank isn't fitted or its lid is open. Check the tanks before 1:00 AM "
                         "and tonight's clean will run.")
        one = dock.blocking({"dock_error_status": 39})
        self.assertEqual(dock.push_text(one, "1:00 AM"), (
            "Robot won't clean tonight",
            "The dirty-water tank is full. Empty it before 1:00 AM and tonight's clean will run."))
        two = dock.blocking({"dss": BLOCKED})
        self.assertEqual(dock.push_text(two, "1:00 AM")[1],
                         "The dirty-water tank may be full or not pushed in and the clean-water tank may be "
                         "empty or not pushed in. Sort them before 1:00 AM and tonight's clean will run.")
        three = dock.blocking({"dss": BLOCKED, "dock_error_status": 53})
        self.assertTrue(dock.push_text(three, "1:00 AM")[1].startswith("The dock needs 3 things: "))
        self.assertIn("and 1 more. Open the app to see them.", dock.push_text(three, "1:00 AM")[1])
        self.assertEqual(dock.push_text([], "1:00 AM", robot_error="Clean-water tank empty")[1],
                         "It reports \"Clean-water tank empty\". Clear it before 1:00 AM and tonight's clean will run.")
        text = json.dumps([dock.push_text(r, "1:00 AM") for r in (one, two, three, [])])
        for name in fakes.ROOM_NAMES.values():
            self.assertNotIn(name, text)
        self.assertNotIn("Routine", text)


# ---- the card, the header and the tile ----------------------------------------------

@override_settings(TIME_ZONE=LA_NAME, USE_TZ=True)
class CardTests(SimpleTestCase):
    def footer(self, now, starts, status=None):
        return ui.dock_card(status or {"dss": BLOCKED}, starts, now)["footer"]

    def test_tonight_today_tomorrow(self):
        wed = (2026, 12, 9)
        self.assertEqual(self.footer(at(*wed, 15), [st(1, 0)]),
                         "Tonight's clean at 1:00 AM won't start until this is fixed.")
        self.assertEqual(self.footer(at(*wed, 0, 30), [st(1, 0)]),
                         "Tonight's clean at 1:00 AM won't start until this is fixed.")
        self.assertEqual(self.footer(at(*wed, 9), [st(14, 0)]),
                         "Today's clean at 2:00 PM won't start until this is fixed.")
        self.assertEqual(self.footer(at(*wed, 15), [st(9, 0)]),
                         "Tomorrow's clean at 9:00 AM won't start until this is fixed.")

    def test_a_1_am_run_seen_at_10_am_is_tonights(self):
        self.assertEqual(self.footer(at(2026, 12, 9, 10), [st(1, 0)]),
                         "Tonight's clean at 1:00 AM won't start until this is fixed.")

    def test_the_day_word_follows_the_runs_own_time(self):
        wed = (2026, 12, 9)
        word = ui.day_word
        self.assertEqual(word(at(2026, 12, 10, 1), at(*wed, 8)), "Tonight's", "8 AM: the coming night")
        self.assertEqual(word(at(*wed, 18), at(*wed, 10)), "Tonight's", "6 PM is tonight")
        self.assertEqual(word(at(*wed, 17, 59), at(*wed, 10)), "Today's")
        # The same nights the 8 PM push calls "tonight": up to 8 AM.
        self.assertEqual(word(at(2026, 12, 10, 7, 30), at(*wed, 20)), "Tonight's")
        self.assertEqual(word(at(2026, 12, 10, 8), at(*wed, 20)), "Tomorrow's")
        # At 8 PM a run tomorrow evening is tomorrow's, not tonight's (it's under 24 h away).
        self.assertEqual(word(at(2026, 12, 10, 19), at(*wed, 20)), "Tomorrow's")
        # In the small hours: this morning's run is still tonight's; the next night's is tomorrow's.
        self.assertEqual(word(at(*wed, 1), at(*wed, 0, 30)), "Tonight's")
        self.assertEqual(word(at(2026, 12, 10, 1), at(*wed, 2, 48)), "Tomorrow's")
        # Further out: the weekday.
        self.assertEqual(word(at(2026, 12, 11, 1), at(*wed, 10)), "Friday's")
        # DST: the night the clocks go back still ends at 8 AM local.
        self.assertEqual(word(at(2026, 11, 1, 7, 30), at(2026, 10, 31, 20)), "Tonight's")

    def test_clears_by_itself_without_a_timed_run(self):
        now = at(2026, 12, 9, 15)
        card = ui.dock_card({"dss": BLOCKED}, [], now)
        self.assertEqual(card["footer"], ui.DOCK_FOOTER_CLEARS)
        self.assertFalse(card["timed"])
        # Only attention-only conditions: no clean is blocked, so no time.
        card = ui.dock_card({"dss": 1 << 6}, [st(1, 0)], now)
        self.assertEqual(card["footer"], ui.DOCK_FOOTER_CLEARS)
        self.assertFalse(card["blocking"])
        # A run more than a day away isn't named.
        self.assertEqual(self.footer(now, [st(1, 0, [6])]), ui.DOCK_FOOTER_CLEARS)

    def test_the_card_lists_every_row_with_its_action(self):
        card = ui.dock_card({"dss": BAG, "dock_error_status": 39}, [], at(2026, 12, 9, 15))
        self.assertEqual([i["name"] for i in card["items"]],
                         ["Dirty-water tank full", "Check the clean-water tank", "Check the dust bag"])
        self.assertEqual([i["blocking"] for i in card["items"]], [True, True, False])
        self.assertTrue(all(i["action"] for i in card["items"]))
        self.assertIsNone(ui.dock_card({"dss": CLEAR}, [st(1, 0)], at(2026, 12, 9, 15)))


@override_settings(TIME_ZONE=LA_NAME, USE_TZ=True)
class PageAndTileTests(fakes.Base, SimpleTestCase):
    def setUp(self):
        super().setUp()
        fakes.seed_account()
        self.robot = store.duid_hash(fakes.CANARY["duid"])

    def build(self, status):
        conn = page(status)
        connection.set_manager(conn)
        return ui.build(conn, False)

    def test_header_card_and_tile_clear_by_themselves(self):
        history.save_sched(self.robot, {"at": 1, "starts": [st(1, 0)]})     # any age counts
        out = self.build(dict(DOCKED, dss=BLOCKED))
        self.assertEqual((out["robot"]["t"], out["robot"]["sub"]), ("Docked", "Charged, but the dock needs attention"))
        self.assertEqual([i["name"] for i in out["dock"]["items"]],
                         ["Check the dirty-water tank", "Check the clean-water tank"])
        self.assertTrue(out["dock"]["timed"])
        self.assertTrue(out["dock"]["footer"].endswith("clean at 1:00 AM won't start until this is fixed."))
        self.assertEqual(homepage.status().text, "2 dock problems · Check the dirty-water tank")
        self.assertEqual(homepage.status().level, homepage.WARN)
        # The dock sees the fix: the next sample clears everything, nothing to dismiss.
        out = self.build(dict(DOCKED, dss=CLEAR, dock_error_status=0))
        self.assertIsNone(out["dock"])
        self.assertEqual(out["robot"]["sub"], "Charged and ready")
        self.assertTrue(homepage.status().text.startswith("Docked"))

    def test_charging_sub_line_and_attention_only(self):
        out = self.build(dict(CHARGING, dock_error_status=39))
        self.assertEqual((out["robot"]["t"], out["robot"]["sub"]), ("Charging", "Charging, but the dock needs attention"))
        self.assertEqual(homepage.status().text, "Dirty-water tank full")
        out = self.build(dict(CHARGING, dss=1 << 6))
        self.assertEqual(out["robot"]["sub"], "Ready to clean", "attention-only doesn't block")
        self.assertEqual(out["dock"]["footer"], ui.DOCK_FOOTER_CLEARS)
        self.assertEqual(homepage.status().text, "Check the dust bag")

    def test_tile_priority_help_then_dock_then_failed(self):
        state = history._empty(self.robot)
        entry = history.summary_of(history.parse_record([record(1_700_000_000, error=8, complete=0, finish=34)]),
                                   history.FAILED, {"segs": [16], "hid": fakes.HEADER_ID, "stop": 16})
        state["failure"] = dict(entry, acked=False)
        state["last"] = entry
        history.save(state)
        self.build({"state": 12, "error_code": 5, "dss": BLOCKED})
        self.assertEqual(homepage.status().text, "Needs help")
        self.build(dict(DOCKED, dss=BLOCKED))
        self.assertEqual(homepage.status().text, "2 dock problems · Check the dirty-water tank")
        self.build(dict(DOCKED, dss=CLEAR))
        self.assertEqual(homepage.status().text, "Last clean didn't finish")
        self.build({"state": 5, "in_cleaning": 1, "battery": 80, "error_code": 0, "dss": BLOCKED})
        self.assertTrue(homepage.status().text.startswith("Cleaning"))

    def test_the_tile_works_from_the_cache_while_the_app_sleeps(self):
        writer = fakes.StaticConnection(status=None)
        writer._set_status(dict(DOCKED, battery=90, dss=BLOCKED, dock_error_status=39), "local")
        cached = store.read_cache(self.robot)["status"]
        self.assertEqual((cached["dss"], cached["dock_error_status"], cached["charge_status"]), (BLOCKED, 39, None))
        connection.set_manager(fakes.StaticConnection(status=None))        # a fresh, idle-stopped process
        self.assertEqual(homepage.status().text, "2 dock problems · Dirty-water tank full")

    def test_the_cache_still_reads_in_0_4_1(self):
        writer = fakes.StaticConnection(status=None)
        writer._set_status(dict(DOCKED, dss=BLOCKED, dock_error_status=39), "local")
        frozen = {"v", "robot", "product", "model", "ip", "proto", "rooms", "map", "map_id", "status", "status_at",
                  "updated"}
        with patch.object(store, "_CACHE_KEYS", frozen):
            self.assertIn("status", store.read_cache(self.robot))
        raw = json.loads((store.data_dir() / store.CACHE_FILE).read_text("utf-8"))
        self.assertEqual(set(raw) - frozen, set(), "the dock fields are nested inside status")

    def test_the_docked_brush_note_and_the_clean_shortcut(self):
        out = self.build({"state": 12, "error_code": 5, "charge_status": 1, "battery": 90, "dss": BLOCKED})
        self.assertEqual(out["robot"]["note"], "Clear hair or string from the main brush, then press the robot's power button.")
        out = self.build({"state": 12, "error_code": 5, "in_cleaning": 1, "battery": 90})
        self.assertTrue(out["robot"]["note"].endswith("or tap Send home."), "off the dock, Send home still helps")
        # Blocked, the whole-home shortcut is still offered: never refused locally.
        self.build(dict(DOCKED, dss=BLOCKED, dock_error_status=39))
        self.assertEqual([s.id for s in homepage.shortcuts()], ["whole"])


# ---- the evening push -----------------------------------------------------------------

def blocked(**extra):
    return dict(DOCKED, dss=BLOCKED, **extra)


def clear(**extra):
    return dict(DOCKED, dss=CLEAR, dock_error_status=0, **extra)


@override_settings(TIME_ZONE=LA_NAME, USE_TZ=True)
class EveningTests(WatcherBase, SimpleTestCase):
    WED = (2026, 12, 9)

    def make(self):
        self.cloud = getattr(self, "cloud", None) or CloudReader(self.reader)
        return history.Watcher(self.robot, self.cloud, self.clock)

    def setUp(self):
        super().setUp()
        self.cloud.times = [st(1, 0)]

    def start(self, when, times=None):
        """A new process at ``when`` (epoch); ``times`` is the Routine list the cloud returns."""
        if times is not None:
            self.cloud.times = times
        self.clock.now = when
        self.watcher = self.make()

    def dock_pushes(self):
        return [p for p in self.pushes() if p["title"] == dock.TITLE]

    def test_one_push_at_eight_with_a_cloud_run_tonight(self):
        self.start(at(*self.WED, 20))
        self.sample(blocked())
        pushes = self.dock_pushes()
        self.assertEqual(len(pushes), 1)
        self.assertEqual(pushes[0]["message"],
                         "The dirty-water tank may be full or not pushed in and the clean-water tank may be empty "
                         "or not pushed in. Sort them before 1:00 AM and tonight's clean will run.")
        self.assertEqual(pushes[0]["priority"], "default")
        self.assertEqual(pushes[0]["click"], "/?show=dock")
        for _ in range(40):
            self.sample(blocked())
        self.assertEqual(len(self.dock_pushes()), 1, "once per night")
        self.assertEqual(json.loads((store.data_dir() / history.DOCK_FILE).read_text("utf-8")),
                         {"v": 1, "robot": self.robot, "night": "2026-12-09", "state": "sent"})
        for name in fakes.ROOM_NAMES.values():
            self.assertNotIn(name, json.dumps(pushes))
        # The next night is a new night.
        self.clock.now = at(2026, 12, 10, 20)
        self.sample(blocked())
        self.assertEqual(len(self.dock_pushes()), 2)

    def test_the_push_key_and_click(self):
        calls = []

        def phone(title, body, **kw):
            calls.append((title, body, kw))
            return True

        self.start(at(*self.WED, 20))
        with patch.object(notify, "phone", side_effect=phone):
            self.sample(blocked(dock_error_status=39))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][2], {"key": "dock:2026-12-09", "priority": "default", "click": "/?show=dock"})
        self.assertEqual(calls[0][1], "The dirty-water tank is full and the clean-water tank may be empty or not "
                                      "pushed in. Sort them before 1:00 AM and tonight's clean will run.")

    def test_no_push_without_a_blocking_condition(self):
        self.start(at(*self.WED, 20))
        self.sample(dict(DOCKED, dss=1 << 6, dock_error_status=42))
        self.sample(clear())
        self.assertEqual(self.dock_pushes(), [])

    def test_a_robot_error_on_the_dock_pushes(self):
        self.start(at(*self.WED, 20))
        self.sample({"state": 12, "error_code": 38, "charge_status": 1, "battery": 90, "in_cleaning": 0})
        self.assertEqual([p["message"] for p in self.dock_pushes()],
                         ["It reports \"Clean-water tank empty\". Clear it before 1:00 AM and tonight's clean will run."])

    def test_a_robot_error_off_the_dock_doesnt(self):
        self.start(at(*self.WED, 20))
        self.sample({"state": 12, "error_code": 8, "battery": 90, "in_cleaning": 0})
        self.assertEqual(self.dock_pushes(), [])

    def test_no_cloud_run_tonight_no_push(self):
        for times in ([], [st(9, 0)], [st(1, 0, [6])]):       # none; a morning run; a Sunday-only run
            self.start(at(*self.WED, 20), times)
            self.sample(blocked())
            self.assertEqual(self.dock_pushes(), [], times)

    def test_learned_times_never_count(self):
        today = datetime.date(*self.WED)
        for n in range(1, 6):
            day = today - datetime.timedelta(days=n)
            t = at(day.year, day.month, day.day, 1)
            self.reader.records[t] = record(t, start_type=101)
        self.cloud.down = True
        self.start(at(*self.WED, 20))
        self.sample(blocked())
        self.assertIsNone(self.watcher.sched)
        self.assertIn(60, self.watcher.state["times"], "learned 01:00")
        self.assertEqual(self.dock_pushes(), [])

    def test_a_disabled_routine_never_counts(self):
        self.start(at(*self.WED, 20), parse_routines(routine(cron="0 1 * * *", enabled=False)))
        self.sample(blocked())
        self.assertEqual(self.dock_pushes(), [])
        self.start(at(2026, 12, 10, 20), parse_routines(routine(cron="0 1 * * *")))
        self.sample(blocked())
        self.assertEqual(len(self.dock_pushes()), 1)

    def test_the_saved_list_of_any_age_when_the_cloud_is_down(self):
        history.save_sched(self.robot, {"at": at(2026, 6, 1, 12), "starts": [st(1, 0)]})
        self.cloud.down = True
        self.start(at(*self.WED, 20))
        self.sample(blocked())
        self.assertEqual(len(self.dock_pushes()), 1)

    def test_a_good_empty_list_replaces_the_saved_one(self):
        history.save_sched(self.robot, {"at": at(2026, 12, 8, 12), "starts": [st(1, 0)]})
        self.start(at(*self.WED, 20), [])
        self.sample(blocked())
        self.assertEqual(self.dock_pushes(), [])

    def test_a_weekday_routine_counts_on_its_own_day(self):
        weekdays = [st(1, 0, [0, 1, 2, 3, 4])]          # Monday to Friday, 1 AM
        for day, pushed in ((10, True), (11, False), (12, False), (13, True)):    # Thu, Fri, Sat, Sun
            self.start(at(2026, 12, day, 20), weekdays)
            before = len(self.dock_pushes())
            self.sample(blocked())
            self.assertEqual(len(self.dock_pushes()) - before, int(pushed), day)

    def test_a_cold_start_at_8_01(self):
        self.start(at(*self.WED, 20, 1))
        self.sample(blocked())
        self.assertEqual(len(self.dock_pushes()), 1)

    def test_a_sample_before_eight_never_counts(self):
        self.start(at(*self.WED, 19, 59))
        self.sample(blocked())                  # 19:59:30
        self.assertEqual(self.dock_pushes(), [])
        self.clock.step(60)                     # 20:00:30: the refresh failed, only the tick runs
        asyncio.run(self.watcher.tick())
        self.assertEqual(self.dock_pushes(), [])
        self.clock.now = at(*self.WED, 20, 5)
        self.sample(blocked())
        self.assertEqual(len(self.dock_pushes()), 1)

    def test_an_old_sample_in_the_window_doesnt_count(self):
        self.start(at(*self.WED, 19, 58))
        self.sample(clear())
        self.watcher.dock_sample = (blocked(), at(*self.WED, 20, 0, 10))
        self.clock.now = at(*self.WED, 20, 0, 10) + history.SAMPLE_FRESH + 30
        asyncio.run(self.watcher.tick())
        self.assertEqual(self.dock_pushes(), [], "two minutes old")
        self.clock.now = at(*self.WED, 20, 0, 10) + history.SAMPLE_FRESH
        asyncio.run(self.watcher.tick())
        self.assertEqual(len(self.dock_pushes()), 1, "at the limit it still counts")

    def test_a_newer_clear_sample_wins(self):
        self.start(at(*self.WED, 19, 58))
        self.sample(clear())
        self.watcher.on_status(blocked(), at(*self.WED, 19, 59, 50))
        self.watcher.on_status(clear(), at(*self.WED, 20, 0, 5))
        self.clock.now = at(*self.WED, 20, 0, 10)
        asyncio.run(self.watcher.tick())
        self.assertEqual(self.dock_pushes(), [])

    def test_after_the_window_no_push_and_one_log_line(self):
        self.start(at(*self.WED, 20, 30, 1) - 30)
        with self.assertLogs("bdh_roborock.history", logging.INFO) as logs:
            self.sample(blocked())
            self.sample(blocked())
        self.assertEqual(self.dock_pushes(), [])
        self.assertEqual(sum("evening push window has passed" in line for line in logs.output), 1)

    def test_the_pre_wake_never_pushes(self):
        self.start(at(2026, 12, 10, 1, 56, 30))      # 01:57 after the step: the wake before a 02:00 run
        self.cloud.times = [st(2, 0)]
        self.sample(blocked())
        self.assertEqual(self.dock_pushes(), [])

    def test_a_claim_from_before_a_restart_holds(self):
        for n, state in enumerate(("open", "sent", "uncertain")):
            day = 9 + n
            history.save_dock_claim(self.robot, f"2026-12-{day:02d}", state)
            self.start(at(2026, 12, day, 20))
            self.sample(blocked())
            self.assertEqual(self.dock_pushes(), [], state)
        # Another robot's claim doesn't hold for this one.
        history.save_dock_claim("another-robot", "2026-12-12", "sent")
        self.start(at(2026, 12, 12, 20))
        self.sample(blocked())
        self.assertEqual(len(self.dock_pushes()), 1)

    def test_a_push_then_a_restart_never_pushes_again(self):
        self.start(at(*self.WED, 20))
        self.sample(blocked())
        self.start(self.clock.now + 60)
        self.sample(blocked())
        self.assertEqual(len(self.dock_pushes()), 1)

    def test_the_claim_is_on_disk_before_the_hub_is_asked(self):
        seen = []

        def phone(title, body, **kw):
            seen.append(json.loads((store.data_dir() / history.DOCK_FILE).read_text("utf-8")))
            return True

        self.start(at(*self.WED, 20))
        with patch.object(notify, "phone", side_effect=phone):
            self.sample(blocked())
        self.assertEqual(seen, [{"v": 1, "robot": self.robot, "night": "2026-12-09", "state": "open"}])

    def test_no_claim_no_push(self):
        self.start(at(*self.WED, 20))
        with patch.object(history, "save_dock_claim", side_effect=OSError("disk full")):
            self.sample(blocked())
            self.sample(blocked())
        self.assertEqual(self.dock_pushes(), [])

    def test_an_unconfirmed_push_is_uncertain_and_never_retried(self):
        self.start(at(*self.WED, 20))
        with patch.object(notify, "phone", return_value=False) as phone:
            self.sample(blocked())
            self.sample(blocked())
            self.start(self.clock.now)
            self.sample(blocked())
        self.assertEqual(phone.call_count, 1)
        self.assertEqual(json.loads((store.data_dir() / history.DOCK_FILE).read_text("utf-8"))["state"],
                         "uncertain")

    def test_dst_nights(self):
        # Fall back (1 AM happens twice) and spring forward: the window is 20:00 local each time.
        for (y, mo, d), hours in (((2026, 10, 31), 13), ((2026, 3, 7), 11)):
            eve = history.current_evening(at(y, mo, d, 20, 10))
            self.assertEqual(eve["start"], at(y, mo, d, 20))
            self.assertEqual(eve["end"] - eve["start"], hours * 3600)
            self.start(at(y, mo, d, 20))
            self.sample(blocked())
            self.assertIn("before 1:00 AM", self.dock_pushes()[-1]["message"], (y, mo, d))
            self.start(at(y, mo, d, 20, 30, 1) - 30)
            self.watcher.dock_night = None          # as if tonight were unclaimed
            before = len(self.dock_pushes())
            self.sample(blocked())
            self.assertEqual(len(self.dock_pushes()), before, "20:30 local is the end")

    def test_another_zone_counts_by_hub_time(self):
        # December: Phoenix is an hour ahead of Los Angeles. 08:59 there is 07:59 here; 09:01 is 08:01.
        self.start(at(*self.WED, 20), [st(9, 1, tz="America/Phoenix")])
        self.sample(blocked())
        self.assertEqual(self.dock_pushes(), [])
        self.start(at(2026, 12, 10, 20), [st(8, 59, tz="America/Phoenix")])
        self.sample(blocked())
        self.assertIn("before 7:59 AM", self.dock_pushes()[0]["message"])

    def test_the_evening_wake_is_armed_and_cancelled(self):
        mon = ahead(0)
        thu = mon + datetime.timedelta(days=3)
        self.start(at(mon.year, mon.month, mon.day, 12), [st(1, 0, [4])])     # Monday noon; a Friday 1 AM run
        self.sample(clear())
        self.assertIn("eve", self.broker.wakes)
        self.assertEqual(history.next_evening(history.cloud_starts(self.watcher.sched), self.clock.now),
                         at(thu.year, thu.month, thu.day, 20), "Thursday evening, the night before the run")
        self.assertEqual(self.watcher.state["wakes"][0], "eve")
        # The Routine goes: the evening wake is cancelled with the rest.
        self.cloud.times = []
        self.clock.step(schedule.STALE_AFTER)
        self.watcher.want_schedule(self.clock.now)
        self.sample(clear())
        self.assertNotIn("eve", self.broker.wakes)
        self.assertNotIn("eve", self.watcher.state["wakes"])

    def learned_timer(self, day, h=1):
        """The robot's own timer ran at ``h``:00 on the three days before ``day``: a learned start."""
        self.watcher.state["runs"] = {
            str(at(*(day - datetime.timedelta(days=n)).timetuple()[:3], h)): 3 for n in (1, 2, 3)}
        self.watcher._apply_times(self.clock.now)

    def read_routines(self, times):
        """A page opens and the Routine list is read now (no hour passes for the hourly reconcile)."""
        self.cloud.times = times
        self.watcher.sched_due = True
        return self.sample(clear(), step=60)

    def test_a_routine_at_a_learned_time_arms_the_evening_wake_at_once(self):
        mon = ahead(0)
        self.start(at(mon.year, mon.month, mon.day, 12), [])
        self.sample(clear())
        self.learned_timer(mon)
        self.sample(clear())
        merged = list(self.watcher.starts)
        self.assertEqual(len(merged), 1)
        self.assertNotIn("eve", self.broker.wakes, "learned times never arm it")
        # A 1:00 AM Routine is enabled at the learned time: the merged starts don't change...
        now = self.read_routines([st(1, 0)])
        self.assertEqual(self.watcher.starts, merged)
        # ...but the 8 PM wake is armed now, not at the next hourly reconcile.
        self.assertIn("eve", self.broker.wakes)
        self.assertEqual(self.watcher.state["wakes"][0], "eve")
        self.assertEqual(self.watcher.reconciled_at, now)

    def test_a_routine_removed_at_a_learned_time_cancels_the_evening_wake_at_once(self):
        mon = ahead(0)
        self.start(at(mon.year, mon.month, mon.day, 12), [st(1, 0)])
        self.sample(clear())
        self.learned_timer(mon)
        self.sample(clear())
        merged = list(self.watcher.starts)
        self.assertIn("eve", self.broker.wakes)
        now = self.read_routines([])
        self.assertEqual(self.watcher.starts, merged, "the learned timer still covers 1:00 AM")
        self.assertNotIn("eve", self.broker.wakes)
        self.assertNotIn("eve", self.watcher.state["wakes"])
        self.assertEqual(self.watcher.reconciled_at, now)

    def test_an_unchanged_routine_list_doesnt_reconcile_again(self):
        mon = ahead(0)
        self.start(at(mon.year, mon.month, mon.day, 12), [st(1, 0)])
        self.sample(clear())
        done = self.watcher.reconciled_at
        self.read_routines([st(1, 0)])
        self.assertEqual(self.watcher.reconciled_at, done)

    def test_a_failed_arm_keeps_the_key_and_retries(self):
        from bdh_sdk import lifecycle

        day = ahead()
        self.start(at(day.year, day.month, day.day, 12))
        with patch.object(lifecycle, "wake_at", side_effect=OSError("broker down")):
            self.sample(clear())
        self.assertIn("eve", self.watcher.state["wakes"])
        self.assertEqual(self.watcher.reconciled_at, self.clock.now - history.RECONCILE_EVERY + history.RECORD_EVERY)
        self.sample(clear(), step=history.RECORD_EVERY)
        self.assertIn("eve", self.broker.wakes)


# ---- rollback -------------------------------------------------------------------------

async def reconcile_0_4_1(w, now):
    """0.4.1's reconcile, frozen: it knows no evening wake."""
    w.reconciled_at = now
    plan = history.wake_plan(w.starts, now)
    failed = []
    for key in sorted(set(w.state["wakes"]) - set(plan)):
        ok, _ = await w._hub_ok(w.lifecycle.cancel_wake, key)
        if not ok:
            failed.append(key)
    for key, when in sorted(plan.items()):
        await w._hub(w.lifecycle.wake_at, key, when, "check on a scheduled clean")
    if failed:
        w.reconciled_at = now - history.RECONCILE_EVERY + history.RECORD_EVERY
    wakes = sorted(set(plan) | set(failed))[:history.MAX_WAKES]
    if wakes != w.state["wakes"]:
        w.state["wakes"] = wakes
        w._save()


@override_settings(TIME_ZONE=LA_NAME, USE_TZ=True)
class RollbackTests(WatcherBase, SimpleTestCase):
    def make(self):
        self.cloud = getattr(self, "cloud", None) or CloudReader(self.reader)
        return history.Watcher(self.robot, self.cloud, self.clock)

    def setUp(self):
        super().setUp()
        self.cloud.times = [st(1, 0)]

    def start(self, when):
        self.clock.now = when
        self.watcher = self.make()

    def test_an_older_build_cancels_the_evening_wake_and_keeps_every_file(self):
        day = ahead()
        self.start(at(day.year, day.month, day.day, 20))
        self.sample(blocked())
        self.assertIn("eve", self.broker.wakes)
        for name in (history.STATE_FILE, history.SCHED_FILE, history.DOCK_FILE):
            self.assertTrue((store.data_dir() / name).exists(), name)
        value = json.loads((store.data_dir() / history.STATE_FILE).read_text("utf-8"))
        self.assertTrue(_valid_0_3_0(value), sorted(value))
        # 0.4.1 starts: its reconcile cancels "eve" and it never opens the dock file.
        older = self.make()
        asyncio.run(reconcile_0_4_1(older, self.clock.now))
        self.assertNotIn("eve", self.broker.wakes)
        self.assertNotIn("eve", history.peek(self.robot)["wakes"])
        self.assertTrue((store.data_dir() / history.DOCK_FILE).exists())
        self.assertTrue(_valid_0_3_0(json.loads((store.data_dir() / history.STATE_FILE).read_text("utf-8"))))
        # Back on this build the same night: re-armed, and the claim still holds.
        self.start(self.clock.now + 60)
        self.sample(blocked())
        self.assertIn("eve", self.broker.wakes)
        self.assertEqual(len([p for p in self.pushes() if p["title"] == dock.TITLE]), 1)


# ---- voice ----------------------------------------------------------------------------

class VoiceTests(LiveBase, SimpleTestCase):
    def setUp(self):
        super().setUp()
        from .test_voice import acts

        acts(self.robot)

    def dock(self, **fields):
        self.robot.status.update(fields)
        self.poll()

    def test_a_sent_start_adds_a_heads_up(self):
        self.dock(dock_error_status=39)
        out = voice.run_tool("clean_home", {})
        self.assertEqual(out.answer, {"result": "sent", "say": voice.SAY["sent_whole"] + " Heads-up: the "
                                      "dirty-water tank is full, so it may not run."})
        self.assertEqual(self.sends("app_start"), 1, "never refused for the dock")

    def test_two_conditions(self):
        self.dock(dss=BLOCKED)
        out = voice.run_tool("clean_home", {})
        self.assertTrue(out.answer["say"].endswith(
            "Heads-up: the dock needs 2 things, so it may not run. They're on the screen."))
        self.assertEqual(self.sends("app_start"), 1)

    def test_attention_only_adds_nothing(self):
        self.dock(dss=1 << 6, dock_error_status=42)
        out = voice.run_tool("clean_home", {})
        self.assertEqual(out.answer, {"result": "sent", "say": voice.SAY["sent_whole"]})

    def test_a_refused_or_unconfirmed_start_adds_the_note(self):
        self.dock(dock_error_status=39)
        self.robot.behaviour["app_start"] = "silent"
        with patch.object(voice, "TOOL_BUDGET", 4.5):
            out = voice.run_tool("clean_home", {})
        self.assertEqual(out.answer, {"result": "not_confirmed",
                                      "say": voice.SAY["maybe_start"] + " The dirty-water tank is full."})
        self.assertEqual(self.sends("app_start"), 1)
        self.robot.behaviour["app_start"] = "ok"
        self.robot.status.update(state=5, in_cleaning=3)
        self.poll()
        self.assertEqual(voice.run_tool("clean_home", {}),
                         {"result": "not_sent", "say": voice.SAY["busy_robot"] + " The dirty-water tank is full."})
