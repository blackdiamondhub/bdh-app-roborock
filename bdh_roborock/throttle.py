"""Persistent sign-in throttle, shared by every worker and kept across restarts.

Roborock allows 10 code emails an hour and 20 a day per account; the hub stays
well under that (3 an hour, 8 a day) and allows 5 verify attempts per code.
Every allowance is *consumed* under an exclusive ``flock`` before the request
goes out, so two workers (or a retry after a crash) can never both use the
last one, and a request that dies mid-flight still counts.
"""

import fcntl
import json
import os
import time
from contextlib import contextmanager

from . import store

CODES_PER_HOUR = 3
CODES_PER_DAY = 8
VERIFY_PER_CODE = 5
CODE_TTL = 10 * 60
FILE = "roborock-throttle.json"
LOCK = ".roborock-throttle.lock"


class Throttled(Exception):
    """Refused locally. ``retry_at`` is a Unix time or ``None`` (never, for this code)."""

    def __init__(self, reason, retry_at=None):
        super().__init__(reason)
        self.reason = reason
        self.retry_at = retry_at


@contextmanager
def _locked(now=None):
    directory = store.data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        path = directory / FILE
        try:
            state = json.loads(path.read_text("utf-8"))
            if not isinstance(state, dict):
                raise ValueError
        except (OSError, ValueError):
            # Unreadable state fails safe: treat the day's quota as used for an hour.
            state = {"sends": [], "verify": {}, "blocked_until": 0}
            if path.exists():
                state["blocked_until"] = (time.time() if now is None else now) + 3600
        yield state
        tmp = directory / (FILE + ".tmp")
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _prune(state, now):
    state["sends"] = [t for t in state.get("sends", []) if isinstance(t, (int, float)) and now - t < 86400]
    verify = state.get("verify", {})
    state["verify"] = {k: v for k, v in verify.items()
                       if isinstance(v, dict) and v.get("expires", 0) > now - 86400}


def next_send_at(now=None):
    """When the next code may be sent (``now`` if it may be sent now)."""
    now = time.time() if now is None else now
    with _locked(now) as state:
        _prune(state, now)
        return _next_send(state, now)


def _next_send(state, now):
    sends = sorted(state["sends"])
    times = [now, float(state.get("blocked_until") or 0)]
    hour = [t for t in sends if now - t < 3600]
    if len(hour) >= CODES_PER_HOUR:
        times.append(hour[-CODES_PER_HOUR] + 3600)
    if len(sends) >= CODES_PER_DAY:
        times.append(sends[-CODES_PER_DAY] + 86400)
    return max(times)


def reserve_send(now=None):
    """Use one code-send allowance, or raise :class:`Throttled`."""
    now = time.time() if now is None else now
    with _locked(now) as state:
        _prune(state, now)
        at = _next_send(state, now)
        if at > now:
            raise Throttled("wait", at)
        state["sends"].append(now)


def block_sends_until(when):
    """Roborock said "too frequent": send nothing before ``when``."""
    with _locked() as state:
        state["blocked_until"] = max(float(state.get("blocked_until") or 0), when)


def start_code(code_id, now=None):
    """Register a freshly sent code; it expires after :data:`CODE_TTL`."""
    now = time.time() if now is None else now
    with _locked(now) as state:
        _prune(state, now)
        state["verify"][code_id] = {"used": 0, "expires": now + CODE_TTL}
        return now + CODE_TTL


def reserve_verify(code_id, now=None):
    """Use one verify attempt for ``code_id`` *before* sending it, or raise."""
    now = time.time() if now is None else now
    with _locked(now) as state:
        entry = state.get("verify", {}).get(code_id)
        if entry is None or entry.get("expires", 0) <= now:
            raise Throttled("expired")
        if entry.get("used", 0) >= VERIFY_PER_CODE:
            raise Throttled("attempts")
        entry["used"] = entry.get("used", 0) + 1
        return VERIFY_PER_CODE - entry["used"]


def finish_code(code_id):
    with _locked() as state:
        state.get("verify", {}).pop(code_id, None)


def reset():
    """Tests only."""
    try:
        (store.data_dir() / FILE).unlink()
    except FileNotFoundError:
        pass
