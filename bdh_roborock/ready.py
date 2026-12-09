"""The "Scheduled cleans" setting (#25): whether to warn before a Routine, and when.

Stored in ``/data/roborock-ready.json`` as ``{"v": 1, "warn", "mode", "at"}``:

* ``warn``: send the phone push when a check finds the robot can't clean.
* ``mode``: ``"auto"`` (3 hours before each clean; 8 PM the evening before when
  that lands between 9 PM and 8 AM) or ``"fixed"`` (once a day at ``at``).
* ``at``: hub-local minutes of the day for ``"fixed"`` (kept while Automatic,
  so switching back shows the last time chosen).

It is a hub preference, not account data: a sign-out keeps it. Older versions
never open the file. Missing or invalid means the defaults (on, Automatic).
"""

import json

from . import store

FILE = "roborock-ready.json"
VERSION = 1
MODES = ("auto", "fixed")
DEFAULT_AT = 19 * 60          # 7:00 PM, shown when "At a set time" is first chosen
DEFAULTS = {"warn": True, "mode": "auto", "at": DEFAULT_AT}


def _path():
    return store.data_dir() / FILE


def valid(warn, mode, at):
    return (isinstance(warn, bool) and mode in MODES and isinstance(at, int) and not isinstance(at, bool)
            and 0 <= at < 1440)


def load():
    """``{"warn", "mode", "at", "since"}``. ``since`` is when it was last saved (epoch, 0 = never)."""
    path = _path()
    try:
        if path.stat().st_size > 4096:
            raise ValueError("too large")
        since = int(path.stat().st_mtime)
        value = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return dict(DEFAULTS, since=0)
    if not (isinstance(value, dict) and value.get("v") == VERSION
            and valid(value.get("warn"), value.get("mode"), value.get("at"))):
        return dict(DEFAULTS, since=0)
    return {"warn": value["warn"], "mode": value["mode"], "at": value["at"], "since": since}


def save(warn, mode, at):
    """Write the setting atomically; ``ValueError`` when it isn't valid."""
    from . import history

    if not valid(warn, mode, at):
        raise ValueError("invalid readiness setting")
    history._write(_path(), {"v": VERSION, "warn": warn, "mode": mode, "at": at})
