#!/usr/bin/env python3
"""Point the TV at this machine's HDMI input.

Run it once at startup. It never turns the TV on or off: if the TV is off, or
already showing this machine, it does nothing. The only thing it changes is
which input the TV is displaying.

Settings come from the environment, usually an env file the service reads:

    TV_API       base URL of the machine running api.py
    TV_PIN       sent as X-PIN
    TV_API_KEY   sent as X-API-Key, if the API has one set
    TV_HDMI      the HDMI port this machine is plugged into
    TV_WAIT      seconds to keep retrying while the network comes up
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

API = os.environ.get("TV_API", "http://127.0.0.1:8000").rstrip("/")
PIN = os.environ.get("TV_PIN", "")
API_KEY = os.environ.get("TV_API_KEY", "")
HDMI = int(os.environ.get("TV_HDMI", "1"))
# Startup races the network coming up, so keep trying for a while.
WAIT = float(os.environ.get("TV_WAIT", "60"))


def log(message: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}", flush=True)


def request(method: str, path: str, timeout: float = 30) -> dict | None:
    headers = {}
    if PIN:
        headers["X-PIN"] = PIN
    if API_KEY:
        headers["X-API-Key"] = API_KEY
    req = urllib.request.Request(f"{API}{path}", method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as e:
        log(f"{method} {path} -> {e.code} {e.read().decode(errors='replace')[:200]}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        log(f"{method} {path} failed: {e}")
    return None


def wait_for_api(seconds: float) -> bool:
    deadline = time.time() + seconds
    while True:
        if request("GET", "/health", timeout=3):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(2)


def main() -> int:
    target = f"HDMI{HDMI}"
    if not wait_for_api(WAIT):
        log(f"the API at {API} never answered; leaving the TV alone")
        return 1
    power = (request("GET", "/power") or {}).get("power")
    if power != "on":
        # Switching inputs on a TV that is off would turn it on, which is not this
        # script's job: it only decides what an already-on TV is showing.
        log(f"TV reports {power}; leaving it alone")
        return 0
    current = (request("GET", "/inputs/current") or {}).get("current")
    if current == target:
        log(f"TV is already on {target}")
        return 0
    log(f"switching the TV from {current} to {target}")
    answer = request("POST", f"/inputs/hdmi/{HDMI}", timeout=60)
    if not answer:
        log(f"could not switch to {target}")
        return 1
    log(f"TV is now on {answer.get('current', target)} (method: {answer.get('method')})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
