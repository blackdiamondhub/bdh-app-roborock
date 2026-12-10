# Roborock

A BlackDiamondHub app for a Roborock robot vacuum (built for a Saros 10R). It
shows what the robot is doing, draws the map, and lets anyone at the lodge
pause it, resume it, send it home or clean chosen rooms. An admin signs in to
the Roborock account once in hub Settings. Design: issue #1.

## How it works

- **One robot, one connection.** The container keeps one lazy, shared
  connection to the robot picked at sign-in (`connection.py`). It builds that
  robot's channel directly instead of the library's device manager, which
  would connect every device on the account.
- **Commands go over the home network only.** Pause, resume, home and room
  cleaning are sent over the local TCP session, after a liveness check, and
  never through the cloud. They are sent once, never replayed. If the robot
  doesn't answer, the page says "Not confirmed - check the robot".
- **A fail-closed allowlist** (`guard.py`) sits under the library: every
  frame it would publish is checked, and only known reads (status, room
  mapping, map) and the five slice-1 writes pass, and the writes only on
  the local channel. Cloud write APIs (scenes, routines, firmware) are blocked.
- **Rooms come from the robot's map.** Segment ids are checked against the
  active map just before sending. If the map can't be verified (old, a
  different floor, or its rooms changed), choosing rooms is disabled and
  Whole home still works. Saved per-room settings (suction, mop, passes) are
  never written.
- **The map is only an aid.** The upstream parser handles framing and
  decompression; `masks.py` adds room outlines. Maps in an untested format
  fall back to the room list.
- **Map taps select the same chip as the list, nothing more.** A tap counts
  only while the drawing was fetched between two local reads of the same room
  binding and every drawn segment agrees with the robot's own room list
  (`ui.map_json`). Otherwise the map is a picture and the list works as
  always; the send-time check is the same either way. Areas the robot lists
  as not-a-room are drawn hatched as "Unnamed area" and can't be chosen.
  Known limit: if a room's outline changes without its id changing, taps use
  the older drawing until the next map fetch (at most 5 minutes idle).
- **Rotate** turns the map a quarter turn. The turn is saved on the hub per
  robot map (key from the robot and the map's creation time, so it survives
  restarts and idle-stops), so every screen shows it and a kiosk that loses
  its browser storage keeps it. Other open screens follow on their next poll;
  the last turn wins. `?rot=` previews a turn without saving it.
- **Passes 1/2/3** apply to this clean only; saved per-room settings are
  never written.

## Data and secrets

- The tokens, the chosen robot and the sign-in challenge live in the hub
  secret store (`bdh_sdk.secrets`), never in files.
- `/data/roborock-cache.json` is a small, versioned, schema-checked JSON
  cache (no pickle) with no tokens, keys or ids. It is written atomically and
  discarded if corrupt.
- `/data/roborock-map.bin` keeps the last map drawing (gzip, with only ids
  beside it) so the page shows it at once after an idle stop. It is used only
  for the same account, robot and map, written atomically, ignored if
  unreadable, and deleted on sign-out, unlink or a robot change.
- A log filter is installed before the library is first used. It redacts
  tokens, keys, device ids, emails and codes, including in tracebacks.
- Sign-in codes are throttled across processes: 3 an hour, 8 a day, 5 tries
  per code. Signing out wipes everything. A revoked sign-in keeps working
  locally and asks the admin to sign in again.
- `/data/roborock-ready.json` holds the Scheduled cleans setting (warning
  on or off, Automatic or a fixed time). It survives sign-out.
  `/data/roborock-checks.json` records each readiness check per scheduled
  run (when it ran, the outcome, the push claim), so a restart never sends a
  second push for the same run. Both are versioned and ignored if unreadable.
- `/data/roborock-rotation.json` holds the map's turn for at most 8 robot
  maps (the oldest change is dropped). It survives sign-out. A screen that
  kept a turn in browser storage under an older version sends it once, and
  only if the hub has none. The browser copy is still written, so rolling
  back to 0.5.0b1 (which ignores the file) keeps the last turn each screen saw.

### Readiness checks and rollback

One check runs before each enabled cloud Routine run: Automatic is 3 hours
before, or 8 PM the evening before when that lands between 9 PM and 8 AM;
a fixed time is the last such time strictly before the run. Each check
reads only fresh status (no new polling, no robot writes), logs one line
and pushes at most once per run, and only when the warning is on.

Rolling back to 0.4.2b1 is safe: it ignores `roborock-ready.json` and
`roborock-checks.json`, cancels the `ready` wake and re-arms its 8 PM `eve`
wake; 0.5.0b1 does the reverse on the way forward. `roborock-dock.json` is
still written best-effort in the 0.4.2b1 format. Across a version change
one duplicate or one missed push for that night is accepted.

## Not in this version

Voice tools and shortcuts (slice 2), the maintenance and routines tabs
(slice 3), the cleaning path overlay and night theme.

## Develop and test

Use builder.mi, not a production hub. CI (`app-ci@v0.66.0b2`) runs the tests inside
the real hub, plus a Selenium job.

TODO: `ci.yml` and `release.yml` call the SDK workflows at `@v0.66.0b2` with
`sdk_ref: v0.66.0b2`, because hub main pins SDK 0.66.0b2. Go back to `@v0` (and
drop `sdk_ref`) once 0.66.0 is final.

To run the tests by hand in a hub checkout:

```sh
pip install -r requirements.txt bdh-sdk-wheel -e /path/to/bdh-app-roborock
python manage.py test bdh_roborock --settings=BlackDiamondHub.settings_test --exclude-tag=selenium
python manage.py test bdh_roborock --tag=selenium      # needs Chrome; RR_SHOTS=<dir> keeps screenshots
python -m bdh_sdk.lint /path/to/bdh-app-roborock
```

Tests use synthetic robots and maps (`tests/fakes.py`) and the public
fixtures in `tests/fixtures`. Never commit real room names, maps, ids or
network data.

## Plugin

`network=lan`, `lifecycle=on_demand`, `memory_mb=192`. Pins
`python-roborock==7.38.0` and `vacuum-map-parser-roborock==0.1.5`. Version
`0.1.1b1` ships to the beta catalog: after a release, run the catalog
`build.yml` for `roborock` and install through hub Settings on Mercer Island.
Promotion to stable is a separate decision, not part of this release.
