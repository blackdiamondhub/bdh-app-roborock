"""What the dock needs, from the status the app already reads (#23).

``get_status`` carries two dock fields, both read-only and both clearing by
themselves once the dock sees the fix (no resolve call exists or is needed):

* ``dss``: 2-bit fields, ``(dss >> shift) & mask``. On the Saros dock 2 means
  OK, 1 means a problem and 0 means "not reported", so only ``== 1`` flags.
* ``dock_error_status``: one dock code at a time (python-roborock
  ``RoborockDockErrorCode``). It is a separate namespace from the robot's
  ``error_code``, even where the numbers overlap.

Everything the page, the tile, voice and the evening push say about the dock
comes from :data:`GROUPS` and :data:`SOURCES` below: the words, and which
signals block the next clean. Change them here only.
"""

# dss field -> (shift, mask). The hatch field is three bits wide.
DSS_FIELDS = {
    "clean": (2, 0b11),
    "dirty": (4, 0b11),
    "bag": (6, 0b11),
    "filter": (8, 0b11),
    "fluid": (10, 0b11),
    "hatch": (12, 0b111),
    "fan": (15, 0b11),
}
DSS_LIMIT = 1 << 17         # nothing above the fan field; larger (or negative) values are garbage
PROBLEM = 1

# One row per thing to fix. Within a group the most specific source's words win
# (a dock code beats dss), and the group blocks if any of its sources does.
#   name:   short, bold on the card and on the tile
#   action: what to do, on the card
#   say:    a clause for the push and voice ("the dirty-water tank is full"); blocking rows only
#   verb:   the push's one-condition instruction ("Empty it")
_WORDS = {
    "dirty_full": ("Dirty-water tank full",
                   "Empty the dirty-water tank, rinse it and push it back in until it clicks.",
                   "the dirty-water tank is full", "Empty it"),
    "dirty_check": ("Check the dirty-water tank",
                    "Empty it if it's full, then push it back in until it clicks.",
                    "the dirty-water tank may be full or not pushed in", "Check it"),
    "clean_empty": ("Clean-water tank empty",
                    "Fill the clean-water tank with tap water and push it back in until it clicks.",
                    "the clean-water tank is empty", "Fill it"),
    "clean_check": ("Check the clean-water tank",
                    "Fill it if it's empty, then push it back in until it clicks.",
                    "the clean-water tank may be empty or not pushed in", "Check it"),
    "tanks": ("Check the water tanks", "Push both water tanks in until they click, and make sure their lids are shut.",
              "a water tank isn't fitted or its lid is open", "Check the tanks"),
    "tray": ("Check the wash tray", "Slide out the tray under the dock, rinse it and slide it back.",
             "the wash tray needs a rinse", "Clean it"),
    "bag_missing": ("Dust bag missing", "Fit a dust bag in the top of the dock.",
                    None, None),
    "bag_or_filter": ("Dust bag or filter missing", "Make sure the dust bag and the dock filter are both fitted.",
                      None, None),
    "dust_path": ("Dust path blocked",
                  "Check the dust bag and dock filter, and clear anything stuck where the robot empties its bin.",
                  None, None),
    "bag_check": ("Check the dust bag", "Fit a new dust bag if it's full or missing.",
                  None, None),
    "filter_check": ("Check the dock filter", "Take out the dock's dust filter, tap off any dust and put it back.",
                     None, None),
    "fluid": ("Cleaning solution low", "Top up the cleaning solution in the dock.",
              None, None),
    "dock": ("Dock problem", "Check the dock. The Roborock app shows the details.",
             "the dock reports a problem", "Check it"),
}

# Display order of the groups (after blocking-first).
GROUP_ORDER = ("dirty", "clean", "tanks", "tray", "dust", "filter", "fluid", "dock")

# signal -> (group, words, blocking, specific). Codes are dock_error_status values.
SOURCES = {
    ("code", 39): ("dirty", "dirty_full", True, True),
    ("dss", "dirty"): ("dirty", "dirty_check", True, False),
    ("code", 38): ("clean", "clean_empty", True, True),
    ("dss", "clean"): ("clean", "clean_check", True, False),
    ("code", 44): ("tanks", "tanks", True, True),
    ("code", 53): ("tray", "tray", True, True),
    ("code", 42): ("tray", "tray", False, True),
    ("code", 46): ("dust", "bag_missing", False, True),
    ("code", 32): ("dust", "bag_or_filter", False, True),
    ("code", 34): ("dust", "dust_path", False, True),
    ("dss", "bag"): ("dust", "bag_check", False, False),
    ("dss", "filter"): ("filter", "filter_check", False, False),
    ("dss", "fluid"): ("fluid", "fluid", False, False),
    ("code", 33): ("dock", "dock", False, True),
    ("code", 35): ("dock", "dock", False, True),
    ("dss", "hatch"): ("dock", "dock", False, False),
    ("dss", "fan"): ("dock", "dock", False, False),
}
UNKNOWN_CODE = ("dock", "dock", True, True)     # a dock code this table doesn't know: blocking, to be safe

FIELDS = ("dock_error_status", "dss")           # what the status cache keeps for the tile


def _int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def dss_flags(dss):
    """The dss field names whose value is exactly 1. Anything but a plain int in range flags nothing."""
    if not _int(dss) or not 0 <= dss < DSS_LIMIT:
        return []
    return [name for name, (shift, mask) in DSS_FIELDS.items() if (dss >> shift) & mask == PROBLEM]


def _signals(status):
    if not isinstance(status, dict):
        return []
    out = [("dss", name) for name in dss_flags(status.get("dss"))]
    code = status.get("dock_error_status")
    if _int(code) and code > 0:
        out.append(("code", code))
    return out


def conditions(status):
    """``[{"key", "group", "name", "action", "say", "verb", "blocking"}]``, blocking first, then table order.

    A pure function of one status: a fixed dock reads as an empty list on the
    very next sample, so nothing has to be cleared.
    """
    groups = {}
    for signal in _signals(status):
        group, words, blocking, specific = SOURCES.get(signal) or UNKNOWN_CODE
        have = groups.get(group)
        if have is None:
            groups[group] = {"words": words, "blocking": blocking, "specific": specific}
            continue
        have["blocking"] = have["blocking"] or blocking
        if specific and not have["specific"]:
            have.update(words=words, specific=True)
    rows = []
    for group, item in groups.items():
        name, action, say, verb = _WORDS[item["words"]]
        rows.append({"key": item["words"], "group": group, "name": name, "action": action, "say": say,
                     "verb": verb, "blocking": item["blocking"]})
    rows.sort(key=lambda r: (not r["blocking"], GROUP_ORDER.index(r["group"])))
    return rows


def blocking(status):
    return [r for r in conditions(status) if r["blocking"]]


def tile_text(rows):
    """The tile's words after "Not ready · " or "Ready · " (#25).

    Blocking rows: "Dirty-water tank full", or "2 dock problems" when several.
    Attention-only rows: "Check the dust bag", or "Dock needs 2 things". A count
    when there are several, so the tile never implies there's only one.
    """
    if not rows:
        return None
    if len(rows) == 1:
        return rows[0]["name"]
    if any(r["blocking"] for r in rows):
        return f"{len(rows)} dock problems"
    return f"Dock needs {len(rows)} things"


def _cap(text):
    return text[:1].upper() + text[1:]


def heads_up(status):
    """Voice, after a start the robot accepted: ``None`` when nothing blocks."""
    rows = blocking(status)
    if not rows:
        return None
    if len(rows) == 1:
        return f"Heads-up: {rows[0]['say']}, so it may not run."
    return f"Heads-up: the dock needs {len(rows)} things, so it may not run. They're on the screen."


def refused_note(status):
    """Voice, after a start that was refused or not confirmed: ``None`` when nothing blocks."""
    rows = blocking(status)
    if not rows:
        return None
    if len(rows) == 1:
        return _cap(rows[0]["say"]) + "."
    return f"The dock needs {len(rows)} things; they're on the screen."


TITLE = "Robot won't clean tonight"
PUSH_CLICK = "/?show=dock"
ERROR_CLICK = "/"           # the robot's own error: the Clean tab, where the red note is


def title(day="Tonight's"):
    """"Robot won't clean tonight / today / tomorrow / on Friday" from :func:`ui.day_word`."""
    word = day[:-2] if day.endswith("'s") else day
    if word in ("Tonight", "Today", "Tomorrow"):
        return f"Robot won't clean {word.lower()}"
    return f"Robot won't clean on {word}"


def push_text(rows, when, robot_error=None, day="Tonight's"):
    """``(title, body)`` for the readiness push. ``rows`` are blocking rows; ``robot_error`` the robot's
    own short error name when it is in error on the dock; ``day`` the run's day word ("Today's").
    ``when`` carries the zone ("11:00 AM PST"). No room or Routine names, ever."""
    head = title(day)
    clean = day[:1].lower() + day[1:] if day in ("Tonight's", "Today's", "Tomorrow's") else day
    if rows:
        if len(rows) == 1:
            return head, (f"{_cap(rows[0]['say'])}. {rows[0]['verb']} before {when} "
                          f"and {clean} clean will run.")
        if len(rows) == 2:
            return head, (f"{_cap(rows[0]['say'])} and {rows[1]['say']}. Sort them before {when} "
                          f"and {clean} clean will run.")
        return head, (f"The dock needs {len(rows)} things: {rows[0]['say']}, {rows[1]['say']}, "
                      f"and {len(rows) - 2} more. Open the app to see them.")
    if robot_error is None:
        return head, f"It needs help. Fix it before {when} and {clean} clean will run."
    name = robot_error[:1].lower() + robot_error[1:]
    return head, f"It needs help: {name}. Fix it before {when} and {clean} clean will run."
