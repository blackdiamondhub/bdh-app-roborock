"""The map's rotation, saved on the hub (#27).

Stored in ``/data/roborock-rotation.json`` as
``{"v": 1, "maps": {"<map_id>": {"rot": 0|90|180|270, "at": <epoch>}}}``, so every
screen shows the same turn and a kiosk that loses its browser storage keeps it.
Keyed on ``Binding.map_id`` (16 hex characters): a re-made map or another robot
starts upright. At most :data:`MAX_MAPS` maps are kept; the oldest change is
dropped first. A hub preference, not account data: a sign-out keeps it.

Older versions never open the file. Missing, oversized or invalid means "no
saved rotation"; nothing here raises on a bad file.
"""

import json
import os
import tempfile
import threading
import time

from . import store

FILE = "roborock-rotation.json"
VERSION = 1
TURNS = (0, 90, 180, 270)
MAX_MAPS = 8
MAX_BYTES = 4096

_lock = threading.Lock()


def _path():
    return store.data_dir() / FILE


def valid_id(map_id):
    return isinstance(map_id, str) and len(map_id) == 16 and all(c in "0123456789abcdef" for c in map_id)


def valid_rot(rot):
    return isinstance(rot, int) and not isinstance(rot, bool) and rot in TURNS


def _entry_ok(map_id, entry):
    return (valid_id(map_id) and isinstance(entry, dict) and valid_rot(entry.get("rot"))
            and isinstance(entry.get("at"), (int, float)) and not isinstance(entry.get("at"), bool))


def _read():
    """``{map_id: {"rot", "at"}}`` with only the valid entries; ``{}`` when the file is missing or bad."""
    try:
        path = _path()
        if path.stat().st_size > MAX_BYTES:
            return {}
        value = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    if not isinstance(value, dict) or value.get("v") != VERSION or not isinstance(value.get("maps"), dict):
        return {}
    return {k: {"rot": e["rot"], "at": e["at"]} for k, e in value["maps"].items() if _entry_ok(k, e)}


def _write(maps):
    directory = store.data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"v": VERSION, "maps": maps}, separators=(",", ":"), sort_keys=True)
    fd, tmp = tempfile.mkstemp(prefix=".rr-rot-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, _path())
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def get(map_id):
    """The saved turn for ``map_id``, or ``None`` when the hub has none."""
    if not valid_id(map_id):
        return None
    entry = _read().get(map_id)
    return entry["rot"] if entry else None


def save(map_id, rot, only_if_unset=False, now=None):
    """Save ``rot`` for ``map_id`` (last write wins) and return the turn now in force.

    ``only_if_unset``: the one-time move from a browser's storage; a value the
    hub already has is kept. ``ValueError`` for a bad id or turn.
    """
    if not valid_id(map_id) or not valid_rot(rot):
        raise ValueError("invalid rotation")
    with _lock:
        maps = _read()
        if only_if_unset and map_id in maps:
            return maps[map_id]["rot"]
        maps[map_id] = {"rot": rot, "at": time.time() if now is None else now}
        while len(maps) > MAX_MAPS:
            del maps[min((m for m in maps if m != map_id), key=lambda m: maps[m]["at"])]
        _write(maps)
        return rot
