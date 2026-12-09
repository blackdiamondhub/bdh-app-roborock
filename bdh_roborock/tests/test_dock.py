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
        self.assertEqual(dock.tile_text(dock.conditions({"dss": BLOCKED})), "2 dock problems")
        # A count of whatever rows it's given: the tile passes blocking rows, or attention-only ones.
        self.assertEqual(dock.tile_text(dock.blocking({"dss": BAG})), "2 dock problems")
        self.assertEqual(dock.tile_text(dock.conditions({"dss": 1 << 6})), "Check the dust bag")
        two = dock.conditions({"dss": 1 << 6, "dock_error_status": 42})
        self.assertFalse(any(r["blocking"] for r in two))
        self.assertEqual(dock.tile_text(two), "Dock needs 2 things")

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
                         "It needs help: clean-water tank empty. Fix it before 1:00 AM and tonight's clean will run.")
        # Every day word (#25): the title and the body agree; the time carries its zone.
        for day, head, word in (("Today's", "Robot won't clean today", "today's"),
                                ("Tomorrow's", "Robot won't clean tomorrow", "tomorrow's"),
                                ("Friday's", "Robot won't clean on Friday", "Friday's")):
            title, body = dock.push_text(one, "11:00 AM PST", day=day)
            self.assertEqual(title, head)
            self.assertEqual(body, f"The dirty-water tank is full. Empty it before 11:00 AM PST and {word} clean will run.")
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
        self.assertEqual(homepage.status().text, "Not ready · 2 dock problems")
        self.assertEqual(homepage.status().level, homepage.WARN)
        # The dock sees the fix: the next sample clears everything, nothing to dismiss.
        out = self.build(dict(DOCKED, dss=CLEAR, dock_error_status=0))
        self.assertIsNone(out["dock"])
        self.assertTrue(out["robot"]["sub"].startswith("Charged and ready for "), out["robot"]["sub"])
        self.assertTrue(homepage.status().text.startswith("Ready · Next clean "))

    def test_charging_sub_line_and_attention_only(self):
        out = self.build(dict(CHARGING, dock_error_status=39))
        self.assertEqual((out["robot"]["t"], out["robot"]["sub"]), ("Charging", "Charging, but the dock needs attention"))
        self.assertEqual(homepage.status().text, "Not ready · Dirty-water tank full")
        out = self.build(dict(CHARGING, dss=1 << 6))
        self.assertEqual(out["robot"]["sub"], "Ready to clean", "attention-only doesn't block; no Routine")
        self.assertEqual(out["dock"]["footer"], ui.DOCK_FOOTER_CLEARS)
        self.assertEqual(homepage.status().text, "Ready · Check the dust bag")
        self.assertEqual(homepage.status().level, homepage.WARN)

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
        self.assertEqual(homepage.status().text, "Not ready · 2 dock problems")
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
        self.assertEqual(homepage.status().text, "Not ready · 2 dock problems")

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
