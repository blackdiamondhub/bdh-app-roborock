"""The "Scheduled cleans" setting (#25): whether to warn before a Routine, and when.

Stored in ``/data/roborock-ready.json`` as ``{"v": 1, "warn", "mode", "at", "saved"}``:

* ``warn``: send the phone push when a check finds the robot can't clean.
* ``mode``: ``"auto"`` (3 hours before each clean; 8 PM the evening before when
  that lands between 9 PM and 8 AM) or ``"fixed"`` (once a day at ``at``).
* ``at``: hub-local minutes of the day for ``"fixed"`` (kept while Automatic,
  so switching back shows the last time chosen).
* ``saved``: when it last changed (epoch). A change applies to later checks
  only: a check timed before it is never run, nor logged as missed.

It is a hub preference, not account data: a sign-out keeps it. Older versions
never open the file. Missing or invalid means the defaults (on, Automatic).
"""

import json
import time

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
        value = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return dict(DEFAULTS, since=0)
    if not (isinstance(value, dict) and value.get("v") == VERSION
            and valid(value.get("warn"), value.get("mode"), value.get("at"))):
        return dict(DEFAULTS, since=0)
    since = value.get("saved")
    since = since if isinstance(since, int) and not isinstance(since, bool) and since >= 0 else 0
    return {"warn": value["warn"], "mode": value["mode"], "at": value["at"], "since": since}


def save(warn, mode, at, now=None):
    """Write the setting atomically; ``ValueError`` when it isn't valid."""
    from . import history

    if not valid(warn, mode, at):
        raise ValueError("invalid readiness setting")
    old = load()
    if old["since"] and (old["warn"], old["mode"], old["at"]) == (warn, mode, at):
        return                    # unchanged: its time stays, so no check that is due now is dropped
    saved = int(time.time() if now is None else now)
    history._write(_path(), {"v": VERSION, "warn": warn, "mode": mode, "at": at, "saved": saved})
