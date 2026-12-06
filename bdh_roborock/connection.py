"""The one connection to the robot, shared by every request in the container.

A daemon thread runs one asyncio loop. The first request that needs the robot
starts it (lazily); until then nothing touches the network. Only the robot the
admin picked is ever connected: the app builds that robot's ``V1Channel``
itself instead of running the library's device manager, which would connect
every device on the account.

Reads (status, room mapping, network info, the map) may use the library's
channels: the guard only lets read methods through them. Writes never do. A
write goes through :meth:`Connection._local_write`, which

* refuses unless the local TCP session is up (no MQTT fallback, ever);
* checks the robot answers on that session first (liveness);
* for room cleans, re-reads the room mapping and the active map and refuses
  if they no longer match what the page showed;
* publishes exactly once under a write permit, inside one deadline;
* reports ``ok`` only on the robot's own "ok", ``not_sent`` only when nothing
  left the hub, and ``maybe`` ("Not confirmed - check the robot") for
  anything after the frame was handed to the socket. There is no retry.
"""

import asyncio
import hashlib
import logging
import os
import threading
import time

from . import guard, masks, redact, signin, store

_LOGGER = logging.getLogger(__name__)

WRITE_DEADLINE = 10.0          # one budget for liveness + checks + the send
READ_TIMEOUT = 6.0
POLL_ACTIVE = 3.0              # status poll while someone has the page open
POLL_IDLE = 60.0
VIEWER_TTL = 20.0
STALE_AFTER = 15.0             # no status for this long: "Not updating" pill
UNREACHABLE_AFTER = 90.0       # ...and this long: "Can't reach the robot"
CONNECT_GRACE = 20.0
MAP_REFRESH_ACTIVE = 30.0
MAP_REFRESH_IDLE = 300.0
MAP_FRESH = 600.0              # a map older than this can't vouch for room ids
NO_MAP = 63

OK, MAYBE, NOT_SENT = "ok", "maybe", "not_sent"


class Refused(Exception):
    """The hub refused before anything was sent. ``code`` is a fixed reason."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def lan_granted():
    """Whether the container runs with the hub's LAN grant.

    With ``network=lan`` the supervisor runs the app on the host network
    (``BDH_HOST=127.0.0.1``, no proxy). Without the admin's grant it falls back
    to ``outbound``: a bridge network and an HTTP proxy, which can't reach the
    robot on TCP 58867. That is the "not ready" state; the app never switches
    commands to the cloud instead.
    """
    from django.conf import settings

    forced = getattr(settings, "ROBOROCK_LAN", None)
    if forced is not None:
        return bool(forced)
    if any(os.environ.get(k) for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")):
        return False
    return os.environ.get("BDH_HOST", "127.0.0.1") in ("127.0.0.1", "localhost")


def passes_enabled():
    from django.conf import settings

    return bool(getattr(settings, "ROBOROCK_PASSES", False)) or os.environ.get("ROBOROCK_PASSES") == "1"


def current_map(status):
    value = status.get("map_status") if status else None
    if not isinstance(value, int):
        return None
    index = value >> 2
    return None if index == NO_MAP else index


def topology(map_index, mapping):
    """A short revision for "this map with these room ids"."""
    text = f"{map_index}:" + ",".join(f"{seg}={iot}" for seg, iot in sorted(mapping.items()))
    return hashlib.sha256(text.encode()).hexdigest()[:12]


class _Cache:
    """The library's cache protocol, backed by memory plus the scrubbed JSON file.

    Only the robot's LAN address is persisted (so a cold start can go straight
    to local TCP); everything else the library caches stays in memory.
    """

    def __init__(self, duid, robot_hash):
        from roborock.data import NetworkInfo
        from roborock.devices.cache import CacheData, DeviceCacheData

        self._robot = robot_hash
        self._data = CacheData()
        ip = store.read_cache(robot_hash).get("ip")
        if isinstance(ip, str) and ip:
            self._data.device_info[duid] = DeviceCacheData(network_info=NetworkInfo(ip=ip))

    async def get(self):
        return self._data

    async def set(self, value):
        self._data = value
        for info in value.device_info.values():
            ip = getattr(info.network_info, "ip", None)
            if ip and ip != store.read_cache(self._robot).get("ip"):
                store.update_cache(self._robot, ip=ip)


async def _real_channel(robot, user_data, on_unauthorized):
    """Build the selected robot's V1Channel and an async closer."""
    from roborock.data import HomeDataDevice, UserData
    from roborock.devices.cache import DeviceCache
    from roborock.devices.rpc.v1_channel import create_v1_channel
    from roborock.diagnostics import Diagnostics
    from roborock.mqtt.roborock_session import create_lazy_mqtt_session
    from roborock.protocol import create_mqtt_params

    ud = UserData.from_dict(user_data)
    params = create_mqtt_params(ud.rriot)
    redact.remember(params.username, params.password)
    params.diagnostics = Diagnostics().subkey("mqtt_session")
    params.unauthorized_hook = on_unauthorized
    session = await create_lazy_mqtt_session(params)
    dev = robot["device"]
    device = HomeDataDevice(duid=dev["duid"], name=dev["name"], local_key=dev["local_key"],
                            product_id=dev["product_id"], pv=dev.get("pv"), fv=dev.get("fv"))
    cache = _Cache(dev["duid"], store.duid_hash(dev["duid"]))
    channel = create_v1_channel(ud, params, session, device, DeviceCache(dev["duid"], cache))
    return channel, session.close


async def _real_rooms(robot, user_data):
    """Fresh room names from the cloud (names live in the account, not on the robot)."""
    from roborock.data import UserData
    from roborock.web_api import RoborockApiClient

    account = store.account() or {}
    client = RoborockApiClient(username=account.get("email", ""), base_url=account.get("base_url"))
    rooms = await client.get_rooms(UserData.from_dict(user_data), robot.get("home_id"))
    return {str(r.id): r.name for r in rooms if r.name}


class Connection:
    """Owns the loop thread, the channel and everything learned from the robot."""

    def __init__(self, channel_factory=None, rooms_factory=None, clock=time.time):
        self._factory = channel_factory or _real_channel
        self._rooms_factory = rooms_factory or _real_rooms
        self._clock = clock
        self._lock = threading.Lock()
        self._loop = None
        self._thread = None
        self._task = None
        self._channel = None
        self._closer = None
        self._unsub = None
        self._write_lock = None
        self._map_lock = None
        self._wake = None
        self.robot = None
        self.started = None
        self.status = None
        self.status_at = None
        self.status_via = None
        self.last_error = None
        self.mapping = {}
        self.mapping_at = None
        self.room_names = {}
        self.map_raw = None
        self.map_index = None
        self.map_at = None
        self.map_error = None
        self._map_views = {}
        self.viewer_at = 0.0
        self.job = None

    # ---- lifecycle -------------------------------------------------------------

    def ensure_started(self):
        """Start the loop and connect, once. Cheap after the first call."""
        with self._lock:
            if self._thread is not None:
                return True
            robot = store.home_data()
            user_data = store.user_data()
            if not robot or not user_data:
                return False
            guard.install()
            masks.install_decompress_limit()
            self.robot = robot
            self.room_names = dict(robot.get("rooms") or {})
            cached = store.read_cache(store.duid_hash(robot["device"]["duid"]))
            if isinstance(cached.get("rooms"), dict):
                self.room_names.update(cached["rooms"])
            self.started = self._clock()
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(target=self._run, name="roborock", daemon=True)
            self._thread.start()
            asyncio.run_coroutine_threadsafe(self._start(user_data), self._loop)
            return True

    def _run(self):
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    async def _start(self, user_data):
        self._write_lock = asyncio.Lock()
        self._map_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        try:
            self._channel, self._closer = await self._factory(self.robot, user_data, self._unauthorized)
            self._unsub = await self._channel.subscribe(lambda _message: None)
        except Exception as err:  # noqa: BLE001 - keep trying in the poll loop
            self.last_error = type(err).__name__
            _LOGGER.warning("Roborock connect failed: %s", type(err).__name__)
        self._task = asyncio.ensure_future(self._poll_loop(user_data))

    def call(self, coro, timeout):
        """Run ``coro`` on the loop from a request thread."""
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout)

    def close(self):
        with self._lock:
            if self._loop is None:
                return

            async def shutdown():
                if self._task:
                    self._task.cancel()
                if self._unsub:
                    self._unsub()
                if self._closer:
                    try:
                        await self._closer()
                    except Exception:  # noqa: BLE001
                        pass

            try:
                asyncio.run_coroutine_threadsafe(shutdown(), self._loop).result(5)
            except Exception:  # noqa: BLE001
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(5)
            self._loop = self._thread = self._channel = None

    def _unauthorized(self):
        # MQTT said "not authorised": could be a revoked token or a blip.
        signin.mark_checking()

    # ---- reads -----------------------------------------------------------------

    def touch(self):
        """A page is looking: poll fast for a while."""
        self.viewer_at = self._clock()
        if self._loop and self._wake:
            self._loop.call_soon_threadsafe(self._wake.set)

    async def _poll_loop(self, user_data):
        last_map = 0.0
        last_names = 0.0
        while True:
            if self._channel is None:
                try:
                    self._channel, self._closer = await self._factory(self.robot, user_data, self._unauthorized)
                    self._unsub = await self._channel.subscribe(lambda _message: None)
                except Exception as err:  # noqa: BLE001
                    self.last_error = type(err).__name__
                    self._channel = None
            if self._channel is not None:
                await self.refresh_status()
                now = self._clock()
                if not self.mapping or now - (self.mapping_at or 0) > 60:
                    await self.refresh_mapping()
                busy = bool(self.status and self.status.get("in_cleaning"))
                if now - last_map > (MAP_REFRESH_ACTIVE if busy else MAP_REFRESH_IDLE) or self.map_raw is None:
                    if await self.refresh_map():
                        last_map = now
                    else:
                        last_map = now - (MAP_REFRESH_IDLE - 20)
                if now - last_names > 3600:
                    last_names = now
                    await self._refresh_names(user_data)
            active = self._clock() - self.viewer_at < VIEWER_TTL
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), POLL_ACTIVE if active else POLL_IDLE)
            except asyncio.TimeoutError:
                pass

    async def refresh_status(self):
        try:
            if self._channel.is_local_connected:
                result = await self._local_call("get_status", None, READ_TIMEOUT)
                via = "local"
            else:
                result = await asyncio.wait_for(
                    self._channel.rpc_channel.send_command("get_status"), READ_TIMEOUT)
                via = "cloud"
        except Exception as err:  # noqa: BLE001
            self.last_error = type(err).__name__
            return False
        status = result[0] if isinstance(result, list) and result else result
        if not isinstance(status, dict):
            return False
        self._set_status(status, via)
        return True

    def _set_status(self, status, via):
        self.status = status
        self.status_at = self._clock()
        self.status_via = via
        self.last_error = None
        self._track_job()
        try:
            store.update_cache(store.duid_hash(self.robot["device"]["duid"]), status={
                k: status.get(k) for k in ("state", "battery", "error_code", "in_cleaning", "dry_status")
            })
        except (OSError, ValueError):
            pass

    async def refresh_mapping(self):
        try:
            if self._channel.is_local_connected:
                result = await self._local_call("get_room_mapping", None, READ_TIMEOUT)
            else:
                result = await asyncio.wait_for(
                    self._channel.rpc_channel.send_command("get_room_mapping"), READ_TIMEOUT)
        except Exception:  # noqa: BLE001
            return False
        mapping = parse_mapping(result)
        if mapping is None:
            return False
        self.mapping = mapping
        self.mapping_at = self._clock()
        return True

    async def refresh_map(self):
        """Fetch the active map over the cloud map channel (the only way to get it).

        ``get_map_v1`` always returns the active map, but the file doesn't say
        which one: the header's u32 at 0x0C is not the status map flag (on a
        Saros 10R it is an unrelated number). So the map is bound to the status
        flag read just before and just after the fetch; if the robot switched
        floors in between, or either read failed, the map is thrown away.
        """
        async with self._map_lock:
            before = current_map(self.status) if await self.refresh_status() else None
            try:
                if before is None:
                    raise masks.Unsupported("no active map flag")
                raw = await asyncio.wait_for(
                    self._channel.map_rpc_channel.send_command("get_map_v1"), 20)
                if not isinstance(raw, (bytes, bytearray)):
                    raise masks.Unsupported("map reply is not bytes")
                masks.read_header(bytes(raw))
            except Exception as err:  # noqa: BLE001
                self.map_error = type(err).__name__
                return False
            after = current_map(self.status) if await self.refresh_status() else None
            if after != before:
                self.map_error = "MapChanged"
                return False
            self.map_raw = bytes(raw)
            self.map_index = before
            self.map_at = self._clock()
            self.map_error = None
            return True

    async def _refresh_names(self, user_data):
        from roborock.exceptions import RoborockInvalidCredentials

        try:
            names = await asyncio.wait_for(self._rooms_factory(self.robot, user_data), 15)
        except RoborockInvalidCredentials:
            signin.mark_revoked()
            return
        except Exception:  # noqa: BLE001
            return
        signin.mark_ok()
        if names:
            self.room_names.update(names)
            try:
                store.update_cache(store.duid_hash(self.robot["device"]["duid"]), rooms=self.room_names)
            except (OSError, ValueError):
                pass

    def map_view(self):
        """The parsed map for the current bytes (parsed once per map revision)."""
        raw = self.map_raw
        if raw is None:
            return None
        key = hashlib.sha256(raw).hexdigest()[:16]
        view = self._map_views.get(key)
        if view is None:
            try:
                view = masks.parse(raw)
            except masks.Unsupported as err:
                view = err
            self._map_views = {key: view}
        return None if isinstance(view, Exception) else view

    # ---- writes ----------------------------------------------------------------

    async def _local_call(self, method, params, timeout, write=False):
        """One request on the local TCP session. Never touches MQTT.

        Returns the robot's result. Raises :class:`Refused` when nothing was
        sent, and :class:`Unconfirmed` when the frame was handed to the socket
        but no valid reply came back.
        """
        from roborock.protocols.v1_protocol import RequestMessage, decode_rpc_response

        channel = self._channel
        local = getattr(channel, "_local_channel", None)
        if channel is None or local is None or not channel.is_local_connected:
            raise Refused("no_local")
        request = RequestMessage(method, params=params)
        message = channel._local_encoder(request)
        future = asyncio.get_running_loop().create_future()

        def on_message(response):
            try:
                decoded = decode_rpc_response(response)
            except Exception:  # noqa: BLE001
                return
            if decoded is None or decoded.request_id != request.request_id or future.done():
                return
            if decoded.api_error:
                # The robot answered "no": nothing was started.
                future.set_exception(Refused("robot_refused"))
            else:
                future.set_result(decoded.data)

        unsub = await local.subscribe(on_message)
        dispatched = False
        try:
            try:
                if write:
                    with guard.permit(method):
                        guard.check_publish(message, "local")
                        dispatched = True
                        await local.publish(message)
                else:
                    guard.check_publish(message, "local")
                    dispatched = True
                    await local.publish(message)
            except guard.Blocked:
                raise Refused("blocked") from None
            except Exception as err:  # noqa: BLE001
                from roborock.exceptions import RoborockConnectionException

                if isinstance(err, RoborockConnectionException):
                    # LocalChannel raises this before encoding: nothing was written.
                    raise Refused("no_local") from None
                raise Unconfirmed("send_error") from None
            try:
                return await asyncio.wait_for(future, timeout)
            except asyncio.TimeoutError:
                raise Unconfirmed("no_reply") from None
        finally:
            unsub()
            if not dispatched and not future.done():
                future.cancel()

    async def _write(self, method, params, checks=None):
        """Liveness, optional checks, then exactly one local send."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + WRITE_DEADLINE
        if self._write_lock is None or self._write_lock.locked():
            raise Refused("busy")
        async with self._write_lock:
            def left():
                remaining = deadline - loop.time()
                if remaining <= 0.5:
                    raise Refused("timeout")
                return remaining

            try:
                status = await self._local_call("get_status", None, min(READ_TIMEOUT, left()))
            except Unconfirmed:
                raise Refused("no_reply") from None
            status = status[0] if isinstance(status, list) and status else status
            if isinstance(status, dict):
                self._set_status(status, "local")
            if checks is not None:
                await checks(status, left)
            result = await self._local_call(method, params, left(), write=True)
        # The library decodes a bare "ok" result to {} (and anything else
        # non-list to an API error), so {} is the robot's "ok" too.
        if result in (["ok"], "ok", ["OK"], {}):
            return OK
        raise Unconfirmed("unexpected_reply")

    def command(self, action, segments=None, rev=None, passes=1):
        """Run a write from a request thread. Returns ``{"result", "reason"}``."""
        if not lan_granted():
            return {"result": NOT_SENT, "reason": "notready"}
        if not self.ensure_started() or self._loop is None:
            return {"result": NOT_SENT, "reason": "signedout"}
        try:
            method, params, checks = self._plan(action, segments, rev, passes)
            outcome = self.call(self._write(method, params, checks), WRITE_DEADLINE + 2)
        except Refused as err:
            return {"result": NOT_SENT, "reason": err.code}
        except Unconfirmed as err:
            return {"result": MAYBE, "reason": err.code}
        except TimeoutError:
            # The loop didn't finish in time; we can't know whether it sent.
            return {"result": MAYBE, "reason": "timeout"}
        if action == "rooms":
            self.job = {"segs": list(segments), "seen": [], "started": self._clock(), "now": None}
        elif action == "whole":
            self.job = {"segs": None, "seen": [], "started": self._clock(), "now": None}
        self.touch()
        return {"result": outcome, "reason": None}

    def _plan(self, action, segments, rev, passes):
        status = self.status or {}
        if action == "pause":
            return "app_pause", None, None
        if action == "home":
            return "app_charge", None, None
        if action == "resume":
            kind = status.get("in_cleaning")
            if kind == 3:
                return "resume_segment_clean", None, None
            if kind == 2:
                return "resume_zoned_clean", None, None
            return "app_start", None, None
        if action == "whole":
            return "app_start", None, self._check_startable
        if action == "rooms":
            segs = validate_segments(segments)
            if passes not in (1, 2, 3) or (passes != 1 and not passes_enabled()):
                raise Refused("passes")
            params = {"segments": segs}
            if passes != 1:
                params["repeat"] = passes
            return "app_segment_clean", [params], self._room_checks(segs, rev)
        raise Refused("unknown_action")

    async def _check_startable(self, status, left):
        if not isinstance(status, dict):
            raise Refused("no_status")
        if status.get("error_code") or status.get("state") == 12:
            raise Refused("robot_error")
        if status.get("in_cleaning"):
            raise Refused("busy_robot")

    def _room_checks(self, segs, rev):
        async def checks(status, left):
            await self._check_startable(status, left)
            # Re-read the mapping on the same local session and compare with
            # what the page showed. A changed or switched map refuses.
            try:
                result = await self._local_call("get_room_mapping", None, min(READ_TIMEOUT, left()))
            except Unconfirmed:
                raise Refused("map_unverified") from None
            mapping = parse_mapping(result)
            if mapping is None:
                raise Refused("map_unverified")
            self.mapping, self.mapping_at = mapping, self._clock()
            index = current_map(status)
            if not self.map_verified(index):
                raise Refused("map_unverified")
            if rev != topology(index, mapping):
                raise Refused("map_changed")
            if any(seg not in mapping for seg in segs):
                raise Refused("map_changed")
        return checks

    def map_verified(self, index=None):
        """Rooms may be chosen only while a recent map matches the active map."""
        index = current_map(self.status) if index is None else index
        return (index is not None and self.map_index == index and self.map_at is not None
                and self._clock() - self.map_at < MAP_FRESH and bool(self.mapping))

    # ---- job tracking --------------------------------------------------------

    def _track_job(self):
        status = self.status or {}
        job = self.job
        if job is None:
            return
        if not status.get("in_cleaning") and status.get("state") in (8, 100, 3, 2):
            if self._clock() - job["started"] > 60:
                self.job = None
            return
        view = self.map_view()
        if view is not None and view.robot is not None and status.get("state") in (5, 18, 17, 26, 10):
            seg = view.room_at(*view.robot)
            if seg is not None and job["segs"] and seg in job["segs"]:
                if job["now"] is not None and job["now"] != seg and job["now"] not in job["seen"]:
                    job["seen"].append(job["now"])
                job["now"] = seg


class Unconfirmed(Exception):
    """Sent (or possibly sent) but the robot didn't confirm."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def parse_mapping(result):
    """``get_room_mapping`` -> ``{segment_id: iot_room_id}`` or ``None``."""
    if not isinstance(result, list):
        return None
    mapping = {}
    for entry in result:
        if not isinstance(entry, list) or len(entry) < 2:
            return None
        seg, iot = entry[0], entry[1]
        if not isinstance(seg, int) or isinstance(seg, bool) or not 0 < seg < 64:
            return None
        mapping[seg] = str(iot)
    return mapping


def validate_segments(segments):
    if not isinstance(segments, list) or not 0 < len(segments) <= 32:
        raise Refused("no_rooms")
    out = []
    for seg in segments:
        if not isinstance(seg, int) or isinstance(seg, bool) or not 0 < seg < 64:
            raise Refused("bad_room")
        if seg not in out:
            out.append(seg)
    return out


_manager = None
_manager_lock = threading.Lock()


def manager():
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = Connection()
        return _manager


def set_manager(value):
    """Tests: swap the shared connection (returns the old one)."""
    global _manager
    with _manager_lock:
        old, _manager = _manager, value
        return old


def reset():
    """Sign-out: close the connection; the next use starts from scratch."""
    old = set_manager(None)
    if old is not None:
        old.close()
