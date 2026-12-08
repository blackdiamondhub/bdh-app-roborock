"""When the robot cleans by itself, from the Roborock app's Routines (read-only).

The raw Routine list (``GET /v2/user/scene/device/{duid}``, see
``guard.cloud_get``) carries each Routine's timer trigger. The library's
``get_scenes`` drops all of it, so the raw response is parsed here. Rules
(roborock#14), each one a trap seen on a real account:

* only the **scene-level** ``enabled`` counts: a Routine switched off in the
  app keeps ``enabled: true`` on its trigger and an old ``nextFireTime``;
* only the **top-level** ``triggers[]``: the copy nested in ``param`` can be
  out of date;
* only Routines whose action is sent to **our** robot.

Read at app start (a scheduled wake starts the app) and when a page opens with
the last read more than :data:`STALE_AFTER` old. Never on a timer.
"""

import datetime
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
        lo, _, hi = part.partition("-")
        if not lo.isdigit() or (hi and not hi.isdigit()):
            return None
        a, b = int(lo), int(hi or lo)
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


def _ours(scene, duid):
    items = (_json(scene.get("param")).get("action") or {}).get("items") or []
    return any(isinstance(i, dict) and i.get("entityId") == duid for i in items)


def parse(result, duid, now, local_tz):
    """``{minute of day (local): [weekdays, Monday 0]}`` for our robot's enabled Routines.

    Raises ``ValueError`` when the response isn't a Routine list at all (the
    caller then keeps what it had).
    """
    if isinstance(result, dict):
        result = result.get("result")
    if not isinstance(result, list):
        raise ValueError("not a routine list")
    found = {}
    for scene in result:
        if not isinstance(scene, dict) or scene.get("enabled") is not True or not _ours(scene, duid):
            continue
        for trigger in scene.get("triggers") or []:
            if not isinstance(trigger, dict) or trigger.get("type") != "TIMER":
                continue
            tp = _json(trigger.get("param"))
            if tp.get("enabled") is False:
                continue
            cron = parse_cron(tp.get("cron"))
            if cron is None:
                _LOGGER.info("Roborock: skipped a routine timer of an unknown form")
                continue
            hour, minute, days = cron
            try:
                tz = ZoneInfo(tp.get("timeZoneId") or "")
            except Exception:  # noqa: BLE001 - missing or unknown zone: the hub's
                tz = local_tz
            today = datetime.datetime.fromtimestamp(now, tz).date()
            for delta in range(7):
                day = today + datetime.timedelta(days=delta)
                if (day.weekday() + 1) % 7 not in days:
                    continue
                at = datetime.datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz).astimezone(local_tz)
                found.setdefault(at.hour * 60 + at.minute, set()).add(at.weekday())
    return {m: sorted(found[m]) for m in sorted(found)[:MAX_TIMES]}
