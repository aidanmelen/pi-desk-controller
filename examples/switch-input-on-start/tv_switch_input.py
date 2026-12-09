#!/usr/bin/env python3
"""Point the TV at this machine's HDMI input.

Run it at startup and on wake. If the TV is off or in standby it is turned on
first, then switched to this machine's input. It never turns the TV off, and
it does nothing at all when the TV is already showing this machine. Set
TV_POWER_ON=0 to leave a sleeping TV alone.

Settings come from the environment, or from ~/.config/samsungtv/client.env on
macOS and /etc/samsungtv/client.env on Linux (override with TV_ENV_FILE):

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

def load_env_file() -> None:
    """Read KEY=VALUE lines from the settings file, without overriding the real
    environment. Doing this here means the service can run the script directly
    rather than wrapping it in a shell, which macOS would list as a background
    item named "sh"."""
    path = os.environ.get("TV_ENV_FILE", "")
    candidates = [path] if path else [
        os.path.expanduser("~/.config/samsungtv/client.env"),
        "/etc/samsungtv/client.env",
    ]
    for candidate in candidates:
        try:
            lines = open(candidate).read().splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
        return


load_env_file()

API = os.environ.get("TV_API", "http://127.0.0.1:8000").rstrip("/")
PIN = os.environ.get("TV_PIN", "")
API_KEY = os.environ.get("TV_API_KEY", "")
HDMI = int(os.environ.get("TV_HDMI", "1"))
# Startup races the network coming up, so keep trying for a while.
WAIT = float(os.environ.get("TV_WAIT", "60"))
# Turn a TV that is off or in standby back on before switching to this input.
POWER_ON = os.environ.get("TV_POWER_ON", "1").lower() not in ("0", "false", "no")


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
        if not POWER_ON:
            log(f"TV reports {power}; leaving it alone")
            return 0
        log(f"TV reports {power}; turning it on")
        # /power/on sends the wake packet and waits for the TV to report itself on.
        if not request("POST", "/power/on", timeout=90):
            log("could not turn the TV on")
            return 1
    current = (request("GET", "/inputs/current") or {}).get("current")
    if current == target:
        log(f"TV is already on {target}")
        return 0
    log(f"switching the TV from {current} to {target}")
    # A TV that just woke can ignore the first request while it finishes booting.
    for attempt in range(3):
        answer = request("POST", f"/inputs/hdmi/{HDMI}", timeout=60)
        if answer:
            log(f"TV is now on {answer.get('current', target)} (method: {answer.get('method')})")
            return 0
        if attempt < 2:
            time.sleep(3)
    log(f"could not switch to {target}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
