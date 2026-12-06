"""Fail-closed read-only guard for python-roborock V1 devices (Phase 0 spike).

Two independent layers, both installed by `install()`:

1. `RpcChannel._send_rpc` (every V1 RPC, on every transport: local, MQTT, map, blob)
   raises `BlockedCommand` before encoding/publishing unless the method is in
   READ_ALLOWLIST. It also records (method, transport) for evidence.
2. `publish()` on the transport classes (LocalChannel, MqttChannel, plus any extra
   classes passed in, e.g. the test FakeChannel) parses the plaintext RPC payload and
   raises unless the method is allowlisted. Only HELLO/PING protocol frames (the local
   handshake and keepalive) pass without an RPC method. Anything unparseable raises.

A01/B01 devices publish through MqttChannel.publish without a V1 dps-101 payload, so
layer 2 blocks them too (this spike only talks to a V1 robot).
"""
from __future__ import annotations

import json
from collections import Counter

from roborock.devices.rpc import v1_channel
from roborock.devices.transport.local_channel import LocalChannel
from roborock.devices.transport.mqtt_channel import MqttChannel
from roborock.roborock_message import RoborockMessage, RoborockMessageProtocol

# Reads only. Deliberately excluded: LOAD_MULTI_MAP (home.discover_home), RESOLVE_ERROR,
# every app_*/set_*/reset_* write, timers (incl. DND timer), camera.
READ_ALLOWLIST: frozenset[str] = frozenset(
    {
        "get_status",
        "app_get_init_status",  # device_features
        "get_consumable",
        "get_clean_summary",
        "get_clean_record",  # clean_summary.refresh() reads the last record
        "get_network_info",
        "get_multi_maps_list",
        "get_map_v1",  # active map only
        "get_room_mapping",
        "get_dust_collection_mode",
        "get_dust_collection_switch_status",
        "get_wash_towel_mode",
        "get_smart_wash_params",
        "app_get_dryer_setting",
        "get_customize_clean_mode",
        "get_random_pkey",  # only used by the blob channel; harmless read
    }
)

_HANDSHAKE = {
    RoborockMessageProtocol.HELLO_REQUEST,
    RoborockMessageProtocol.PING_REQUEST,
}

SENT: Counter = Counter()  # (method, transport) -> count, for evidence
BLOCKED: Counter = Counter()


class BlockedCommand(Exception):
    """Raised before any non-allowlisted command reaches a transport."""


def _method_name(method) -> str:
    return getattr(method, "value", method)


def _check(method, where: str) -> str:
    name = _method_name(method)
    if not isinstance(name, str) or name not in READ_ALLOWLIST:
        BLOCKED[(str(name), where)] += 1
        raise BlockedCommand(f"blocked non-read command {name!r} at {where}")
    return name


def _payload_method(message: RoborockMessage) -> str:
    try:
        outer = json.loads(message.payload)
        inner = json.loads(outer["dps"]["101"])
        return inner["method"]
    except Exception as err:  # noqa: BLE001 - fail closed on anything odd
        raise BlockedCommand(f"unparseable RPC payload (protocol {message.protocol})") from err


def _guard_publish(cls, label: str, attr: str = "publish") -> None:
    if getattr(getattr(cls, attr), "_rr_guarded", False):
        return
    original = getattr(cls, attr)

    async def publish(self, message, *args, **kwargs):
        if message.protocol not in _HANDSHAKE:
            _check(_payload_method(message), f"{label}.publish")
        return await original(self, message, *args, **kwargs)

    publish._rr_guarded = True
    setattr(cls, attr, publish)


def install(extra_publish: tuple[tuple[type, str], ...] = ()) -> None:
    rpc_cls = v1_channel.RpcChannel
    if not getattr(rpc_cls._send_rpc, "_rr_guarded", False):
        original = rpc_cls._send_rpc  # staticmethod -> plain function on access

        async def _send_rpc(strategy, request, logger):
            name = _check(request.method, f"rpc[{strategy.name}]")
            SENT[(name, strategy.name)] += 1
            return await original(strategy, request, logger)

        _send_rpc._rr_guarded = True
        rpc_cls._send_rpc = staticmethod(_send_rpc)

    _guard_publish(LocalChannel, "local")
    _guard_publish(MqttChannel, "mqtt")
    for cls, attr in extra_publish:  # e.g. the test FakeChannel guards `_publish`
        _guard_publish(cls, cls.__name__, attr)

    # Cloud HTTP write used by the V1 traits (routines.execute_routine).
    from roborock.web_api import UserWebApiClient

    async def _no_execute(*_a, **_k):
        BLOCKED[("execute_routine", "web")] += 1
        raise BlockedCommand("blocked web write execute_routine")

    UserWebApiClient.execute_routine = _no_execute
