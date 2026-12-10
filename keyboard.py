#!/usr/bin/env python3
"""Drive the TV from a USB shortcut keyboard plugged into the Raspberry Pi.

Built for the XP-Pen ACK05 wireless shortcut remote (it shows up as
"Hanvon Ugee Shortcut Remote"), but any keyboard works: point KEYBOARD at it
and change BINDINGS.

The TV is controlled over HDMI-CEC, through the HDMI cable the Pi already uses,
so this needs no network settings, no IP Remote and no Allow prompt on the TV.

    python keyboard.py           run, sending each bound key to the TV
    python keyboard.py --learn   also print key releases and raw HID reports

Every key press is printed with the time to the millisecond, and so is every
command sent to the TV, with how long it waited and how long CEC took.

The keyboard is grabbed while this runs, so its keys reach only this program
and not the desktop (the dial sends Ctrl + keypad +/-, which would otherwise
zoom whatever window has focus). Unplugging the receiver is fine: it waits for
the keyboard to come back.

Needs read access to /dev/input (the `input` group) and to the CEC device
(the `video` group); the default Raspberry Pi OS user has both. The dial's
centre button is only visible on the remote's raw HID channel, which is
root-only until deploy/70-xppen-shortcut-remote.rules is installed.
"""

from __future__ import annotations

import argparse
import fcntl
import glob
import json
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.request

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
KEY_O, KEY_S, KEY_N, KEY_Z, KEY_SPACE = 24, 31, 49, 44, 57

MODIFIERS = {
    KEY_LEFTCTRL: "ctrl", KEY_RIGHTCTRL: "ctrl",
    KEY_LEFTSHIFT: "shift", KEY_RIGHTSHIFT: "shift",
    KEY_LEFTALT: "alt", KEY_RIGHTALT: "alt",
    KEY_LEFTMETA: "meta", KEY_RIGHTMETA: "meta",
}

# (modifiers held, key code) -> action. Run with --learn to see what each
# button sends, then add a line here.
BINDINGS: dict[tuple[frozenset[str], int], str] = {
    (frozenset({"ctrl"}), KEY_KPPLUS): "volume-up",     # dial clockwise
    (frozenset({"ctrl"}), KEY_KPMINUS): "volume-down",  # dial anticlockwise
    (frozenset({"ctrl"}), KEY_S): "power-toggle",
    (frozenset({"ctrl"}), KEY_O): "hdmi-2",
    (frozenset({"ctrl"}), KEY_N): "hdmi-4",
    (frozenset({"ctrl"}), KEY_Z): "game-mode",
    (frozenset({"ctrl", "shift"}), KEY_Z): "pause",  # stop all TV commands for a moment
    (frozenset(), KEY_SPACE): "light-toggle",
    # A modifier on its own, tapped and let go with no other key, is bound with
    # no modifiers held: (frozenset(), KEY_LEFTSHIFT). It acts on release.
    (frozenset(), KEY_LEFTSHIFT): "hdmi-1",
    (frozenset(), KEY_LEFTCTRL): "hdmi-3",
}

# What the centre button of the ACK05 dial does. That button has no key assigned
# in the remote, so Linux sees no key press at all; the remote only sends an empty
# keyboard report on its raw HID channel. Set to "" to leave the button alone.
UNASSIGNED_BUTTON = os.environ.get("TV_UNASSIGNED_BUTTON", "mute")
# One press can arrive as a short burst of empty reports; treat a burst as one.
UNASSIGNED_DEBOUNCE = 0.3

# struct input_event on 64-bit Linux: timeval (two longs), type, code, value.
EVENT = struct.Struct("llHHi")
EV_KEY = 1
PRESS, REPEAT = 1, 2
EVIOCGRAB = 0x40044590  # _IOW('E', 0x90, int)


# Names for the key codes this keyboard is known to send, for the log.
KEY_NAMES = {
    KEY_KPPLUS: "keypad+", KEY_KPMINUS: "keypad-", KEY_O: "O", KEY_S: "S", KEY_N: "N", KEY_Z: "Z", KEY_SPACE: "space",
    KEY_LEFTCTRL: "left ctrl", KEY_RIGHTCTRL: "right ctrl",
    KEY_LEFTSHIFT: "left shift", KEY_RIGHTSHIFT: "right shift",
    KEY_LEFTALT: "left alt", KEY_RIGHTALT: "right alt",
    KEY_LEFTMETA: "left meta", KEY_RIGHTMETA: "right meta",
}


def log(message: str) -> None:
    now = time.time()
    print(f"{time.strftime('%H:%M:%S', time.localtime(now))}.{int(now % 1 * 1000):03d} {message}", flush=True)


def describe(held: set[str], code: int) -> str:
    return "+".join(sorted(held) + [KEY_NAMES.get(code, f"key{code}")])


def cec(*args: str) -> str | None:
    """Run cec-ctl; return what it printed, or None if it failed."""
    result = subprocess.run(
        ["cec-ctl", "-d", CEC_DEVICE, *args], capture_output=True, text=True
    )
    if result.returncode != 0:
        log(f"cec-ctl {' '.join(args)} failed: {(result.stderr or result.stdout).strip()[:200]}")
        return None
    return result.stdout


def claim_cec_address() -> None:
    """Register the Pi on the CEC bus as a playback device, so the TV accepts
    its button presses. Done at every start, since it is lost on reboot."""
    cec("--playback", "--osd-name", CEC_NAME)


def press(button: str) -> None:
    """Press and release one of the TV's remote-control buttons, by cec-ctl's name for it."""
    cec("--to", "0", "--user-control-pressed", f"ui-cmd={button}", "--user-control-released")


def tv_is_on() -> bool:
    """Ask the TV for its power state over CEC. The TV doesn't always answer
    there, so with no answer ask over the network (if TV_IP is set); no answer
    at all counts as off."""
    answer = cec("--to", "0", "--give-device-power-status") or ""
    match = re.search(r"pwr-state: .*\(0x(\w+)\)", answer)
    if match:
        # 0x00 is on and 0x02 is on its way on; 0x01 standby, 0x03 on its way to standby.
        return match.group(1) in ("00", "02")
    state = network_power_state()
    log(f"  TV gave no power state over CEC; over the network it says {state or 'nothing'}")
    return state == "on"


def network_power_state() -> str | None:
    """The TV's PowerState from its info page, which needs no pairing: "on",
    "standby", or None when TV_IP is unset or the TV doesn't answer."""
    ip = os.environ.get("TV_IP")
    if not ip:
        return None
    try:
        with urllib.request.urlopen(f"http://{ip}:8001/api/v2/", timeout=2) as response:
            return json.load(response).get("device", {}).get("PowerState", "on")
    except (OSError, ValueError):
        return None


def power_toggle() -> None:
    """Turn the TV off if it is on, on if it is not. Asking first is more reliable
    than CEC's own power-toggle button, which TVs do not all honour."""
    if tv_is_on():
        cec("--to", "0", "--standby")
    else:
        cec("--to", "0", "--image-view-on")


def switch_input(port: int) -> None:
    """Show HDMI input `port` by announcing its address as the active source.
    The TV follows that whatever is plugged in there, CEC or not."""
    cec("--active-source", f"phys-addr={port}.0.0.0")


# Game Mode and Back can't be done over CEC, so they go over the network with the
# `tv` command (tv.py), which needs TV_IP set and the Pi paired with the TV.
TV_COMMAND = os.environ.get(
    "TV_COMMAND", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".venv", "bin", "tv")
)


running_tv: subprocess.Popen[str] | None = None  # the `tv` command running now, for pause() to stop


def tv_command(*args: str) -> None:
    """Run the `tv` command, which reaches the TV over the network."""
    global running_tv
    command = TV_COMMAND if os.path.exists(TV_COMMAND) else shutil.which("tv")
    if not command:
        log(f"can't run tv {' '.join(args)}: {TV_COMMAND} not found. Run `uv sync` here.")
        return
    running_tv = subprocess.Popen(
        [command, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    stdout, stderr = running_tv.communicate()
    stopped = running_tv.returncode < 0
    running_tv = None
    if stopped:
        log(f"  tv {' '.join(args)} stopped part way")
        return
    output = (stdout or stderr).strip()
    if output:
        log(f"  {output[:200]}")


def game_mode_toggle() -> None:
    """Switch Game Mode between On and Off, through the TV's settings menu."""
    tv_command("game-mode", "toggle")


# A Logitech Litra Glow (or Beam) plugged into the Pi, driven over its USB HID channel.
# Needs deploy/71-logitech-litra.rules so the input group can write to it.
LIGHT_LUMENS = int(os.environ.get("TV_LIGHT_LUMENS", "120"))
light_on = False  # the light can't be asked, so remember what was last set


def litra_device() -> str | None:
    for node in glob.glob("/sys/class/hidraw/hidraw*"):
        try:
            with open(f"{node}/device/uevent") as uevent:
                if "Litra" in uevent.read():
                    return "/dev/" + os.path.basename(node)
        except OSError:
            continue
    return None


def litra_send(device: str, *data: int) -> None:
    """One 20-byte output report: 0x11 0xff 0x04, a command, its arguments."""
    with open(device, "wb", buffering=0) as light:
        light.write(bytes([0x11, 0xFF, 0x04, *data]).ljust(20, b"\0"))


def light_toggle() -> None:
    """Turn the Litra on at LIGHT_LUMENS if it was off, off if it was on."""
    global light_on
    device = litra_device()
    if not device:
        log("  no Litra light plugged in")
        return
    try:
        if light_on:
            litra_send(device, 0x1C, 0x00)  # power off
        else:
            litra_send(device, 0x1C, 0x01)  # power on
            litra_send(device, 0x4C, 0x00, max(20, min(250, LIGHT_LUMENS)))  # brightness
    except PermissionError:
        log(f"  no permission to write {device}. Install deploy/71-logitech-litra.rules.")
        return
    light_on = not light_on
    log(f"  light {'on' if light_on else 'off'}")


# The pause button stops every TV command: it drops the ones waiting, stops the
# one running (a Game Mode menu walk halts where it is) and ignores new ones for
# PAUSE_SECONDS. The light keeps working, since it isn't the TV.
PAUSE_SECONDS = float(os.environ.get("TV_PAUSE_SECONDS", "5"))
NOT_PAUSED = {"light-toggle"}
paused_until = 0.0


def pause(jobs: queue.Queue[tuple[str, float]]) -> None:
    global paused_until
    paused_until = time.monotonic() + PAUSE_SECONDS
    dropped = 0
    while True:
        try:
            jobs.get_nowait()
        except queue.Empty:
            break
        dropped += 1
    process = running_tv
    if process and process.poll() is None:
        process.kill()
    log(f"  paused TV commands for {PAUSE_SECONDS:g} s; dropped {dropped} waiting")


def submit(jobs: queue.Queue[tuple[str, float]], action: str) -> None:
    """Queue an action for the sender. Pause acts at once, so it can stop what is queued."""
    if action == "pause":
        pause(jobs)
    else:
        jobs.put((action, time.monotonic()))


# What each action does. Bind keys to these names in BINDINGS.
ACTIONS = {
    "volume-up": lambda: press("volume-up"),
    "volume-down": lambda: press("volume-down"),
    "mute": lambda: press("mute"),  # toggles: press again to unmute
    # The TV ignores CEC's Back in its own menus, so send its remote's Return key.
    "back": lambda: tv_command("key", "KEY_RETURN"),
    "power-toggle": power_toggle,
    **{f"hdmi-{n}": (lambda n=n: switch_input(n)) for n in (1, 2, 3, 4)},
    "game-mode": game_mode_toggle,
    "light-toggle": light_toggle,  # Litra on at LIGHT_LUMENS, or off
    # "pause" is not here: submit() handles it as soon as it is pressed.
}


def sender(jobs: queue.Queue[tuple[str, float]]) -> None:
    """Send CEC presses one at a time, in order, without holding up the reader.
    A fast spin of the dial queues several and they go out back to back."""
    while True:
        action, queued_at = jobs.get()
        started = time.monotonic()
        if started < paused_until and action not in NOT_PAUSED:
            log(f"  skipped {action}: paused for {paused_until - started:.1f} s more")
            continue
        ACTIONS[action]()
        done = time.monotonic()
        log(
            f"  did {action}: waited {(started - queued_at) * 1000:.0f} ms behind "
            f"earlier presses, took {(done - started) * 1000:.0f} ms"
        )


def find_keyboards() -> list[str]:
    """Every input device matching KEYBOARD. The remote shows up twice when its
    cable is plugged in as well as its wireless receiver, and either may be the
    one sending keys."""
    return sorted(glob.glob(KEYBOARD))


def read_keys_until_gone(path: str, jobs: queue.Queue[tuple[str, float]], learn: bool) -> None:
    try:
        read_keys(path, jobs, learn)
    except PermissionError:
        log(f"No permission to read {path}. Add this user to the input group.")
    except OSError as e:  # unplugged mid-read
        log(f"keyboard {os.path.basename(path)} went away ({e.strerror})")


def raw_channel(event_path: str) -> str | None:
    """The /dev/hidraw node behind an input device, if it has one."""
    event = os.path.basename(os.path.realpath(event_path))
    try:
        names = os.listdir(f"/sys/class/input/{event}/device/device/hidraw")
    except OSError:
        return None
    return f"/dev/{names[0]}" if names else None


def watch_unassigned_button(path: str, jobs: queue.Queue[tuple[str, float]], learn: bool) -> None:
    """Spot presses of a button with no key assigned, until the keyboard goes away.

    Every keyboard report says which keys are down. A report with none down
    normally just ends a key press; one that follows another empty report ends
    nothing, so it can only be a button that sends no key.
    """
    keys_down = False
    # Opening the channel can deliver a stale empty report; ignore the first moment.
    last_press = time.monotonic() + 1.0 - UNASSIGNED_DEBOUNCE
    try:
        with open(path, "rb", buffering=0) as device:
            log(f"watching {path} for the button with no key")
            while True:
                report = device.read(64)
                if not report:
                    return
                # The first byte is the report ID; the rest are modifiers and keys.
                empty = not any(report[1:])
                if learn:
                    log(f"raw report {report.hex(' ')}")
                if empty and not keys_down:
                    now = time.monotonic()
                    if now - last_press >= UNASSIGNED_DEBOUNCE:
                        log(f"pressed centre button -> {UNASSIGNED_BUTTON}")
                        submit(jobs, UNASSIGNED_BUTTON)
                    elif learn:
                        log("centre button again within the debounce time, ignored")
                    last_press = now
                keys_down = not empty
    except PermissionError:
        log(
            f"No permission to read {path}, so the button with no key does nothing. "
            "Install the udev rule from deploy/70-xppen-shortcut-remote.rules."
        )
    except OSError:
        pass  # keyboard unplugged; read_keys notices too


def read_keys(path: str, jobs: queue.Queue[tuple[str, float]], learn: bool) -> None:
    """Read one keyboard until it is unplugged."""
    held: set[str] = set()
    tapped: int | None = None  # the modifier pressed with no other key, so far
    with open(path, "rb", buffering=0) as device:
        fcntl.ioctl(device, EVIOCGRAB, 1)  # keep these keys away from the desktop
        log(f"reading {os.path.realpath(path)} ({os.path.basename(path)})")
        raw = raw_channel(path) if UNASSIGNED_BUTTON else None
        if raw:
            threading.Thread(
                target=watch_unassigned_button, args=(raw, jobs, learn), daemon=True
            ).start()
        while True:
            data = device.read(EVENT.size * 64)
            if not data:
                return
            for offset in range(0, len(data) - EVENT.size + 1, EVENT.size):
                _, _, kind, code, value = EVENT.unpack_from(data, offset)
                if kind != EV_KEY:
                    continue
                if code in MODIFIERS:
                    if value == PRESS:
                        held.add(MODIFIERS[code])
                        tapped = code  # a modifier on its own, unless a key follows
                    elif value == 0:
                        held.discard(MODIFIERS[code])
                        if tapped == code:  # let go with no other key in between
                            action = BINDINGS.get((frozenset(), code))
                            log(f"tapped {KEY_NAMES.get(code, f'key{code}')} alone (code {code}) -> {action or 'not bound'}")
                            if action:
                                submit(jobs, action)
                        tapped = None
                    continue
                tapped = None
                if value != PRESS:  # releases, and auto-repeat while held
                    if learn:
                        log(f"{'released' if value == 0 else 'repeat'} {describe(held, code)}")
                    continue
                action = BINDINGS.get((frozenset(held), code))
                log(f"pressed {describe(held, code)} (code {code}) -> {action or 'not bound'}")
                if action:
                    submit(jobs, action)


def main() -> None:
    parser = argparse.ArgumentParser(description="Control the TV from a USB shortcut keyboard over HDMI-CEC.")
    parser.add_argument("--learn", action="store_true", help="also print key releases and the raw reports behind the centre button")
    args = parser.parse_args()

    if not shutil.which("cec-ctl"):
        sys.exit("cec-ctl is missing. Install it with: sudo apt install v4l-utils")
    if not os.path.exists(CEC_DEVICE):
        sys.exit(f"{CEC_DEVICE} not found. Is vc4-kms-v3d enabled in /boot/firmware/config.txt?")
    claim_cec_address()

    jobs: queue.Queue[tuple[str, float]] = queue.Queue()
    threading.Thread(target=sender, args=(jobs,), daemon=True).start()

    # Read every matching keyboard at once, each in its own thread, and pick up
    # ones plugged in later.
    readers: dict[str, threading.Thread] = {}
    waiting = False
    while True:
        readers = {device: t for device, t in readers.items() if t.is_alive()}
        paths = find_keyboards()
        if not paths and not readers and not waiting:
            log(f"waiting for a keyboard matching {KEYBOARD}")
        waiting = not paths and not readers
        for path in paths:
            device = os.path.realpath(path)
            if device not in readers:
                readers[device] = threading.Thread(
                    target=read_keys_until_gone, args=(path, jobs, args.learn), daemon=True
                )
                readers[device].start()
        time.sleep(2)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
