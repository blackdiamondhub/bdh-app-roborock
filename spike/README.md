# Phase 0 spike scripts

Read-only probes used to learn what python-roborock 7.38.0 offers for the Saros 10R
(`roborock.vacuum.a144`). Not app code. Real-home output is never committed here.

- `guard.py` - fail-closed allowlist. Wraps the V1 RPC send path and the local/MQTT
  publish path; any method not in `READ_ALLOWLIST` raises before it is encoded or sent.
  Also blocks the cloud `execute_routine` write.
- `test_guard.py` - proves the guard against the library's fake cloud / V1 simulator
  (writes such as app_start, app_charge, resolve_error, load_multi_map, reset_consumable,
  execute_routine never reach a transport). Needs `aiohttp<3.14` with aioresponses 0.7.9.
- `login.py` - email-code login. `request_code_v4` and `code_login_v4` must use the same
  client id (`RR_DEVICE_ID`), or Roborock rejects the code (error 2018).
- `probe.py` - `read` (home data, features, status, consumables, dock, rooms, routines,
  active map render) and `soak MINUTES N` (N concurrent local sessions polling status while
  watching HA entities, aborting on non-idle state or HA unavailability).
  UserData on stdin line 1, HA token on stdin line 2; never printed.
- `ha_probe.py` - HA log-level toggle (runtime only) and safe log-pattern counts used to
  prove HA's own transport during the overlap test.
