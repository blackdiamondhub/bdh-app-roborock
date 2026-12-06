"""Fake-transport proof for the spike's fail-closed read guard.

Runs the real python-roborock client (DeviceManager, V1Channel, RpcChannel, traits)
against the library's own V1VacuumSimulator. Proves, before touching the real robot:
  * the probe's exact startup + read sequence only sends allowlisted methods;
  * writes (incl. resolve_error, discover_home's LOAD_MULTI_MAP, segment clean, resets,
    timers) raise and never reach a transport;
  * the transport publish layer blocks on its own, independent of the RPC layer.
Run: OUT=/tmp/out RR_EMAIL=test@example.invalid python -m pytest -q spike/test_guard.py
"""
import asyncio
import os

import pytest

os.environ.setdefault("RR_EMAIL", "test_user@example.invalid")
os.environ.setdefault("OUT", "/tmp/rr_guard_test_out")

import guard  # noqa: E402
from roborock.testing import FakeChannel, FakeRoborockCloud, V1VacuumSimulator  # noqa: E402

guard.install(extra_publish=((FakeChannel, "_publish"),))

import probe  # noqa: E402
from roborock.data import HomeDataProduct, RoborockCategory  # noqa: E402
from roborock.devices.traits.v1.consumeable import ConsumableAttribute  # noqa: E402
from roborock.devices.transport.mqtt_channel import MqttChannel  # noqa: E402
from roborock.protocols.v1_protocol import RequestMessage  # noqa: E402
from roborock.roborock_message import RoborockMessage, RoborockMessageProtocol  # noqa: E402
from roborock.testing.cloud import DEFAULT_USER_DATA  # noqa: E402

pytestmark = pytest.mark.asyncio


def _two_maps(_params):
    info = [{"mapFlag": f, "add_time": 1700000000 + f, "length": 1, "name": n, "bak_maps": []}
            for f, n in ((0, "Floor A"), (1, "Floor B"))]
    return [{"max_multi_map": 4, "max_bak_map": 1, "multi_map_count": 2, "map_info": info}]


def _sim() -> V1VacuumSimulator:
    product = HomeDataProduct(id="p-a144", name="Saros 10R", model="roborock.vacuum.a144",
                              category=RoborockCategory.VACUUM)
    sim = V1VacuumSimulator(duid="fake_a144", product=product)
    # Two maps, so home.discover_home() has a non-active map to LOAD_MULTI_MAP.
    sim.custom_handlers["get_multi_maps_list"] = _two_maps
    return sim


def _published_methods(sim) -> list[str]:
    msgs = list(sim.mqtt_channel.published_messages) + list(sim.local_channel.published_messages)
    return [guard._payload_method(m) for m in msgs if m.protocol not in guard._HANDSHAKE]


async def test_probe_read_sequence_sends_only_allowlisted_reads():
    guard.SENT.clear(), guard.BLOCKED.clear()
    cloud = FakeRoborockCloud()
    sim = _sim()
    cloud.add_device(sim)
    with cloud.patch_device_manager():
        await probe.read_mode(DEFAULT_USER_DATA)
    sent = _published_methods(sim)
    assert sent, "probe sent nothing"
    assert set(sent) <= guard.READ_ALLOWLIST, set(sent) - guard.READ_ALLOWLIST
    assert not guard.BLOCKED, guard.BLOCKED
    print("startup+read methods:", sorted(set(sent)))


@pytest.mark.parametrize(
    "action, method",
    [
        (lambda p: p.command.send("app_start"), "app_start"),
        (lambda p: p.command.send("app_charge"), "app_charge"),
        (lambda p: p.command.send("set_timer", params=[["1", ["0 9 * * *", ["start_clean", 0]]]]), "set_timer"),
        (lambda p: p.status.resolve_error(error_code=1), "resolve_error"),
        (lambda p: p.maps.set_current_map(0), "load_multi_map"),
        (lambda p: p.home.discover_home(), "load_multi_map"),
        (lambda p: p.rooms.clean_segments([16]), "app_segment_clean"),
        (lambda p: p.consumables.reset_consumable(next(iter(ConsumableAttribute))), "reset_consumable"),
        (lambda p: p.routines.execute_routine(1), "execute_routine"),
    ],
)
async def test_writes_raise_and_never_reach_a_transport(action, method):
    guard.BLOCKED.clear()
    cloud = FakeRoborockCloud()
    sim = _sim()
    cloud.add_device(sim)
    with cloud.patch_device_manager():
        manager, dev, *_ = await probe.connect(DEFAULT_USER_DATA, "t")
        try:
            before = len(_published_methods(sim))
            with pytest.raises(Exception) as ei:
                await asyncio.wait_for(action(dev.v1_properties), 30)
            print(method, "->", type(ei.value).__name__, str(ei.value)[:160])
            new = _published_methods(sim)[before:]
            assert method not in new, new
            assert set(new) <= guard.READ_ALLOWLIST, new
            assert any(m == method for (m, _w) in guard.BLOCKED), guard.BLOCKED
        finally:
            await manager.close()


async def test_publish_layer_blocks_independently():
    msg = RequestMessage("app_start", params=None).encode_message(RoborockMessageProtocol.RPC_REQUEST)
    with pytest.raises(guard.BlockedCommand):
        await FakeChannel(is_local=False).publish(msg)
    with pytest.raises(guard.BlockedCommand):
        await MqttChannel.publish(object(), msg)  # raises before touching self
    junk = RoborockMessage(protocol=RoborockMessageProtocol.RPC_REQUEST, payload=b"not json")
    with pytest.raises(guard.BlockedCommand):
        await MqttChannel.publish(object(), junk)
    ok = RequestMessage("get_status", params=None).encode_message(RoborockMessageProtocol.RPC_REQUEST)
    ch = FakeChannel(is_local=False)
    await ch.publish(ok)  # allowed read goes through
    assert len(ch.published_messages) == 1
