# Roborock

A BlackDiamondHub app generated from the SDK's tested starter. The switch
is deliberately an **example**, not a connection to real equipment.

## Develop and test

Use the shared Linux builder (or your project's CI), not a production hub.
Install a released SDK wheel from GitHub first; it is not on PyPI:

```sh
python -m pip install "bdh-sdk[runtime] @ https://github.com/blackdiamondhub/bdh-sdk/releases/download/v0.60.0/bdh_sdk-0.60.0-py3-none-any.whl"
python -m pip install -e .
python -m django test roborock --settings=tests_settings -v 2
python -m bdh_sdk.lint .
python -m build --wheel
```

In an SDK checkout, install `-e /path/to/bdh-sdk[runtime]` instead. `build`
is a development tool; install it if it is not already available.
`tests_settings.py` is only a self-contained test harness, never production
settings. Installed app CI also runs these tests inside the real hub.

## What is wired up

- Hub `base.html`, namespaced assets, a homepage tile and live status.
  The hub already draws branding and the page title; do not duplicate them.
- Responsive touch controls, light/dark theme tokens, loading, read-only,
  unavailable and uncertain-action states; no native JavaScript dialogs.
- Server-side admin checks, CSRF, POST-only mutations and strict input types.
  HTTP and voice use the same service and guest permission, off by default.
- Read-only voice queries and a confirmed action through the standard SDK
  tools hook. Respect the hub's assistant allowlist; offering tools needs no
  `tools` permission (running an assistant session does).
- Declarative admin settings and a `SECRET` field. Read secrets only through
  `bdh_sdk.secrets.get("api_token", app="roborock")`; never return them in
  page state, logs, status, voice answers or exceptions.
- Durable per-app state, reusable hub/image CI, and beta-first releases.
- Home/away/preparing: Intentionally not registered. Home/away must be a deliberate product decision, not a default side effect. Do not stop a pet's feeding schedule when people leave.

## Before connecting real devices

Replace the example operation in `service.py`; do not add a separate voice
implementation. Status callbacks must return quickly from cached data, with
freshness timestamps and explicit errors. Unknown state is not "off" or "OK".
Keep account, region, device discovery/selection and permissions in the hub's
admin settings, not a guest-accessible app tab. Add `Setting` declarations or
an admin-checked `SettingsPage` for richer configuration.

For irreversible/physical actions, add durable idempotency, limits and a
single-attempt transport (including retries inside third-party clients).
An HTTP success may mean **accepted**, not physically completed. On a
timeout report uncertainty and reconcile; never silently retry feeding,
unlocking, purchases or other non-idempotent actions.

`confirm=True` asks the assistant for verbal confirmation; it is **not**
proof of a screen tap. If an action needs a tap, offer a prepare tool that
returns `ToolResult(show="/confirm/<draft>/")` and an admin/guest-checked
POST confirmation page with a short-lived, single-use server-side draft.
Use `touch=True` on a direct execution tool as well if one is exposed.

## Home / away / preparing (opt-in)

The `--occupancy` generator option registers both `occupancy` and
`occupancy_status`, sets `occupancy_label` and uses `lifecycle="always"`.
The example updates only its local switch. Real device integrations must
durably accept requests, return promptly, do slow work in a background
worker, and report `working`, `done`, `partial` or `failed` from stored
results. Never report done merely because a cloud request was accepted.
Handle replayed request ids without repeating effects, ensure a newer
request supersedes older work, preserve timezone-aware arrival deadlines,
and resume pending work after restart. The example's bounded replay history
is not an exactly-once protocol for irreversible actions.

Choose the policy explicitly: e.g. a fireplace may turn off while away.
A pet feeder should generally **not participate**: pets still need meals.
Do not confuse occupancy participation with reporting a `Stay`, a user's
admin/guest role, or opting into the vacation app as an orchestrator.

## Feature decisions / acceptance checklist

- [ ] Replace the example UI and service with real behavior and regression tests.
- [ ] Decide who may view/control; enforce the same policy for HTTP and voice.
- [ ] Keep setup in admin settings and credentials in the hub secret store.
- [ ] Verify device capabilities, units, command limits and discovery.
- [ ] Test stale/offline/auth failures and uncertain action outcomes.
- [ ] Test mobile/kiosk layout, keyboard access and actual iframe controls.
- [ ] Decide whether actions need verbal confirmation or a physical screen tap.
- [ ] Decide home/away/preparing policy, or document why it is omitted.
- [ ] Review optional alerts, speakers, push, screensaver data and appliances
      integration; declare only capabilities and grants actually needed.
- [ ] Choose `network` (`none`, `outbound`, `lan`), lifecycle and measured memory
      budget. No unnecessary permissions or background workers.
- [ ] Keep the repo public under `blackdiamondhub/bdh-app-roborock` and use CI.
- [ ] Publish a beta; verify release assets, central image build and catalog
      beta entry, then install through hub Settings and validate on MI.
- [ ] Promote the **same** catalog entry to stable only after beta validation.

## Release path

CI checks the wheel against the hub and builds/smoke-tests the container.
The release workflow publishes wheel, dependency lock and build manifest;
the **central catalog builder**, not this repo, publishes the GHCR image.
Version `0.1.0b1` starts in beta. After the release succeeds:

```sh
gh workflow run build.yml -R blackdiamondhub/bdh-app-catalog -f apps=roborock
```

Watch the image build **and its catalog PR**, not just the app's merge.
New installs and permission grants require admin review in hub Settings.
Once tested, promote the existing entry using the catalog's `promote.yml`.
