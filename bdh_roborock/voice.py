"""Assistant tools: "clean the studio", "pause the vacuum", "is it done?".

Every tool reads the room names live from the robot's own binding on each
call, sends at most one command through :meth:`Connection.command` (the same
checks as a tap, including the send-time binding check), and answers with a
``say`` line for the assistant to speak as written.

Starts run without a tap (rule 11's low-risk, stoppable exception): a clean
the robot acknowledged shows the app's main page on the screen that heard it,
with Pause and Send home on it. Nothing watches for the start itself, so the
answer is "Sent to the robot", never "Started".

Nothing is guessed: a room that matches more than one name returns the
candidates so the assistant asks, and nothing is sent until every room asked
for resolves to exactly one. After one failed clarification the answer says
to pick the room on the screen.
"""

import difflib
import re
import time

from bdh_sdk import ALL_MODES
from bdh_sdk.tools import Tool, ToolError, ToolResult
from django.urls import reverse

from . import connection, dock, store, ui

TOOL_BUDGET = 16.0     # the hub stops waiting for a tool after 20 s
READY_WAIT = 8.0       # how long a cold start may take to come up before "still connecting"
MAX_ROOMS_TEXT = 200
FUZZY = 0.85

# ---- spoken lines (bdh-ux, final copy) ----------------------------------------

SAY = {
    "sent": "Sent to the robot.",
    "sent_whole": "Sent to the robot to clean the whole home.",
    "maybe_start": "I couldn't confirm it started. Check the robot before asking again.",
    "maybe_other": "I couldn't confirm the robot got that. Check the robot before asking again.",
    "busy_robot": "The robot is busy right now, so I didn't start anything.",
    "not_running": "The robot isn't cleaning, so there's nothing to pause.",
    "not_paused": "The robot isn't paused, so there's nothing to resume.",
    "already_home": "The robot is already on its dock.",
    "robot_error": "The robot needs help, so I didn't start anything. Check the robot.",
    "map_changed": "The robot's rooms just changed, so nothing was sent. Please ask again.",
    "map_unverified": ("I can't check the robot's rooms right now, so nothing was sent. "
                       "You can still ask for the whole home."),
    "not_ready": "The robot is still connecting, so nothing was sent. Ask me again in a moment.",
    "unreachable": "I can't reach the robot right now, so nothing was sent.",
    "robot_refused": "The robot didn't accept that, so nothing started. Check the robot.",
    "busy": "The robot is still handling the last request. Ask again in a moment.",
    "not_set_up": "The robot vacuum isn't set up on this hub yet.",
    "relinked": "The robot connection just restarted, so nothing was sent. Please ask again.",
    "pick": "I still can't tell which room you mean. You can choose it in the Roborock app.",
    "room_hidden": "That room isn't on the robot's map, so I didn't start a clean.",
}

# Command refusal codes -> line. Anything not listed can't reach the robot.
_REASONS = {
    "busy_robot": "busy_robot", "not_running": "not_running", "not_paused": "not_paused",
    "already_home": "already_home", "robot_error": "robot_error", "map_changed": "map_changed",
    "map_unverified": "map_unverified", "floors": "map_unverified", "robot_refused": "robot_refused",
    "unsupported": "robot_refused", "busy": "busy", "notready": "not_set_up", "relinked": "relinked",
    "room_hidden": "room_hidden",
}

_DESCRIBE_SAY = " Speak the reply's 'say' text as written."

TOOLS = (
    Tool("clean_rooms", "Clean rooms",
         "Start the robot vacuum on the rooms the user named. If the reply has 'candidates', ask using its "
         "'say', then call again with the full original list, the unclear room replaced by the chosen name, "
         "the same passes and clarifying=true." + _DESCRIBE_SAY,
         params={"type": "object", "properties": {
             "rooms": {"type": "string", "minLength": 1, "maxLength": MAX_ROOMS_TEXT,
                       "description": "The rooms as the user said them, separated by commas."},
             "passes": {"type": "integer", "minimum": 1, "maximum": 3,
                        "description": "How many times to clean them; 1 unless the user asks for more."},
             "clarifying": {"type": "boolean",
                            "description": "True when this call answers your own question about which room."},
         }, "required": ["rooms"]},
         modes=ALL_MODES),
    Tool("clean_home", "Clean the whole home",
         "Start the robot vacuum on a full clean of the whole home." + _DESCRIBE_SAY, modes=ALL_MODES),
    Tool("pause", "Pause the vacuum", "Pause the robot vacuum while it is cleaning." + _DESCRIBE_SAY,
         modes=ALL_MODES),
    Tool("resume", "Resume the vacuum", "Resume the robot vacuum's paused clean." + _DESCRIBE_SAY,
         modes=ALL_MODES),
    Tool("send_home", "Send the vacuum home", "Send the robot vacuum back to its dock." + _DESCRIBE_SAY,
         modes=ALL_MODES),
    Tool("status", "Vacuum status",
         "What the robot vacuum is doing now and its battery level." + _DESCRIBE_SAY,
         modes=ALL_MODES, readonly=True),
)


def tools(mode=None):
    return list(TOOLS)


def _say(key, **extra):
    return dict({"say": SAY[key]}, **extra)


# ---- room matching ------------------------------------------------------------

_NUMBERS = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7",
            "eight": "8", "nine": "9", "ten": "10", "first": "1", "second": "2", "third": "3"}


def normalise(text):
    """Casefold, ``&`` as "and", no punctuation, digits split from letters,
    number words as digits, no leading "the"."""
    text = text.casefold().replace("&", " and ")
    text = re.sub(r"[^\w\s]|_", " ", text)
    text = re.sub(r"(?<=[^\W\d])(?=\d)|(?<=\d)(?=[^\W\d])", " ", text)
    words = [_NUMBERS.get(w, w) for w in text.split()]
    if words and words[0] == "the":
        words = words[1:]
    return " ".join(words)


# Words that may surround a room's name without naming another room ("the pantry room").
_FILLER = frozenset({"room", "area", "please", "just", "only", "too", "also", "now"})
# A trailing word that may be dropped when the rest is a room's exact full name.
_GENERIC = frozenset({"floor", "floors", "room"})


def _contains(words, part):
    n = len(part)
    return n > 0 and any(words[i:i + n] == part for i in range(len(words) - n + 1))


def _within(said, name):
    """``name`` was said with nothing but filler around it: "studio garage" names
    two rooms, so it must not quietly become "studio"."""
    n = len(name)
    return n > 0 and any(said[i:i + n] == name and set(said[:i] + said[i + n:]) <= _FILLER
                         for i in range(len(said) - n + 1))


def _digits(key):
    return [w for w in key.split() if w.isdigit()]


def _exact(key, norm):
    """The exact-name tiers, on a normalised ``key`` against ``{seg: normalised
    name}``: the full name, else the full name once a trailing floor/floors/room
    is dropped ("kitchen floor"). ``(seg, None)``, ``(None, [segs])`` for two
    rooms with that very name, or ``None`` when neither tier hits."""
    exact = [seg for seg, n in norm.items() if n == key]
    if len(exact) == 1:
        return exact[0], None
    if exact:
        return None, exact
    words = key.split()
    if len(words) > 1 and words[-1] in _GENERIC:
        trimmed = [seg for seg, n in norm.items() if n == " ".join(words[:-1])]
        if len(trimmed) == 1:
            return trimmed[0], None
    return None


def match_one(piece, rooms):
    """``piece`` against ``{seg: name}``: ``(seg, None)`` or ``(None, candidates)``.

    Tiers, first that hits wins: the exact name (or exact once a trailing
    floor/room is dropped); a whole-word part of a name (or a name inside what
    was said); a close spelling. More than one hit in a tier is ambiguous
    (candidates); none at all is ``(None, [])``.
    """
    key = normalise(piece)
    if not key:
        return None, []
    norm = {seg: normalise(name) for seg, name in rooms.items()}
    hit = _exact(key, norm)
    if hit is not None:
        return hit
    words = key.split()
    part = [seg for seg, n in norm.items() if _contains(n.split(), words) or _within(words, n.split())]
    if len(part) == 1:
        return part[0], None
    if part:
        return None, part
    numbers = _digits(key)
    close = [seg for seg, n in norm.items()
             if _digits(n) == numbers and difflib.SequenceMatcher(None, key, n).ratio() >= FUZZY]
    if len(close) == 1:
        return close[0], None
    return None, close


def _pieces(text, norm):
    """``text`` split at commas and semicolons, except where consecutive pieces
    together are exactly one room's full name ("Living, Dining", or with a
    trailing floor/room: "Living, Dining floor")."""
    pieces = [p.strip() for p in re.split(r"[,;]", text) if p.strip()]
    out, i = [], 0
    while i < len(pieces):
        for j in range(len(pieces), i, -1):
            if j == i + 1 or _exact(normalise(" ".join(pieces[i:j])), norm) is not None:
                out.append(" ".join(pieces[i:j]))
                i = j
                break
    return out


def match_rooms(text, rooms):
    """Every room in ``text`` -> ``{"segs": [...]}``, or the first problem:
    ``{"ambiguous": piece, "candidates": [seg...]}`` / ``{"unknown": piece}``, with
    the rooms that did resolve as ``resolved`` (never sendable: no ``segs``)."""
    segs, problems = [], []
    norm = {seg: normalise(name) for seg, name in rooms.items()}
    for piece in _pieces(text, norm):
        key = normalise(piece)
        if re.search(r"\b(and|plus)\b", key) and _exact(key, norm) is None:
            # "studio and pantry" (or "studio & pantry"): split unless the whole
            # phrase is a room's own name, as said or with a trailing floor/room
            # ("bed and bath", "bed and bath floor").
            parts = [(p, *match_one(p, rooms)) for p in re.split(r"\b(?:and|plus)\b", key) if p.strip()]
        else:
            parts = [(piece, *match_one(piece, rooms))]
        for part, seg, candidates in parts:
            if seg is not None:
                if seg not in segs:
                    segs.append(seg)
            elif candidates:
                problems.append({"ambiguous": part.strip(), "candidates": candidates})
            else:
                problems.append({"unknown": part.strip()})
    if not segs and not problems:
        problems.append({"unknown": text.strip()})
    for kind in ("ambiguous", "unknown"):
        for problem in problems:
            if kind in problem:
                return dict(problem, resolved=segs)
    return {"segs": segs}


def _or_list(names):
    names = list(names)
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]


def _closest(piece, rooms, n=3):
    key = normalise(piece)
    ranked = sorted(rooms.items(), key=lambda kv: (-difflib.SequenceMatcher(None, key, normalise(kv[1])).ratio(),
                                                   kv[1].casefold()))
    return [name for _seg, name in ranked[:n]]


# ---- the connection side ------------------------------------------------------

class _Gone(Exception):
    def __init__(self, key):
        super().__init__(key)
        self.key = key


class _Call:
    """One tool call: one connection, one link, one deadline."""

    def __init__(self):
        self.deadline = time.monotonic() + TOOL_BUDGET
        if not connection.lan_granted() or not store.home_data() or not store.user_data():
            raise _Gone("not_set_up")
        self.conn = connection.manager()
        if not self.conn.ensure_started():
            raise _Gone("relinked" if store.home_data() else "not_set_up")
        self.gen = self.conn.gen

    def left(self):
        return self.deadline - time.monotonic()

    def ready(self, wait=READY_WAIT):
        """Wait (within the budget) until local TCP is up; else "still connecting"."""
        end = time.monotonic() + max(0.0, min(wait, self.left() - connection.SEND_RESERVE))
        while True:
            self.check()
            if self.conn.local_ready():
                return
            if time.monotonic() >= end:
                raise _Gone("not_ready")
            time.sleep(0.1)

    def check(self):
        if self.conn.closed or connection.manager() is not self.conn or self.conn.gen != self.gen:
            raise _Gone("relinked")

    def binding(self):
        """The robot's room binding, read live: ``(Binding, {seg: name} shown, {seg: name} hidden)``.

        Hidden rooms are ones the current map doesn't show (#29): never
        offered, but still matched, so a name that means one of them is
        refused instead of falling through to a similar room.
        """
        def left():
            remaining = self.deadline - time.monotonic() - connection.SEND_RESERVE
            if remaining <= 0.5:
                raise connection.Refused("timeout")
            return remaining
        try:
            binding, _status = self.conn.call(self.conn._read_binding(left),
                                              max(0.1, self.left() - connection.SEND_RESERVE))
        except connection.Refused as err:
            raise _Gone("unreachable" if err.code == "timeout" else
                        "map_changed" if err.code == "map_changed" else "map_unverified") from None
        except Exception:  # noqa: BLE001 - a timeout or a dropped socket: nothing was sent
            raise _Gone("unreachable") from None
        self.check()
        names = binding.names or {}
        # Rooms the current map doesn't show aren't offered by voice either (#29).
        snap = self.conn.map_snapshot()
        gone = ui.hidden(self.conn, snap, self.conn.map_view(snap), binding)
        named = {seg: names[str(iot)] for seg, iot in binding.mapping.items() if names.get(str(iot))}
        rooms = {seg: name for seg, name in named.items() if seg not in gone}
        hidden = {seg: name for seg, name in named.items() if seg in gone}
        return binding, rooms, hidden

    def send(self, action, **kw):
        self.check()
        return self.conn.command(action, gen=self.gen, deadline=self.deadline, via="voice", **kw)


def _refused(result):
    reason = result.get("reason")
    if reason == "signedout":
        return "not_set_up" if not store.home_data() else "relinked"
    return _REASONS.get(reason, "unreachable")


# ---- the tools ----------------------------------------------------------------

def run_tool(tool_id, args, mode=None):
    handler = _HANDLERS.get(tool_id)
    if handler is None:
        raise ToolError("Unknown tool")
    try:
        return handler(args or {})
    except _Gone as gone:
        return _say(gone.key, result="not_sent")


def _start(result, what_said):
    """A start's answer; one the robot may have taken shows the main page (rule 49).

    The start is always sent, never refused for the dock (#23); a blocked dock
    adds one heads-up sentence. Attention-only conditions add nothing.
    """
    status = connection.manager().status or {}
    if result["result"] == connection.NOT_SENT:
        return _with(_say(_refused(result), result="not_sent"), dock.refused_note(status))
    if result["result"] == connection.MAYBE:
        answer = _with(_say("maybe_start", result="not_confirmed"), dock.refused_note(status))
    else:
        answer = _with({"result": "sent", "say": what_said}, dock.heads_up(status))
    return ToolResult(answer, show=reverse("roborock_index") + "?view=overlay")


def _off_map(names):
    """A named room the map doesn't show (#29): nothing is sent, nothing else is tried."""
    names = list(names)
    verb = "isn't" if len(names) == 1 else "aren't"
    return {"result": "not_on_map", "rooms": names,
            "say": f"{ui.join_names(names)} {verb} on the robot's map, so I didn't start a clean."}


def _with(answer, extra):
    if extra:
        answer["say"] = f"{answer['say']} {extra}"
    return answer


def _times(passes):
    return {2: " twice", 3: " three times"}.get(passes, "")


def clean_rooms(args):
    text = args.get("rooms")
    if not isinstance(text, str) or not text.strip():
        raise ToolError("Say which rooms to clean.")
    passes = args.get("passes") or 1
    clarifying = bool(args.get("clarifying"))
    call = _Call()
    call.ready()
    binding, rooms, hidden = call.binding()
    if not rooms:
        return _say("map_unverified", result="not_sent")
    # Matched against every named room, hidden ones too: a name that means a
    # room the map doesn't show must not start a similar one instead (#29).
    found = match_rooms(text, {**rooms, **hidden})
    off_map = [hidden[s] for s in found.get("segs", found.get("resolved", [])) if s in hidden]
    if off_map:
        return _off_map(off_map)
    if "candidates" in found:
        shown = [s for s in found["candidates"] if s not in hidden]
        if not shown:
            return _off_map(sorted({hidden[s] for s in found["candidates"]}, key=str.casefold))
        found["candidates"] = shown
    if "segs" not in found:
        if clarifying:
            # One clarification already failed: pick it on the screen.
            return _say("pick", result="pick_on_screen")
        if "ambiguous" in found:
            names = sorted({rooms[s] for s in found["candidates"]}, key=str.casefold)
            if len(names) < 2:
                # Two rooms with the same name: only the room list can tell them apart.
                return _say("pick", result="pick_on_screen")
            resolved = [rooms[s] for s in found["resolved"]]
            return {"result": "ambiguous", "candidates": names, "resolved": resolved,
                    "say": f"Which one: {_or_list(names)}?"}
        names = sorted(rooms.values(), key=str.casefold)
        piece = found["unknown"]
        if len(names) <= 6:
            say = f"I don't know a room called {piece}. The rooms are {ui.join_names(names)}."
        else:
            say = (f"I don't know a room called {piece}. Try a room like {_or_list(_closest(piece, rooms))}, "
                   "or say the whole home.")
        return {"result": "unknown_room", "rooms": names, "say": say}
    segs = found["segs"]
    result = call.send("rooms", segments=segs, rev=binding.rev, passes=passes)
    return _start(result, f"Sent to the robot to clean {ui.join_names(rooms[s] for s in segs)}{_times(passes)}.")


def clean_home(args):
    call = _Call()
    call.ready()
    return _start(call.send("whole"), SAY["sent_whole"])


def _simple(action):
    call = _Call()
    call.ready()
    result = call.send(action)
    if result["result"] == connection.NOT_SENT:
        return _say(_refused(result), result="not_sent")
    if result["result"] == connection.MAYBE:
        return _say("maybe_other", result="not_confirmed")
    return _say("sent", result="sent")


def _first_lower(text):
    return text[:1].lower() + text[1:]


def _stuck_room(conn, current):
    """The room it stopped in, only from a drawing proved current (as the page's marker)."""
    try:
        snap, binding = conn.map_snapshot(), conn.binding
        if binding is None or not ui.is_bound(conn, binding):
            return None
        view = conn.map_view(snap)
        names = {r["seg"]: r["name"] for r in ui.rooms(conn, view, dict(binding.mapping),
                                                         ui.names_for(conn.room_names, binding))}
        mark = ui.marker(conn, snap, view, binding, current, names, "live")
        return mark.get("room") if mark else None
    except Exception:  # noqa: BLE001 - the plain answer still works
        return None


def status(args):
    call = _Call()
    conn = call.conn
    if conn.status is None or conn._clock() - (conn.status_at or 0) > connection.STALE_AFTER:
        try:
            call.ready(wait=4.0)
            call.conn.call(conn.refresh_status(), 3.0)
        except _Gone as gone:
            if gone.key != "not_ready":
                raise
        except Exception:  # noqa: BLE001
            pass
    current = conn.status
    if current is None or conn._clock() - (conn.status_at or 0) > connection.STALE_AFTER:
        # The refresh failed: an older sample is not the robot's state now.
        return {"result": "unknown", "say": "I can't reach the robot right now."}
    state = current.get("state")
    battery = current.get("battery")
    tail = f", battery {battery} percent." if isinstance(battery, int) else "."
    error = current.get("error_code")
    if error or state in ui.ERROR:
        room = _stuck_room(conn, current)
        if ui.stuck(error):
            say = f"The robot is stuck in {room}." if room else "The robot is stuck."
        else:
            say = f"The robot needs help: {_first_lower(ui.ERRORS.get(error, 'it has an error'))}."
    elif state in ui.OFFLINE:
        say = "I can't reach the robot right now."
    elif state in ui.CLEANING:
        room = None
        job, binding = conn.job, conn.binding
        if job and job.get("now") is not None and binding is not None:
            room = (binding.names or {}).get(str(binding.mapping.get(job["now"])))
        say = f"The robot is cleaning {room}{tail}" if room else f"The robot is cleaning{tail}"
    elif state == connection.PAUSED:
        say = "The robot is paused."
    elif state in ui.RETURNING:
        say = "The robot is heading back to the dock."
    elif state in ui.CHARGING | ui.CHARGED | set(ui.DOCK_BUSY):
        say = f"The robot is on its dock{tail}"
    else:
        say = f"The robot is off its dock and not cleaning{tail}"
    return {"result": "status", "say": say}


_HANDLERS = {
    "clean_rooms": clean_rooms,
    "clean_home": clean_home,
    "pause": lambda args: _simple("pause"),
    "resume": lambda args: _simple("resume"),
    "send_home": lambda args: _simple("home"),
    "status": status,
}
