"""Fail-closed command allowlist for python-roborock.

Two independent layers, installed once by :func:`install` before the first
device manager exists:

1. ``RpcChannel._send_rpc``: every RPC the library itself sends (traits,
   startup feature discovery, the map channel) must be a *read* on
   :data:`READS`. Writes never go through the library's combined channel,
   because that channel retries over MQTT after a failed local send.
2. ``LocalChannel.publish`` / ``MqttChannel.publish``: the plaintext method is
   parsed from every outgoing RPC frame. Reads pass. A write passes only on
   the *local* channel and only while :func:`permit` has granted that exact
   method to the current task (see ``connection.LocalWriter``). Anything
   unparseable, any write on MQTT, and any unknown method raise
   :class:`Blocked` before a byte leaves the process.

The web API's ``execute_routine`` (a cloud write) is replaced as well.
"""

import contextvars
import json
import logging
import re
from contextlib import contextmanager

_LOGGER = logging.getLogger(__name__)

READS = frozenset({
    "get_status",
    "app_get_init_status",        # device features at startup
    "get_room_mapping",
    "get_map_v1",                 # active map only, over the MQTT map channel
    "get_network_info",           # LAN address, over MQTT
    "get_consumable",
    "get_clean_summary",
    "get_clean_record",
    "get_clean_record_map",       # one past run's map (its rooms, where it stopped), over MQTT
    "get_multi_maps_list",
    "get_dust_collection_mode",
    "get_dust_collection_switch_status",
    "get_wash_towel_mode",
    "get_smart_wash_params",
    "app_get_dryer_setting",
    "get_customize_clean_mode",
    "get_random_pkey",
})

# Exactly the writes slice 1 sends, and only through LocalWriter.
WRITES = frozenset({
    "app_segment_clean",          # chosen rooms
    "app_start",                  # whole home, and resume after a full clean
    "app_pause",
    "app_charge",                 # send home
    "resume_segment_clean",
    "resume_zoned_clean",
})

_HANDSHAKE_PROTOCOLS = None  # filled lazily (HELLO/PING requests)
_permit: contextvars.ContextVar = contextvars.ContextVar("bdh_roborock_write_permit", default=None)


class Blocked(Exception):
    """A command the app does not allow reached a transport."""


@contextmanager
def permit(method):
    """Allow one local publish of ``method`` from the current task."""
    if method not in WRITES:
        raise Blocked(f"{method!r} is not an allowed write")
    token = _permit.set(method)
    try:
        yield
    finally:
        _permit.reset(token)


def _name(method):
    return getattr(method, "value", method)


def check_rpc(method):
    """Layer 1: library RPCs may only read."""
    name = _name(method)
    if not isinstance(name, str) or name not in READS:
        raise Blocked(f"blocked {name!r} on the library channel")
    return name


def payload_method(message):
    """The RPC method inside a V1 request frame, or raise :class:`Blocked`."""
    try:
        outer = json.loads(message.payload)
        inner = json.loads(outer["dps"]["101"])
        method = inner["method"]
    except Exception as err:  # noqa: BLE001 - fail closed on anything odd
        raise Blocked("unparseable RPC frame") from err
    if not isinstance(method, str):
        raise Blocked("RPC frame without a method")
    return method


def check_publish(message, transport):
    """Layer 2: what may leave on ``transport`` ("local" or "mqtt")."""
    global _HANDSHAKE_PROTOCOLS
    if _HANDSHAKE_PROTOCOLS is None:
        from roborock.roborock_message import RoborockMessageProtocol as P

        _HANDSHAKE_PROTOCOLS = {P.HELLO_REQUEST, P.PING_REQUEST}
    if message.protocol in _HANDSHAKE_PROTOCOLS:
        return None
    method = payload_method(message)
    if method in READS:
        return method
    if method in WRITES and transport == "local" and _permit.get() == method:
        return method
    raise Blocked(f"blocked {method!r} on {transport}")


def _wrap_publish(cls, transport):
    original = cls.publish
    if getattr(original, "_bdh_guarded", False):
        return

    async def publish(self, message, *args, **kwargs):
        check_publish(message, transport)
        return await original(self, message, *args, **kwargs)

    publish._bdh_guarded = True
    cls.publish = publish


_installed = False


def install():
    """Install both layers (idempotent)."""
    global _installed
    if _installed:
        return
    from roborock.devices.rpc import v1_channel
    from roborock.devices.transport.local_channel import LocalChannel
    from roborock.devices.transport.mqtt_channel import MqttChannel
    from roborock.web_api import UserWebApiClient

    rpc_cls = v1_channel.RpcChannel
    original = rpc_cls._send_rpc

    async def _send_rpc(strategy, request, logger):
        check_rpc(request.method)
        return await original(strategy, request, logger)

    rpc_cls._send_rpc = staticmethod(_send_rpc)
    _wrap_publish(LocalChannel, "local")
    _wrap_publish(MqttChannel, "mqtt")

    async def _no_execute(*_args, **_kwargs):
        raise Blocked("routines can't be run from the hub")

    UserWebApiClient.execute_routine = _no_execute
    from roborock.web_api import RoborockApiClient

    for name in CLOUD_WRITES:
        if hasattr(RoborockApiClient, name):
            setattr(RoborockApiClient, name, _no_execute)
    _installed = True


# The one raw cloud read the app makes itself: the Routine list (schedule.py).
CLOUD_READS = (re.compile(r"/v2/user/scene/device/[A-Za-z0-9_-]{1,64}"),)


async def cloud_get(client, user_data, path):
    """A GET of an allowed path, signed by the library; anything else is blocked.

    Sent here rather than through the library's ``PreparedRequest``, which lets
    aiohttp follow redirects: a redirect would be a second request to a path
    this allowlist never saw (#14 A3). Any 3xx is refused, not followed.
    """
    if not isinstance(path, str) or not any(p.fullmatch(path) for p in CLOUD_READS):
        raise Blocked("blocked a cloud path")
    import aiohttp

    prepared = client._rriot_request(user_data, path)
    url = "/".join(s.strip("/") for s in [prepared.base_url, path])
    session = prepared.session
    own = session is None
    if own:
        session = aiohttp.ClientSession()
    try:
        async with session.request("GET", url, headers=dict(prepared.base_headers), allow_redirects=False) as resp:
            if 300 <= resp.status < 400:
                raise Blocked("refused a cloud redirect")
            if resp.status != 200:
                raise ValueError(f"cloud read failed ({resp.status})")
            return await resp.json(content_type=None)
    finally:
        if own:
            await session.close()


# Web API calls that change something in the account or on the robot.
CLOUD_WRITES = ("execute_scene", "create_job", "update_job", "start_firmware_update",
                "set_silent_ota", "nc_prepare", "add_device")
