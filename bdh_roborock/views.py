import json
import logging
import re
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
    return render(request, "roborock/index.html",
                  {"admin": admin, "initial": ui.build(connection.manager(), admin)})


def _job_id(value):
    """A job id from a URL or body: short and URL-safe, else ``None``."""
    if isinstance(value, str) and _JOB_ID.fullmatch(value):
        return value
    return None


_JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")


@require_GET
def voice(request, job):
    """The page a voice start shows on the screen that heard it (rule 49).

    The same page as the app, opened on the job: its banner follows that one
    job, and its controls act on it only while it is still the current job.
    """
    job = _job_id(job)
    if job is None:
        raise Http404
    admin = is_admin(request)
    return render(request, "roborock/index.html",
                  {"admin": admin, "voice_job": job, "initial": ui.build(connection.manager(), admin, voice=job)})


@require_GET
def state(request):
    job = request.GET.get("job")
    if job is not None and _job_id(job) is None:
        return JsonResponse({"error": "bad_request"}, status=400)
    return JsonResponse(ui.build(connection.manager(), is_admin(request), voice=job))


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
    job = data.get("job")
    if job is not None and (_job_id(job) is None or data["action"] not in ("pause", "resume", "home")):
        # A voice popup only pauses, resumes or sends home its own job.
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
        result = conn.command(data["action"], data.get("segments"), rev, passes, gen=gen, job=job)
    _LOGGER.info("Roborock %s by %s: %s (%s)", data["action"], "admin" if is_admin(request) else "guest",
                 result["result"], result["reason"])
    return JsonResponse(result)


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
        out.update(step="reauth" if account.get("revoked") else "checking" if account.get("checking")
                   else "signedin",
                   email=account.get("email"), robot=robot["device"].get("name"),
                   model=robot["product"].get("name"), link=link,
                   rooms=sum(1 for iot in conn.mapping.values() if str(iot) != connection.PLACEHOLDER) or None,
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
    return out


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
