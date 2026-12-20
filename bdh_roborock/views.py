import json
import logging
import time

from bdh_sdk import is_admin
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET, require_POST

from . import connection, signin, store, throttle, ui

_LOGGER = logging.getLogger(__name__)

ACTIONS = ("pause", "resume", "home", "whole", "rooms")


def _body(request):
    try:
        data = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _admin_or_404(request):
    if not is_admin(request):
        raise Http404


@require_GET
def index(request):
    admin = is_admin(request)
    show = request.GET.get("show") if request.GET.get("show") in ("last", "dock") else ""
    overlay = request.GET.get("view") == "overlay"
    conn = connection.manager()
    try:
        # Only asks for a Routine-list read later; nothing here may fail the page.
        conn.page_opened()
    except Exception as err:  # noqa: BLE001 - the page renders without a schedule refresh
        _LOGGER.warning("Roborock: schedule refresh on page open failed: %s", type(err).__name__)
    return render(request, "roborock/index.html",
                  {"admin": admin, "show": show, "overlay": overlay, "initial": ui.build(conn, admin)})


@require_GET
def state(request):
    return JsonResponse(ui.build(connection.manager(), is_admin(request)))


@require_GET
def map_data(request):
    if not connection.lan_granted() or not store.home_data():
        return JsonResponse({"off": "unavailable"})
    conn = connection.manager()
    conn.ensure_started()
    return JsonResponse(ui.map_json(conn))


@require_POST
def command(request):
    data = _body(request)
    if data is None or data.get("action") not in ACTIONS:
        return JsonResponse({"result": "not_sent", "reason": "bad_request"}, status=400)
    passes = data.get("passes", 1)
    if not isinstance(passes, int) or isinstance(passes, bool):
        return JsonResponse({"result": "not_sent", "reason": "passes"}, status=400)
    rev = data.get("rev")
    if rev is not None and not isinstance(rev, str):
        return JsonResponse({"result": "not_sent", "reason": "bad_request"}, status=400)
    gen = data.get("gen")
    if not isinstance(gen, str) or not gen:
        return JsonResponse({"result": "not_sent", "reason": "bad_request"}, status=400)
    if not connection.lan_granted():
        # Never start a connection without the LAN grant.
        return JsonResponse({"result": "not_sent", "reason": "notready"})
    conn = connection.manager()
    conn.ensure_started()
    # The page chose on one link (account + robot). After a sign-out or relink
    # the shared connection is a new one with another gen: refuse, even when
    # the new robot's room ids look the same.
    if gen != conn.gen:
        result = {"result": "not_sent", "reason": "relinked"}
    else:
        result = conn.command(data["action"], data.get("segments"), rev, passes, gen=gen)
    _LOGGER.info("Roborock %s by %s: %s (%s)", data["action"], "admin" if is_admin(request) else "guest",
                 result["result"], result["reason"])
    return JsonResponse(result)


@require_POST
def seen(request):
    """Mark the failed last clean as seen. Anyone at the screen may; only while it is back and healthy."""
    from . import history

    if not connection.lan_granted() or not store.home_data():
        return JsonResponse({"ok": False, "reason": "notready"}, status=400)
    conn = connection.manager()
    status = conn.status
    fresh = conn.status_at is not None and time.time() - conn.status_at < connection.STALE_AFTER
    if conn.watcher is None or status is None or not fresh or not history.is_healthy(status):
        return JsonResponse({"ok": False, "reason": "busy"}, status=409)
    done = conn.watcher.acknowledge()
    _LOGGER.info("Roborock last clean marked seen by %s", "admin" if is_admin(request) else "guest")
    return JsonResponse({"ok": done})


@require_POST
def save_rotation(request):
    """Save the map's turn on the hub (#27): ``{"map_id", "rot", "migrate"?}``.

    Anyone who may use the page may turn the map (as with the Rotate button
    before). Only the current map's id is taken; ``migrate`` (a browser's old
    saved turn) never replaces one the hub has. Reads and writes one local file:
    no robot or cloud traffic. Answers the turn now in force.
    """
    from . import rotation

    data = _body(request)
    migrate = data.get("migrate", False) if data else None
    if (not data or set(data) - {"map_id", "rot", "migrate"} or not isinstance(migrate, bool)
            or not rotation.valid_id(data.get("map_id")) or not rotation.valid_rot(data.get("rot"))):
        return JsonResponse({"error": "invalid"}, status=400)
    if not connection.lan_granted() or not store.home_data():
        return JsonResponse({"error": "notready"}, status=400)
    current = connection.manager().map_id
    if data["map_id"] != current:
        return JsonResponse({"error": "map_changed", "map_id": current}, status=409)
    try:
        rot = rotation.save(data["map_id"], data["rot"], only_if_unset=migrate)
    except (OSError, ValueError) as err:
        _LOGGER.warning("Roborock: couldn't save the map rotation: %s", type(err).__name__)
        return JsonResponse({"error": "save"}, status=500)
    _LOGGER.info("Roborock map rotation %s %d by %s", "moved from a browser:" if migrate else "set to", rot,
                 "admin" if is_admin(request) else "guest")
    return JsonResponse({"map_id": data["map_id"], "rot": rot})


# ---- the History tab (#15) -----------------------------------------------------
# data and map read the app's own store only; refresh starts at most one job
# (never within a minute of the last). Nothing here can 500 the tab.

def _history(conn, request):
    try:
        return ui.history_data(conn, is_admin(request))
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Roborock: history data failed: %s", type(err).__name__)
        return {"state": "ok", "admin": is_admin(request), "groups": [], "count": 0,
                "job": {"running": False, "result": "error", "updated": None}}


@require_GET
def history_data(request):
    return JsonResponse(_history(connection.manager(), request))


@require_POST
def history_refresh(request):
    conn = connection.manager()
    if connection.lan_granted() and store.home_data():
        try:
            if conn.ensure_started():
                conn.history_refresh()
        except Exception as err:  # noqa: BLE001 - the tab shows the error state instead
            _LOGGER.warning("Roborock: history refresh didn't start: %s", type(err).__name__)
    return JsonResponse(_history(conn, request))


@require_GET
def history_map(request):
    try:
        begin = int(request.GET.get("id", ""))
    except ValueError:
        return JsonResponse({"off": "bad_request"}, status=400)
    try:
        return JsonResponse(ui.history_map(connection.manager(), begin))
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Roborock: history map failed: %s", type(err).__name__)
        return JsonResponse({"off": "unavailable"})


# ---- settings (admin only) ------------------------------------------------------

def _settings_state(now=None):
    now = time.time() if now is None else now
    out = {"lan": connection.lan_granted(), "next_send": throttle.next_send_at(now)}
    account = store.account()
    robot = store.home_data()
    challenge = signin.pending()
    pending = store.pending_robots()
    if account and robot:
        conn = connection.manager()
        if out["lan"]:
            # Without the LAN grant the app never connects (and never falls back to the cloud).
            conn.ensure_started()
        link = "unknown"
        if conn.status_at is not None:
            age = now - conn.status_at
            link = ("local" if conn.status_via == "local" else "cloud") if age < connection.UNREACHABLE_AFTER \
                else "unreachable"
        snap = conn.map_snapshot()
        gone = ui.hidden(conn, snap, conn.map_view(snap), conn.binding)   # not counted (#29)
        out.update(step="reauth" if account.get("revoked") else "checking" if account.get("checking")
                   else "signedin",
                   email=account.get("email"), robot=robot["device"].get("name"),
                   model=robot["product"].get("name"), link=link,
                   rooms=sum(1 for seg, iot in conn.mapping.items()
                             if str(iot) != connection.PLACEHOLDER and seg not in gone) or None,
                   areas=ui.drawn_areas(conn, now),
                   map_at=ui.fmt_time(conn.map_at),
                   map_ok=conn.map_view() is not None, last_heard=ui.fmt_time(conn.status_at),
                   since_text=ui.fmt_day(account.get("since")))
    elif account and pending:
        out.update(step="choose", email=account.get("email"),
                   robots=[signin._public(r) for r in pending])
    elif challenge and not challenge["expired"]:
        out.update(step="code", email=challenge["email"], expires=challenge["expires"],
                   expires_text=ui.fmt_time(challenge["expires"]))
    elif challenge:
        out.update(step="expired", email=challenge["email"])
    else:
        out.update(step="signedout")
    if not out["lan"] and out["step"] == "signedout":
        out["step"] = "notready"
    if out["next_send"]:
        out["next_send_text"] = ui.fmt_time(out["next_send"])
    if out["step"] == "signedin":
        out["ready"] = _ready_state(conn, account, robot, now)
    return out


def _ready_state(conn, account, robot, now):
    """The "Scheduled cleans" card (#25): the setting, how many Routines it covers, the last check."""
    from . import history, ready

    setting = ready.load()
    starts = ui.cloud_schedule(conn)
    last = history.last_check(store.duid_hash(robot["device"]["duid"]), account.get("link"))
    return {"warn": setting["warn"], "mode": setting["mode"], "at": setting["at"],
            "at_value": f"{setting['at'] // 60:02d}:{setting['at'] % 60:02d}",
            "at_text": ui.fmt_minutes(setting["at"]), "routines": len(starts),
            "kept": ui.ready_kept(setting), "last_text": ui.last_check_text(last, now, bool(starts))}


@require_GET
def settings_page(request):
    _admin_or_404(request)
    return render(request, "roborock/settings.html", {"initial": _settings_state()})


@require_GET
def settings_state(request):
    _admin_or_404(request)
    return JsonResponse(_settings_state())


def _signin_error(err):
    body = {"error": err.code}
    if err.retry_at:
        body["retry_at"] = err.retry_at
        body["retry_text"] = ui.fmt_time(err.retry_at)
    return JsonResponse(body, status=400)


def _notready():
    return JsonResponse({"error": "notready"}, status=400)


@require_POST
def signin_send(request):
    _admin_or_404(request)
    if not connection.lan_granted():
        return _notready()
    data = _body(request) or {}
    try:
        signin.send_code(data.get("email"))
    except signin.SignInError as err:
        return _signin_error(err)
    return JsonResponse(_settings_state())


@require_POST
def signin_verify(request):
    _admin_or_404(request)
    if not connection.lan_granted():
        return _notready()
    data = _body(request) or {}
    try:
        # No command runs while the stored account changes; the next use
        # reconnects with the new tokens.
        with connection.account_change():
            signin.verify(data.get("code"))
    except signin.SignInError as err:
        return _signin_error(err)
    return JsonResponse(_settings_state())


@require_POST
def signin_choose(request):
    _admin_or_404(request)
    if not connection.lan_granted():
        return _notready()
    data = _body(request) or {}
    try:
        with connection.account_change():
            signin.choose(data.get("robot"))
    except signin.SignInError as err:
        return _signin_error(err)
    return JsonResponse(_settings_state())


@require_POST
def signin_cancel(request):
    _admin_or_404(request)
    with connection.account_change():
        signin.cancel()
        if not store.home_data():
            # Dropping the half-finished sign-in also drops the robot list.
            store.clear_pending_robots()
            if store.account() and not store.home_data():
                signin.sign_out()
    return JsonResponse(_settings_state())


@require_POST
def signout(request):
    _admin_or_404(request)
    with connection.account_change():
        signin.sign_out()
    return JsonResponse(_settings_state())


@require_POST
def ready_save(request):
    """Save the "Scheduled cleans" setting: ``{"warn": bool, "mode": "auto"|"fixed", "at": minutes}``.

    Strict: anything else is refused, and the answer says what is still in force.
    """
    from . import ready

    _admin_or_404(request)
    data = _body(request)
    if not data or set(data) != {"warn", "mode", "at"} or not ready.valid(data["warn"], data["mode"], data["at"]):
        return JsonResponse({"error": "invalid", "kept": ui.ready_kept(ready.load())}, status=400)
    try:
        ready.save(data["warn"], data["mode"], data["at"])
    except (OSError, ValueError) as err:
        _LOGGER.warning("Roborock: couldn't save the scheduled-cleans setting: %s", type(err).__name__)
        return JsonResponse({"error": "save", "kept": ui.ready_kept(ready.load())}, status=500)
    _LOGGER.info("Roborock scheduled-clean warning set: %s, %s", "on" if data["warn"] else "off",
                 "automatic" if data["mode"] == "auto" else f"at {ui.fmt_minutes(data['at'])}")
    return JsonResponse(_settings_state())
