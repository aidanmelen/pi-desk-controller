#!/usr/bin/env python3
"""HTTP API around tv.py, for machines plugged into the TV over HDMI.

Runs on a Raspberry Pi that reaches the TV over LAN:

    uvicorn api:app --host 0.0.0.0 --port 8000

Every endpoint maps to one of the CLI commands. The TV accepts one control
connection at a time, so requests are serialised behind a lock.
"""

from __future__ import annotations

import html
import os
import re
import threading
import time

from fastapi import Depends, FastAPI, Header, HTTPException, Path

import tv

# Optional shared secret. When set, every request must send it as X-API-Key.
API_KEY = os.environ.get("TV_API_KEY", "")
# Remote key names the TV accepts, e.g. KEY_VOLUP.
KEY_NAME = re.compile(r"^KEY_[A-Z0-9_]{1,32}$")
# One TV, one control connection: hold this for the whole of each TV operation.
tv_lock = threading.RLock()  # reentrant: toggle calls switch_hdmi while holding it

# On the Pi the routing table already reaches the TV, and pinning every socket to one
# port would also pin this server's own listening socket. Opt in with TV_PIN_IFACE=1
# when running on a Mac whose VPN swallows the link-local route.
if os.environ.get("TV_PIN_IFACE") == "1":
    tv.pin_traffic_to_interface(tv.TV_IFACE)

app = FastAPI(
    title="samsung-tv-controller",
    description="Local HTTP control for a Samsung TV.",
    version="1.0.0",
)


def require_api_key(x_api_key: str = Header(default="")) -> None:
    if API_KEY and x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key.")


def reachable_info() -> dict:
    info = tv.device_info()
    if info is None:
        raise HTTPException(
            status_code=503,
            detail=f"Can't reach the TV at {tv.TV_IP}. Check the cable and the TV's IP settings.",
        )
    return info


@app.get("/health", summary="Liveness check; does not touch the TV")
def health() -> dict:
    return {"status": "ok"}


@app.get("/info", summary="Model, power state and MAC addresses", dependencies=[Depends(require_api_key)])
def get_info() -> dict:
    with tv_lock:
        info = reachable_info()
        wired_mac = tv.wired_mac_from_arp()
    return {
        "name": html.unescape(str(info.get("name", ""))),
        "model": html.unescape(str(info.get("modelName", ""))),
        "power": info.get("PowerState", "on"),
        "network": info.get("networkType"),
        "reported_mac": info.get("wifiMac"),
        "wired_mac": wired_mac,
        "ip": tv.TV_IP,
    }


@app.get("/power", summary="Current power state", dependencies=[Depends(require_api_key)])
def get_power() -> dict:
    with tv_lock:
        return {"power": reachable_info().get("PowerState", "on")}


@app.post("/power/on", summary="Wake the TV with Wake-on-LAN", dependencies=[Depends(require_api_key)])
def power_on() -> dict:
    with tv_lock:
        if tv.power_state() == "on":
            return {"power": "on", "changed": False}
        if not tv.TV_MAC:
            raise HTTPException(status_code=500, detail="TV_MAC is not set; GET /info while the TV is on to find it.")
        for _ in range(3):
            tv.send_wake_packet()
            time.sleep(0.5)
        pressed_power = False
        for _ in range(20):
            state = tv.power_state()
            if state == "on":
                return {"power": "on", "changed": True}
            # Some models wake only as far as network standby; one power press finishes the job.
            if state == "standby" and not pressed_power:
                tv.connect().send_key("KEY_POWER")
                pressed_power = True
            time.sleep(1)
    raise HTTPException(status_code=504, detail="Sent the wake packets, but the TV didn't report that it's on.")


@app.post("/power/off", summary="Turn the TV off", dependencies=[Depends(require_api_key)])
def power_off() -> dict:
    with tv_lock:
        if tv.power_state() != "on":
            return {"power": "off", "changed": False}
        tv.connect().send_key("KEY_POWER")  # KEY_POWER toggles, so only send it when the TV is on
    return {"power": "off", "changed": True}


@app.get("/inputs", summary="List the TV's inputs", dependencies=[Depends(require_api_key)])
def get_inputs() -> dict:
    with tv_lock:
        sources = tv.list_inputs()
    return {
        "inputs": [
            {
                "name": tv.input_name(str(s.get("sourceId", ""))),
                "title": s.get("title", ""),
                "source_id": s.get("sourceId", ""),
                "current": str(s.get("currentSource")).lower() == "true",
            }
            for s in sources
        ]
    }


@app.get("/inputs/current", summary="The input the TV is showing", dependencies=[Depends(require_api_key)])
def get_current_input() -> dict:
    with tv_lock:
        return {"current": tv.current_input()}


@app.post("/inputs/hdmi/{number}", summary="Switch to HDMI input N", dependencies=[Depends(require_api_key)])
def switch_hdmi(number: int = Path(ge=1, le=4)) -> dict:
    target = f"HDMI{number}"
    with tv_lock:
        try:
            if tv.switch_input_directly(number):
                return {"current": target, "method": "direct"}
        except Exception:
            pass  # channel missing on this firmware, or no answer
        # Fall back to KEY_TV as a known starting point, then step to the input.
        remote = tv.connect()
        remote.send_key("KEY_TV", key_press_delay=tv.STEP_DELAY)
        remote.send_key("KEY_HDMI", times=tv.HDMI_STEPS[number], key_press_delay=tv.STEP_DELAY)
        return {"current": target, "method": "keys"}


@app.post("/inputs/toggle", summary="Switch between HDMI 1 and HDMI 2", dependencies=[Depends(require_api_key)])
def toggle_input() -> dict:
    with tv_lock:
        number = 2 if tv.current_input() == "HDMI1" else 1
    return switch_hdmi(number)


@app.post("/inputs/next", summary="Step to the next source", dependencies=[Depends(require_api_key)])
def next_input() -> dict:
    with tv_lock:
        tv.connect().send_key("KEY_HDMI")  # steps to the next source, TV included
    return {"status": "ok"}


@app.post("/source", summary="Open the TV's input menu", dependencies=[Depends(require_api_key)])
def open_source_menu() -> dict:
    with tv_lock:
        tv.connect().send_key("KEY_SOURCE")
    return {"status": "ok"}


@app.post("/key/{name}", summary="Send any remote key", dependencies=[Depends(require_api_key)])
def send_key(name: str) -> dict:
    if not KEY_NAME.match(name):
        raise HTTPException(status_code=400, detail="Key names look like KEY_VOLUP.")
    with tv_lock:
        tv.connect().send_key(name)
    return {"status": "ok", "key": name}
