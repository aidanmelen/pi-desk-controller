#!/usr/bin/env python3
"""Keep the TV in step with this Mac sleeping and waking.

On sleep the TV is turned off, and on wake it is turned back on and switched to
the HDMI input this Mac is plugged into. Everything goes through the HTTP API,
so this machine needs no pairing with the TV of its own.

Run it from launchd; see the README next to this file.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

from AppKit import NSWorkspace
from Foundation import NSObject
from PyObjCTools import AppHelper

API = os.environ.get("TV_API", "http://127.0.0.1:8000").rstrip("/")
PIN = os.environ.get("TV_PIN", "")
API_KEY = os.environ.get("TV_API_KEY", "")
# The HDMI port this Mac is plugged into.
HDMI = int(os.environ.get("TV_HDMI", "1"))
# always:  turn the TV off whenever this Mac sleeps
# if-mine: only when the TV is actually showing this Mac (leaves other devices alone)
# never:   never turn the TV off
OFF_ON_SLEEP = os.environ.get("TV_OFF_ON_SLEEP", "if-mine")
# Waking brings the network back a moment after the notification arrives.
WAKE_GRACE = float(os.environ.get("TV_WAKE_GRACE", "20"))


def log(message: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}", flush=True)


def request(method: str, path: str, timeout: float = 30) -> dict | None:
    """Call the API. Returns the parsed body, or None if the call failed."""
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
        detail = e.read().decode(errors="replace")[:200]
        log(f"{method} {path} -> {e.code} {detail}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        log(f"{method} {path} failed: {e}")
    return None


def my_input() -> str:
    return f"HDMI{HDMI}"


def wait_for_api(seconds: float) -> bool:
    """Wake fires before the network is back, so give the API a moment to answer."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        if request("GET", "/health", timeout=3):
            return True
        time.sleep(1)
    return False


def on_sleep() -> None:
    if OFF_ON_SLEEP == "never":
        return
    if OFF_ON_SLEEP == "if-mine":
        # Sleep gives us only a few seconds, so ask once with a short timeout.
        current = (request("GET", "/inputs/current", timeout=4) or {}).get("current")
        if current != my_input():
            log(f"sleeping; TV is on {current}, not {my_input()}, so leaving it alone")
            return
    answer = request("POST", "/power/off", timeout=6)
    log(f"sleeping; turned the TV off ({answer})" if answer else "sleeping; could not turn the TV off")


def on_wake() -> None:
    if not wait_for_api(WAKE_GRACE):
        log("woke; the API never answered, giving up")
        return
    power = (request("GET", "/power") or {}).get("power")
    if power != "on":
        log(f"woke; TV reports {power}, turning it on")
        if not request("POST", "/power/on", timeout=60):
            log("woke; the TV did not come on")
            return
    current = (request("GET", "/inputs/current") or {}).get("current")
    if current == my_input():
        log(f"woke; TV already on {current}")
        return
    log(f"woke; switching from {current} to {my_input()}")
    request("POST", f"/inputs/hdmi/{HDMI}", timeout=60)


class SleepWakeObserver(NSObject):
    def willSleep_(self, notification) -> None:
        on_sleep()

    def didWake_(self, notification) -> None:
        on_wake()


def main() -> None:
    observer = SleepWakeObserver.alloc().init()
    centre = NSWorkspace.sharedWorkspace().notificationCenter()
    centre.addObserver_selector_name_object_(
        observer, "willSleep:", "NSWorkspaceWillSleepNotification", None
    )
    centre.addObserver_selector_name_object_(
        observer, "didWake:", "NSWorkspaceDidWakeNotification", None
    )
    log(f"watching sleep and wake; TV API at {API}, this Mac is on {my_input()}")
    AppHelper.runConsoleEventLoop(installInterrupt=True)


if __name__ == "__main__":
    sys.exit(main())
