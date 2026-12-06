"""Phase 0 spike probe for one Roborock V1 robot (read-only, fail-closed).

Input:  stdin line 1 = UserData JSON (secret; never printed or written).
Env:    RR_EMAIL (account username), RR_MODEL (default roborock.vacuum.a144),
        OUT (output dir, default /w/out), HA_URL, HA_WATCH; stdin line 2 = HA token (soak mode only).

  python probe.py read                 # one session: features, status, consumables, dock,
                                       # clean summary, network, maps (active map only), rooms
  python probe.py soak MINUTES N       # N local sessions, poll status every 10 s, watch HA

Every RPC goes through guard.py's allowlist. home.discover_home(), status.resolve_error(),
maps.set_current_map() and any write raise before reaching a transport.
Output is redacted (IDs, keys, tokens, serials, network identifiers, email) before writing.
"""
from __future__ import annotations

import asyncio
import dataclasses
import enum
import json
import logging
import os
import re
import resource
import sys
import time
from datetime import datetime, timezone

import guard

guard.install()

from roborock.data import UserData  # noqa: E402
from roborock.data import RoborockStateCode  # noqa: E402
from roborock.devices.cache import InMemoryCache  # noqa: E402
from roborock.devices.device_manager import UserParams, create_device_manager, create_web_api_wrapper  # noqa: E402

# Upstream logs responses/keys at INFO/DEBUG; keep it quiet.
logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
for name in ("roborock", "aiomqtt", "paho"):
    logging.getLogger(name).setLevel(logging.ERROR)

OUT = os.environ.get("OUT", "/w/out")
MODEL = os.environ.get("RR_MODEL", "roborock.vacuum.a144")
IDLE_STATES = {
    RoborockStateCode.charging,
    RoborockStateCode.charging_complete,
    RoborockStateCode.idle,
}
_SENSITIVE_KEY = re.compile(
    r"(duid|local_?key|^sn$|serial|token|^uid$|rruid|mac|bssid|ssid|^ip$|password|secret|^h$|^s$|^k$|"
    r"^u$|^a$|^m$|^l$|deviceid|device_id|tuya|iot_?id|iot_name_id|^lat$|^lon$|latitude|longitude|timezone_id)",
    re.I,
)
_SECRETS: set[str] = set()


def log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} {msg}", file=sys.stderr, flush=True)


def maxrss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def redact(obj):
    if isinstance(obj, dict):
        return {
            k: ("<redacted>" if _SENSITIVE_KEY.search(str(k)) and not isinstance(v, (dict, list)) else redact(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    if isinstance(obj, str):
        for s in _SECRETS:
            if s and len(s) >= 4 and s in obj:
                obj = obj.replace(s, "<redacted>")
        return obj
    if isinstance(obj, bytes):
        return f"<{len(obj)} bytes>"
    return obj


def jsonable(obj):
    if isinstance(obj, enum.Enum):
        return obj.name
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: jsonable(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if hasattr(obj, "as_dict"):
        try:
            return jsonable(obj.as_dict())
        except Exception:  # noqa: BLE001
            pass
    if isinstance(obj, dict):
        return {str(k): jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [jsonable(v) for v in obj]
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    if isinstance(obj, bytes):
        return obj
    if hasattr(obj, "name") and hasattr(obj, "value"):
        return f"{obj.name}"
    return str(obj)


def write(name: str, data) -> None:
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, name), "w") as f:
        json.dump(redact(jsonable(data)), f, indent=1, default=str)


def collect_secrets(user_data: UserData, home) -> None:
    _SECRETS.add(os.environ["RR_EMAIL"])
    ud = user_data.as_dict()

    def walk(o):
        if isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
        elif isinstance(o, (str, int)) and len(str(o)) >= 6:
            _SECRETS.add(str(o))

    walk(ud)
    for d in list(home.devices) + list(home.received_devices):
        for v in (d.duid, d.local_key, d.sn):
            if v:
                _SECRETS.add(str(v))


async def connect(user_data: UserData, label: str):
    """Fetch home data, scope it to the target model, then start the manager.

    Scoping: create_device_manager() has no device filter, but with prefer_cache=True it
    discovers from Cache.home_data. We pre-load a cache whose home_data holds only the
    target robot, so no other device on the account is ever connected.
    """
    params = UserParams(username=os.environ["RR_EMAIL"], user_data=user_data)
    web = create_web_api_wrapper(params)
    home = await web.get_home_data()
    collect_secrets(user_data, home)
    products = {p.id: p for p in home.products}
    all_devs = [("own", d) for d in home.devices] + [("shared", d) for d in home.received_devices]
    keep = [d for _, d in all_devs if products.get(d.product_id) and products[d.product_id].model == MODEL]
    if len(keep) != 1:
        raise SystemExit(f"expected exactly one {MODEL}, found {len(keep)}")
    target = keep[0]
    scoped = dataclasses.replace(
        home,
        devices=[d for d in home.devices if d.duid == target.duid],
        received_devices=[d for d in home.received_devices if d.duid == target.duid],
    )
    cache = InMemoryCache()
    cd = await cache.get()
    cd.home_data = scoped
    await cache.set(cd)

    ready = asyncio.get_running_loop().create_future()

    def on_ready(dev):
        if not ready.done():
            ready.set_result(dev)

    t0 = time.monotonic()
    manager = await create_device_manager(params, cache=cache, ready_callback=on_ready, prefer_cache=True)
    devices = await manager.get_devices()
    log(f"[{label}] manager created; connected devices={len(devices)} (account devices={len(all_devs)})")
    try:
        dev = await asyncio.wait_for(ready, timeout=60)
    except TimeoutError:
        await manager.close()
        raise SystemExit(f"[{label}] device not ready in 60 s")
    log(f"[{label}] ready in {time.monotonic() - t0:.1f}s")
    return manager, dev, home, all_devs, products


def transport(dev) -> dict:
    ch = dev._channel  # V1Channel
    lc = getattr(ch, "_local_channel", None)
    return {
        "local_connected": ch.is_local_connected,
        "mqtt_connected": ch.is_mqtt_connected,
        "local_protocol_version": str(lc.protocol_version.value) if lc is not None else None,
    }


def state_of(props):
    return props.status.state


def check_idle(props, where: str) -> None:
    st = state_of(props)
    if st not in IDLE_STATES:
        raise SystemExit(f"ABORT at {where}: robot state {st} is not idle")


async def read_mode(user_data: UserData) -> None:
    rss0 = maxrss_mb()
    manager, dev, home, all_devs, products = await connect(user_data, "s1")
    out: dict = {"library": {}, "account": {}, "device": {}, "transport": {}, "errors": {}}
    try:
        import importlib.metadata as md

        out["library"] = {p: md.version(p) for p in ("python-roborock", "vacuum-map-parser-roborock")}
        out["account"] = {
            "devices": [
                {
                    "kind": kind,
                    "name": d.name,
                    "model": products[d.product_id].model if d.product_id in products else None,
                    "product_name": products[d.product_id].name if d.product_id in products else None,
                    "pv": d.pv,
                    "online": d.online,
                    "fv": d.fv,
                    "connected_by_spike": d.duid == dev.duid,
                }
                for kind, d in all_devs
            ],
            "home_rooms": [r.name for r in home.rooms],
        }
        props = dev.v1_properties
        out["transport"]["after_connect"] = transport(dev)
        check_idle(props, "connect")
        out["device"]["status"] = props.status
        out["device"]["status_extra"] = {
            "state_name": str(props.status.state),
            "dock_type": str(props.status.dock_type),
            "error_code": str(props.status.error_code),
        }
        out["device"]["device_features"] = props.device_features
        df = jsonable(props.device_features)
        out["device"]["features_supported"] = sorted(k for k, v in df.items() if k.startswith("is_") and v is True)
        out["device"]["features_unsupported"] = sorted(k for k, v in df.items() if k.startswith("is_") and v is False)
        out["device"]["dock_features"] = getattr(props.device_features, "dock_features", None)
        optional = [
            "camera", "child_lock", "collision_avoidance", "collision_avoidance_mode", "led_status",
            "flow_led_status", "valley_electricity_timer", "dust_collection_mode", "dust_collection",
            "wash_towel_mode", "smart_wash_params", "obstacle_photos", "mop_dryer", "customize_clean_mode",
        ]
        out["device"]["optional_traits"] = {n: getattr(props, n, None) is not None for n in optional}

        steps = [
            ("consumables", props.consumables),
            ("clean_summary", props.clean_summary),
            ("network_info", props.network_info),
            ("maps", props.maps),
            ("rooms", props.rooms),
        ]
        for n in ("dust_collection_mode", "dust_collection", "wash_towel_mode", "smart_wash_params",
                  "mop_dryer", "customize_clean_mode"):
            if getattr(props, n, None) is not None:
                steps.append((n, getattr(props, n)))
        for name, trait in steps:
            try:
                await trait.refresh()
                out["device"][name] = trait
            except guard.BlockedCommand as e:
                out["errors"][name] = f"blocked: {e}"
            except Exception as e:  # noqa: BLE001
                out["errors"][name] = f"{type(e).__name__}: {e}"
            await props.status.refresh()
            check_idle(props, name)

        # Cloud routines (HTTP GET). The last clean on this robot was start_type=routines.
        try:
            out["device"]["routines"] = await props.routines.get_routines()
        except Exception as e:  # noqa: BLE001
            out["errors"]["routines"] = f"{type(e).__name__}: {str(e)[:200]}"

        # Active map only (no LOAD_MULTI_MAP).
        rss_before_map = maxrss_mb()
        t0 = time.monotonic()
        try:
            await props.map_content.refresh()
            mc = props.map_content
            out["map"] = {
                "parse_seconds": round(time.monotonic() - t0, 2),
                "raw_bytes": len(mc.raw_api_response or b""),
                "png_bytes": len(mc.image_content or b""),
            }
            if mc.image_content:
                os.makedirs(OUT, exist_ok=True)
                with open(os.path.join(OUT, "map.png"), "wb") as f:
                    f.write(mc.image_content)
            md_ = mc.map_data
            if md_ is not None:
                out["map"]["rooms"] = {
                    str(k): {"name": getattr(r, "name", None)} for k, r in (getattr(md_, "rooms", None) or {}).items()
                }
                img = getattr(md_, "image", None)
                out["map"]["image_dims"] = getattr(getattr(img, "dimensions", None), "__dict__", None) and {
                    k: v for k, v in img.dimensions.__dict__.items() if isinstance(v, (int, float))
                }
                out["map"]["has"] = {
                    k: getattr(md_, k, None) is not None
                    for k in ("charger", "vacuum_position", "path", "no_go_areas", "walls", "obstacles", "carpet_map")
                }
        except Exception as e:  # noqa: BLE001
            out["map"] = {"error": f"{type(e).__name__}: {str(e)[:300]}"}
        out["memory_mb"] = {
            "maxrss_start": round(rss0, 1),
            "maxrss_before_map": round(rss_before_map, 1),
            "maxrss_after_map": round(maxrss_mb(), 1),
        }
        await props.status.refresh()
        check_idle(props, "map")
        out["device"]["status_final"] = props.status
        out["transport"]["final"] = transport(dev)
        out["transport"]["rpc_calls"] = {f"{m}@{t}": n for (m, t), n in sorted(guard.SENT.items())}
        out["transport"]["blocked"] = {f"{m}@{w}": n for (m, w), n in sorted(guard.BLOCKED.items())}
    finally:
        await manager.close()
        write("summary.json", out)
        log(f"wrote {OUT}/summary.json; rpc={dict(guard.SENT)} blocked={dict(guard.BLOCKED)}")


async def ha_states(session, url, token, ids):
    import aiohttp

    res = {}
    for eid in ids:
        try:
            async with session.get(f"{url}/api/states/{eid}", headers={"Authorization": f"Bearer {token}"},
                                   timeout=aiohttp.ClientTimeout(total=10)) as r:
                j = await r.json()
                res[eid] = (j.get("state"), j.get("last_updated"), j.get("last_reported"))
        except Exception as e:  # noqa: BLE001
            res[eid] = ("ERR", type(e).__name__, None)
    return res


async def soak_mode(user_data: UserData, minutes: float, nsess: int) -> None:
    import aiohttp

    ha_url, ha_token = os.environ["HA_URL"], HA_TOKEN
    # Comma-separated HA entity ids; the first must be the vacuum entity, the second its status sensor.
    watch = [e.strip() for e in os.environ["HA_WATCH"].split(",") if e.strip()]
    sessions = []
    samples = []
    verdict = "completed"
    async with aiohttp.ClientSession() as http:
        base = await ha_states(http, ha_url, ha_token, watch)
        samples.append({"t": time.time(), "phase": "baseline", "ha": base})
        try:
            for i in range(nsess):
                label = f"s{i + 1}"
                m, d, *_ = await connect(user_data, label)
                sessions.append((label, m, d))
                check_idle(d.v1_properties, f"{label} connect")
                log(f"[{label}] transport {transport(d)}")
            end = time.monotonic() + minutes * 60
            while time.monotonic() < end:
                row = {"t": time.time(), "sessions": {}}
                for label, _m, d in sessions:
                    before = dict(guard.SENT)
                    try:
                        await asyncio.wait_for(d.v1_properties.status.refresh(), 15)
                        after = guard.SENT
                        via = [t for (mm, t), n in after.items() if mm == "get_status" and n > before.get((mm, t), 0)]
                        st = d.v1_properties.status
                        row["sessions"][label] = {"ok": True, "via": via, "state": str(st.state), "battery": st.battery,
                                                  **transport(d)}
                        check_idle(d.v1_properties, f"{label} poll")
                    except SystemExit:
                        raise
                    except Exception as e:  # noqa: BLE001
                        row["sessions"][label] = {"ok": False, "err": f"{type(e).__name__}: {str(e)[:120]}",
                                                  **transport(d)}
                row["ha"] = await ha_states(http, ha_url, ha_token, watch)
                samples.append(row)
                write(f"soak_{nsess}.partial.json", {"sessions": nsess, "samples": samples})
                bad = [e for e, (s, *_r) in row["ha"].items() if s in ("unavailable", "ERR")]
                log(f"poll {json.dumps(redact(row['sessions']))} ha_bad={bad}")
                if bad and any(e in watch[:2] for e in bad):
                    verdict = f"ABORT: HA entities unavailable {bad}"
                    break
                await asyncio.sleep(10)
        except SystemExit as e:
            verdict = f"ABORT: {e}"
        finally:
            for label, m, _d in sessions:
                await m.close()
                log(f"[{label}] closed")
            # Recovery watch after closing.
            for _ in range(6):
                await asyncio.sleep(10)
                samples.append({"t": time.time(), "phase": "after_close",
                                "ha": await ha_states(http, ha_url, ha_token, watch)})
    write(f"soak_{nsess}.json", {"verdict": verdict, "sessions": nsess, "minutes": minutes,
                                 "rpc_calls": {f"{m}@{t}": n for (m, t), n in guard.SENT.items()},
                                 "blocked": {f"{m}@{w}": n for (m, w), n in guard.BLOCKED.items()},
                                 "maxrss_mb": round(maxrss_mb(), 1), "samples": samples})
    log(f"soak verdict: {verdict}")


def main() -> None:
    global HA_TOKEN
    user_data = UserData.from_dict(json.loads(sys.stdin.readline()))
    HA_TOKEN = sys.stdin.readline().strip()  # soak mode: stdin line 2
    mode = sys.argv[1]
    if mode == "read":
        asyncio.run(read_mode(user_data))
    elif mode == "soak":
        asyncio.run(soak_mode(user_data, float(sys.argv[2]), int(sys.argv[3])))
    else:
        raise SystemExit("usage: probe.py read | soak MINUTES N")


if __name__ == "__main__":
    main()
