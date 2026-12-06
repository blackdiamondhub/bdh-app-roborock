"""Phase 0 spike: Roborock email-code login.

  Both steps need the same RR_DEVICE_ID (random, e.g. secrets.token_urlsafe(16)).
  RR_EMAIL=... python login.py request        # sends the email code (rate-limited: 10/h, 20/day)
  RR_EMAIL=... RR_CODE=... python login.py login   # writes UserData JSON to stdout ONLY

stdout of `login` is the secret UserData; the caller must capture it, never print it.
Diagnostics go to stderr.
"""
import asyncio
import json
import os
import sys

from roborock.web_api import RoborockApiClient


async def main(mode: str) -> int:
    client = RoborockApiClient(username=os.environ["RR_EMAIL"])
    # Roborock binds the email code to header_clientid, which derives from a random
    # per-instance identifier. Request and login must use the same one.
    client._device_identifier = os.environ["RR_DEVICE_ID"]
    if mode == "request":
        await client.request_code_v4()
        print("code requested", file=sys.stderr)
        return 0
    if mode == "login":
        code = os.environ.get("RR_CODE") or sys.stdin.readline()
        ud = await client.code_login_v4(code.strip())
        sys.stdout.write(json.dumps(ud.as_dict()))
        print("login ok", file=sys.stderr)
        return 0
    print("usage: login.py request|login", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1])))
