"""When the robot cleans by itself, from the Roborock app's Routines (read-only).

The raw Routine list (``GET /v2/user/scene/device/{duid}``, see
``guard.cloud_get``) carries each Routine's timer trigger. The library's
``get_scenes`` drops all of it, so the raw response is parsed here. Rules
(roborock#14), each one a trap seen on a real account:

* only the **scene-level** ``enabled`` counts, both ways: a Routine switched off
  in the app keeps ``enabled: true`` on its trigger and an old ``nextFireTime``,
  so the trigger's copy is ignored whichever way it disagrees;
* only the **top-level** ``triggers[]``: the copy nested in ``param`` can be
  out of date;
* only Routines whose action is sent to **our** robot.

Read at app start (a scheduled wake starts the app) and when someone opens the
page (a navigation, not the page's status polls) with the last read more than
:data:`STALE_AFTER` old. Never on a timer.
"""

import json
import logging
from zoneinfo import ZoneInfo

_LOGGER = logging.getLogger(__name__)

PATH = "/v2/user/scene/device/{duid}"
STALE_AFTER = 6 * 3600
MAX_TIMES = 6               # two wakes each, under history.MAX_WAKES


def _json(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}
    return {}


def _dows(field):
    """Cron day-of-week field -> set of cron days (0 = Sunday), or ``None`` if it isn't plain."""
    if field == "*":
        return set(range(7))
    out = set()
    for part in field.split(","):
        lo, dash, hi = part.partition("-")
        if not lo.isdigit() or (dash and not hi.isdigit()):
            return None               # "1-", "-1", "1-x": malformed, never guessed
        a, b = int(lo), int(hi) if dash else int(lo)
        if not (0 <= a <= b <= 7):
            return None
        out.update(d % 7 for d in range(a, b + 1))
    return out


def parse_cron(cron):
    """``"M H * * DOW"`` -> ``(hour, minute, cron days)``; ``None`` for any other form."""
    parts = cron.split() if isinstance(cron, str) else []
    if len(parts) != 5 or parts[2] != "*" or parts[3] != "*":
        return None
    m, h = parts[0], parts[1]
    if not (m.isdigit() and h.isdigit()) or int(m) > 59 or int(h) > 23:
        return None
    days = _dows(parts[4])
    return None if not days else (int(h), int(m), days)


def valid_start(s):
    """A start as stored: ``{"tz": zone name or None, "h", "m", "days": weekdays, Monday 0}``."""
    return (isinstance(s, dict) and set(s) == {"tz", "h", "m", "days"}
            and (s["tz"] is None or (isinstance(s["tz"], str) and 0 < len(s["tz"]) <= 64))
            and type(s["h"]) is int and 0 <= s["h"] <= 23 and type(s["m"]) is int and 0 <= s["m"] <= 59
            and isinstance(s["days"], list) and bool(s["days"])
            and all(type(d) is int and 0 <= d <= 6 for d in s["days"]) and s["days"] == sorted(set(s["days"])))


def _ours(scene, duid):
    items = (_json(scene.get("param")).get("action") or {}).get("items") or []
    return any(isinstance(i, dict) and i.get("entityId") == duid for i in items)


def _zone_name(name):
    if not isinstance(name, str) or not name or len(name) > 64:
        return None
    try:
        ZoneInfo(name)
    except Exception:  # noqa: BLE001 - missing or unknown zone: the hub's
        return None
    return name


def parse(result, duid):
    """Our robot's enabled Routine starts, each in its **own** zone (see :func:`valid_start`).

    Kept as cron time + zone + weekdays, not flattened to hub-local minutes, so
    every occurrence is computed on its own date (DST on different dates in the
    two zones stays right; #14 A4). Raises ``ValueError`` when the response
    isn't a Routine list at all (the caller then keeps what it had).
    """
    if isinstance(result, dict):
        result = result.get("result")
    if not isinstance(result, list):
        raise ValueError("not a routine list")
    found = {}
    for scene in result:
        # The scene-level flag alone decides, both ways; the trigger's own
        # ``enabled`` copy is ignored (#14 A1).
        if not isinstance(scene, dict) or scene.get("enabled") is not True or not _ours(scene, duid):
            continue
        for trigger in scene.get("triggers") or []:
            if not isinstance(trigger, dict) or trigger.get("type") != "TIMER":
                continue
            tp = _json(trigger.get("param"))
            cron = parse_cron(tp.get("cron"))
            if cron is None:
                _LOGGER.info("Roborock: skipped a routine timer of an unknown form")
                continue
            hour, minute, days = cron
            key = (_zone_name(tp.get("timeZoneId")) or "", hour, minute)
            found.setdefault(key, set()).update((d + 6) % 7 for d in days)    # cron Sunday 0 -> Monday 0
    starts = [{"tz": tz or None, "h": h, "m": m, "days": sorted(d)} for (tz, h, m), d in sorted(found.items())]
    return starts[:MAX_TIMES]


def named(result, duid):
    """Our robot's enabled Routine starts with their names: ``[{"scene", "name", "tz", "h", "m", "days"}]``.

    For the History tab's "Routine: <name>" only (#15). Same rules as
    :func:`parse`; kept in memory, never in the schedule file or a log line.
    ``scene`` tells Routines apart (two may share a name); a Routine with no
    name is listed too (``""``), so it still counts as a match.
    """
    if isinstance(result, dict):
        result = result.get("result")
    if not isinstance(result, list):
        return []
    out = []
    for index, scene in enumerate(result):
        if not isinstance(scene, dict) or scene.get("enabled") is not True or not _ours(scene, duid):
            continue
        name = scene.get("name")
        name = name.strip()[:64] if isinstance(name, str) else ""
        for trigger in scene.get("triggers") or []:
            if not isinstance(trigger, dict) or trigger.get("type") != "TIMER":
                continue
            tp = _json(trigger.get("param"))
            cron = parse_cron(tp.get("cron"))
            if cron is None:
                continue
            hour, minute, days = cron
            out.append({"scene": index, "name": name, "tz": _zone_name(tp.get("timeZoneId")), "h": hour, "m": minute,
                        "days": sorted((d + 6) % 7 for d in days)})
    return out[:32]