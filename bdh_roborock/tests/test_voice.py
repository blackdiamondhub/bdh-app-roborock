"""Slice 2: assistant tools and hub quick actions.

Every room name here is made up.
"""

import asyncio
import json
import time
from unittest.mock import patch

from bdh_sdk import ALL_MODES
from bdh_sdk.runtime import endpoints
from bdh_sdk.tools import ToolError, ToolResult
from django.test import SimpleTestCase
from django.urls import reverse

from bdh_roborock import connection, homepage, store, ui, voice
from bdh_roborock.plugin import spec

from . import fakes
from .test_connection import LiveBase

# segment -> a made-up name, over the fakes' mapping (segment 16..20 -> iot 9001..9004, 9999)
NAMES = {16: "Studio", 17: "Pantry", 18: "Gallery 1", 19: "Gallery 2", 20: "Bed and bath"}

DOCKED = {"state": 8, "in_cleaning": 0}


def name_rooms(robot, names):
    """The robot's own room list, with ``names`` by segment ("" = unnamed)."""
    robot.listed_rooms = [{"id": seg, "iot_name_id": str(iot), "tag": tag, "iot_name": names.get(seg, "")}
                          for seg, iot, tag in robot.mapping]


def acts(robot):
    """The fake robot shows each write in its status, as a real one does."""
    answer = robot.answer

    def act(method, params):
        out = answer(method, params)
        s = robot.status
        if method == "app_segment_clean":
            s.update(state=18, in_cleaning=3)
        elif method == "app_start":
            s.update(state=5, in_cleaning=s.get("in_cleaning") or 1)
        elif method == "resume_segment_clean":
            s.update(state=18)
        elif method == "app_pause":
            s.update(state=10)
        elif method == "app_charge":
            s.update(state=6)
        return out
    robot.answer = act


class MatcherTests(SimpleTestCase):
    def test_spoken_forms_of_one_name(self):
        for said, seg in (("the studio", 16), ("STUDIO!", 16), ("gallery two", 19), ("Gallery2", 19),
                          ("bed & bath", 20), ("the pantry room", 17), ("studioo", 16)):
            self.assertEqual(voice.match_one(said, NAMES), (seg, None), said)

    def test_more_than_one_hit_is_ambiguous_never_a_guess(self):
        self.assertEqual(voice.match_one("gallery", NAMES), (None, [18, 19]))
        self.assertEqual(voice.match_one("garage", NAMES), (None, []))

    def test_a_trailing_floor_or_room_is_dropped_only_for_an_exact_name(self):
        rooms = {1: "Studio", 2: "Studio Nook area", 3: "Gallery 1", 4: "Gallery 2", 5: "Media room", 6: "Media",
                 7: "Ground floor"}
        for said, seg in (("studio floor", 1), ("the Studio floors", 1), ("studio room", 1),
                          ("studio nook area floor", 2),
                          # The word is part of a name: that name wins, nothing is dropped.
                          ("media room", 5), ("media", 6), ("ground floor", 7)):
            self.assertEqual(voice.match_one(said, rooms), (seg, None), said)
        # Still ambiguous or unknown: never a guess.
        self.assertEqual(voice.match_one("gallery", rooms), (None, [3, 4]))
        self.assertIsNone(voice.match_one("gallery floor", rooms)[0])
        self.assertIsNone(voice.match_one("studio nook floor", rooms)[0])
        self.assertIn("ambiguous", voice.match_rooms("studio floor and gallery", rooms))
        # The exact tiers (as said, then with the trailing word dropped) come before any split.
        rooms = {1: "Bed", 2: "Bath", 3: "Bed and Bath", 4: "Living, Dining"}
        for said, want in (("bed and bath floor", [3]), ("bed and bath", [3]), ("Living, Dining floor", [4]),
                           ("bed floor and bath", [1, 2]), ("bed, bath room", [1, 2]),
                           ("bed and bath floor, living, dining", [3, 4])):
            self.assertEqual(voice.match_rooms(said, rooms), {"segs": want}, said)

    def test_lists_and_joined_names(self):
        self.assertEqual(voice.match_rooms("studio and the pantry", NAMES), {"segs": [16, 17]})
        self.assertEqual(voice.match_rooms("Studio, gallery 1; studio", NAMES), {"segs": [16, 18]})
        # A name with "and" in it stays one room.
        self.assertEqual(voice.match_rooms("bed and bath", NAMES), {"segs": [20]})

    def test_one_unresolved_piece_fails_the_whole_request(self):
        self.assertEqual(voice.match_rooms("studio, gallery", NAMES),
                         {"ambiguous": "gallery", "candidates": [18, 19], "resolved": [16]})
        self.assertEqual(voice.match_rooms("studio, garage", NAMES), {"unknown": "garage", "resolved": [16]})
        # Ambiguity is asked about before an unknown room.
        self.assertIn("ambiguous", voice.match_rooms("garage, gallery", NAMES))
        # Joined by "and" or run together, every room must resolve: never just the one that did.
        for said in ("studio and garage", "studio & garage", "studio garage", "garage studio"):
            self.assertNotIn("segs", voice.match_rooms(said, NAMES), said)
        self.assertEqual(voice.match_rooms("studio & pantry", NAMES), {"segs": [16, 17]})


class EligibilityTests(SimpleTestCase):
    def test_the_quick_action_table(self):
        table = (
            (DOCKED, {"whole"}),
            ({"state": 100, "in_cleaning": 0}, {"whole"}),
            ({"state": 5, "in_cleaning": 1}, {"pause", "home"}),
            ({"state": 18, "in_cleaning": 3}, {"pause", "home"}),
            ({"state": 10, "in_cleaning": 3}, {"resume", "home"}),
            ({"state": 10, "in_cleaning": 0}, {"home"}),
            ({"state": 6, "in_cleaning": 1}, set()),
            ({"state": 5, "in_cleaning": 1, "in_returning": 1}, set()),
            ({"state": 5, "in_cleaning": 1, "error_code": 3}, set()),
            ({"state": 12, "in_cleaning": 0}, set()),
            ({"state": 8, "in_cleaning": 3}, set()),
        )
        for status, want in table:
            got = {a for a in ("whole", "pause", "resume", "home") if connection.eligible(a, status)}
            self.assertEqual(got, want, status)


class VoiceTests(LiveBase, SimpleTestCase):
    def setUp(self):
        super().setUp()
        name_rooms(self.robot, NAMES)
        acts(self.robot)

    def run_tool(self, tool, args=None):
        return voice.run_tool(tool, args or {})

    def nothing_sent(self):
        self.assertEqual(self.robot.writes, [])
        self.assertEqual(self.channel.mqtt_writes(), [])

    def test_clean_rooms_sends_once_locally_and_shows_the_main_page(self):
        out = self.run_tool("clean_rooms", {"rooms": "the studio and gallery two", "passes": 2})
        self.assertIsInstance(out, ToolResult)
        self.assertEqual(out.answer, {"result": "sent",
                                      "say": "Sent to the robot to clean Studio and Gallery 2 twice."})
        self.assertEqual(self.robot.writes, [("app_segment_clean", [{"segments": [16, 19], "repeat": 2}])])
        self.assertEqual(self.channel.mqtt_writes(), [])
        self.assertEqual(out.show, reverse("roborock_index") + "?view=overlay")
        self.assertIsNone(out.open)

    def test_whole_home_says_sent_never_started(self):
        out = self.run_tool("clean_home")
        self.assertEqual(out.answer, {"result": "sent", "say": voice.SAY["sent_whole"]})
        self.assertEqual(out.show, reverse("roborock_index") + "?view=overlay")
        self.assertEqual(self.sends("app_start"), 1)
        self.assertNotIn("Started", " ".join(voice.SAY.values()))

    def test_ambiguous_room_returns_candidates_and_sends_nothing(self):
        out = self.run_tool("clean_rooms", {"rooms": "gallery"})
        self.assertEqual(out, {"result": "ambiguous", "candidates": ["Gallery 1", "Gallery 2"], "resolved": [],
                               "say": "Which one: Gallery 1 or Gallery 2?"})
        self.nothing_sent()

    def test_clean_the_studio_floor_sends_without_asking(self):
        out = self.run_tool("clean_rooms", {"rooms": "the studio floor"})
        self.assertEqual(out.answer, {"result": "sent", "say": "Sent to the robot to clean Studio."})
        self.assertEqual(self.robot.writes, [("app_segment_clean", [{"segments": [16]}])])

    def test_a_compound_name_with_a_trailing_floor_is_one_room_not_split(self):
        # Reviewer's repro: "Bed and bath floor" must be the one room, never Bed + Bath.
        name_rooms(self.robot, {**NAMES, 16: "Bed", 17: "Bath"})
        out = self.run_tool("clean_rooms", {"rooms": "bed and bath floor"})
        self.assertEqual(out.answer, {"result": "sent", "say": "Sent to the robot to clean Bed and bath."})
        self.assertEqual(self.robot.writes, [("app_segment_clean", [{"segments": [20]}])])

    def test_a_real_list_still_splits_next_to_a_compound_name(self):
        name_rooms(self.robot, {**NAMES, 16: "Bed", 17: "Bath"})
        out = self.run_tool("clean_rooms", {"rooms": "bed and the pantry floor, bath"})
        self.assertEqual(out["result"], "unknown_room")
        self.nothing_sent()   # "pantry floor" isn't a room now: nothing goes until it's all resolved
        out = self.run_tool("clean_rooms", {"rooms": "bed floor and bath, gallery 2"})
        self.assertEqual(out.answer["result"], "sent")
        self.assertEqual(self.robot.writes, [("app_segment_clean", [{"segments": [16, 17, 19]}])])

    def test_a_partly_resolved_request_sends_nothing(self):
        for rooms in ("studio, gallery", "studio, garage", "studio and garage"):
            out = self.run_tool("clean_rooms", {"rooms": rooms})
            self.assertIn(out["result"], ("ambiguous", "unknown_room"), rooms)
        self.nothing_sent()

    def test_the_full_name_resolves_a_clarification(self):
        out = self.run_tool("clean_rooms", {"rooms": "Gallery 2", "clarifying": True})
        self.assertEqual(out.answer["result"], "sent")
        self.assertEqual(self.robot.writes, [("app_segment_clean", [{"segments": [19]}])])

    def test_one_failed_clarification_says_pick_on_the_screen_and_never_loops(self):
        for rooms in ("gallery", "garage"):
            out = self.run_tool("clean_rooms", {"rooms": rooms, "clarifying": True})
            self.assertEqual(out, {"result": "pick_on_screen", "say": voice.SAY["pick"]})
        self.nothing_sent()

    def test_two_rooms_with_the_same_name_go_to_the_room_list(self):
        name_rooms(self.robot, {**NAMES, 19: "Gallery 1"})
        out = self.run_tool("clean_rooms", {"rooms": "gallery 1"})
        self.assertEqual(out, {"result": "pick_on_screen", "say": voice.SAY["pick"]})
        self.nothing_sent()

    def test_unknown_room_lists_every_room_when_there_are_few(self):
        out = self.run_tool("clean_rooms", {"rooms": "garage"})
        self.assertEqual(out["result"], "unknown_room")
        self.assertEqual(out["say"], "I don't know a room called garage. The rooms are "
                                     "Bed and bath, Gallery 1, Gallery 2, Pantry and Studio.")
        self.nothing_sent()

    def test_unknown_room_offers_the_closest_three_when_there_are_many(self):
        more = {21: "Loft", 22: "Boathouse", 23: "Atelier"}
        self.robot.mapping += [[seg, str(9100 + seg), 14] for seg in more]
        name_rooms(self.robot, {**NAMES, **more})
        out = self.run_tool("clean_rooms", {"rooms": "loftt room"})
        self.assertEqual(out["result"], "unknown_room")
        self.assertTrue(out["say"].startswith("I don't know a room called loftt room. Try a room like Loft, "),
                        out["say"])
        self.assertTrue(out["say"].endswith(", or say the whole home."))
        self.assertEqual(len(out["rooms"]), 8)
        self.nothing_sent()

    def test_a_room_erased_from_the_map_is_not_a_voice_room(self):
        # #29: the robot lists it, but every pixel is marked removed on the map.
        self.robot.map_bytes = fakes.ten_r_like(removed=[(61, 32, 119, 59)])   # all of 19, "Gallery 2"
        self.assertTrue(self.conn.call(self.conn.refresh_map(), 5))
        out = self.run_tool("clean_rooms", {"rooms": "gallery 2"})
        self.assertEqual(out, {"result": "not_on_map", "rooms": ["Gallery 2"],
                               "say": "Gallery 2 isn't on the robot's map, so I didn't start a clean."})
        self.nothing_sent()
        out = self.run_tool("clean_rooms", {"rooms": "garage"})
        self.assertEqual(out["say"], "I don't know a room called garage. The rooms are "
                                     "Bed and bath, Gallery 1, Pantry and Studio.", "never offered")
        self.nothing_sent()

    def test_a_hidden_room_never_falls_through_to_a_similar_name(self):
        # Reviewer's repro: "Office" erased from the map, "Office Nook" still drawn.
        name_rooms(self.robot, {**NAMES, 18: "Office Nook", 19: "Office"})
        self.robot.map_bytes = fakes.ten_r_like(removed=[(61, 32, 119, 59)])   # all of 19
        self.assertTrue(self.conn.call(self.conn.refresh_map(), 5))
        for said in ("office", "the office", "office room", "studio and office"):
            out = self.run_tool("clean_rooms", {"rooms": said})
            self.assertEqual(out["result"], "not_on_map", said)
            self.assertEqual(out["say"], "Office isn't on the robot's map, so I didn't start a clean.", said)
        self.nothing_sent()
        out = self.run_tool("clean_rooms", {"rooms": "office nook"})
        self.assertEqual(out.answer["say"], "Sent to the robot to clean Office Nook.")
        self.assertEqual(self.robot.writes, [("app_segment_clean", [{"segments": [18]}])])

    def test_a_hidden_room_is_refused_at_dispatch_too(self):
        # A reply matched before the room was hidden: the write path refuses it itself.
        self.robot.map_bytes = fakes.ten_r_like(removed=[(61, 32, 119, 59)])   # all of 19
        self.assertTrue(self.conn.call(self.conn.refresh_map(), 5))
        with patch.object(ui, "hidden", return_value=frozenset()):
            out = self.run_tool("clean_rooms", {"rooms": "gallery 2"})
        self.assertEqual(out, {"result": "not_sent",
                               "say": "That room isn't on the robot's map, so I didn't start a clean."})
        self.nothing_sent()

    def test_an_unnamed_area_is_not_a_voice_room(self):
        name_rooms(self.robot, {s: n for s, n in NAMES.items() if s != 20})
        out = self.run_tool("clean_rooms", {"rooms": "unnamed room 1"})
        self.assertEqual(out["result"], "unknown_room")
        self.assertNotIn("Unnamed", out["say"])
        self.nothing_sent()

    def test_names_are_read_live_on_each_call(self):
        name_rooms(self.robot, {**NAMES, 16: "Workshop"})
        self.assertEqual(self.run_tool("clean_rooms", {"rooms": "studio"})["result"], "unknown_room")
        out = self.run_tool("clean_rooms", {"rooms": "workshop"})
        self.assertEqual(out.answer["say"], "Sent to the robot to clean Workshop.")

    def test_a_rename_between_match_and_send_sends_nothing(self):
        real = voice._Call.binding

        def then_rename(call):
            out = real(call)
            name_rooms(self.robot, {**NAMES, 16: "Workshop"})
            return out
        with patch.object(voice._Call, "binding", then_rename):
            out = self.run_tool("clean_rooms", {"rooms": "studio"})
        self.assertEqual(out, {"result": "not_sent", "say": voice.SAY["map_changed"]})
        self.nothing_sent()

    def test_a_relink_between_match_and_send_sends_nothing(self):
        real = voice._Call.binding
        other = fakes.StaticConnection()

        def then_relink(call):
            out = real(call)
            connection.set_manager(other)
            return out
        with patch.object(voice._Call, "binding", then_relink):
            out = self.run_tool("clean_rooms", {"rooms": "studio"})
        self.assertEqual(out, {"result": "not_sent", "say": voice.SAY["relinked"]})
        self.nothing_sent()
        self.assertEqual(other.commands, [])

    def test_still_connecting_sends_nothing(self):
        self.local.is_connected = False
        with patch.object(voice, "READY_WAIT", 0.3):
            for tool, args in (("clean_rooms", {"rooms": "studio"}), ("clean_home", {}), ("send_home", {})):
                self.assertEqual(self.run_tool(tool, args), {"result": "not_sent", "say": voice.SAY["not_ready"]})
        self.nothing_sent()

    def test_the_callers_deadline_carries_into_the_write(self):
        """The hub stops waiting for a tool before WRITE_DEADLINE: a slow liveness read that
        leaves too little of the tool's own budget sends nothing."""
        self.robot.delay["get_status"] = 1.6
        with patch.object(voice, "TOOL_BUDGET", 3.5):
            out = self.run_tool("clean_home")
        self.assertEqual(out, {"result": "not_sent", "say": voice.SAY["unreachable"]})
        self.nothing_sent()

    def test_too_little_time_left_touches_nothing(self):
        """A caller already near its deadline gets "not sent" at once: no liveness read is
        queued on the loop behind other work, and nothing is written."""
        self.poll()
        before = list(self.robot.reads)
        out = self.conn.command("whole", gen=self.conn.gen,
                                deadline=time.monotonic() + connection.SEND_RESERVE - 0.5)
        self.assertEqual(out, {"result": "not_sent", "reason": "timeout"})
        self.assertEqual(self.robot.reads, before)
        self.nothing_sent()

    def test_a_late_reply_is_not_confirmed_and_never_resent(self):
        self.robot.behaviour["app_start"] = "silent"
        with patch.object(voice, "TOOL_BUDGET", 4.5):
            out = self.run_tool("clean_home")
        self.assertEqual(out.answer, {"result": "not_confirmed", "say": voice.SAY["maybe_start"]})
        self.assertEqual(out.show, reverse("roborock_index") + "?view=overlay")
        self.assertEqual(self.sends("app_start"), 1)
        self.assertEqual(self.channel.mqtt_writes(), [])

    def test_pause_resume_and_send_home(self):
        self.cleaning(in_cleaning=3, state=18)
        self.poll()
        for tool in ("pause", "resume", "send_home"):
            self.assertEqual(self.run_tool(tool), {"result": "sent", "say": voice.SAY["sent"]}, tool)
        self.assertEqual([w for w, _ in self.robot.writes], ["app_pause", "resume_segment_clean", "app_charge"])
        self.assertEqual(self.channel.mqtt_writes(), [])

    def test_nothing_to_pause_or_resume(self):
        self.assertEqual(self.run_tool("pause"), {"result": "not_sent", "say": voice.SAY["not_running"]})
        self.assertEqual(self.run_tool("resume"), {"result": "not_sent", "say": voice.SAY["not_paused"]})
        self.assertEqual(self.run_tool("send_home"), {"result": "not_sent", "say": voice.SAY["already_home"]})
        self.cleaning()
        self.assertEqual(self.run_tool("clean_home"), {"result": "not_sent", "say": voice.SAY["busy_robot"]})
        self.assertEqual(self.robot.writes, [])

    def test_a_revoked_sign_in_with_a_reachable_robot_still_works(self):
        fakes.seed_account(revoked=int(time.time()))
        self.assertEqual(self.run_tool("clean_home").answer["result"], "sent")

    def test_not_set_up(self):
        store.wipe_all()
        self.assertEqual(self.run_tool("status"), {"result": "not_sent", "say": voice.SAY["not_set_up"]})
        self.nothing_sent()

    def test_status_line(self):
        self.assertEqual(self.run_tool("status")["say"], "The robot is on its dock, battery 100 percent.")
        self.cleaning(battery=64)
        self.poll()
        self.assertEqual(self.run_tool("status")["say"], "The robot is cleaning, battery 64 percent.")
        self.assertEqual(self.robot.writes, [])

    def hook_tool(self, rooms, **args):
        status, body = endpoints.hook(spec, {"hook": "run_tool", "tool_id": "clean_rooms",
                                             "args": dict(args, rooms=rooms)})
        self.assertEqual(status, 200)
        return body["result"].get("_bdh", {}).get("answer", body["result"])

    def test_a_number_is_never_fuzzed_into_another_room(self):
        """"Gallery 3" when only Gallery 1 and 2 exist is unknown, never Gallery 2."""
        name_rooms(self.robot, {**NAMES, 18: "Studio 2"})
        for said in ("gallery 3", "studio 3", "galery 3"):
            self.assertEqual(self.hook_tool(said)["result"], "unknown_room", said)
        self.nothing_sent()

    def test_an_exact_full_name_wins_over_splitting(self):
        """A room called "Studio, Pantry" beside rooms "Studio" and "Pantry"."""
        self.assertEqual(voice.match_rooms("bed and bath, studio", NAMES), {"segs": [20, 16]})
        name_rooms(self.robot, {**NAMES, 20: "Studio, Pantry"})
        out = self.hook_tool("studio, pantry")
        self.assertEqual(out["result"], "sent", out)
        self.assertEqual(self.robot.writes, [("app_segment_clean", [{"segments": [20]}])])

    def test_a_clarification_keeps_the_other_rooms(self):
        """Both calls, as the tool's instructions tell the assistant to make them."""
        first = self.hook_tool("studio, gallery", passes=2)
        self.assertEqual((first["result"], first["candidates"], first["resolved"]),
                         ("ambiguous", ["Gallery 1", "Gallery 2"], ["Studio"]))
        self.nothing_sent()
        self.assertIn("full original list", voice.TOOLS[0].description)
        second = self.hook_tool("studio, Gallery 2", passes=2, clarifying=True)
        self.assertEqual(second["result"], "sent")
        self.assertEqual(self.robot.writes, [("app_segment_clean", [{"segments": [16, 19], "repeat": 2}])])

    def test_status_after_a_failed_refresh_is_not_given_as_current(self):
        self.cleaning()
        self.poll()
        self.assertEqual(self.run_tool("status")["say"], "The robot is cleaning, battery 100 percent.")
        self.conn.status_at -= connection.STALE_AFTER + 5        # the last sample is old...
        self.local.is_connected = False                         # ...and the robot dropped off Wi-Fi
        self.assertEqual(self.run_tool("status"), {"result": "unknown", "say": "I can't reach the robot right now."})

    def test_the_error_line_keeps_its_own_capitals(self):
        self.robot.status.update(error_code=5)
        self.poll()
        with patch.dict("bdh_roborock.ui.ERRORS", {5: "Wheel jammed near the TV"}):
            self.assertEqual(self.run_tool("status")["say"], "The robot needs help: wheel jammed near the TV.")

    def test_tools_are_for_everyone_and_need_no_tap(self):
        status, body = endpoints.hook(spec, {"hook": "tools"})
        self.assertEqual(status, 200)
        self.assertEqual({t["id"] for t in body["result"]},
                         {"clean_rooms", "clean_home", "pause", "resume", "send_home", "status"})
        for tool in voice.TOOLS:
            self.assertEqual((tool.touch, tool.confirm, tool.modes), (False, False, ALL_MODES), tool.id)
        self.assertNotIn("number", json.dumps(voice.TOOLS[0].params))   # no ordinal parameter

    def test_run_tool_through_the_hub_hook(self):
        status, body = endpoints.hook(spec, {"hook": "run_tool", "tool_id": "clean_rooms",
                                             "args": {"rooms": "pantry"}})
        self.assertEqual(status, 200)
        envelope = body["result"]["_bdh"]
        self.assertEqual(envelope["answer"]["say"], "Sent to the robot to clean Pantry.")
        self.assertEqual(envelope["show"], reverse("roborock_index") + "?view=overlay")


class ShortcutTests(LiveBase, SimpleTestCase):
    def setUp(self):
        super().setUp()
        acts(self.robot)

    def listed(self):
        return [s.id for s in homepage.shortcuts()]

    def test_listed_from_live_status(self):
        self.assertEqual(self.listed(), ["whole"])
        self.cleaning()
        self.poll()
        self.assertEqual(self.listed(), ["pause", "home"])
        self.robot.status.update(state=10, in_cleaning=1)
        self.poll()
        self.assertEqual(self.listed(), ["resume", "home"])
        self.robot.status.update(state=6)
        self.poll()
        self.assertEqual(self.listed(), [])

    def test_a_tap_sends_once_locally(self):
        self.assertEqual(homepage.run_shortcut("whole"), homepage.SENT)
        self.assertEqual(self.robot.writes, [("app_start", [])])
        self.assertEqual(self.channel.mqtt_writes(), [])
        for action in ("pause", "resume", "home"):
            self.assertEqual(homepage.run_shortcut(action), homepage.SENT, action)
        self.assertEqual([w for w, _ in self.robot.writes], ["app_start", "app_pause", "app_start", "app_charge"])

    def test_a_stale_tap_is_neutral_and_sends_nothing(self):
        """Listed on an older sample; the fresh one under the lock says it no longer applies."""
        self.cleaning()
        self.poll()
        self.assertIn("pause", self.listed())
        self.robot.status.update(DOCKED)                       # docked since the listing
        self.assertEqual(homepage.run_shortcut("pause"), "Not cleaning")
        self.assertEqual(homepage.run_shortcut("home"), "Already docked")
        self.assertEqual(homepage.run_shortcut("resume"), "Not cleaning")
        self.robot.status.update(state=5, in_cleaning=1)       # started from the Roborock app
        self.assertEqual(homepage.run_shortcut("whole"), "Already cleaning")
        self.assertEqual(homepage.run_shortcut("resume"), "Already cleaning")
        self.robot.status.update(state=6)
        self.assertEqual(homepage.run_shortcut("home"), "Going home")
        self.assertEqual(self.robot.writes, [])

    def test_a_whole_home_tap_while_returning_says_going_home(self):
        self.robot.status.update(state=6, in_cleaning=0)
        self.assertEqual(homepage.run_shortcut("whole"), "Going home")
        self.assertEqual(self.robot.writes, [])

    def cold(self, delay):
        """A fresh process woken by the tap: local session comes up after ``delay`` s."""
        cold = fakes.fake_connection()
        factory = cold._factory

        async def slow(*a):
            await asyncio.sleep(delay)
            return await factory(*a)
        cold._factory = slow
        connection.set_manager(cold)
        self.addCleanup(cold.close)
        return cold

    def test_the_first_tap_after_idle_stop_waits_for_the_connection(self):
        cold = self.cold(0.8)
        self.assertEqual(homepage.run_shortcut("whole"), homepage.SENT)
        self.assertEqual(cold.fake_robot.writes, [("app_start", [])])

    def test_a_cold_start_slower_than_the_budget_sends_nothing(self):
        cold = self.cold(homepage.SHORTCUT_BUDGET + 1)
        with self.assertRaisesMessage(ToolError, "Still connecting"):
            homepage.run_shortcut("whole")
        self.assertEqual(cold.fake_robot.writes, [])

    def test_a_robot_error_is_a_failure_not_a_stale_tap(self):
        self.robot.status.update(error_code=3)
        with self.assertRaises(ToolError):
            homepage.run_shortcut("whole")
        self.assertEqual(self.robot.writes, [])

    def test_a_lost_reply_is_not_confirmed_and_sent_once(self):
        self.robot.behaviour["app_start"] = "silent"
        self.assertEqual(homepage.run_shortcut("whole"), homepage.NOT_CONFIRMED)
        self.assertEqual(self.sends("app_start"), 1)
        self.assertEqual(self.channel.mqtt_writes(), [])

    def test_the_hubs_short_wait_carries_into_the_write(self):
        self.robot.delay["get_status"] = 2.5
        with self.assertRaises(ToolError):
            homepage.run_shortcut("whole")
        self.assertEqual(self.sends("app_start"), 0)

    def test_a_revoked_sign_in_with_a_reachable_robot_still_works(self):
        fakes.seed_account(revoked=int(time.time()))
        self.assertEqual(self.listed(), ["whole"])
        self.assertEqual(homepage.run_shortcut("whole"), homepage.SENT)

    def test_through_the_hub_hooks(self):
        status, body = endpoints.hook(spec, {"hook": "shortcuts"})
        self.assertEqual((status, [s["id"] for s in body["result"]]), (200, ["whole"]))
        status, body = endpoints.hook(spec, {"hook": "run_shortcut", "shortcut_id": "home"})
        self.assertEqual((status, body), (200, {"result": "Already docked"}))
        status, body = endpoints.hook(spec, {"hook": "run_shortcut", "shortcut_id": "app_start"})
        self.assertEqual(status, 422)
        self.assertEqual(self.robot.writes, [])


class ShortcutListingTests(fakes.Base, SimpleTestCase):
    """Without a live sample, the cached one counts only by its own sample time."""

    def setUp(self):
        super().setUp()
        fakes.seed_account()
        self.conn = fakes.StaticConnection(status=None)
        connection.set_manager(self.conn)
        self.robot = store.duid_hash(fakes.CANARY["duid"])

    def test_cached_status_is_judged_by_its_sample_time(self):
        now = int(time.time())
        store.update_cache(self.robot, status=DOCKED, status_at=now - homepage.CACHED_FOR - 5)
        self.assertEqual(homepage.shortcuts(), [])        # the cache file itself was just written
        store.update_cache(self.robot, status=DOCKED, status_at=now - 60)
        self.assertEqual([s.id for s in homepage.shortcuts()], ["whole"])
        store.update_cache(self.robot, status=DOCKED, status_at=None)
        self.assertEqual(homepage.shortcuts(), [])

    def test_an_old_live_sample_lists_nothing(self):
        self.conn.status, self.conn.status_at = dict(DOCKED), time.time() - homepage.LIVE_FOR - 1
        self.assertEqual(homepage.shortcuts(), [])
        self.conn.status_at = time.time()
        self.assertEqual([s.id for s in homepage.shortcuts()], ["whole"])

    def test_no_lan_grant_or_no_account_lists_nothing(self):
        self.conn.status, self.conn.status_at = dict(DOCKED), time.time()
        with patch.object(connection, "lan_granted", lambda: False):
            self.assertEqual(homepage.shortcuts(), [])
        store.wipe_all()
        self.assertEqual(homepage.shortcuts(), [])
        with self.assertRaises(ToolError):
            homepage.run_shortcut("whole")
        self.assertEqual(self.conn.commands, [])
