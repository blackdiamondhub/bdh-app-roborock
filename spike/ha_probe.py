"""HA helper for the concurrency test: read-only checks plus a runtime-only
(non-persisted) debug level for the roborock loggers, always reverted.

Token on stdin line 1. Never prints raw log lines (they can contain IPs/keys);
only counts of known-safe patterns.

  python ha_probe.py info
  python ha_probe.py debug_on | debug_off
  python ha_probe.py count [since_iso]
"""
import asyncio, json, os, re, sys
import aiohttp

HA = os.environ["HA_URL"]
TOK = sys.stdin.readline().strip()
H = {"Authorization": f"Bearer {TOK}"}
LOGGERS = ["roborock", "homeassistant.components.roborock"]
PATS = {
    "rx_local": re.compile(r"received local message"),
    "rx_mqtt": re.compile(r"received MQTT message"),
    "local_connected": re.compile(r"Connected to local channel successfully"),
    "local_lost": re.compile(r"Connection lost to"),
    "cmd_failed": re.compile(r"Command \S+ failed on (\w+) channel"),
    "local_attempt_fail": re.compile(r"local connection attempt failed|Background reconnect failed"),
}


async def ws_call(session, msg):
    async with session.ws_connect(f"{HA}/api/websocket") as ws:
        await ws.receive_json()
        await ws.send_json({"type": "auth", "access_token": TOK})
        r = await ws.receive_json()
        assert r["type"] == "auth_ok", r["type"]
        await ws.send_json({"id": 1, **msg})
        while True:
            r = await ws.receive_json()
            if r.get("id") == 1:
                return r


ANSI = re.compile(r"\x1b\[[0-9;]*m")


async def logs(session):
    for path in ("/api/hassio/core/logs", "/api/error_log"):
        hdr = {**H, "Accept": "text/plain", "Range": "entries=:-20000:"}
        async with session.get(HA + path, headers=hdr) as r:
            if r.status == 200:
                return path, ANSI.sub("", await r.text())
    return None, ""


async def main():
    mode = sys.argv[1]
    async with aiohttp.ClientSession() as s:
        if mode == "info":
            r = await ws_call(s, {"type": "logger/log_info"})
            print("log_info:", json.dumps([x for x in r.get("result", []) if "roborock" in x.get("domain", "")]))
            for path in ("/api/hassio/core/logs", "/api/error_log"):
                async with s.get(HA + path, headers={**H, "Accept": "text/plain"}) as resp:
                    body = await resp.read()
                    print(path, resp.status, len(body))
        elif mode in ("debug_on", "debug_off"):
            level = "DEBUG" if mode == "debug_on" else "WARNING"  # WARNING = level 30 seen in log_info
            r = await ws_call(s, {"type": "logger/integration_log_level", "integration": "roborock",
                                  "level": level, "persistence": "none"})
            print("integration_log_level", level, r.get("success"))
            r = await ws_call(s, {"type": "logger/log_info"})
            print("log_info:", json.dumps([x for x in r.get("result", []) if "roborock" in x.get("domain", "")]))
        elif mode == "count":
            path, text = await logs(s)
            since = sys.argv[2] if len(sys.argv) > 2 else ""
            lines = [l for l in text.splitlines() if "roborock" in l.lower()]
            if since:
                lines = [l for l in lines if l[:19].replace("T", " ") >= since.replace("T", " ")[:19]]
            c = {k: 0 for k in PATS}
            chans = {}
            per_min = {}
            for l in lines:
                if PATS["rx_local"].search(l):
                    per_min[l[11:16]] = per_min.get(l[11:16], 0) + 1
            for l in lines:
                for k, p in PATS.items():
                    m = p.search(l)
                    if m:
                        c[k] += 1
                        if k == "cmd_failed":
                            chans[m.group(1)] = chans.get(m.group(1), 0) + 1
            first = lines[0][:19] if lines else None
            last = lines[-1][:19] if lines else None
            print(json.dumps({"source": path, "roborock_lines": len(lines), "first": first, "last": last,
                              "counts": c, "failed_by_channel": chans, "rx_local_per_min": per_min}))


asyncio.run(main())
