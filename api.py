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
import secrets
import sys
import threading
import time

import websocket
from fastapi import Depends, FastAPI, Header, HTTPException, Path, Request
from fastapi.responses import JSONResponse
from samsungtvws.exceptions import ConnectionFailure, UnauthorizedError

import tv

# Optional shared secret. When set, every request must send it as X-API-Key.
API_KEY = os.environ.get("TV_API_KEY", "")
# Where a generated PIN is kept, next to the TV pairing token.
PIN_FILE = tv.TOKEN_FILE.parent / "api_pin"


def configured_pin() -> str:
    """The PIN every request must send as X-PIN.

    A PIN is on by default: set TV_PIN to choose one, TV_PIN=off to turn the check off,
    or leave it unset and a six-digit PIN is generated once and reused across restarts.
    """
    chosen = os.environ.get("TV_PIN", "")
    if chosen.lower() == "off":
        return ""
    if chosen:
        return chosen
    if PIN_FILE.exists():
        return PIN_FILE.read_text().strip()
    generated = f"{secrets.randbelow(1_000_000):06d}"
    PIN_FILE.parent.mkdir(parents=True, exist_ok=True)
    PIN_FILE.write_text(generated)
    PIN_FILE.chmod(0o600)
    print(f"Generated API PIN {generated}, saved to {PIN_FILE}. Send it as the X-PIN header.", file=sys.stderr)
    return generated


# Checked alongside the API key: when both are set a request has to carry both headers,
# so a leaked key on its own is not enough to control the TV.
PIN = configured_pin()
# A PIN is short enough to guess, so lock an address out after a few bad attempts.
PIN_MAX_FAILURES = int(os.environ.get("TV_PIN_MAX_FAILURES", "5"))
PIN_LOCKOUT_SECONDS = float(os.environ.get("TV_PIN_LOCKOUT_SECONDS", "300"))
# client address -> (consecutive failures, locked-out until this time)
failed_attempts: dict[str, tuple[int, float]] = {}
failed_attempts_lock = threading.Lock()
# Remote key names the TV accepts, e.g. KEY_VOLUP.
KEY_NAME = re.compile(r"^KEY_[A-Z0-9_]{1,32}$")
# One TV, one control connection: hold this for the whole of each TV operation.
tv_lock = threading.RLock()  # reentrant: toggle calls switch_hdmi while holding it

# On the Pi the routing table already reaches the TV, and pinning every socket to one
# port would also pin this server's own listening socket. Opt in with TV_PIN_IFACE=1
# when running on a Mac whose VPN swallows the link-local route.
if os.environ.get("TV_PIN_IFACE") == "1":
    tv.pin_traffic_to_interface(tv.TV_IFACE)

if not tv.TV_IP:
    raise RuntimeError(
        "Set TV_IP to the TV's address before starting the API, e.g. TV_IP=192.168.1.50. "
        "The TV shows its address under Network > Network Status."
    )

app = FastAPI(
    title="samsung-tv-controller",
    description="Local HTTP control for a Samsung TV.",
    version="1.0.0",
)


def client_address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def lockout_remaining(address: str) -> float:
    """Seconds left on this address's lockout, 0 when it may try again."""
    with failed_attempts_lock:
        _, until = failed_attempts.get(address, (0, 0.0))
    return max(0.0, until - time.time())


def record_failure(address: str) -> None:
    with failed_attempts_lock:
        failures, _ = failed_attempts.get(address, (0, 0.0))
        failures += 1
        until = time.time() + PIN_LOCKOUT_SECONDS if failures >= PIN_MAX_FAILURES else 0.0
        failed_attempts[address] = (0 if until else failures, until)


def clear_failures(address: str) -> None:
    with failed_attempts_lock:
        failed_attempts.pop(address, None)


def require_auth(
    request: Request,
    x_api_key: str = Header(default=""),
    x_pin: str = Header(default=""),
) -> None:
    """Check whichever of the API key and the PIN are configured; both must match."""
    address = client_address(request)
    remaining = lockout_remaining(address)
    if remaining:
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed attempts. Try again in {int(remaining) + 1} seconds.",
            headers={"Retry-After": str(int(remaining) + 1)},
        )
    # compare_digest keeps the comparison time independent of how much of the secret matched.
    key_ok = not API_KEY or secrets.compare_digest(x_api_key, API_KEY)
    pin_ok = not PIN or secrets.compare_digest(x_pin, PIN)
    if not (key_ok and pin_ok):
        record_failure(address)
        wanted = " and ".join(
            h for h, needed in (("X-API-Key", API_KEY), ("X-PIN", PIN)) if needed
        )
        raise HTTPException(status_code=401, detail=f"Invalid or missing {wanted}.")
    clear_failures(address)


@app.exception_handler(UnauthorizedError)
def tv_refused_us(request: Request, exc: UnauthorizedError) -> JSONResponse:
    return JSONResponse(
        status_code=502,
        content={
            "detail": "The TV refused the connection. On the TV, open Device Connection "
            "Manager > Device List, delete or allow this device, and try again."
        },
    )


@app.exception_handler(ConnectionFailure)
def tv_never_answered(request: Request, exc: ConnectionFailure) -> JSONResponse:
    if "timeOut" in str(exc):
        return JSONResponse(
            status_code=504,
            content={"detail": "The TV's Allow prompt wasn't answered in time. Accept it with the remote and retry."},
        )
    return JSONResponse(status_code=502, content={"detail": f"The TV rejected the connection: {exc}"})


@app.exception_handler(websocket.WebSocketException)
@app.exception_handler(OSError)
def tv_unreachable(request: Request, exc: Exception) -> JSONResponse:
    # Cable unplugged, TV fully off, or the wrong address: the same thing /info reports.
    return JSONResponse(
        status_code=503,
        content={"detail": f"Can't reach the TV at {tv.TV_IP}. Check the cable and the TV's IP settings."},
    )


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


@app.get("/info", summary="Model, power state and MAC addresses", dependencies=[Depends(require_auth)])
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


@app.get("/power", summary="Current power state", dependencies=[Depends(require_auth)])
def get_power() -> dict:
    with tv_lock:
        return {"power": reachable_info().get("PowerState", "on")}


@app.post("/power/on", summary="Wake the TV with Wake-on-LAN", dependencies=[Depends(require_auth)])
def power_on() -> dict:
    with tv_lock:
        if tv.power_state() == "on":
            return {"power": "on", "changed": False}
        if not tv.TV_MAC:
            raise HTTPException(
                status_code=503,
                detail="TV_MAC is not set, so there is nothing to send the wake packet to. "
                "GET /info while the TV is on to read its wired MAC.",
            )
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


@app.post("/power/off", summary="Turn the TV off", dependencies=[Depends(require_auth)])
def power_off() -> dict:
    with tv_lock:
        if tv.power_state() != "on":
            return {"power": "off", "changed": False}
        tv.connect().send_key("KEY_POWER")  # KEY_POWER toggles, so only send it when the TV is on
    return {"power": "off", "changed": True}


@app.get("/inputs", summary="List the TV's inputs", dependencies=[Depends(require_auth)])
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


@app.get("/inputs/current", summary="The input the TV is showing", dependencies=[Depends(require_auth)])
def get_current_input() -> dict:
    with tv_lock:
        return {"current": tv.current_input()}


@app.post("/inputs/hdmi/{number}", summary="Switch to HDMI input N", dependencies=[Depends(require_auth)])
def switch_hdmi(number: int = Path(ge=1, le=4)) -> dict:
    target = f"HDMI{number}"
    with tv_lock:
        try:
            if tv.switch_input_directly(number):
                return {"current": target, "method": "direct"}
        except (OSError, websocket.WebSocketException, ConnectionFailure):
            pass  # channel missing on this firmware, or no answer; the keys below may still work
        # Fall back to KEY_TV as a known starting point, then step to the input.
        remote = tv.connect()
        remote.send_key("KEY_TV", key_press_delay=tv.STEP_DELAY)
        remote.send_key("KEY_HDMI", times=tv.HDMI_STEPS[number], key_press_delay=tv.STEP_DELAY)
        return {"current": target, "method": "keys"}


@app.post("/inputs/toggle", summary="Switch between HDMI 1 and HDMI 2", dependencies=[Depends(require_auth)])
def toggle_input() -> dict:
    with tv_lock:
        number = 2 if tv.current_input() == "HDMI1" else 1
    return switch_hdmi(number)


@app.post("/inputs/next", summary="Step to the next source", dependencies=[Depends(require_auth)])
def next_input() -> dict:
    with tv_lock:
        tv.connect().send_key("KEY_HDMI")  # steps to the next source, TV included
    return {"status": "ok"}


@app.post("/source", summary="Open the TV's input menu", dependencies=[Depends(require_auth)])
def open_source_menu() -> dict:
    with tv_lock:
        tv.connect().send_key("KEY_SOURCE")
    return {"status": "ok"}


@app.post("/key/{name}", summary="Send any remote key", dependencies=[Depends(require_auth)])
def send_key(name: str) -> dict:
    if not KEY_NAME.match(name):
        raise HTTPException(status_code=400, detail="Key names look like KEY_VOLUP.")
    with tv_lock:
        tv.connect().send_key(name)
    return {"status": "ok", "key": name}
