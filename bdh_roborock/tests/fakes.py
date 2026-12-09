"""Synthetic robots, maps and accounts for the tests.

Nothing here is real home data: room names, ids, keys and the map are made up.
The map builder writes the V1 ``rr`` framing the library reads (file header,
then ``type, header length, payload length`` blocks); the layout below is
shaped like a Saros 10R map (landscape, room ids from 16, a submap block,
charger and robot blocks, a trailing digest) without copying one.
"""

import asyncio
import contextlib
import dataclasses
import json
import shutil
import struct
import tempfile
import time

from django.test import override_settings

from bdh_roborock import connection, redact, store, throttle


async def _no_cloud(_robot, _user_data):
    raise OSError("no cloud in tests")


# Tests never reach the cloud: a Connection built without a scenes factory gets this one.
REAL_SCENES = connection._real_scenes
connection._real_scenes = _no_cloud

# ---- canaries: every one of these must never reach a log, page or cache -----

CANARY = {
    "email": "canary.owner@example.invalid",
    "token": "rr-canary-token-7f3a9c",
    "rruid": "rruid-canary-55e1",
    "u": "u-canary-0b8d",
    "s": "s-canary-91fe",
    "h": "h-canary-c3d2",
    "k": "k-canary-a7b6",
    "duid": "duid-canary-4c2e",
    "local_key": "lk-canary-e8f1",
    "code": "731946",
}

ROOM_NAMES = {"9001": "Studio", "9002": "Pantry", "9003": "Gallery", "9004": "Atrium"}
# segment id -> iot room id (the robot's get_room_mapping), 10R-style ids from 16
MAPPING = [[16, "9001", 14], [17, "9002", 14], [18, "9003", 14], [19, "9004", 14], [20, "9999", 14]]
MAP_INDEX = 3            # the status map flag (map_status >> 2)
# The map file's own u32 at 0x0C. On a real 10R it is unrelated to the flag, so keep them different.
HEADER_ID = 517


def user_data():
    c = CANARY
    return {"token": c["token"], "rruid": c["rruid"], "uid": 424242,
            "rriot": {"u": c["u"], "s": c["s"], "h": c["h"], "k": c["k"],
                      "r": {"a": "https://api.invalid", "m": "ssl://mqtt.invalid:8883"}}}


def robot_record():
    return {"home_id": 1234,
            "device": {"duid": CANARY["duid"], "name": "Test robot", "local_key": CANARY["local_key"],
                       "product_id": "p1", "pv": "1.0", "fv": "02.00.00"},
            "product": {"id": "p1", "name": "Saros 10R", "model": "roborock.vacuum.a144", "category": "robot.vacuum.cleaner"},
            "rooms": dict(ROOM_NAMES)}


def seed_account(revoked=None, checking=None):
    store.save_user_data(user_data())
    store.save_home_data(robot_record())
    store.save_account({"email": CANARY["email"], "base_url": "https://api.invalid", "since": 1_700_000_000,
                        "revoked": revoked, "checking": checking, "duid": CANARY["duid"]})


@contextlib.contextmanager
def environment(lan=True):
    """A temp /data, LAN on, the shared connection reset before and after."""
    tmp = tempfile.mkdtemp(prefix="rr-test-")
    try:
        with override_settings(ROBOROCK_DATA_DIR=tmp, ROBOROCK_LAN=lan):
            connection.reset()
            try:
                yield tmp
            finally:
                connection.reset()
                with connection._manager_lock:
                    connection._unsafe.clear()   # a test's deliberately failed close stays in that test
                redact.forget_all()
                throttle.reset()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---- synthetic V1 maps -------------------------------------------------------

def block(kind, payload, extra=b""):
    return struct.pack("<HHI", kind, 8 + len(extra), len(payload)) + extra + payload


def map_file(blocks, version=(1, 1), index=MAP_INDEX):
    body = b"".join(blocks)
    header = b"rr" + struct.pack("<HI", 20, len(body)) + struct.pack("<HHII", version[0], version[1], index, 7)
    assert len(header) == 20
    return header + body + block(1024, b"\0" * 20)


def image_block(pixels, width, height, top=180, left=200, extra_prefix=b"\x05\0\0\0"):
    """``pixels`` is a bytes object in *view* order (row 0 is the top row)."""
    assert len(pixels) == width * height
    raw = b"".join(pixels[(height - 1 - r) * width:(height - r) * width] for r in range(height))
    return block(2, raw, extra_prefix + struct.pack("<IIII", top, left, height, width))


def position_block(kind, px, py, width, height, top=180, left=200):
    """A charger/robot block at *view* pixel (px, py)."""
    x_mm = int((px + left) * 50)
    y_mm = int(((height - py) + top) * 50)
    return block(kind, struct.pack("<III", x_mm, y_mm, 0))


def room_byte(seg):
    return (seg << 3) | 7


def ten_r_like(width=120, height=60, removed=None, index=HEADER_ID, version=(1, 0), robot=(12, 48), extra=()):
    """A landscape 10R-shaped plan: a wall frame and five rooms (16..20).

    Layout in view pixels (x right, y down), inside a one-pixel wall frame:
    16 top-left, 17 top-right, 18 bottom-left, 19 bottom-right, 20 a hall
    strip between them, a grey-wall pixel and a scan pixel for precedence.
    """
    px = bytearray(width * height)

    def fill(x0, y0, x1, y1, value):
        for y in range(y0, y1):
            px[y * width + x0:y * width + x1] = bytes([value]) * (x1 - x0)

    fill(0, 0, width, height, 0x01)
    fill(1, 1, 60, 28, room_byte(16))
    fill(61, 1, width - 1, 28, room_byte(17))
    fill(1, 32, 60, height - 1, room_byte(18))
    fill(61, 32, width - 1, height - 1, room_byte(19))
    fill(1, 28, width - 1, 32, room_byte(20))
    fill(60, 1, 61, 28, 0x01)           # wall between 16 and 17
    px[5 * width + 5] = 0xFF             # inside (not room 31)
    px[6 * width + 5] = 0x07             # scan (not room 0)
    px[7 * width + 5] = 0x08             # grey wall (&7 == 0)
    blocks = [image_block(bytes(px), width, height),
              position_block(1, 10, 10, width, height),
              position_block(8, robot[0], robot[1], width, height)]
    if removed:
        sub = bytearray(width * height)
        for (x0, y0, x1, y1) in removed:
            for y in range(y0, y1):
                r = height - 1 - y
                sub[r * width + x0:r * width + x1] = b"\x10" * (x1 - x0)
        blocks.append(block(17, bytes(sub)))
    blocks.extend(extra)              # e.g. a run's path and room list (a record map, #15)
    return map_file(blocks, version=version, index=index)


def plan(rooms, width=120, height=60, index=HEADER_ID, robot=(110, 50)):
    """A synthetic plan: walls everywhere except ``{seg: (x0, y0, x1, y1)}`` rooms (view pixels)."""
    px = bytearray(b"\x01" * (width * height))
    for seg, (x0, y0, x1, y1) in rooms.items():
        for y in range(y0, y1):
            px[y * width + x0:y * width + x1] = bytes([room_byte(seg)]) * (x1 - x0)
    return map_file([image_block(bytes(px), width, height),
                     position_block(1, robot[0] - 4, robot[1], width, height),
                     position_block(8, robot[0], robot[1], width, height)], version=(1, 0), index=index)


# ---- a fake robot behind a fake V1Channel -------------------------------------

def _reply(request_id, result=None, error=None):
    from roborock.roborock_message import RoborockMessage, RoborockMessageProtocol

    inner = {"id": request_id}
    if error is not None:
        inner["error"] = error
    else:
        inner["result"] = result
    payload = json.dumps({"dps": {"102": json.dumps(inner)}, "t": int(time.time())}).encode()
    return RoborockMessage(protocol=RoborockMessageProtocol.GENERAL_RESPONSE, payload=payload)


class FakeRobot:
    """What the robot knows and how it answers each method."""

    def __init__(self, map_bytes=None):
        self.status = {"state": 8, "battery": 100, "error_code": 0, "in_cleaning": 0,
                       "map_status": (MAP_INDEX << 2) | 3, "clean_time": 0, "clean_area": 0}
        self.mapping = [list(m) for m in MAPPING]
        self.map_bytes = map_bytes if map_bytes is not None else ten_r_like()
        self.floors = 1
        self.add_time = 1_700_000_000   # when the active map was made (map_info[].add_time)
        # The robot's own room list for the active map; None = derived from the mapping
        # (names from ROOM_NAMES). Set a list of {id, iot_name_id, iot_name, tag} to override.
        self.listed_rooms = None
        self.cloud_down = False  # every MQTT/cloud request fails (a blocked or dead cloud)
        self.delay = {}          # method -> seconds the robot takes to answer (blocks the loop)
        # method -> "ok" | "drop" | "silent" | "refuse" | "reply:<json>" (a raw dps 102 body)
        self.behaviour = {}
        self.writes = []
        self.reads = []
        self.on_map = None      # called while a map is being fetched (e.g. to switch floors)
        self.on_mapping = None  # called while the room mapping is read (e.g. to switch floors)

    def answer(self, method, params):
        from bdh_roborock import guard

        if method in guard.READS:
            self.reads.append(method)
        if method == "get_status":
            return [dict(self.status)]
        if method == "get_room_mapping":
            if self.on_mapping:
                self.on_mapping()
            return [list(m) for m in self.mapping]
        if method == "get_multi_maps_list":
            flag = self.status["map_status"] >> 2
            rooms = self.listed_rooms if self.listed_rooms is not None else [
                {"id": int(seg), "iot_name_id": str(iot), "tag": tag, "iot_name": ROOM_NAMES.get(str(iot), "")}
                for seg, iot, tag in self.mapping]
            return [{"max_multi_map": 4, "max_bak_map": 1, "multi_map_count": self.floors,
                     "map_info": [{"mapFlag": flag if n == 0 else n + 7, "add_time": self.add_time,
                                   "length": 9, "name": "", "bak_maps": [],
                                   "rooms": [dict(r) for r in rooms] if n == 0 else [], "furnitures": []}
                                  for n in range(self.floors)]}]
        if method in guard.READS:
            return []
        self.writes.append((method, params))
        return ["ok"]


class FakeLocal:
    """A local TCP session: records every frame handed to it."""

    def __init__(self, robot):
        from roborock.protocols.v1_protocol import LocalProtocolVersion

        self.robot = robot
        self.is_connected = True
        self._transport = None
        self.protocol_version = LocalProtocolVersion.V1
        self.sent = []
        self._subs = []

    async def connect(self):
        self.is_connected = True

    def close(self):
        self.is_connected = False

    async def subscribe(self, callback):
        self._subs.append(callback)

        def unsub():
            if callback in self._subs:
                self._subs.remove(callback)
        return unsub

    async def publish(self, message):
        from roborock.exceptions import RoborockConnectionException, RoborockException

        from bdh_roborock import guard

        guard.check_publish(message, "local")
        if not self.is_connected:
            raise RoborockConnectionException("not connected")
        inner = json.loads(json.loads(message.payload)["dps"]["101"])
        method, request_id, params = inner["method"], inner["id"], inner.get("params")
        self.sent.append(method)
        if method in self.robot.delay:
            time.sleep(self.robot.delay[method])
        mode = self.robot.behaviour.get(method, "ok")
        if mode == "drop":
            # The frame reached the robot (it acts on it), then the socket died.
            self.robot.answer(method, params)
            self.is_connected = False
            raise RoborockException("connection lost after write")
        if mode == "silent":
            self.robot.answer(method, params)
            return
        if mode == "refuse":
            reply = _reply(request_id, error={"code": -10007, "message": "invalid status"})
        elif mode.startswith("reply:"):
            # The robot acted, then answered with something malformed.
            self.robot.answer(method, params)
            inner = json.loads(mode[6:])
            inner.setdefault("id", request_id)
            from roborock.roborock_message import RoborockMessage, RoborockMessageProtocol

            reply = RoborockMessage(protocol=RoborockMessageProtocol.GENERAL_RESPONSE, payload=json.dumps(
                {"dps": {"102": json.dumps(inner)}, "t": int(time.time())}).encode())
        else:
            reply = _reply(request_id, self.robot.answer(method, params))
        loop = asyncio.get_running_loop()
        for callback in list(self._subs):
            loop.call_soon(callback, reply)


class _CloudRpc:
    def __init__(self, robot, log):
        self.robot = robot
        self.log = log
        self.params = []        # (method, params) as sent, for argument checks

    async def send_command(self, method, params=None, **_kw):
        name = getattr(method, "value", method)
        self.log.append(name)
        self.params.append((name, params))
        if self.robot.cloud_down:
            raise OSError("cloud unreachable")
        if name == "get_map_v1":
            if self.robot.on_map:
                self.robot.on_map()
            return self.robot.map_bytes
        return self.robot.answer(name, params)


class FakeChannel:
    """Stands in for ``V1Channel``: a local session plus the MQTT channels."""

    def __init__(self, robot, local=True):
        self.robot = robot
        self._local_channel = FakeLocal(robot)
        self._local_channel.is_connected = local
        self.sockets = connection.LocalSockets()     # the ledger the real factory returns
        self.sockets.track(self._local_channel)
        self.mqtt = []          # every method sent over MQTT (rpc or map channel)
        self.rpc_channel = _CloudRpc(robot, self.mqtt)
        self.map_rpc_channel = _CloudRpc(robot, self.mqtt)

    @property
    def is_local_connected(self):
        return self._local_channel.is_connected

    def _local_encoder(self, request):
        from roborock.roborock_message import RoborockMessageProtocol

        return request.encode_message(RoborockMessageProtocol.GENERAL_REQUEST,
                                      version=self._local_channel.protocol_version)

    async def subscribe(self, _callback):
        return lambda: None

    def mqtt_writes(self):
        from bdh_roborock import guard

        return [m for m in self.mqtt if m not in guard.READS]


def fake_connection(robot=None, local=True, names=None):
    """A real :class:`connection.Connection` wired to a fake robot."""
    robot = robot or FakeRobot()
    channels = []
    cloud_rooms = []

    async def factory(_robot, _user_data, _hook):
        channel = FakeChannel(robot, local=local)
        channels.append(channel)
        return channel, _noop, channel.sockets

    async def rooms(_robot, _user_data):
        cloud_rooms.append(time.time())
        return dict(names if names is not None else ROOM_NAMES)

    conn = connection.Connection(channel_factory=factory, rooms_factory=rooms)
    conn.fake_robot = robot
    conn.fake_channels = channels
    conn.fake_cloud_rooms = cloud_rooms   # every cloud get_rooms call
    return conn


async def _noop():
    return None


def wait_for(predicate, timeout=5.0, what="condition"):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def ready(conn):
    """Start ``conn`` and wait until status, mapping and map are in."""
    assert conn.ensure_started()
    wait_for(lambda: conn.status is not None and conn.mapping and conn.map_raw is not None
             and not conn.map_snapshot().restored
             and (conn.binding is not None or not conn._channel or not conn._channel.is_local_connected),
             what="first status, binding and map")
    return conn


def save_a_map(age=None, robot=None):
    """Run a connection until it has fetched (and so saved) a drawing, then stop it like an
    idle stop. ``age`` (seconds) back-dates the saved drawing."""
    conn = ready(fake_connection(robot=robot))
    wait_for(lambda: (store.data_dir() / store.MAP_FILE).exists(), what="the saved map")
    conn.close()
    if age is not None:
        head, raw = store.read_map()
        assert store.save_map(dict(head, at=time.time() - age), raw)
    return store.read_map()


def gated(conn):
    """Hold ``conn``'s connect until the returned event is set (a robot that hasn't answered yet)."""
    import threading

    gate = threading.Event()
    real = conn._factory

    async def factory(*args):
        while not gate.is_set():
            await asyncio.sleep(0.02)
        return await real(*args)

    conn._factory = factory
    return gate


class StaticConnection(connection.Connection):
    """A connection that never starts a loop: tests set its fields directly."""

    def __init__(self, bound=True, proven=True, **fields):
        super().__init__()
        self.commands = []
        self.reply = {"result": "ok", "reason": None}
        self.started = time.time() - 60
        self.robot = robot_record()
        self._identity = "static-link-1"   # set _identity to stand for another account or robot
        for key, value in fields.items():
            setattr(self, key, value)
        flag = connection.current_map(self.status)
        if bound and "binding" not in fields and self.mapping and flag is not None:
            # As read from a robot that lists every mapped room under its own name.
            listed = {seg: str(iot) for seg, iot in self.mapping.items()}
            listed.update(fields.get("areas_listed", {}))
            names = {str(iot): self.room_names[str(iot)] for iot in self.mapping.values()
                     if self.room_names.get(str(iot))}
            self.binding = connection.Binding(flag=flag, mapping=dict(self.mapping), floors=1,
                                              at=time.time(), listed=listed, names=names,
                                              add_time=1_700_000_000)
            self.map_id = self.binding.map_id("static")
        # Proven: the drawing was fetched between two reads of this very binding.
        if proven and self.binding is not None and self.map_raw is not None:
            self._map = dataclasses.replace(self._map, bind=self.binding.rev)

    def ensure_started(self, check_identity=False):
        return True

    def touch(self):
        self.viewer_at = time.time()

    def command(self, action, segments=None, rev=None, passes=1, gen=None, **kw):
        self.commands.append((action, segments, rev, passes))
        return dict(self.reply)


class Base:
    """Mixin for SimpleTestCase: a fake hub broker and a clean environment."""

    lan = True

    def setUp(self):
        from bdh_sdk.testing import FakeBroker

        from bdh_roborock.plugin import spec

        super().setUp()
        self.broker = FakeBroker.for_plugin(spec, install=True).start()
        self.addCleanup(self.broker.stop)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.data = stack.enter_context(environment(lan=self.lan))

    def secrets(self):
        return {name: value for (app, name), value in self.broker.secrets.items() if app == "roborock"}
