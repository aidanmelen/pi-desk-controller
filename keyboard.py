#!/usr/bin/env python3
"""Drive the TV from a USB shortcut keyboard plugged into the Raspberry Pi.

Built for the XP-Pen ACK05 wireless shortcut remote (it shows up as
"Hanvon Ugee Shortcut Remote"), but any keyboard works: point KEYBOARD at it
and change BINDINGS.

The TV is controlled over HDMI-CEC, through the HDMI cable the Pi already uses,
so this needs no network settings, no IP Remote and no Allow prompt on the TV.

    python keyboard.py           run, sending each bound key to the TV
    python keyboard.py --learn   print every key the keyboard sends, bound or not

The keyboard is grabbed while this runs, so its keys reach only this program
and not the desktop (the dial sends Ctrl + keypad +/-, which would otherwise
zoom whatever window has focus). Unplugging the receiver is fine: it waits for
the keyboard to come back.

Needs read access to /dev/input (the `input` group) and to the CEC device
(the `video` group); the default Raspberry Pi OS user has both.
"""

from __future__ import annotations

import argparse
import fcntl
import glob
import os
import queue
import shutil
import struct
import subprocess
import sys
import threading
import time

# Which input device to read. A glob, so it survives the receiver being moved
# to another USB port.
KEYBOARD = os.environ.get(
    "TV_KEYBOARD", "/dev/input/by-id/usb-Hanvon_Ugee_Shortcut_Remote*-event-kbd"
)
# The Pi's CEC adapter for the HDMI port the TV is on. /dev/cec0 is HDMI 0,
# the port next to the USB-C power socket.
CEC_DEVICE = os.environ.get("TV_CEC_DEVICE", "/dev/cec0")
# The name the Pi shows under the TV's connected devices.
CEC_NAME = os.environ.get("TV_CEC_NAME", "Raspberry Pi")

# Linux key codes, from linux/input-event-codes.h.
KEY_LEFTCTRL, KEY_RIGHTCTRL = 29, 97
KEY_LEFTSHIFT, KEY_RIGHTSHIFT = 42, 54
KEY_LEFTALT, KEY_RIGHTALT = 56, 100
KEY_LEFTMETA, KEY_RIGHTMETA = 125, 126
KEY_KPMINUS, KEY_KPPLUS = 74, 78

MODIFIERS = {
    KEY_LEFTCTRL: "ctrl", KEY_RIGHTCTRL: "ctrl",
    KEY_LEFTSHIFT: "shift", KEY_RIGHTSHIFT: "shift",
    KEY_LEFTALT: "alt", KEY_RIGHTALT: "alt",
    KEY_LEFTMETA: "meta", KEY_RIGHTMETA: "meta",
}

# CEC remote-control buttons the TV understands, by the name cec-ctl uses.
ACTIONS = {
    "volume-up": "volume-up",
    "volume-down": "volume-down",
    "mute": "mute",  # toggles: press again to unmute
}

# (modifiers held, key code) -> action. Run with --learn to see what each
# button sends, then add a line here.
BINDINGS: dict[tuple[frozenset[str], int], str] = {
    (frozenset({"ctrl"}), KEY_KPPLUS): "volume-up",     # dial clockwise
    (frozenset({"ctrl"}), KEY_KPMINUS): "volume-down",  # dial anticlockwise
}

# struct input_event on 64-bit Linux: timeval (two longs), type, code, value.
EVENT = struct.Struct("llHHi")
EV_KEY = 1
PRESS, REPEAT = 1, 2
EVIOCGRAB = 0x40044590  # _IOW('E', 0x90, int)


def log(message: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {message}", flush=True)


def cec(*args: str) -> bool:
    result = subprocess.run(
        ["cec-ctl", "-d", CEC_DEVICE, *args], capture_output=True, text=True
    )
    if result.returncode != 0:
        log(f"cec-ctl {' '.join(args)} failed: {(result.stderr or result.stdout).strip()[:200]}")
    return result.returncode == 0


def claim_cec_address() -> None:
    """Register the Pi on the CEC bus as a playback device, so the TV accepts
    its button presses. Done at every start, since it is lost on reboot."""
    cec("--playback", "--osd-name", CEC_NAME)


def press(button: str) -> None:
    cec("--to", "0", "--user-control-pressed", f"ui-cmd={button}", "--user-control-released")


def sender(jobs: queue.Queue[str]) -> None:
    """Send CEC presses one at a time, in order, without holding up the reader.
    A fast spin of the dial queues several and they go out back to back."""
    while True:
        action = jobs.get()
        log(action)
        press(ACTIONS[action])


def find_keyboard() -> str | None:
    matches = sorted(glob.glob(KEYBOARD))
    return matches[0] if matches else None


def read_keys(path: str, jobs: queue.Queue[str], learn: bool) -> None:
    """Read one keyboard until it is unplugged."""
    held: set[str] = set()
    with open(path, "rb", buffering=0) as device:
        fcntl.ioctl(device, EVIOCGRAB, 1)  # keep these keys away from the desktop
        log(f"reading {os.path.realpath(path)} ({os.path.basename(path)})")
        while True:
            data = device.read(EVENT.size * 64)
            if not data:
                return
            for offset in range(0, len(data) - EVENT.size + 1, EVENT.size):
                _, _, kind, code, value = EVENT.unpack_from(data, offset)
                if kind != EV_KEY:
                    continue
                if code in MODIFIERS:
                    (held.add if value else held.discard)(MODIFIERS[code])
                    continue
                if value != PRESS:  # ignore releases, and auto-repeat while held
                    continue
                action = BINDINGS.get((frozenset(held), code))
                if learn or action is None:
                    combo = "+".join(sorted(held) + [str(code)])
                    log(f"key {combo} -> {action or 'not bound'}")
                if action:
                    jobs.put(action)


def main() -> None:
    parser = argparse.ArgumentParser(description="Control the TV from a USB shortcut keyboard over HDMI-CEC.")
    parser.add_argument("--learn", action="store_true", help="print every key the keyboard sends")
    args = parser.parse_args()

    if not shutil.which("cec-ctl"):
        sys.exit("cec-ctl is missing. Install it with: sudo apt install v4l-utils")
    if not os.path.exists(CEC_DEVICE):
        sys.exit(f"{CEC_DEVICE} not found. Is vc4-kms-v3d enabled in /boot/firmware/config.txt?")
    claim_cec_address()

    jobs: queue.Queue[str] = queue.Queue()
    threading.Thread(target=sender, args=(jobs,), daemon=True).start()

    waiting = False
    while True:
        path = find_keyboard()
        if path is None:
            if not waiting:
                log(f"waiting for a keyboard matching {KEYBOARD}")
                waiting = True
            time.sleep(2)
            continue
        waiting = False
        try:
            read_keys(path, jobs, args.learn)
        except PermissionError:
            sys.exit(f"No permission to read {path}. Add this user to the input group.")
        except OSError as e:  # receiver unplugged mid-read
            log(f"keyboard went away ({e.strerror})")
        time.sleep(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
