"""Admin sign-in to the Roborock account: email -> code -> verify.

Roborock ties a one-time code to the client id that asked for it (an MD5 of
the email and a random per-client identifier). The hub may handle "send code"
and "verify" in different requests, workers or even after a restart, so the
identifier and the regional server picked for the email are kept server-side
in the ``signin_challenge`` secret and restored before verifying.

Throttling (:mod:`throttle`) is consumed before each request goes out.
Nothing here ever returns or logs a token, key or code; errors are mapped to
fixed messages the page can show.
"""

import asyncio
import logging
import secrets as pysecrets
import time

from . import redact, store, throttle

_LOGGER = logging.getLogger(__name__)

PV_V1 = "1.0"
_TIMEOUT = 30


class SignInError(Exception):
    """A sign-in step failed. ``code`` is one of the fixed reasons the page knows."""

    def __init__(self, code, retry_at=None):
        super().__init__(code)
        self.code = code
        self.retry_at = retry_at


def _run(coro):
    async def bounded():
        return await asyncio.wait_for(coro, _TIMEOUT)

    return asyncio.run(bounded())


def _normalise_email(email):
    email = (email or "").strip()
    if len(email) > 254 or "@" not in email or email.startswith("@") or " " in email:
        raise SignInError("bad_email")
    return email


def _client(email, challenge=None):
    from roborock.web_api import IotLoginInfo, RoborockApiClient

    client = RoborockApiClient(username=email)
    if challenge:
        client._device_identifier = challenge["device_identifier"]
        client._iot_login_info = IotLoginInfo(
            base_url=challenge["base_url"], country=challenge["country"],
            country_code=challenge["country_code"])
        client._base_urls = [challenge["base_url"]]
    # The library also keeps an in-memory limiter (10/hour, 20/day); ours is
    # stricter and persists, so the library's never decides on its own.
    return client


# ---- step 1: send a code ----------------------------------------------------

def send_code(email, now=None):
    """Email a code. Returns ``{"email", "expires", "resend_at"}``."""
    from roborock.exceptions import (RoborockAccountDoesNotExist, RoborockException,
                                     RoborockInvalidEmail, RoborockNoResponseFromBaseURL,
                                     RoborockTooFrequentCodeRequests)

    email = _normalise_email(email)
    redact.remember(email)
    now = time.time() if now is None else now
    try:
        throttle.reserve_send(now)
    except throttle.Throttled as err:
        raise SignInError("wait", err.retry_at) from None
    client = _client(email)

    async def go():
        await client.request_code_v4()
        info = await client._get_iot_login_info()
        return info

    try:
        info = _run(go())
    except RoborockTooFrequentCodeRequests:
        until = now + 3600
        throttle.block_sends_until(until)
        raise SignInError("wait", until) from None
    except (RoborockAccountDoesNotExist, RoborockInvalidEmail, RoborockNoResponseFromBaseURL):
        raise SignInError("no_account") from None
    except (RoborockException, OSError, TimeoutError, asyncio.TimeoutError):
        raise SignInError("unreachable") from None
    except Exception:  # noqa: BLE001 - e.g. a non-JSON reply; never leak details
        _LOGGER.warning("Roborock code request failed unexpectedly")
        raise SignInError("unreachable") from None
    code_id = pysecrets.token_hex(8)
    expires = throttle.start_code(code_id, now)
    store.save_challenge({
        "email": email,
        "device_identifier": client._device_identifier,
        "base_url": info.base_url,
        "country": info.country,
        "country_code": info.country_code,
        "code_id": code_id,
        "sent": now,
        "expires": expires,
    })
    return {"email": email, "expires": expires, "resend_at": throttle.next_send_at()}


def pending():
    """The open challenge (without secrets) or ``None``."""
    challenge = store.challenge()
    if not challenge:
        return None
    return {"email": challenge.get("email"), "sent": challenge.get("sent"),
            "expires": challenge.get("expires"), "expired": challenge.get("expires", 0) <= time.time()}


def cancel():
    store.clear_challenge()


# ---- step 2: verify ---------------------------------------------------------

def verify(code, now=None):
    """Check the code; on success store the account and pick the robot.

    Returns ``{"robots": [...]}`` when the account has more than one supported
    robot (the admin picks one with :func:`choose`), else ``{"robot": {...}}``.
    """
    from roborock.exceptions import RoborockException, RoborockInvalidCode

    code = (code or "").strip()
    if not code.isdigit() or not 4 <= len(code) <= 8:
        raise SignInError("bad_code")
    challenge = store.challenge()
    if not challenge:
        raise SignInError("expired")
    now = time.time() if now is None else now
    try:
        throttle.reserve_verify(challenge["code_id"], now)
    except throttle.Throttled as err:
        if err.reason == "attempts":
            store.clear_challenge()
            throttle.finish_code(challenge["code_id"])
        raise SignInError("expired" if err.reason == "expired" else "attempts") from None
    redact.remember(code)
    client = _client(challenge["email"], challenge)

    async def go():
        user_data = await client.code_login_v4(code, challenge["country"], challenge["country_code"])
        store.remember_user_data(user_data.as_dict())
        home = await client.get_home_data_v3(user_data)
        return user_data, home

    try:
        user_data, home = _run(go())
    except RoborockInvalidCode:
        raise SignInError("wrong") from None
    except RoborockException:
        raise SignInError("unreachable") from None
    except Exception:  # noqa: BLE001
        _LOGGER.warning("Roborock sign-in failed unexpectedly")
        raise SignInError("unreachable") from None
    finally:
        redact.remember(code)

    throttle.finish_code(challenge["code_id"])
    store.clear_challenge()
    old = store.account() or {}
    previous = old.get("duid")
    robots, unsupported = candidates(home)
    if previous:
        # Signing in again (after Roborock signed the hub out) keeps the same robot.
        robots = [r for r in robots if r["device"]["duid"] == previous] or robots
    if len(robots) != 1:
        # No robot chosen yet: the old robot and its key go before the new
        # account's tokens are stored, so the two never mix.
        store.clear_home_data()
        store.clear_pending_robots()
    if store.account_id(store.user_data()) != store.account_id(user_data.as_dict()):
        # Another Roborock account, even one that shares this robot: no drawing carries over (#19).
        store.clear_map()
    store.save_user_data(user_data.as_dict())
    account = {"email": challenge["email"], "base_url": challenge["base_url"],
               "since": int(now), "revoked": None, "checking": None, "duid": None}
    if not robots:
        store.save_account(account)
        raise SignInError("unsupported" if unsupported else "no_robot")
    if len(robots) > 1:
        store.save_account(account)
        store.save_pending_robots(robots)
        return {"robots": [_public(r) for r in robots]}
    if previous and robots[0]["device"]["duid"] == previous and old.get("link"):
        # Signing in again to the same robot keeps its History (#15).
        account["link"] = old["link"]
    _select(account, robots[0])
    return {"robot": _public(robots[0])}


def candidates(home):
    """Supported robots in ``home`` (compact dicts) and whether others exist."""
    from roborock.data import RoborockCategory

    products = {str(p.id): p for p in home.products}
    rooms = {str(r.id): r.name for r in (home.rooms or []) if r.name}
    robots, unsupported = [], False
    for device in list(home.devices or []) + list(home.received_devices or []):
        product = products.get(str(device.product_id))
        if product is None:
            continue
        if device.pv == PV_V1 and product.category == RoborockCategory.VACUUM:
            robots.append({
                "home_id": home.id,
                "device": {"duid": device.duid, "name": device.name, "local_key": device.local_key,
                           "product_id": str(device.product_id), "pv": device.pv, "fv": device.fv},
                "product": {"id": str(product.id), "name": product.name, "model": product.model,
                            "category": product.category.value},
                "rooms": rooms,
            })
        elif product.category == RoborockCategory.VACUUM or device.pv != PV_V1:
            unsupported = True
    return robots, unsupported


def _public(robot):
    return {"id": store.duid_hash(robot["device"]["duid"]), "name": robot["device"]["name"],
            "model": robot["product"]["name"]}


def _select(account, robot):
    from . import runs

    link = account.get("link")
    if not link:
        # A new link (another robot, or a fresh sign-in): no earlier run may show under it.
        runs.delete_all()
        store.clear_map()      # nor any drawing saved under the old one (#19)
        link = pysecrets.token_hex(8)
    store.save_home_data(robot)
    account = dict(account, duid=robot["device"]["duid"], link=link)
    store.save_account(account)
    store.clear_pending_robots()
    store.update_cache(store.duid_hash(robot["device"]["duid"]),
                       product=robot["product"]["name"], model=robot["product"]["model"],
                       rooms={}, status=None, ip=None, map=None)


def choose(robot_id):
    """Pick one of several robots offered by :func:`verify`."""
    account = store.account()
    for robot in store.pending_robots() or []:
        if store.duid_hash(robot["device"]["duid"]) == robot_id:
            _select(account, robot)
            return _public(robot)
    raise SignInError("no_robot")


# ---- account health -----------------------------------------------------------

def mark_checking(now=None):
    account = store.account()
    if account and not account.get("revoked") and not account.get("checking"):
        store.save_account(dict(account, checking=int(time.time() if now is None else now)))


def mark_revoked(now=None):
    """Roborock rejected the token. Keep the local credentials: the robot still
    answers on the LAN with its local key, only cloud reads stop."""
    account = store.account()
    if account and not account.get("revoked"):
        store.save_account(dict(account, revoked=int(time.time() if now is None else now), checking=None))


def mark_ok():
    account = store.account()
    if account and (account.get("revoked") or account.get("checking")):
        store.save_account(dict(account, revoked=None, checking=None))


def sign_out():
    """Forget the account, the robot's key and every cached fact."""
    store.wipe_all()
    redact.forget_all()
