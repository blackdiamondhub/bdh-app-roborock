"""The one connection to the robot, shared by every request in the container.

A daemon thread runs one asyncio loop. The first request that needs the robot
starts it (lazily); until then nothing touches the network. Only the robot the
admin picked is ever connected: the app builds that robot's ``V1Channel``
itself instead of running the library's device manager, which would connect
every device on the account.

Reads (status, room mapping, network info, the map) may use the library's
channels: the guard only lets read methods through them. Writes never do. A
write goes through :meth:`Connection._act`, which

* refuses unless the local TCP session is up (no MQTT fallback, ever);
* reads the robot's status on that session first (liveness) and picks the
  command from that fresh status, never from a cached one;
* for room cleans, re-establishes the room binding (below) on the same local
  session and refuses if it no longer matches what the page showed;
* publishes exactly once under a write permit, inside one deadline that
  starts when the request is admitted;
* reports ``ok`` only on the robot's own "ok", ``not_sent`` only when nothing
  left the hub (or the robot sent a genuine error), and ``maybe`` ("Not
  confirmed - check the robot") for anything else after the frame was handed
  to the socket. There is no retry.

The room binding
----------------

What a segment id means comes from the robot, over the local session: the
active map flag (status), the number of saved floors
(``get_multi_maps_list``) and the room mapping (``get_room_mapping``), read
in that order and closed by a second status read with the same flag. Room
cleaning is only offered for a robot with exactly one saved floor: with more,
a switch between two reads can't be ruled out, so the app fails closed
(Whole home still works). The same floor list carries the robot's own room
list for the map (segment, room id, name; id -1 marks a drawn area that
isn't a room), which names the rooms and decides what the drawing's areas
are. The cloud map never authorises a write. Its shapes may select a room
chip only when the drawing was fetched between two local binding reads with
the same revision (:meth:`Connection.refresh_map`) and every drawn segment
agrees with that binding (``ui.map_json``); the send-time check is the same
as for the list.

Every write also names the link it was chosen on (:attr:`Connection.gen`,
an opaque hash of the account and robot). A page left open across a sign-out
or relink carries the old one and is refused, even if the new robot happens
to have the same room ids.
"""

import asyncio
import concurrent.futures
import contextlib
import contextvars
import dataclasses
import hashlib
import json
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass

from . import dock, guard, masks, redact, schedule, signin, store

_LOGGER = logging.getLogger(__name__)

WRITE_DEADLINE = 10.0          # one budget for liveness + checks + the send
SEND_RESERVE = 2.0             # a send starts only with at least this long left for its reply
READ_TIMEOUT = 6.0
POLL_ACTIVE = 3.0              # status poll while someone has the page open
POLL_IDLE = 60.0
VIEWER_TTL = 20.0
STALE_AFTER = 15.0             # no status for this long: "Not updating" pill
UNREACHABLE_AFTER = 90.0       # ...and this long: "Can't reach the robot"
CONNECT_GRACE = 20.0
MAP_REFRESH_ACTIVE = 30.0
MAP_REFRESH_IDLE = 300.0
MAP_FRESH = 600.0              # a drawing older than this gets the "Map from" marker
BINDING_EVERY = 60.0           # re-read the room binding this often while local
BINDING_TTL = 300.0            # ...and stop offering rooms if it is older than this
CLOSE_TIMEOUT = 5.0            # one transport close; longer is a failed close
SHUTDOWN_TIMEOUT = WRITE_DEADLINE + 12   # the whole teardown; longer is unproven
NO_MAP = 63

OK, MAYBE, NOT_SENT = "ok", "maybe", "not_sent"

# Robot states (``status["state"]``) the server accepts for each action. The
# page hides buttons too, but these decide.
CLEANING_STATES = frozenset({5, 7, 11, 16, 17, 18, 26, 34} | set(range(6301, 6310)))
RETURNING_STATES = frozenset({6, 15, 6310})
PAUSABLE = CLEANING_STATES | {6, 6310}
PAUSED = 10
# Resting states a new clean may start from (asleep, idle, charging, charged).
START_STATES = frozenset({2, 3, 8, 100})
# Already at or going to the dock with no job: "Send home" has nothing to do.
AT_HOME = frozenset({6, 8, 15, 22, 23, 25, 33, 100})
RESUME = {1: "app_start", 2: "resume_zoned_clean", 3: "resume_segment_clean"}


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


def current_map(status):
    value = status.get("map_status") if status else None
    if not isinstance(value, int):
        return None
    index = value >> 2
    return None if index == NO_MAP else index


def topology(map_index, mapping, names=None, listed=None, add_time=None):
    """A short revision for "this map with these room ids" (and, when the robot
    sent them, its room names, its own room list and the map's creation time).

    Only robot data goes in: never anything decoded from the map drawing.
    """
    text = f"{map_index}:" + ",".join(f"{seg}={iot}" for seg, iot in sorted(mapping.items()))
    if names:
        text += "|n:" + ",".join(f"{iot}={name}" for iot, name in sorted(names.items()))
    if listed is not None:
        text += "|l:" + ",".join(f"{seg}={iot}" for seg, iot in sorted(listed.items())) + f"|t:{add_time}"
    return hashlib.sha256(text.encode()).hexdigest()[:12]


PLACEHOLDER = "-1"   # the robot's room list marks a drawn area that isn't a room with iot id -1


@dataclass(frozen=True)
class Binding:
    """What segment ids mean right now, read from the robot over local TCP.

    ``mapping`` is what may be cleaned (``get_room_mapping`` minus the robot's
    placeholders). ``listed`` is the robot's own room list for the active map
    (segment -> iot id, ``None`` if it sent none), ``names`` its room names
    (iot id -> name) and ``add_time`` when that map was made.
    """

    flag: int
    mapping: dict
    floors: int
    at: float
    listed: dict = None
    names: dict = dataclasses.field(default_factory=dict)
    add_time: int = None

    @property
    def rev(self):
        return topology(self.flag, self.mapping, self.names, self.listed, self.add_time)

    @property
    def areas(self):
        """Segments the robot lists as not-a-room (drawn as "Unnamed area")."""
        return frozenset(s for s, iot in (self.listed or {}).items() if iot == PLACEHOLDER)

    def map_id(self, robot_hash):
        """A stable, opaque id for this robot's map (the page keys its rotation on it).

        Survives restarts and idle-stops; another robot or a re-made map gets
        another id. ``None`` when the robot didn't say when the map was made.
        """
        if self.add_time is None:
            return None
        return map_id_for(robot_hash, self.flag, self.add_time)


def map_id_for(robot_hash, flag, add_time):
    """:meth:`Binding.map_id` for a map slot and creation time."""
    return hashlib.sha256(f"rot:{robot_hash}:{flag}:{add_time}".encode()).hexdigest()[:16]


@dataclass(frozen=True)
class MapSnap:
    """One drawing as fetched: bytes, the status flag it was fetched under, when.

    Replaced as a whole, never edited, so a reader that captures it once sees
    one consistent drawing however the poll loop moves on meanwhile.
    """

    raw: bytes = None
    index: int = None
    at: float = None
    # The binding revision this drawing was fetched between (the same on a
    # local binding read just before and just after the fetch), else None.
    bind: str = None
    # When the robot made the map drawn (the binding's add_time, equal on both
    # reads), else None: with ``index`` it says which map this drawing is.
    made: int = None
    # When this drawing was asked for (the clock just before the request): a
    # robot position is "where it is now" only if asked after the error began.
    asked: float = None
    # Read back from /data at start (#19), not fetched by this process: shown
    # until the first fetch replaces it, and dropped if the robot's binding
    # says it is of another map.
    restored: bool = False


NO_DRAWING = MapSnap()


@dataclass(frozen=True)
class MapsList:
    count: int
    listed: dict = None      # segment -> iot id from the active map's room list
    names: dict = None       # iot id -> name
    add_time: int = None


def _int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def parse_maps_list(result, flag):
    """``get_multi_maps_list`` -> :class:`MapsList`, or ``None`` (fail closed).

    ``None`` for anything unexpected, including a single-floor list whose one
    entry isn't the active map flag. A missing or malformed room list only
    leaves ``listed`` empty (the map then can't be matched; the room list
    still works).
    """
    info = result[0] if isinstance(result, list) and len(result) == 1 else result
    if not isinstance(info, dict):
        return None
    count = info.get("multi_map_count")
    if not _int(count) or count < 1:
        return None
    entries = info.get("map_info")
    if not isinstance(entries, list) or len(entries) != count:
        return None
    if count != 1:
        return MapsList(count)
    entry = entries[0]
    if not (isinstance(entry, dict) and entry.get("mapFlag") == flag):
        return None
    add_time = entry.get("add_time") if _int(entry.get("add_time")) else None
    rooms = entry.get("rooms")
    listed, names = {}, {}
    if not isinstance(rooms, list) or len(rooms) > 64:
        return MapsList(1, None, {}, add_time)
    for room in rooms:
        seg = room.get("id") if isinstance(room, dict) else None
        iot = room.get("iot_name_id") if isinstance(room, dict) else None
        if not _int(seg) or not 0 < seg < 64 or not isinstance(iot, (str, int)) or isinstance(iot, bool) \
                or seg in listed:
            return MapsList(1, None, {}, add_time)
        listed[seg] = str(iot)
        name = room.get("iot_name")
        if str(iot) != PLACEHOLDER and isinstance(name, str) and name.strip() and len(name) <= 64:
            names[str(iot)] = name.strip()
    return MapsList(1, listed, names, add_time)


def parse_floors(result, flag):
    """``get_multi_maps_list`` -> the number of saved floors, or ``None``."""
    info = parse_maps_list(result, flag)
    return None if info is None else info.count


class RobotError(Exception):
    """The robot answered with a genuine error object (``{"error": {"code": n}}``)."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def parse_reply(message):
    """A V1 RPC reply -> ``(request_id, "result"|"error", value)``, or ``None``.

    Stricter than the library's decoder: that one maps "ok" and malformed
    results alike to ``{}`` or an API error. Here only a well-formed
    ``{"id", "result"}`` or ``{"id", "error": {"code": int}}`` counts.
    """
    try:
        outer = json.loads(bytes(message.payload).decode())
        inner = json.loads(outer["dps"]["102"])
    except Exception:  # noqa: BLE001 - not a reply we understand
        return None
    if not isinstance(inner, dict):
        return None
    request_id = inner.get("id")
    if not isinstance(request_id, int) or isinstance(request_id, bool):
        return None
    if "error" in inner:
        error = inner["error"]
        if "result" not in inner and isinstance(error, dict) and isinstance(error.get("code"), int) \
                and not isinstance(error.get("code"), bool):
            return request_id, "error", error["code"]
        return request_id, "bad", None
    if "result" not in inner:
        return request_id, "bad", None
    return request_id, "result", inner["result"]


def is_ack(result):
    """The robot's own "ok" to a write."""
    return result == "ok" or result == ["ok"]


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


def _remember_protocol(session, robot_hash):
    """A local-session factory whose channels offer the robot's known protocol first.

    The library tries the V1 hello and then L01 on every new channel. A robot
    that only speaks L01 (the Saros 10R) leaves the V1 hello unanswered for the
    library's whole 5 s timeout, on every connect. The protocol that answered
    is kept in the cache, and each new channel starts with it, so the library
    tries it first; if the robot no longer answers it, the library falls back
    to the other one as before, and the cache follows.
    """
    from roborock.protocols.v1_protocol import LocalProtocolVersion

    def make(host):
        channel = session(host)
        try:
            channel._local_protocol_version = LocalProtocolVersion(store.read_cache(robot_hash).get("proto"))
        except ValueError:
            pass                # none cached, or not one this library knows: its own order
        connect = channel.connect

        async def remembering_connect():
            await connect()
            got = channel._local_protocol_version
            if got is not None and got.value != store.read_cache(robot_hash).get("proto"):
                try:
                    store.update_cache(robot_hash, proto=got.value)
                except (OSError, ValueError) as err:   # only a cost next time, never a failed connect
                    _LOGGER.warning("Roborock protocol not cached: %s", type(err).__name__)
        channel.connect = remembering_connect
        return channel
    return make


def _socket_closed(transport):
    """Whether the transport's socket is really closed (its file descriptor released).

    asyncio closes the socket right after the protocol's ``connection_lost``
    runs, so this is proof that callback fired. ``is_closing()`` is not: a
    graceful close keeps the socket open while buffered output drains.
    """
    sock = transport.get_extra_info("socket")
    if sock is None:
        return False            # can't tell, so not proven
    try:
        return sock.fileno() == -1
    except Exception:  # noqa: BLE001
        return False


# Set by LocalSockets around one tracked connect: called with each transport
# the connect creates, from the protocol's ``connection_made``.
_ACQUIRE = contextvars.ContextVar("roborock_local_acquire", default=None)


class _AcquiringProtocol(asyncio.Protocol):
    """Forwards every callback to the channel's protocol; hands the transport
    to the ledger first, in ``connection_made``."""

    def __init__(self, inner, acquire):
        self._inner, self._acquire = inner, acquire

    def connection_made(self, transport):
        self._acquire(transport)
        self._inner.connection_made(transport)

    def connection_lost(self, exc):
        self._inner.connection_lost(exc)

    def data_received(self, data):
        self._inner.data_received(data)

    def eof_received(self):
        return self._inner.eof_received()

    def pause_writing(self):
        self._inner.pause_writing()

    def resume_writing(self):
        self._inner.resume_writing()


class _AcquiringLoop:
    """The running loop, except that ``create_connection`` hands each new
    transport to the ledger from ``connection_made``: before ``create_connection``
    returns and before any library code holds it."""

    def __init__(self, loop, acquire):
        self._loop, self._acquire = loop, acquire

    def __getattr__(self, name):
        return getattr(self._loop, name)

    async def create_connection(self, protocol_factory, *args, **kwargs):
        # Build and check the protocol before any socket is opened.
        protocol = protocol_factory()
        if isinstance(protocol, asyncio.BufferedProtocol):
            # Not forwarded by the wrapper: refuse rather than open a socket
            # the ledger can't own.
            raise TypeError("buffered protocols are not supported")
        wrapped = _AcquiringProtocol(protocol, self._acquire)
        transport, _ = await self._loop.create_connection(lambda: wrapped, *args, **kwargs)
        return transport, protocol                 # the caller gets its own protocol back


def _decode_endpoint(field, v6):
    """``ip, port`` from a /proc/net/tcp(6) address field such as ``0100007F:1F90``."""
    import ipaddress
    addr, port = field.split(":")
    raw = bytes.fromhex(addr)
    raw = b"".join(raw[i:i + 4][::-1] for i in range(0, len(raw), 4))   # per 32-bit word, host order
    ip = ipaddress.ip_address(raw)
    if v6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return str(ip), int(port, 16)


def _endpoint(host, port):
    """A comparable ``(ip, port)``, or ``None`` when ``host`` isn't an IP literal."""
    import ipaddress
    try:
        ip = ipaddress.ip_address(str(host).strip("[]"))
    except ValueError:
        return None
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    return str(ip), int(port)


def _open_sockets_to(endpoints):
    """How many of this process's TCP sockets are connected to any of ``endpoints``.

    Read from the kernel, not from any library: the socket inodes behind
    /proc/self/fd, matched against the remote address in /proc/net/tcp and
    tcp6. ``None`` when that can't be read (unproven).
    """
    if not endpoints:
        return 0
    if any(e is None for e in endpoints):
        return None
    try:
        inodes = set()
        for name in os.listdir("/proc/self/fd"):
            try:
                link = os.readlink(f"/proc/self/fd/{name}")
            except OSError:
                continue                       # closed while we looked
            if link.startswith("socket:["):
                inodes.add(link[8:-1])
        found = 0
        read = False
        for table, v6 in (("/proc/net/tcp", False), ("/proc/net/tcp6", True)):
            try:
                with open(table, encoding="ascii") as fh:
                    next(fh)
                    read = True
                    for line in fh:
                        parts = line.split()
                        if len(parts) > 9 and parts[9] in inodes and _decode_endpoint(parts[2], v6) in endpoints:
                            found += 1
            except FileNotFoundError:
                continue                       # no IPv6 table
        return found if read else None
    except Exception:  # noqa: BLE001 - anything unexpected is unproven
        return None


def _hook_library_loop():
    """Route the library's local connects through :class:`_AcquiringLoop`.

    ``LocalChannel.connect`` gets its loop from the module-level
    ``get_running_loop()``. Outside a tracked connect the real loop comes
    back unchanged. Idempotent.
    """
    from roborock.devices.transport import local_channel as lc
    if getattr(lc.get_running_loop, "_bdh_acquiring", False):
        return
    original = lc.get_running_loop

    def get_running_loop():
        loop = original()
        acquire = _ACQUIRE.get()
        return _AcquiringLoop(loop, acquire) if acquire is not None else loop
    get_running_loop._bdh_acquiring = True
    lc.get_running_loop = get_running_loop


class LocalSockets:
    """Every local TCP channel the library opens for one connection.

    The library creates local channels itself (at subscribe and from its
    background reconnect loop) and can leave one open without closing it: a
    ``connect`` cancelled or failing mid-handshake with an error it doesn't
    handle, a failed subscribe, a graceful close still draining. Each channel
    is made through :meth:`wrap`, so it is on this list from birth; each
    transport it creates is acquired from the protocol's ``connection_made``
    (see :class:`_AcquiringLoop`), before the library holds it, so a later
    loss of the library's reference doesn't hide it. Then:

    * an attempt that fails or is cancelled has its sockets aborted and proven
      closed before ``connect`` returns, or the ledger fails;
    * a new attempt first aborts and proves closed every earlier channel (the
      library only reconnects to replace one), or the ledger fails;
    * a connect that leaves the channel holding a transport the ledger did
      not acquire fails the ledger (the hook no longer sees the library's
      connects);
    * :meth:`close_all` waits for any connect in flight, seals the ledger (no
      later connect may open a socket), and aborts and proves closed every
      transport not yet proven closed.

    "Proven closed" means the socket's descriptor was released within the
    deadline (see :func:`_socket_closed`); proven channels and transports
    are then dropped from the ledger.

    The backstop, independent of the library: each of those three points
    (a failed attempt, before a new attempt, ``close_all``) also asks the
    kernel whether this process still holds any TCP socket to the robot's
    address (see :func:`_open_sockets_to`). Any such socket left past the
    deadline, or a scan that can't be read, fails the ledger: that covers a
    library that bypasses the hook and drops its reference too.

    A failure calls the ``on_fail`` callback at once (the connection taints
    itself and blocks writes).
    """

    def __init__(self, timeout=None, endpoints=()):
        self._channels = []
        self._transports = []        # (channel, transport) acquired and not yet proven closed
        self._connecting = set()
        self._sealed = False
        self._timeout = timeout
        self._endpoints = set(endpoints)   # (ip, port) of the robot: what the backstop looks for
        self.failed = False
        self._on_fail = None

    def on_fail(self, callback):
        """Call ``callback`` when a socket can't be proven closed (now, if one already couldn't)."""
        self._on_fail = callback
        if self.failed:
            callback()

    def _fail(self):
        self.failed = True
        if self._on_fail is not None:
            self._on_fail()

    def wrap(self, session):
        """A local-session factory whose channels are all tracked."""
        def make(host):
            from roborock.devices.transport import local_channel
            self._endpoints.add(_endpoint(host, local_channel._PORT))
            return self.track(session(host))
        return make

    async def _none_open(self, timeout=None):
        """``True`` once the kernel shows no socket of ours to the robot (within the deadline)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._limit(timeout)
        while True:
            count = _open_sockets_to(self._endpoints)
            if count == 0:
                return True
            if count is None or loop.time() >= deadline:
                return False
            await asyncio.sleep(0.01)

    def track(self, channel):
        _hook_library_loop()
        self._channels.append(channel)
        connect = channel.connect

        async def tracked_connect():
            from roborock.exceptions import RoborockConnectionException
            if self._sealed:
                raise RoborockConnectionException("connection closed")
            done = asyncio.get_running_loop().create_future()
            self._connecting.add(done)
            try:
                if not any(c is channel for c in self._channels):
                    self._channels.append(channel)       # pruned earlier, connecting again
                # The library only connects again to replace a channel: the
                # earlier ones must be shut before this one can carry a write.
                earlier = [c for c in self._channels if c is not channel]
                if not await self._shut(earlier) or not await self._none_open():
                    self._fail()
                if self._sealed:
                    raise RoborockConnectionException("connection closed")
                ok = False
                token = _ACQUIRE.set(lambda transport: self._acquire(channel, transport))
                try:
                    await connect()
                    ok = True
                finally:
                    _ACQUIRE.reset(token)
                    held = getattr(channel, "_transport", None)
                    if held is not None and not self._owns(held):
                        # Opened past the hook: owned from here on, but the
                        # ledger can no longer vouch for what it didn't see.
                        self._acquire(channel, held)
                        self._fail()
                    if not ok:
                        # Failed or cancelled, maybe after TCP opened and the
                        # library let go of it: abort it and prove it closed,
                        # or fail now.
                        try:
                            if not await self._shut([channel]) or not await self._none_open():
                                self._fail()
                        except asyncio.CancelledError:
                            self._fail()
                            raise
            finally:
                self._connecting.discard(done)
                done.set_result(None)
        channel.connect = tracked_connect
        return channel

    def _owns(self, transport):
        return any(t is transport for _c, t in self._transports)

    def _acquire(self, channel, transport):
        if not self._owns(transport):
            self._transports.append((channel, transport))
            with contextlib.suppress(Exception):
                self._endpoints.add(_endpoint(*transport.get_extra_info("peername")[:2]))

    def _limit(self, timeout=None):
        if timeout is not None:
            return timeout
        return self._timeout if self._timeout is not None else CLOSE_TIMEOUT

    async def _shut(self, channels, timeout=None):
        """Close and abort ``channels``; ``True`` once every socket of theirs is released.

        Proven channels and their transports are dropped from the ledger.
        """
        if not channels:
            return True
        for channel in channels:
            if channel.is_connected or getattr(channel, "_transport", None) is not None:
                with contextlib.suppress(Exception):
                    channel.close()
        transports = [t for c, t in self._transports if any(c is x for x in channels)]
        for transport in transports:
            # Even when a graceful close already started: it may be waiting on
            # buffered output to a peer that stopped reading.
            with contextlib.suppress(Exception):
                transport.abort()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._limit(timeout)
        while True:
            if all(_socket_closed(t) for t in transports) and not any(c.is_connected for c in channels):
                self._channels = [c for c in self._channels if not any(c is x for x in channels)]
                self._transports = [(c, t) for c, t in self._transports if not any(t is x for x in transports)]
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.01)

    async def close_all(self, timeout=None):
        """Seal and shut everything; ``True`` only when nothing is connecting or open."""
        self._sealed = True
        if self._connecting:
            await asyncio.wait(list(self._connecting), timeout=self._limit(timeout))
            if self._connecting:
                return False
        if not await self._shut(list(self._channels), timeout):
            return False
        # The backstop: nothing the ledger never saw is still open either.
        return await self._none_open(timeout)


async def _real_channel(robot, user_data, on_unauthorized):
    """Build the selected robot's V1Channel, an async MQTT closer and its local-socket ledger.

    Same as the library's ``create_v1_channel`` except that local channels
    are made through a :class:`LocalSockets` ledger.
    """
    from roborock.data import HomeDataDevice, UserData
    from roborock.devices.cache import DeviceCache
    from roborock.devices.rpc import v1_channel as v1
    from roborock.diagnostics import Diagnostics
    from roborock.mqtt.roborock_session import create_lazy_mqtt_session
    from roborock.protocol import create_mqtt_params

    ud = UserData.from_dict(user_data)
    params = create_mqtt_params(ud.rriot)
    redact.remember(params.username, params.password)
    params.diagnostics = Diagnostics().subkey("mqtt_session")
    params.unauthorized_hook = on_unauthorized
    session = await create_lazy_mqtt_session(params)   # lazy: opens nothing yet
    try:
        dev = robot["device"]
        device = HomeDataDevice(duid=dev["duid"], name=dev["name"], local_key=dev["local_key"],
                                product_id=dev["product_id"], pv=dev.get("pv"), fv=dev.get("fv"))
        cache = _Cache(dev["duid"], store.duid_hash(dev["duid"]))
        sockets = LocalSockets()
        channel = v1.V1Channel(
            device.duid,
            v1.create_security_data(ud.rriot),
            v1.MqttChannel(session, device.duid, device.local_key, ud.rriot, params),
            local_session=sockets.wrap(_remember_protocol(
                v1.create_local_session(device.local_key, device.duid), store.duid_hash(dev["duid"]))),
            device_cache=DeviceCache(dev["duid"], cache),
        )
    except BaseException:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(session.close(), CLOSE_TIMEOUT)
        raise
    return channel, session.close, sockets


async def _real_rooms(robot, user_data):
    """Fresh room names from the cloud (names live in the account, not on the robot)."""
    from roborock.data import UserData
    from roborock.web_api import RoborockApiClient

    account = store.account() or {}
    client = RoborockApiClient(username=account.get("email", ""), base_url=account.get("base_url"))
    rooms = await client.get_rooms(UserData.from_dict(user_data), robot.get("home_id"))
    return {str(r.id): r.name for r in rooms if r.name}


async def _real_scenes(robot, user_data):
    """The raw Routine list for our robot (one guarded GET; see schedule.py)."""
    from roborock.data import UserData
    from roborock.web_api import RoborockApiClient

    account = store.account() or {}
    client = RoborockApiClient(username=account.get("email", ""), base_url=account.get("base_url"))
    duid = robot["device"]["duid"]
    return await guard.cloud_get(client, UserData.from_dict(user_data), schedule.PATH.format(duid=duid))


class Connection:
    """Owns the loop thread, the channel and everything learned from the robot."""

    def __init__(self, channel_factory=None, rooms_factory=None, clock=time.time, closed=False,
                 scenes_factory=None):
        self._factory = channel_factory or _real_channel
        self._rooms_factory = rooms_factory or _real_rooms
        self._scenes_factory = scenes_factory or _real_scenes
        self._clock = clock
        self._lock = threading.Lock()
        self._parse_lock = threading.Lock()
        self._loop = None
        self._thread = None
        self._task = None
        self._start_task = None
        self._start_future = None
        self._write_task = None
        self._dispatched = False
        self.quiesced = None
        self._map = NO_DRAWING
        self._map_asked = None      # the binding revision a drawing was last fetched for
        self._channel = None
        self._closer = None
        self._unsub = None
        self._sockets = None
        self._write_lock = None
        self._map_lock = None
        self._wake = None
        self._identity = None
        self._gen = secrets.token_urlsafe(12)
        self._unclean = set()  # why it is tainted: "open", "local", "mqtt", "tasks" (never cleared)
        self.closed = closed
        self.robot = None
        self.started = None
        self.status = None
        self.status_at = None
        self.status_via = None
        self.last_error = None
        self.mapping = {}
        self.mapping_at = None
        self.binding = None
        self.binding_error = None
        self.room_names = {}
        self.map_id = None          # stable id of the robot's map (rotation key), see Binding.map_id
        self.map_error = None
        self._map_failed = None     # the (reason, kept) last logged: a repeat isn't logged again
        self._map_views = {}
        self.viewer_at = 0.0
        self.job = None
        self.watcher = None         # history.Watcher: runs, the last clean, the failure push
        self.history_job = None     # runs.Job: the History tab's refresh (#15)
        self._map_force = False     # an error began: fetch a new drawing (never join one in flight)
        self._map_owner = None      # store.account_key of this link and robot (None: never saved/restored)
        self._first_map = False     # the "first map after start" line was logged

    @property
    def episode(self):
        """``{"start", "error"}`` while the robot is in error, else ``None``."""
        watcher = self.watcher
        return watcher.episode if watcher is not None else None

    # ---- the drawing, one immutable snapshot -----------------------------------

    def map_snapshot(self):
        """The current drawing. Capture it once and read only from it."""
        return self._map

    @property
    def map_raw(self):
        return self._map.raw

    @map_raw.setter
    def map_raw(self, value):
        self._map = dataclasses.replace(self._map, raw=value)

    @property
    def map_index(self):
        return self._map.index

    @map_index.setter
    def map_index(self, value):
        self._map = dataclasses.replace(self._map, index=value)

    @property
    def map_at(self):
        return self._map.at

    @map_at.setter
    def map_at(self, value):
        self._map = dataclasses.replace(self._map, at=value)

    @property
    def gen(self):
        """Which link this connection acts for: an opaque token minted per connection.

        Every account change (sign-in, relink, robot choice, sign-out, even
        unlinking and relinking the same robot with the same credentials)
        replaces the shared connection, so every link gets a new token; a page
        drawn for an earlier link can never act on a later one.
        """
        return self._gen

    # ---- lifecycle -------------------------------------------------------------

    def ensure_started(self, check_identity=False):
        """Start the loop and connect, once. Cheap after the first call.

        Returns ``False`` once closed. With ``check_identity`` (before any
        write) it is also ``False`` when the stored account or robot is no
        longer the one this connection started with: a sign-out or relink
        replaces the shared connection, and a stale one must never act.
        """
        if self.closed:
            return False
        # History's link (#15), before the watcher can write a row: an account from 0.3.x
        # gets one here, once. Account lock first, then ours (as account_change takes them).
        link = self._history_link() if self._thread is None else None
        with self._lock:
            if self.closed:
                return False
            if self._thread is not None:
                return not check_identity or self._identity == _identity()
            robot = store.home_data()
            user_data = store.user_data()
            if not robot or not user_data:
                return False
            guard.install()
            masks.install_decompress_limit()
            self.robot = robot
            self._identity = _identity(robot, user_data)
            self.room_names = dict(robot.get("rooms") or {})
            cached = store.read_cache(store.duid_hash(robot["device"]["duid"]))
            if isinstance(cached.get("rooms"), dict):
                self.room_names.update(cached["rooms"])
            if isinstance(cached.get("map_id"), str):
                self.map_id = cached["map_id"]
            from . import history, runs

            robot_hash = store.duid_hash(robot["device"]["duid"])
            self._map_owner = store.account_key(store.account_id(user_data), link, robot_hash)
            self._restore_map(robot_hash)
            self.watcher = history.Watcher(robot_hash, _Reader(self), self._clock, parse_lock=self._parse_lock,
                                           rows=runs.Rows(robot_hash, link), link=link)
            self.history_job = runs.Job(self._clock)
            self.started = self._clock()
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(target=self._run, name="roborock", daemon=True)
            self._thread.start()
            self._start_future = asyncio.run_coroutine_threadsafe(self._start(user_data), self._loop)
            return True

    def _history_link(self):
        """The account's History link, minted if it has none; under the account lock, so a
        sign-out or relink can't run in between and two first starts can't mint two."""
        from . import runs

        with _account_lock:
            if self.closed:
                return None
            try:
                return runs.ensure_link()
            except Exception as err:  # noqa: BLE001 - History stays empty; the robot still works
                _LOGGER.warning("Roborock: couldn't set up the run history: %s", type(err).__name__)
                return None

    def _run(self):
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    async def _start(self, user_data):
        # Owned: close() cancels and awaits this task like the poll loop.
        self._start_task = asyncio.current_task()
        self._write_lock = asyncio.Lock()
        self._map_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        if self.closed:
            return
        try:
            await self._connect(user_data)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - the poll loop keeps trying
            self.last_error = type(err).__name__
            _LOGGER.warning("Roborock connect failed: %s", type(err).__name__)
        if not self.closed:
            self._task = asyncio.ensure_future(self._poll_loop(user_data))

    # ---- the transport lifecycle: proven clean or tainted ------------------------
    #
    # Every attempt to open the robot's transports (startup, every poll-loop
    # retry) and every release of them ends in exactly one of two states:
    #
    # * proven clean: the channel was established with no exception or
    #   cancellation (only then is ``self._channel`` set, and every write goes
    #   through it), or it was released with the library's unsubscribe
    #   returning, every local socket shown closed by the ledger and the MQTT
    #   close returning within its deadline;
    # * tainted: anything else. Any exception or cancellation while opening,
    #   any failed or unproven release. ``_taint`` arms the process-wide write
    #   barrier at that moment (not later at teardown), and nothing clears it
    #   short of an app restart. Reads may carry on and retry.

    def _taint(self, why):
        """This connection can't prove its transports closed: block writes now, until restart."""
        if why not in self._unclean:
            _LOGGER.warning("Roborock connection tainted (%s); writes blocked until the app restarts", why)
        self._unclean.add(why)
        _mark_unsafe(self)

    async def _connect(self, user_data):
        """Open the transports: established cleanly, or released and tainted."""
        try:
            channel, closer, sockets = await self._factory(self.robot, user_data, self._unauthorized)
        except BaseException:
            # The factory may have opened something we hold no handle to.
            self._taint("open")
            raise
        # A local socket the ledger can't prove closed (a failed handshake in
        # the library's own retry loop, say) taints at that moment.
        sockets.on_fail(lambda: self._taint("local"))
        try:
            unsub = await channel.subscribe(lambda _message: None)
        except BaseException:
            # Raised or cancelled part-way: the library may already have opened
            # local TCP and MQTT, and returned no unsubscribe to us.
            self._taint("open")
            await self._release(channel, None, closer, sockets)
            raise
        if self.closed:
            await self._release(channel, unsub, closer, sockets)
            return
        self._channel, self._closer, self._unsub, self._sockets = channel, closer, unsub, sockets

    async def _release(self, channel, unsub, closer, sockets):
        """Close one channel's transports. Each step that can't be proven taints."""
        # The library's unsubscribe, or (no unsubscribe yet) its own teardown:
        # cancels its reconnect task, drops the MQTT subscription, closes local.
        teardown = unsub or getattr(channel, "_teardown", None)
        if teardown is not None:
            try:
                teardown()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Roborock unsubscribe failed: %s", type(err).__name__)
                self._taint("local")
        try:
            if not await sockets.close_all(CLOSE_TIMEOUT):
                self._taint("local")
        except asyncio.CancelledError:
            self._taint("local")
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Roborock local close failed: %s", type(err).__name__)
            self._taint("local")
        await self._close_transport(closer)

    async def _close_transport(self, closer):
        """Close the MQTT session within CLOSE_TIMEOUT. Returns success."""
        try:
            await asyncio.wait_for(closer(), CLOSE_TIMEOUT)
        except asyncio.CancelledError:
            self._taint("mqtt")
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Roborock transport close failed: %s", type(err).__name__)
            self._taint("mqtt")
            return False
        return True

    @property
    def transport_clean(self):
        """Never tainted: nothing failed, was cancelled or went unproven (so far)."""
        return not self._unclean

    def call(self, coro, timeout):
        """Run ``coro`` on the loop from a request thread."""
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise

    def close(self):
        """Stop for good: admit nothing, cancel startup and polling, drain, tear down.

        Startup (even mid-subscribe) and the poll loop are cancelled and
        awaited; a write that hasn't reached the socket yet is cancelled (it
        reports Not sent), one already dispatched is allowed to finish. Then
        the transport is closed and the loop stopped. The connection mutex is
        not held across those waits.

        Returns ``True`` (also kept in :attr:`quiesced`) only when the
        connection was never tainted, every task stopped and the transports
        were released with proof (see ``_release``), all within the deadline.
        Anything less (startup cancelled or failed part-way, an unsubscribe,
        local close or MQTT close that raised, timed out or ignored
        cancellation, a task that would not stop) leaves it tainted: writes
        are refused process-wide until the app restarts
        (:func:`writes_blocked`). Nothing is retried in the background.
        """
        self.closed = True
        with self._lock:
            loop, thread, start_future = self._loop, self._thread, self._start_future
        if loop is None:
            return self.transport_clean and self not in _unsafe
        if loop.is_closed():
            return self.quiesced

        async def shutdown():
            me = asyncio.current_task()
            owned = [t for t in (self._start_task, self._task) if t is not None and not t.done()]
            for task in owned:
                task.cancel()
            if owned:
                await asyncio.wait(owned, timeout=5)
            write = self._write_task
            if write is not None and not write.done():
                if not self._dispatched:
                    write.cancel()
                await asyncio.wait([write], timeout=WRITE_DEADLINE + 2)
            channel, unsub, closer, sockets = self._channel, self._unsub, self._closer, self._sockets
            self._channel = self._unsub = self._closer = self._sockets = None
            if closer is not None:
                await self._release(channel, unsub, closer, sockets)
            # Anything else still on the loop (a read for a request thread): cancel it.
            rest = [t for t in asyncio.all_tasks() if t is not me and not t.done()]
            for task in rest:
                task.cancel()
            if rest:
                await asyncio.wait(rest, timeout=2)
            return not [t for t in owned + rest + ([write] if write else []) if not t.done()]

        tasks_ok = False
        if start_future is not None and not start_future.done() and self._start_task is None:
            start_future.cancel()  # not running yet: never let it start
        try:
            tasks_ok = asyncio.run_coroutine_threadsafe(shutdown(), loop).result(SHUTDOWN_TIMEOUT)
        except Exception as err:  # noqa: BLE001
            # Timed out (e.g. a close that ignores cancellation): unproven.
            _LOGGER.warning("Roborock shutdown did not finish: %s", type(err).__name__)
        with self._lock:
            self._loop = self._thread = self._channel = None
            self.binding = None
        self._stop_loop(loop, thread)
        ok = tasks_ok and self.transport_clean and not thread.is_alive()
        if not ok and self.transport_clean:
            self._taint("tasks")       # (a transport failure already tainted it when it happened)
        self.quiesced = ok
        return ok

    def _stop_loop(self, loop, thread):
        with contextlib.suppress(RuntimeError):   # already closed
            loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        if not thread.is_alive():
            with contextlib.suppress(Exception):
                loop.close()

    def _unauthorized(self):
        # MQTT said "not authorised": could be a revoked token or a blip.
        if not self.closed:
            signin.mark_checking()

    # ---- reads -----------------------------------------------------------------

    def touch(self):
        """A page is looking (its open or any status poll): poll fast for a while."""
        self.viewer_at = self._clock()
        loop, wake = self._loop, self._wake
        if loop and wake:
            with contextlib.suppress(RuntimeError):  # closed meanwhile
                loop.call_soon_threadsafe(wake.set)

    def page_opened(self):
        """Someone navigated to the page (not a status poll): the Routine list may be re-read.

        Only here, so a page left open never turns into a timer (#14 A2). A
        watcher not started yet reads it at its own start anyway.
        """
        watcher = self.watcher
        if watcher is not None:
            watcher.want_schedule(self._clock())

    def history_refresh(self):
        """The History tab opened or Refresh was tapped: start one job (#15). Returns the job's view.

        At most one at a time, and none within ``runs.JOB_AGAIN`` of the last
        one ending (someone flicking between tabs). Never waits for it.
        """
        from . import runs

        job, watcher, loop = self.history_job, self.watcher, self._loop
        if job is None or watcher is None or loop is None or self.closed:
            return None
        if not job.due(self._clock()):
            return job.view()
        with self._lock:
            if not job.due(self._clock()):
                return job.view()
            job.running, job.result = True, None
        try:
            job.future = asyncio.run_coroutine_threadsafe(runs.run_job(self, job), loop)
        except RuntimeError:       # the loop closed meanwhile
            job.running = False
        return job.view()

    async def _poll_loop(self, user_data):
        last_map = None             # the first pass always fetches, even with a saved drawing shown (#19)
        last_names = 0.0
        while not self.closed:
            if self._channel is None:
                try:
                    await self._connect(user_data)
                except Exception as err:  # noqa: BLE001
                    self.last_error = type(err).__name__
                if self._channel is None and self.watcher is not None and not self.closed:
                    # No robot this poll: a due readiness check is logged as skipped and its wake
                    # moves on (#25). Hub broker calls only; nothing more is asked of the robot.
                    try:
                        await self.watcher.offline_tick()
                    except asyncio.CancelledError:
                        raise
                    except Exception as err:  # noqa: BLE001 - the watch never stops the poll
                        _LOGGER.warning("Roborock readiness check failed: %s", type(err).__name__)
            if self._channel is not None:
                await self.refresh_status()
                now = self._clock()
                if self._channel.is_local_connected:
                    if self.binding is None or now - self.binding.at > BINDING_EVERY:
                        await self.refresh_binding()
                else:
                    self._unbind("no_local")
                    if not self.mapping or now - (self.mapping_at or 0) > 60:
                        await self.refresh_mapping()
                busy = bool(self.status and self.status.get("in_cleaning"))
                # In error, until a drawing asked for after the error began is in,
                # keep asking at the cleaning rate: it shows where the robot is.
                episode = self.episode
                if episode is not None and not (self._map.asked is not None
                                                and self._map.asked >= episode["start"]):
                    busy = True
                # A new binding revision (rooms renamed, merged or split) gets a
                # drawing fetched under it straight away, once per revision.
                rebind = (self.binding is not None and self._map.bind != self.binding.rev
                          and self._map_asked != self.binding.rev)
                if rebind:
                    self._map_asked = self.binding.rev
                force, self._map_force = self._map_force, False
                if force or rebind or last_map is None \
                        or now - last_map > (MAP_REFRESH_ACTIVE if busy else MAP_REFRESH_IDLE) \
                        or self.map_raw is None:
                    if await self.refresh_map():
                        last_map = now
                    else:
                        last_map = now - (MAP_REFRESH_IDLE - 20)
                if now - last_names > 3600:
                    last_names = now
                    await self._check_account(user_data)
                if self.watcher is not None and not self.closed:
                    try:
                        await self.watcher.tick()
                    except asyncio.CancelledError:
                        raise
                    except Exception as err:  # noqa: BLE001 - the watch never stops the poll
                        _LOGGER.warning("Roborock run watch failed: %s", type(err).__name__)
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
        status = _first(result)
        if not isinstance(status, dict):
            return False
        self._set_status(status, via)
        return True

    def _set_status(self, status, via):
        if self.closed:
            return
        self.status = status
        self.status_at = self._clock()
        self.status_via = via
        self.last_error = None
        if self.binding is not None and current_map(status) != self.binding.flag:
            self._unbind("map_changed")
        watcher = self.watcher
        if watcher is not None:
            before = watcher.episode
            watcher.on_status(status, self.status_at)
            if watcher.episode is not None and watcher.episode is not before:
                # A new error: ask for a new drawing after this moment (one already
                # in flight was asked before it, so it can't show where it stopped).
                self._map_force = True
                if self._wake is not None:
                    self._wake.set()
        self._track_job()
        try:
            # status_at is when this sample was read: the cache's own "updated"
            # also moves on IP, protocol or map writes.
            # The dock fields (#23) sit inside "status", never at the top level: 0.4.1's
            # reader throws the whole cache away on an unknown top-level key.
            store.update_cache(store.duid_hash(self.robot["device"]["duid"]), status={
                k: status.get(k) for k in ("state", "battery", "error_code", "in_cleaning", "in_returning",
                                           "dry_status", "charge_status") + dock.FIELDS
            }, status_at=int(time.time()))
        except (OSError, ValueError):
            pass

    async def refresh_mapping(self):
        """Room ids for the room list when local TCP is down (display only)."""
        try:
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

    async def _local_read(self, method, timeout):
        """A local read; anything but a clean answer raises :class:`Refused`."""
        try:
            return await self._local_call(method, None, timeout)
        except (Unconfirmed, RobotError):
            raise Refused("unverified") from None

    async def _read_binding(self, left=lambda: READ_TIMEOUT):
        """status (flag A) -> floors -> mapping -> status (flag A). Local only.

        Returns ``(binding, last_status)``; raises :class:`Refused` with
        ``unverified``, ``floors`` or ``map_changed``.
        """
        first = _first(await self._local_read("get_status", min(READ_TIMEOUT, left())))
        if not isinstance(first, dict):
            raise Refused("unverified")
        self._set_status(first, "local")
        flag = current_map(first)
        if flag is None:
            raise Refused("unverified")
        maps = parse_maps_list(await self._local_read("get_multi_maps_list", min(READ_TIMEOUT, left())), flag)
        if maps is None:
            raise Refused("unverified")
        if maps.count != 1:
            raise Refused("floors")
        floors = maps.count
        mapping = parse_mapping(await self._local_read("get_room_mapping", min(READ_TIMEOUT, left())))
        if mapping:
            # The robot's placeholders are drawn but aren't rooms: never offered or sent.
            listed = maps.listed or {}
            mapping = {s: i for s, i in mapping.items() if i != PLACEHOLDER and listed.get(s) != PLACEHOLDER}
        if not mapping:
            raise Refused("unverified")
        last = _first(await self._local_read("get_status", min(READ_TIMEOUT, left())))
        if not isinstance(last, dict):
            raise Refused("unverified")
        self._set_status(last, "local")
        if current_map(last) != flag:
            raise Refused("map_changed")
        return Binding(flag=flag, mapping=mapping, floors=floors, at=self._clock(), listed=maps.listed,
                       names=dict(maps.names or {}), add_time=maps.add_time), last

    async def refresh_binding(self):
        try:
            binding, _status = await self._read_binding()
        except Refused as err:
            self._unbind(err.code)
            return False
        except Exception as err:  # noqa: BLE001
            self._unbind(type(err).__name__)
            return False
        self._bind(binding)
        return True

    def _bind(self, binding):
        if self.closed:
            return
        # The binding carries its own mapping; actionable room chips are drawn
        # from that (see ui.build). self.mapping is the display-only copy.
        self.mapping, self.mapping_at = dict(binding.mapping), binding.at
        self.binding_error = None
        old = self._map
        if old.restored and (old.index != binding.flag or old.made != binding.add_time):
            # The saved drawing is of a map the robot no longer has active (#19).
            self._map = NO_DRAWING
            _LOGGER.info("Roborock: the saved map is not the robot's current map; dropped it")
        self.binding = binding
        robot_hash = store.duid_hash(self.robot["device"]["duid"])
        map_id = binding.map_id(robot_hash)
        changes = {}
        if map_id and map_id != self.map_id:
            self.map_id = map_id
            changes["map_id"] = map_id
        if binding.names and any(self.room_names.get(k) != v for k, v in binding.names.items()):
            # The robot's own names win (replaced, never edited in place).
            self.room_names = {**self.room_names, **binding.names}
            changes["rooms"] = self.room_names
        if changes:
            try:
                store.update_cache(robot_hash, **changes)
            except (OSError, ValueError):
                pass

    def _unbind(self, reason):
        self.binding = None
        self.binding_error = reason

    def binding_ok(self, now=None, binding=None):
        """Rooms may be chosen: a fresh local binding that still matches the status.

        Pass a ``binding`` captured earlier to judge exactly that one.
        """
        now = self._clock() if now is None else now
        b = self.binding if binding is None else binding
        status, status_at = self.status, self.status_at
        return (b is not None and not self.closed and self.status_via == "local"
                and status_at is not None and now - status_at < UNREACHABLE_AFTER
                and now - b.at < BINDING_TTL and current_map(status) == b.flag)

    async def refresh_map(self):
        """Fetch the active map over the cloud map channel (the only way to get it).

        While the local session is up the fetch is bracketed by two local
        binding reads: the drawing is proof for the page's map taps
        (``MapSnap.bind``) only if both reads give the same binding revision.
        The robot builds the drawing in answer to this request, so a drawing
        fetched between two equal bindings was made under that binding.
        Without the local session the drawing is display-only.

        The drawing is labelled with the status flag read just before and
        after the fetch; on a mismatch or any failure the old drawing is kept
        only while it is of the still-active map (:meth:`_drop_map`). The
        drawing never authorises a write: see
        :meth:`_read_binding`.
        """
        async with self._map_lock:
            local = self._channel is not None and self._channel.is_local_connected
            first = self.binding if local and await self.refresh_binding() else None
            before = first.flag if first else (current_map(self.status) if await self.refresh_status() else None)
            try:
                if before is None:
                    raise masks.Unsupported("no active map flag")
                asked = self._clock()
                raw = await asyncio.wait_for(
                    self._channel.map_rpc_channel.send_command("get_map_v1"), 20)
                if not isinstance(raw, (bytes, bytearray)):
                    raise masks.Unsupported("map reply is not bytes")
                masks.read_header(bytes(raw))
            except Exception as err:  # noqa: BLE001
                self._drop_map(type(err).__name__, first)
                return False
            second = self.binding if first and await self.refresh_binding() else None
            after = second.flag if second else (current_map(self.status) if await self.refresh_status() else None)
            if after != before:
                self._drop_map("MapChanged", second)
                return False
            proof = first.rev if first and second and first.rev == second.rev else None
            made = first.add_time if first and second and first.add_time == second.add_time else None
            self._map = MapSnap(bytes(raw), before, self._clock(), proof, made, asked)
            self.map_error = None
            self._map_failed = None
            self._log_first_map()
            self._save_map(self._map)
            return True

    def _drop_map(self, reason, fresh=None):
        """A failed refresh keeps a good drawing only while it is provably of
        the map the robot has now: the same slot and the same creation time on
        ``fresh``, a local binding read during this very refresh (the cloud map
        channel times out now and then, mostly while cleaning). A re-made map,
        another map, or no binding read now (an older one proves nothing)
        drops the drawing. Taps still need the drawing's
        own binding proof, so a kept drawing never widens them."""
        old, b = self._map, fresh
        keep = (old.raw is not None and old.made is not None and b is not None
                and old.index == b.flag == current_map(self.status) and old.made == b.add_time)
        if not keep:
            self._map = NO_DRAWING
        if (reason, keep) != self._map_failed:
            self._map_failed = (reason, keep)
            _LOGGER.info("map refresh failed (%s); %s", reason,
                         "kept the last drawing" if keep else "no drawing")
        self.map_error = reason

    # ---- the saved drawing (#19) -------------------------------------------------

    def _restore_map(self, robot_hash):
        """Before the first page render: the last drawing saved for this very account
        link, robot and map, else nothing (the poll loop fetches as before)."""
        if self._map_owner is None or self.map_id is None:
            return
        try:
            saved = store.read_map()
        except Exception as err:  # noqa: BLE001 - a saved map never breaks a start
            _LOGGER.warning("Roborock: couldn't read the saved map: %s", type(err).__name__)
            return
        if saved is None:
            return
        head, raw = saved
        if head["acct"] != self._map_owner or head["robot"] != robot_hash or head["map_id"] != self.map_id:
            _LOGGER.info("Roborock: the saved map is for another account, robot or map; not shown")
            return
        try:
            # The whole drawing, not just its header: a saved map is shown only if it draws.
            view = masks.parse(raw)
            if not view.rooms or not view.as_json(commandable=set()).get("rooms"):
                raise masks.Unsupported("no rooms drawn")
        except Exception as err:  # noqa: BLE001 - a saved map never breaks a start
            _LOGGER.warning("Roborock: ignored the saved map (%s); fetching a new one", type(err).__name__)
            store.clear_map()
            return
        # Never proof for taps (bind=None, restored): a picture until a fresh fetch replaces it.
        self._map = MapSnap(raw, head["index"], float(head["at"]), None, head["made"], None, True)
        self._map_views = {hashlib.sha256(raw).hexdigest()[:16]: view}
        _LOGGER.info("Roborock: showing the saved map (%.0f min old) until a new one is fetched",
                     max(0.0, time.time() - float(head["at"])) / 60)
        if not self.mapping:
            # Display-only room ids until the robot is read (labels on the drawing).
            self.mapping = {int(seg): iot for seg, iot in head["mapping"].items()}

    def _save_map(self, snap):
        """Keep a fetched drawing for the next start, only when it is known which map it is."""
        if self._map_owner is None or snap.made is None or snap.index is None or self.robot is None:
            return
        robot_hash = store.duid_hash(self.robot["device"]["duid"])
        map_id = map_id_for(robot_hash, snap.index, snap.made)
        if map_id != self.map_id:
            return
        head = {"acct": self._map_owner, "robot": robot_hash, "map_id": map_id, "index": snap.index,
                "at": round(snap.at, 3), "made": snap.made,
                "mapping": {str(seg): str(iot) for seg, iot in self.mapping.items()}}
        try:
            store.save_map(head, snap.raw, still=lambda: not self.closed)
        except (OSError, ValueError) as err:
            _LOGGER.warning("Roborock: couldn't save the map: %s", type(err).__name__)

    def _log_first_map(self):
        if not self._first_map:
            self._first_map = True
            _LOGGER.info("Roborock: first map fetched %.1f s after start", self._clock() - (self.started or 0))

    async def _check_account(self, user_data):
        """Settle a doubted sign-in (MQTT said "not authorised", or it was revoked).

        Only then does it ask the cloud anything, and the answer is used for
        the sign-in state alone: room names come from the robot, never from
        here (a cloud label must not reach a chip that can be chosen).
        """
        from roborock.exceptions import RoborockInvalidCredentials

        account = store.account() or {}
        if not (account.get("checking") or account.get("revoked")):
            return
        try:
            await asyncio.wait_for(self._rooms_factory(self.robot, user_data), 15)
        except RoborockInvalidCredentials:
            if not self.closed:
                signin.mark_revoked()
            return
        except Exception:  # noqa: BLE001
            return
        if not self.closed:
            signin.mark_ok()

    def map_view(self, snap=None):
        """The parsed map for one drawing (parsed once per map revision).

        Single-flight: concurrent requests wait for one parse instead of each
        decoding the same map (memory, see the README).
        """
        raw = (self._map if snap is None else snap).raw
        if raw is None:
            return None
        key = hashlib.sha256(raw).hexdigest()[:16]
        view = self._map_views.get(key)
        if view is None:
            with self._parse_lock:
                view = self._map_views.get(key)
                if view is None:
                    try:
                        view = masks.parse(raw)
                    except masks.Unsupported as err:
                        view = err
                    self._map_views = {key: view}
        return None if isinstance(view, Exception) else view

    def map_key(self, snap=None, mapping=None, room_names=None):
        """Identity of one drawing as the page shows it: bytes plus room labels.

        Computed only from the arguments (or one capture of each), so a
        drawing and its key can never come from two different moments.
        """
        snap = self._map if snap is None else snap
        mapping = self.mapping if mapping is None else mapping
        room_names = self.room_names if room_names is None else room_names
        if snap.raw is None:
            return None
        names = ",".join(f"{seg}:{room_names.get(str(iot), '')}" for seg, iot in sorted(mapping.items()))
        text = hashlib.sha256(snap.raw).hexdigest()[:16] + "|" + names + "|" + (snap.bind or "")
        if snap.restored:
            text += "|saved"    # the same bytes fetched again draw the robot (#19)
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    # ---- writes ----------------------------------------------------------------

    async def _local_call(self, method, params, timeout, write=False):
        """One request on the local TCP session. Never touches MQTT.

        Returns the robot's ``result``. Raises :class:`Refused` when nothing
        was sent, :class:`RobotError` on a genuine error reply and
        :class:`Unconfirmed` when the frame was handed to the socket but no
        well-formed reply came back.
        """
        from roborock.protocols.v1_protocol import RequestMessage

        channel = self._channel
        local = getattr(channel, "_local_channel", None)
        if channel is None or local is None or not channel.is_local_connected:
            raise Refused("no_local")
        request = RequestMessage(method, params=params)
        message = channel._local_encoder(request)
        future = asyncio.get_running_loop().create_future()

        def on_message(response):
            reply = parse_reply(response)
            if reply is None or reply[0] != request.request_id or future.done():
                return
            _id, kind, value = reply
            if kind == "result":
                future.set_result(value)
            elif kind == "error":
                future.set_exception(RobotError(value))
            else:
                future.set_exception(Unconfirmed("bad_reply"))

        unsub = await local.subscribe(on_message)
        dispatched = False
        try:
            try:
                # The wrapped LocalChannel.publish checks the frame again (layer 2).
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
            if not future.done():
                future.cancel()

    def local_ready(self):
        """Local TCP is up and writes can be admitted (a cold start takes a few seconds)."""
        channel = self._channel
        return (channel is not None and channel.is_local_connected and self._write_lock is not None
                and self.status is not None)

    def wait_local(self, until):
        """Wait until :meth:`local_ready` or ``until`` (``time.monotonic()``); True if ready."""
        while not self.local_ready():
            if self.closed or time.monotonic() >= until:
                return False
            time.sleep(0.1)
        return True

    def command(self, action, segments=None, rev=None, passes=1, gen=None, *, deadline=None, shortcut=False,
                via="hub"):
        """Run a write from a request thread. Returns ``{"result", "reason"}``.

        ``gen`` is the link the page chose on; the view requires it, and when
        given it must be this connection's (a relinked robot never acts on an
        intent made for the previous one).

        ``deadline`` (``time.monotonic()``) is the caller's own end: a hook the
        hub stops waiting for sooner than :data:`WRITE_DEADLINE`. Nothing is
        sent with less than :data:`SEND_RESERVE` left before it.
        ``shortcut`` re-checks the quick action's own eligibility
        (:func:`eligible`) on the fresh status, under the lock; a tap that no
        longer applies sends nothing and is ``stale``. ``via`` ("hub" or
        "voice") is who asked, for the History tab's "how it started".
        """
        if not lan_granted():
            return {"result": NOT_SENT, "reason": "notready"}
        if writes_blocked():
            # An earlier link's local or MQTT session may still be open:
            # nothing is sent until the app restarts (see Connection.close).
            return {"result": NOT_SENT, "reason": "restart"}
        if self.closed or not self.ensure_started(check_identity=True) or self._loop is None:
            return {"result": NOT_SENT, "reason": "signedout"}
        if gen is not None and gen != self.gen:
            return {"result": NOT_SENT, "reason": "relinked"}
        try:
            request = _validate(action, segments, rev, passes)
        except Refused as err:
            return {"result": NOT_SENT, "reason": err.code}
        request["shortcut"] = bool(shortcut)
        request["via"] = "voice" if via == "voice" else "hub"
        # The deadline starts now, at admission (or earlier, the caller's): a
        # request that waits for the loop past it is refused before anything is sent.
        now = time.monotonic()
        end = now + WRITE_DEADLINE if deadline is None else min(deadline, now + WRITE_DEADLINE)
        if end - now < SEND_RESERVE:
            return {"result": NOT_SENT, "reason": "timeout"}
        try:
            outcome = self.call(self._act(request, end), max(0.1, end - time.monotonic()) + 1)
        except Stale as err:
            return {"result": NOT_SENT, "reason": "stale", "stale": err.code}
        except Refused as err:
            return {"result": NOT_SENT, "reason": err.code}
        except Unconfirmed as err:
            return {"result": MAYBE, "reason": err.code}
        except (TimeoutError, concurrent.futures.TimeoutError, concurrent.futures.CancelledError):
            # Cancelled on the loop; whether a frame already left can't be known.
            return {"result": MAYBE, "reason": "timeout"}
        if action == "rooms":
            self.job = {"segs": list(request["segments"]), "seen": [], "started": self._clock(), "now": None}
        elif action == "whole":
            self.job = {"segs": None, "seen": [], "started": self._clock(), "now": None}
        self.touch()
        return {"result": outcome, "reason": None}

    async def _act(self, request, deadline):
        """Liveness, fresh-state choice, room binding, then exactly one local send."""
        def left():
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                raise Refused("timeout")
            return remaining

        left()
        if self.closed:
            raise Refused("signedout")
        if self._write_lock is None or self._write_lock.locked():
            raise Refused("busy")
        async with self._write_lock:
            self._write_task, self._dispatched = asyncio.current_task(), False
            try:
                return await self._act_locked(request, left)
            except asyncio.CancelledError:
                if self._dispatched:
                    raise
                # close() cancelled it before anything left the hub.
                raise Refused("signedout") from None
            finally:
                self._write_task, self._dispatched = None, False

    async def _act_locked(self, request, left):
        """The checks and the one send, under the write lock."""
        if self.closed:
            raise Refused("signedout")
        try:
            status = _first(await self._local_call("get_status", None, min(READ_TIMEOUT, left())))
        except Unconfirmed:
            raise Refused("no_reply") from None
        except RobotError:
            raise Refused("no_status") from None
        if not isinstance(status, dict):
            raise Refused("no_status")
        self._set_status(status, "local")
        if request["shortcut"]:
            stale = stale_tap(request["action"], status)
            if stale:
                raise Stale(stale)
        method, params = choose(request, status)
        if request["action"] == "rooms":
            try:
                binding, status = await self._read_binding(left)
            except Refused as err:
                self._unbind(err.code)
                raise Refused("map_unverified" if err.code == "unverified" else err.code) from None
            self._bind(binding)
            method, params = choose(request, status)
            if request["rev"] != binding.rev or any(s not in binding.mapping for s in request["segments"]):
                raise Refused("map_changed")
            # A room the latest drawing for this binding doesn't show is never
            # started, even from a page or voice reply made before it was hidden (#29).
            snap = self.map_snapshot()
            # Parsed once per drawing; off the loop in case this one isn't yet.
            view = await asyncio.to_thread(self.map_view, snap)
            gone = hidden_rooms(self, snap, view, binding)
            if any(s in gone for s in request["segments"]):
                raise Refused("room_hidden")
        if left() < SEND_RESERVE:
            # Too little time left to hear the robot's answer: the caller would
            # have given up by then. Nothing is sent.
            raise Refused("timeout")
        if self.closed:
            raise Refused("signedout")
        if writes_blocked():
            raise Refused("restart")
        # From here close() lets the write finish instead of cancelling it.
        self._dispatched = True
        try:
            result = await self._local_call(method, params, left(), write=True)
        except RobotError:
            # The robot answered "no" with an error object: nothing started.
            raise Refused("robot_refused") from None
        if is_ack(result):
            watcher = self.watcher
            if watcher is not None and request["action"] in ("rooms", "whole"):
                # On the loop, before any later status sample can show the run start.
                watcher.sent_pending = (request["via"], self._clock())
            return OK
        if result in ("unknown_method", ["unknown_method"]):
            # The robot doesn't know the command: it did nothing.
            raise Refused("unsupported")
        raise Unconfirmed("unexpected_reply")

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


def _first(result):
    return result[0] if isinstance(result, list) and result else result


class _Reader:
    """The run history reads for :class:`history.Watcher`: guarded reads, never writes.

    Local TCP when it is up, else the cloud RPC channel (a read either way;
    the guard's two layers check each one). The run's map only comes over
    the cloud map channel.
    """

    def __init__(self, conn):
        self.conn = conn

    async def _read(self, method, params=None):
        channel = self.conn._channel
        if channel is None:
            raise Refused("unverified")
        if channel.is_local_connected:
            try:
                return await self.conn._local_call(method, params, READ_TIMEOUT)
            except (Unconfirmed, RobotError):
                raise Refused("unverified") from None
        return await asyncio.wait_for(channel.rpc_channel.send_command(method, params=params), READ_TIMEOUT)

    async def summary(self):
        return await self._read("get_clean_summary")

    async def schedule(self):
        """Our robot's Routine starts from the cloud list (a GET; raises when unavailable)."""
        conn = self.conn
        user_data = store.user_data()
        if conn.robot is None or not user_data:
            raise Refused("unverified")
        raw = await asyncio.wait_for(conn._scenes_factory(conn.robot, user_data), 15)
        duid = conn.robot["device"]["duid"]
        starts = schedule.parse(raw, duid)
        watcher = conn.watcher
        if watcher is not None and watcher.rows is not None:
            watcher.rows.routines = schedule.named(raw, duid)     # memory only, for History (#15)
        return starts

    async def record(self, record_id):
        return await self._read("get_clean_record", [record_id])

    async def record_map(self, record_id):
        channel = self.conn._channel
        if channel is None:
            raise Refused("unverified")
        return await asyncio.wait_for(
            channel.map_rpc_channel.send_command("get_clean_record_map", params={"start_time": record_id}), 20)


def _identity(robot=None, user_data=None):
    """Which account and robot a connection belongs to (a hash, never the values)."""
    robot = store.home_data() if robot is None else robot
    user_data = store.user_data() if user_data is None else user_data
    if not robot or not user_data:
        return None
    text = f"{robot['device'].get('duid')}|{robot['device'].get('local_key')}|{user_data.get('token')}"
    return hashlib.sha256(text.encode()).hexdigest()


def _validate(action, segments, rev, passes):
    """Check the request itself (no robot state yet)."""
    if action not in ("pause", "resume", "home", "whole", "rooms"):
        raise Refused("unknown_action")
    request = {"action": action, "segments": None, "rev": rev, "passes": 1}
    if action == "rooms":
        request["segments"] = validate_segments(segments)
        if isinstance(passes, bool) or passes not in (1, 2, 3):
            raise Refused("passes")
        if not isinstance(rev, str) or not rev:
            raise Refused("map_changed")
        request["passes"] = passes
    return request


def choose(request, status):
    """The one command for ``request`` given the robot's fresh ``status``."""
    state = status.get("state")
    in_cleaning = status.get("in_cleaning")
    error = status.get("error_code")
    if not isinstance(state, int) or isinstance(state, bool):
        raise Refused("no_status")
    action = request["action"]
    if action == "pause":
        if state not in PAUSABLE:
            raise Refused("not_running")
        return "app_pause", None
    if action == "home":
        if not in_cleaning and state in AT_HOME:
            raise Refused("already_home")
        return "app_charge", None
    if action == "resume":
        if error:
            raise Refused("robot_error")
        if state != PAUSED or status.get("in_returning") or in_cleaning not in RESUME:
            raise Refused("not_paused")
        return RESUME[in_cleaning], None
    # Starting a clean: only from rest, with no job, no error and an idle dock.
    if error or state in (9, 12):
        raise Refused("robot_error")
    if state not in START_STATES or in_cleaning or status.get("in_returning"):
        raise Refused("busy_robot")
    if action == "whole":
        return "app_start", None
    params = {"segments": list(request["segments"])}
    if request["passes"] != 1:
        params["repeat"] = request["passes"]
    return "app_segment_clean", [params]


class Unconfirmed(Exception):
    """Sent (or possibly sent) but the robot didn't confirm."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Stale(Exception):
    """A quick action that no longer applies: nothing was sent; ``code`` is the neutral word."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _robot_error(status):
    return bool(status.get("error_code")) or status.get("state") in (9, 12)


def _returning(status):
    return bool(status.get("in_returning")) or status.get("state") in RETURNING_STATES


def eligible(action, status):
    """Whether the quick action ``action`` applies to the robot in ``status``.

    The same rule lists the hub's quick actions and, on a fresh status under
    the write lock, admits a tap: docked or idle with no job for a whole-home
    clean; cleaning for Pause; a resumable paused clean for Resume; cleaning or
    paused for Send home. Nothing while returning, in error or offline.
    """
    if not isinstance(status, dict) or _robot_error(status) or _returning(status):
        return False
    state, in_cleaning = status.get("state"), status.get("in_cleaning")
    cleaning = state in CLEANING_STATES
    if action == "whole":
        return state in START_STATES and not in_cleaning
    if action == "pause":
        return cleaning
    if action == "resume":
        return state == PAUSED and in_cleaning in RESUME
    if action == "home":
        return cleaning or state == PAUSED
    return False


def tested_layout(conn, view):
    """The robot model and map layout are ones checked against the robot's room list."""
    model = ((conn.robot or {}).get("product") or {}).get("model")
    return (model, view.version) in masks.TESTED_LAYOUTS and not view.boxes_only


def drawn_agree(view, binding):
    """Every drawn segment is a room the robot lists with the same id, or its "not a room" marker."""
    listed = binding.listed
    if not listed:
        return False
    for seg in view.rooms:
        if seg in binding.mapping:
            if listed.get(seg) != str(binding.mapping[seg]):
                return False
        elif listed.get(seg) != PLACEHOLDER:
            return False
    return True


def hidden_rooms(conn, snap, view, binding):
    """Rooms the robot lists that this map doesn't show: hidden everywhere rooms are chosen,
    and refused if sent anyway (#29).

    A room whose every pixel the robot marks removed (an area erased in the
    Roborock app, e.g. "Outside" seen through an open door), or that has no
    pixels at all, isn't drawn, and the Roborock app won't delete it. Judged
    only on a drawing fetched under exactly ``binding`` (or the saved drawing
    of this very map at start) whose drawn rooms all agree with the robot's
    list; otherwise nothing is known to be hidden and nothing is. A partly
    removed room is still drawn, so still a room. A newly split room isn't
    hidden by a drawing fetched before it: the new binding revision has none
    until the poll loop fetches one (at start the saved drawing may hide it
    for the second or so before the first fetch).
    """
    if binding is None or view is None or snap.raw is None or not tested_layout(conn, view):
        return frozenset()
    if snap.index != binding.flag:
        return frozenset()
    if snap.bind != binding.rev and not (snap.restored and snap.made is not None and snap.made == binding.add_time):
        # Fetched between two reads of exactly this binding, or the drawing saved for
        # this very map shown at start (#19) until the first fetch replaces it.
        return frozenset()
    if not drawn_agree(view, binding):
        return frozenset()
    return frozenset(set(binding.mapping) - set(view.rooms))


def stale_tap(action, status):
    """``""`` if the tap still applies, else the neutral word for it.

    Raises :class:`Refused` when the robot has a real problem (an error):
    that is a failure, not a stale button.
    """
    if eligible(action, status):
        return ""
    if _robot_error(status):
        raise Refused("robot_error")
    state, in_cleaning = status.get("state"), status.get("in_cleaning")
    busy = bool(in_cleaning) or state in CLEANING_STATES | RETURNING_STATES | {PAUSED}
    if action == "whole":
        if _returning(status):
            return "Going home"
        if busy:
            return "Already cleaning"
        raise Refused("busy_robot")
    if action == "home":
        if _returning(status):
            return "Going home"
        if state in AT_HOME:
            return "Already docked"
        return "Not cleaning"
    if action == "resume" and state in CLEANING_STATES and not _returning(status):
        return "Already cleaning"
    return "Not cleaning"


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
_account_lock = threading.RLock()
_admitting = True
# Tainted connections (see Connection._taint): one may have left a local or
# MQTT session open, so no write is admitted, from any connection, until the
# app restarts (a restart ends every socket the process owned). Set at the
# moment of the failure; never cleared.
_unsafe = set()


def _mark_unsafe(conn):
    with _manager_lock:
        _unsafe.add(conn)


def writes_blocked():
    """Whether any connection in this process was ever tainted (until restart)."""
    with _manager_lock:
        return bool(_unsafe)


def manager():
    """The shared connection, or a closed one while an account change runs."""
    global _manager
    with _manager_lock:
        if not _admitting:
            return Connection(closed=True)
        if _manager is None:
            _manager = Connection()
        return _manager


def set_manager(value):
    """Tests: swap the shared connection (returns the old one)."""
    global _manager
    with _manager_lock:
        old, _manager = _manager, value
        return old


@contextlib.contextmanager
def account_change():
    """Sign-in, relink, robot choice or sign-out.

    Admission closes first, so no new command can start; the old connection
    is closed (it lets a write already past its checks finish) before the
    stored credentials change, and admission reopens with a fresh connection
    afterwards, which mints a new link generation even when the credentials
    are identical. If the old connection's teardown is not proven, the
    credentials still change (sign-out must always work) but writes stay
    refused (:func:`writes_blocked`) until the app restarts.
    """
    global _admitting
    with _account_lock:
        with _manager_lock:
            _admitting = False
        try:
            old = set_manager(None)
            if old is not None and not old.close():
                _LOGGER.warning("Roborock: the previous connection did not stop cleanly; writes blocked")
            yield
        finally:
            with _manager_lock:
                _admitting = True


def reset():
    """Close the connection; the next use starts from scratch."""
    with account_change():
        pass
