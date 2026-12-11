#!/usr/bin/env python3
"""Drive the TV from a USB shortcut keyboard plugged into the Raspberry Pi.

Built for the XP-Pen ACK05 wireless shortcut remote (it shows up as
"Hanvon Ugee Shortcut Remote"), but any keyboard works: point KEYBOARD at it
and change BINDINGS.

The TV is controlled over the network with tv.py, so TV_IP must be set and this
machine paired with the TV (see the README). When the network doesn't work,
volume, mute, power and inputs fall back to HDMI-CEC, if Anynet+ is on on the TV.

    python keyboard.py           run, sending each bound key to the TV
    python keyboard.py --learn   also print key releases and raw HID reports

Every key press is printed with the time to the millisecond, and so is every
command sent to the TV, with how long it waited, how long it took and whether it
failed.

The keyboard is grabbed while this runs, so its keys reach only this program
and not the desktop (the dial sends Ctrl + keypad +/-, which would otherwise
zoom whatever window has focus). Unplugging the receiver is fine: it waits for
the keyboard to come back.

Needs read access to /dev/input (the `input` group), and to the CEC
device (the `video` group) for the fallback. The dial's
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
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable

# Which input device to read. A glob, so it survives the receiver being moved
# to another USB port.
KEYBOARD = os.environ.get(
    "TV_KEYBOARD", "/dev/input/by-id/usb-Hanvon_Ugee_Shortcut_Remote*-event-kbd"
)
# The fallback: the Pi's CEC adapter for the HDMI port the TV is on. /dev/cec0 is
# HDMI 0, the port next to the USB-C power socket. Set to "" for no fallback.
CEC_DEVICE = os.environ.get("TV_CEC_DEVICE", "/dev/cec0")
# The name the Pi shows under the TV's connected devices while using CEC.
CEC_NAME = os.environ.get("TV_CEC_NAME", "Raspberry Pi")

# Linux key codes, from linux/input-event-codes.h.
KEY_LEFTCTRL, KEY_RIGHTCTRL = 29, 97
KEY_LEFTSHIFT, KEY_RIGHTSHIFT = 42, 54
KEY_LEFTALT, KEY_RIGHTALT = 56, 100
KEY_LEFTMETA, KEY_RIGHTMETA = 125, 126
KEY_KPMINUS, KEY_KPPLUS = 74, 78
KEY_O, KEY_S, KEY_N, KEY_Z, KEY_SPACE, KEY_F5 = 24, 31, 49, 44, 57, 63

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
    (frozenset({"ctrl"}), KEY_N): "hdmi-2",
    (frozenset(), KEY_F5): "hdmi-4",
    (frozenset({"ctrl"}), KEY_O): "pause",  # stop all TV commands for a moment
    (frozenset(), KEY_SPACE): "light-toggle",
    # A modifier on its own, tapped and let go with no other key, is bound with
    # no modifiers held: (frozenset(), KEY_LEFTCTRL). It acts on release.
    (frozenset(), KEY_LEFTSHIFT): "game-mode",
    (frozenset(), KEY_LEFTCTRL): "hdmi-1",
    (frozenset(), KEY_LEFTALT): "hdmi-3",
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
    KEY_KPPLUS: "keypad+", KEY_KPMINUS: "keypad-", KEY_O: "O", KEY_S: "S", KEY_N: "N", KEY_Z: "Z", KEY_SPACE: "space", KEY_F5: "F5",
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


# The `tv` command (tv.py), which reaches the TV over the network. `tv serve` is kept
# running and fed one command per line, so a key press doesn't wait for Python to
# start or for a new connection.
TV_COMMAND = os.environ.get(
    "TV_COMMAND", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".venv", "bin", "tv")
)


tv_server: subprocess.Popen[str] | None = None
tv_busy = False  # a command is running now, for pause() to stop
tv_stopped = False  # the last command was cut short by pause(), so don't fall back


def start_tv_server() -> subprocess.Popen[str] | None:
    """The running `tv serve`, started if it isn't."""
    global tv_server
    if tv_server and tv_server.poll() is None:
        return tv_server
    command = TV_COMMAND if os.path.exists(TV_COMMAND) else shutil.which("tv")
    if not command:
        log(f"can't reach the TV: {TV_COMMAND} not found. Run `uv sync` here.")
        return None
    tv_server = subprocess.Popen(
        [command, "serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    return tv_server


def tv_command(*args: str) -> bool:
    """Run one `tv` command and wait for it. True if it worked."""
    global tv_busy, tv_stopped
    tv_stopped = False
    server = start_tv_server()
    if not server:
        return False
    tv_busy = True
    try:
        server.stdin.write(" ".join(args) + "\n")
        server.stdin.flush()
        reply = server.stdout.readline()
    except OSError:
        reply = ""
    finally:
        tv_busy = False
    if not reply:
        server.wait()
        tv_stopped = time.monotonic() < paused_until
        log(f"  tv {' '.join(args)} stopped part way")
        return False
    answer = json.loads(reply)
    if answer["message"]:
        log(f"  {answer['message'][:200]}")
    return answer["ok"]


lan_down_until = 0.0  # don't check the network again before this


def lan_up() -> bool:
    """Whether the TV answers on the network. A "no" is trusted for a few seconds, so
    a spin of the dial doesn't wait for the check on every click."""
    global lan_down_until
    if time.monotonic() < lan_down_until:
        return False
    try:
        socket.create_connection((os.environ.get("TV_IP", ""), 8002), timeout=0.5).close()
        return True
    except OSError:
        lan_down_until = time.monotonic() + 5
        log("  the TV doesn't answer on the network")
        return False


# The Pi registers on the CEC bus only for as long as it is falling back to it, so
# that CEC and the network don't both drive the TV.
cec_claimed = False


def cec(*args: str) -> str | None:
    """Run cec-ctl; return what it printed, or None if it failed or the TV didn't
    acknowledge (which cec-ctl itself doesn't count as failing)."""
    try:
        result = subprocess.run(
            ["cec-ctl", "-d", CEC_DEVICE, "--skip-info", *args],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"  CEC: {e}")
        return None
    output = result.stdout + result.stderr
    if result.returncode != 0:
        log(f"  CEC: {output.strip()[:200]}")
        return None
    if "Not Acknowledged" in output:
        log("  CEC: the TV didn't acknowledge. Is Anynet+ on?")
        return None
    return output


def cec_claim() -> None:
    global cec_claimed
    if not cec_claimed:
        cec_claimed = cec("--playback", "--osd-name", CEC_NAME) is not None


def cec_release() -> None:
    global cec_claimed
    if cec_claimed:
        cec("--clear")
        cec_claimed = False


def cec_press(button: str) -> bool:
    """Press and release a remote button, by cec-ctl's name for it."""
    return cec("--to", "0", "--user-control-pressed", f"ui-cmd={button}", "--user-control-released") is not None


def cec_hdmi(port: int) -> bool:
    """Announce input `port` as the active source, which the TV follows. That is a
    broadcast nobody has to acknowledge, so check first that the TV is listening."""
    if cec("--to", "0", "--poll") is None:
        return False
    return cec("--active-source", f"phys-addr={port}.0.0.0") is not None


def cec_power_toggle() -> bool:
    match = re.search(r"pwr-state: .*\(0x(\w+)\)", cec("--to", "0", "--give-device-power-status") or "")
    if not match:
        return False  # not knowing, don't guess
    # 0x00 is on and 0x02 is on its way on; 0x01 standby, 0x03 on its way to standby.
    on = match.group(1) in ("00", "02")
    return cec("--to", "0", "--standby" if on else "--image-view-on") is not None


def tv_action(args: list[str], fallback: Callable[[], bool]) -> bool:
    """Run a `tv` command over the network, or `fallback` over CEC if that fails."""
    up = lan_up()
    if up:
        if tv_command(*args):
            cec_release()
            return True
        if tv_stopped:
            return False
    if CEC_DEVICE:
        log("  trying CEC instead")
        cec_claim()
        if fallback():
            return True
    # A TV that is fully off doesn't answer, but Wake-on-LAN may still turn it on.
    return not up and args == ["power-toggle"] and tv_command(*args)


# A Logitech Litra Glow (or Beam) plugged into the Pi, driven over its USB HID channel.
# Needs deploy/71-logitech-litra.rules so the input group can write to it.
LIGHT_LUMENS = int(os.environ.get("TV_LIGHT_LUMENS", "105"))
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


def light_toggle() -> bool:
    """Turn the Litra on at LIGHT_LUMENS if it was off, off if it was on."""
    global light_on
    device = litra_device()
    if not device:
        log("  no Litra light plugged in")
        return False
    try:
        if light_on:
            litra_send(device, 0x1C, 0x00)  # power off
        else:
            litra_send(device, 0x1C, 0x01)  # power on
            litra_send(device, 0x4C, 0x00, max(20, min(250, LIGHT_LUMENS)))  # brightness
    except PermissionError:
        log(f"  no permission to write {device}. Install deploy/71-logitech-litra.rules.")
        return False
    light_on = not light_on
    log(f"  light {'on' if light_on else 'off'}")
    return True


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
    server = tv_server
    if tv_busy and server:
        server.kill()  # the next command starts a new one
    log(f"  paused TV commands for {PAUSE_SECONDS:g} s; dropped {dropped} waiting")


def submit(jobs: queue.Queue[tuple[str, float]], action: str) -> None:
    """Queue an action for the sender. Pause acts at once, so it can stop what is queued."""
    if action == "pause":
        pause(jobs)
    else:
        jobs.put((action, time.monotonic()))


# What each action does, returning whether it worked. Bind keys to these names in BINDINGS.
ACTIONS = {
    "volume-up": lambda: tv_action(["key", "KEY_VOLUP"], lambda: cec_press("volume-up")),
    "volume-down": lambda: tv_action(["key", "KEY_VOLDOWN"], lambda: cec_press("volume-down")),
    "mute": lambda: tv_action(["key", "KEY_MUTE"], lambda: cec_press("mute")),  # toggles: press again to unmute
    "back": lambda: tv_command("key", "KEY_RETURN"),
    "power-toggle": lambda: tv_action(["power-toggle"], cec_power_toggle),
    **{
        f"hdmi-{n}": (lambda n=n: tv_action(["hdmi", str(n)], lambda: cec_hdmi(n)))
        for n in (1, 2, 3, 4)
    },
    # Back and Game Mode have no CEC fallback: the TV ignores CEC in its own menus.
    # Switches between On and Off, through the TV's settings menu.
    "game-mode": lambda: tv_command("game-mode", "toggle"),
    "light-toggle": light_toggle,  # Litra on at LIGHT_LUMENS, or off
    # "pause" is not here: submit() handles it as soon as it is pressed.
}
# Volume presses stuck this many seconds behind a slow command (or a TV that isn't
# answering) are dropped, rather than moving the volume long after the dial stopped.
STALE_SECONDS = 2
DROP_WHEN_STALE = {"volume-up", "volume-down", "mute"}


def sender(jobs: queue.Queue[tuple[str, float]]) -> None:
    """Send commands one at a time, in order, without holding up the reader.
    A fast spin of the dial queues several and they go out back to back."""
    while True:
        action, queued_at = jobs.get()
        started = time.monotonic()
        if started < paused_until and action not in NOT_PAUSED:
            log(f"  skipped {action}: paused for {paused_until - started:.1f} s more")
            continue
        if action in DROP_WHEN_STALE and started - queued_at > STALE_SECONDS:
            log(f"  skipped {action}: pressed {started - queued_at:.1f} s ago")
            continue
        ok = ACTIONS[action]()
        done = time.monotonic()
        log(
            f"  {'did' if ok else 'FAILED'} {action}: waited {(started - queued_at) * 1000:.0f} ms behind "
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
    parser = argparse.ArgumentParser(description="Control the TV from a USB shortcut keyboard over the network.")
    parser.add_argument("--learn", action="store_true", help="also print key releases and the raw reports behind the centre button")
    args = parser.parse_args()

    if not os.environ.get("TV_IP"):
        sys.exit("Set TV_IP to the TV's address, e.g. TV_IP=192.168.1.50.")
    start_tv_server()  # now, so the first press doesn't wait for it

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
