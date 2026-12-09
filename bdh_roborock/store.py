"""Where the app keeps what it knows.

Two places, never mixed:

* ``bdh_sdk.secrets`` (the hub's encrypted store) holds everything that can
  operate the robot or the account: the Roborock ``UserData`` (tokens, MQTT
  credentials), the home data scoped to the chosen robot (it carries the
  robot's local key) and the sign-in challenge between "send code" and
  "verify".
* ``/data/roborock-cache.json`` holds a scrubbed, versioned summary: room
  names, the robot's LAN address, the product, the last status for the tile.
  No tokens, no keys, no DUID (only a hash of it, to notice a different
  robot). It is JSON, written atomically, and anything unreadable or from
  another version is thrown away and rebuilt.
"""

import hashlib
import json
import math
import os
import tempfile
import threading
import time
from pathlib import Path

from bdh_sdk import secrets

from . import redact

APP_ID = "roborock"
CACHE_VERSION = 1
CACHE_FILE = "roborock-cache.json"
MAX_CACHE_BYTES = 256 * 1024

# Secret names (all ``[a-z0-9_]``, values at most 8192 characters).
S_USER_DATA = "user_data"
S_ACCOUNT = "account"
S_HOME = "home_data"
S_CHALLENGE = "signin_challenge"
S_PENDING = "pending_robots"
ALL_SECRETS = (S_USER_DATA, S_ACCOUNT, S_HOME, S_CHALLENGE, S_PENDING)

_lock = threading.RLock()


def data_dir():
    from django.conf import settings

    configured = getattr(settings, "ROBOROCK_DATA_DIR", None)
    return Path(configured or os.environ.get("BDH_DATA_DIR", "/data"))


def duid_hash(duid):
    return hashlib.sha256(("bdh-roborock:" + str(duid)).encode()).hexdigest()[:20]


# ---- secrets ---------------------------------------------------------------

def _get_json(name):
    raw = secrets.get(name, app=APP_ID)
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _set_json(name, value):
    text = json.dumps(value, separators=(",", ":"), sort_keys=True)
    if len(text) > secrets.MAX_LENGTH:
        raise ValueError(f"{name} is too large for the secret store")
    secrets.set(name, text, app=APP_ID)


def account():
    """``{"email", "base_url", "duid", "since", "revoked"}`` or ``None``."""
    value = _get_json(S_ACCOUNT)
    if value:
        redact.remember(value.get("email"), value.get("duid"))
    return value


def save_account(value):
    redact.remember(value.get("email"), value.get("duid"))
    _set_json(S_ACCOUNT, value)


def user_data():
    value = _get_json(S_USER_DATA)
    if value:
        remember_user_data(value)
    return value


def remember_user_data(value):
    rriot = value.get("rriot") or {}
    redact.remember(value.get("token"), value.get("rruid"), value.get("uid"),
                    rriot.get("u"), rriot.get("s"), rriot.get("h"), rriot.get("k"))


def save_user_data(value):
    remember_user_data(value)
    _set_json(S_USER_DATA, value)


def home_data():
    value = _get_json(S_HOME)
    if value:
        remember_home(value)
    return value


def remember_home(value):
    """``value`` is the compact robot record from :func:`signin.candidates`."""
    device = value.get("device") or {}
    redact.remember(device.get("duid"), device.get("local_key"))


def save_home_data(value):
    remember_home(value)
    _set_json(S_HOME, value)


def challenge():
    return _get_json(S_CHALLENGE)


def save_challenge(value):
    _set_json(S_CHALLENGE, value)


def clear_challenge():
    secrets.delete(S_CHALLENGE, app=APP_ID)


def save_pending_robots(robots):
    """Robots offered after sign-in when the account has more than one."""
    rooms = robots[0].get("rooms", {}) if robots else {}
    for robot in robots:
        remember_home(robot)
    _set_json(S_PENDING, {"rooms": rooms, "robots": [
        {k: v for k, v in robot.items() if k != "rooms"} for robot in robots]})


def pending_robots():
    value = _get_json(S_PENDING)
    if not value:
        return None
    for robot in value.get("robots", []):
        remember_home(robot)
    return [dict(robot, rooms=value.get("rooms", {})) for robot in value.get("robots", [])]


def clear_pending_robots():
    secrets.delete(S_PENDING, app=APP_ID)


def clear_home_data():
    """Forget the selected robot (its local key) and its cached facts.

    Used when a sign-in hasn't settled on a robot yet: nothing from the old
    account may stay usable meanwhile.
    """
    from . import history

    history.forget()
    with _lock:
        secrets.delete(S_HOME, app=APP_ID)
        try:
            (data_dir() / CACHE_FILE).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            write_cache({})
        clear_map()
    _forget_runs()


def wipe_all():
    """Sign-out / unlink: forget every credential, key and cached fact (and cancel the wakes)."""
    from . import history

    history.forget()
    with _lock:
        for name in ALL_SECRETS:
            secrets.delete(name, app=APP_ID)
        try:
            (data_dir() / CACHE_FILE).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            # A cache we can't delete must at least be unusable.
            write_cache({})
        clear_map()
    _forget_runs()


def _forget_runs():
    """The History rows go last, once nothing can start a connection for the old link (#15)."""
    from . import runs

    runs.delete_all()


# ---- scrubbed cache ----------------------------------------------------------

_CACHE_KEYS = {"v", "robot", "product", "model", "ip", "proto", "rooms", "map", "map_id", "status", "status_at",
               "updated"}


def read_cache(robot=None):
    """The cache for ``robot`` (a :func:`duid_hash`), or ``{}`` when missing,
    corrupt, from another version or for another robot."""
    path = data_dir() / CACHE_FILE
    try:
        if path.stat().st_size > MAX_CACHE_BYTES:
            raise ValueError("cache too large")
        value = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, UnicodeDecodeError):
        _discard(path)
        return {}
    if not isinstance(value, dict) or value.get("v") != CACHE_VERSION or set(value) - _CACHE_KEYS:
        _discard(path)
        return {}
    if robot is not None and value.get("robot") != robot:
        return {}
    rooms = value.get("rooms")
    if rooms is not None and not (isinstance(rooms, dict)
                                  and all(isinstance(k, str) and isinstance(v, str) for k, v in rooms.items())):
        _discard(path)
        return {}
    proto = value.get("proto")
    if proto is not None and not (isinstance(proto, str) and len(proto) <= 8):
        _discard(path)
        return {}
    map_id = value.get("map_id")
    if map_id is not None and not (isinstance(map_id, str) and len(map_id) == 16
                                   and all(c in "0123456789abcdef" for c in map_id)):
        _discard(path)
        return {}
    status_at = value.get("status_at")
    if status_at is not None and (not isinstance(status_at, int) or isinstance(status_at, bool)):
        _discard(path)
        return {}
    return value


def _discard(path):
    try:
        path.unlink()
    except OSError:
        pass


def write_cache(value):
    """Atomically replace the cache file (write a temp file, fsync, rename)."""
    value = {k: v for k, v in value.items() if k in _CACHE_KEYS}
    if value:
        value["v"] = CACHE_VERSION
        value["updated"] = int(time.time())
    text = json.dumps(value, separators=(",", ":"), sort_keys=True)
    if len(text) > MAX_CACHE_BYTES:
        raise ValueError("cache too large")
    directory = data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with _lock:
        fd, tmp = tempfile.mkstemp(prefix=".rr-cache-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, directory / CACHE_FILE)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def update_cache(robot, **changes):
    with _lock:
        current = read_cache(robot) or {"robot": robot}
        current.update(changes)
        current["robot"] = robot
        write_cache(current)
        return current


# ---- the last drawing (#19) --------------------------------------------------
#
# ``/data/roborock-map.bin``: gzip of one JSON header line and the raw
# ``get_map_v1`` bytes, so an app that was idle-stopped can show the last
# drawing on its first page render. Ids only (account key, robot hash, map id,
# segment -> room ids): no names, tokens or keys. Anything unreadable is
# ignored with a warning and deleted; the app then fetches as it always did.

MAP_FILE = "roborock-map.bin"
MAP_VERSION = 1
MAX_MAP_FILE = 1024 * 1024          # compressed, on disk
MAX_MAP_RAW = 8 * 1024 * 1024       # decompressed (header + drawing)
_HEADER_KEYS = {"v", "acct", "robot", "map_id", "index", "at", "made", "mapping"}
MAP_SKEW = 300                      # seconds a saved "at" may be ahead of this clock
_EARLIEST = 1_500_000_000           # 2017: no drawing (or map) is older than that


def account_id(user_data):
    """The Roborock account a sign-in belongs to (its user id), or ``None``."""
    if not isinstance(user_data, dict):
        return None
    value = user_data.get("rruid") or user_data.get("uid")
    return str(value) if value not in (None, "") else None


def account_key(account, link, robot):
    """Which Roborock account, History link and robot a saved drawing belongs to (a hash,
    never the values). ``None`` when any of them is unknown: nothing is saved or shown."""
    if not (account and link and robot):
        return None
    return hashlib.sha256(f"bdh-roborock-map:{account}:{link}:{robot}".encode()).hexdigest()[:20]


def _int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _time_ok(value, now):
    return (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
            and _EARLIEST <= value <= now + MAP_SKEW)


def _map_header_ok(head, now=None):
    now = time.time() if now is None else now
    if not isinstance(head, dict) or set(head) != _HEADER_KEYS or head["v"] != MAP_VERSION:
        return False
    if not all(isinstance(head[k], str) and 0 < len(head[k]) <= 64 for k in ("acct", "robot", "map_id")):
        return False
    if not (_int(head["index"]) and 0 <= head["index"] < 256):
        return False
    if not (_int(head["made"]) and _time_ok(head["made"], now) and _time_ok(head["at"], now)):
        return False
    mapping = head["mapping"]
    return (isinstance(mapping, dict) and len(mapping) <= 64
            and all(isinstance(k, str) and k.isdigit() and isinstance(v, str) and len(v) <= 32
                    for k, v in mapping.items()))


def save_map(head, raw, still=lambda: True):
    """Atomically replace the saved drawing. ``still()`` is checked under the store lock
    right before the rename: a connection closed by a sign-out must not bring the file back."""
    import gzip

    head = dict(head, v=MAP_VERSION)
    if not _map_header_ok(head):
        raise ValueError("bad map header")
    blob = gzip.compress(json.dumps(head, separators=(",", ":"), sort_keys=True).encode() + b"\n" + bytes(raw),
                         compresslevel=6, mtime=0)
    if len(blob) > MAX_MAP_FILE:
        raise ValueError("map too large")
    directory = data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with _lock:
        if not still():
            return False
        fd, tmp = tempfile.mkstemp(prefix=".rr-map-", dir=directory)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(blob)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, directory / MAP_FILE)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    return True


def read_map():
    """``(header, raw)`` of the saved drawing, or ``None`` (missing, or unreadable: then deleted)."""
    import zlib

    path = data_dir() / MAP_FILE
    try:
        if path.stat().st_size > MAX_MAP_FILE:
            raise ValueError("file too large")
        blob = path.read_bytes()
        inflate = zlib.decompressobj(16 + zlib.MAX_WBITS)
        data = inflate.decompress(blob, MAX_MAP_RAW + 1)
        if len(data) > MAX_MAP_RAW or inflate.unconsumed_tail or not inflate.eof:
            raise ValueError("bad or oversized gzip")
        line, sep, raw = data.partition(b"\n")
        head = json.loads(line.decode("utf-8")) if sep else None
        if not _map_header_ok(head) or not raw:
            raise ValueError("bad header")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, UnicodeDecodeError, zlib.error, EOFError) as err:
        import logging

        logging.getLogger(__name__).warning("Roborock: ignored the saved map (%s); fetching a new one",
                                            type(err).__name__)
        _discard(path)
        return None
    return head, raw


def clear_map():
    with _lock:
        try:
            (data_dir() / MAP_FILE).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass
