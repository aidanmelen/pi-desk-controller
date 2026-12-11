#!/usr/bin/env python3
"""Control a Samsung TV over a direct Ethernet link using samsungtvws.

Installed as the `tv` command by `uv sync`; `python tv.py ...` works too.

Commands:
    tv info          show model, power state and MAC addresses (also a connection test)
    tv on            wake the TV with Wake-on-LAN
    tv off           turn the TV off (does nothing if it is already off)
    tv power-toggle  turn the TV off if it is on, on if it is off
    tv hdmi N        switch straight to HDMI input N (1-4)
    tv inputs        list the TV's inputs; * marks the current one
    tv toggle        switch between HDMI 1 and HDMI 2
    tv next-hdmi     step to the next source
    tv source        open the TV's input menu
    tv key KEY_NAME  send any remote key, e.g. KEY_VOLUP
    tv game-mode X   set Game Mode on or off, or toggle between them
    tv serve         read commands from stdin, one per line (used by keyboard.py)

TV_IP must be set to the TV's address; it is specific to your TV, so it has no default.
`on` also needs the TV's MAC address, which is remembered whenever the TV is seen on, or
can be set with TV_MAC. Other settings can be changed here or overridden with environment
variables.
"""

from __future__ import annotations

import argparse
import contextlib
import html
import io
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

try:
    from samsungtvws import SamsungTVWS
    from samsungtvws.exceptions import ConnectionFailure, UnauthorizedError
except ImportError:
    sys.exit('samsungtvws is missing. Install it with: pip install "samsungtvws[cli]"')

try:  # the TV uses a self-signed certificate, so skip the warning about it
    import urllib3

    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except ImportError:
    pass

# Required: the address you gave the TV. There is no sensible default, since it depends
# on your network. `tv info` is the quickest way to check that it answers.
TV_IP = os.environ.get("TV_IP", "")
# The TV's wired MAC address, needed only for `on`. Unset, the one last seen while the TV
# was on is used (MAC_FILE).
TV_MAC = os.environ.get("TV_MAC", "")
# Where to send the wake packet. The all-ones broadcast leaves by the default route, which
# is the wrong port for a TV cabled straight to this machine, so a link-local TV gets its
# own subnet's broadcast address instead.
BROADCAST = os.environ.get("TV_BROADCAST") or (
    "169.254.255.255" if TV_IP.startswith("169.254.") else "255.255.255.255"
)
# Set this to the macOS network port the TV is cabled to (e.g. en9) when a VPN would
# otherwise swallow the route. Empty means "use the routing table", which is usually right.
TV_IFACE = os.environ.get("TV_IFACE", "")
TOKEN_FILE = Path.home() / ".config" / "samsungtv" / "token"
MAC_FILE = Path.home() / ".config" / "samsungtv" / "mac"
# This TV ignores the direct KEY_HDMI1-4 keys, so `hdmi N` jumps to the TV source with
# KEY_TV and then presses "next source" (KEY_HDMI) this many times. Adjust if your
# source order is different.
HDMI_STEPS = {1: 1, 2: 2, 3: 3, 4: 4}
# Seconds to wait after each source change before pressing the next key.
STEP_DELAY = float(os.environ.get("TV_STEP_DELAY", "1.5"))
# Seconds between key presses when walking the settings menu.
MENU_DELAY = float(os.environ.get("TV_MENU_DELAY", "0.1"))
# Seconds to wait after a key that opens a menu, so the menu is there before the
# next arrow press. Arrows sent too soon land in the menu behind it.
MENU_OPEN_DELAY = float(os.environ.get("TV_MENU_OPEN_DELAY", "0.6"))
# The TV can't be asked what Game Mode is set to, so `game-mode toggle` remembers
# what it last set here.
GAME_MODE_FILE = Path.home() / ".config" / "samsungtv" / "game-mode"
# Menu > Advanced Features > Game Mode Settings > Game Mode, which opens a list of
# Auto, On and Off. Adjust if a firmware update moves the menu.
# Counts down from the row the menu opens on. A key with a number waits that many
# seconds after it instead of the usual delay: the first menu is ready quickly, but
# the Game Mode pages are slow, and a click sent too soon there is lost.
GAME_MODE_MENU_KEYS = (
    [("KEY_MENU", 0.3)]  # no KEY_EXIT first: with no menu open it can bring up the home screen
    + ["KEY_DOWN"] * 4 + ["KEY_ENTER"]         # Advanced Features
    + ["KEY_DOWN"] * 5 + [("KEY_ENTER", 1.0)]  # Game Mode Settings
    + [("KEY_ENTER", 0.8)]                     # Game Mode, the first item
)
# Two Downs reach Off, the bottom of the list, wherever the list opens; On is one
# above it. So neither depends on the current setting. (Auto only reacts to
# consoles, not PCs, which is why it is not offered.)
GAME_MODE_CHOICE_KEYS = {
    "off": ["KEY_DOWN", "KEY_DOWN"],
    "on": ["KEY_DOWN", "KEY_DOWN", "KEY_UP"],
}


def require_tv_ip() -> None:
    if not TV_IP:
        sys.exit(
            "Set TV_IP to the TV's address, e.g. TV_IP=192.168.1.50. The TV shows its "
            "address under Network > Network Status."
        )


def pin_traffic_to_interface(name: str) -> None:
    """Send this script's IPv4 traffic out one network port, whatever the routing table says.

    The always-on VPN routes 169.254.x.x into its tunnel. IP_BOUND_IF (macOS, no admin
    rights needed) makes the system use the dock's Ethernet port instead, the same thing
    `curl --interface en9` and `ping -b en9` do.
    """
    if not name or sys.platform != "darwin":
        return
    try:
        index = socket.if_nametoindex(name)
    except OSError:
        sys.exit(f"Network port {name} not found. Is the dock connected? (Set TV_IFACE to change it.)")
    bound_if = getattr(socket, "IP_BOUND_IF", 25)
    base = socket.socket

    class PinnedSocket(base):
        def __init__(self, family=-1, type=-1, proto=-1, fileno=None):
            super().__init__(family, type, proto, fileno)
            if fileno is None and self.family == socket.AF_INET:
                self.setsockopt(socket.IPPROTO_IP, bound_if, index)

    # samsungtvws, requests and wakeonlan all create sockets through socket.socket.
    socket.socket = PinnedSocket


def connect(timeout: float = 5) -> SamsungTVWS:
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    # Port 8002 is the secure port newer TVs require. The first connection shows an
    # Allow prompt on the TV and waits for an answer; the token is then saved so
    # later runs connect silently.
    if not TOKEN_FILE.exists():
        print("First connection: choose Allow on the TV (waiting up to 60 seconds)...", file=sys.stderr)
        timeout = 60
    return SamsungTVWS(
        host=TV_IP, port=8002, token_file=str(TOKEN_FILE), timeout=timeout, name="Mac"
    )


def device_info() -> dict | None:
    try:
        # The info endpoint needs no pairing, so this never triggers the Allow prompt.
        return SamsungTVWS(host=TV_IP, port=8002, timeout=3).rest_device_info().get("device", {})
    except Exception:
        return None  # unreachable: fully off, cable unplugged, or wrong address


def power_state() -> str | None:
    info = device_info()
    if info is None:
        return None
    return info.get("PowerState", "on")


def wired_mac_from_arp() -> str | None:
    try:  # Linux
        for line in Path("/proc/net/arp").read_text().splitlines()[1:]:
            fields = line.split()
            if fields[0] == TV_IP and fields[3] != "00:00:00:00:00:00":
                return fields[3]
        return None
    except OSError:
        pass
    try:  # macOS
        out = subprocess.run(["arp", "-n", TV_IP], capture_output=True, text=True).stdout
    except OSError:
        return None
    match = re.search(r" at ([0-9a-f:]{11,17}) ", out, re.IGNORECASE)
    return match.group(1) if match else None


def remember_mac() -> None:
    """Save the TV's MAC while it answers, since it can't be looked up once it is off."""
    mac = wired_mac_from_arp()
    if mac and not (MAC_FILE.exists() and MAC_FILE.read_text().strip() == mac):
        MAC_FILE.parent.mkdir(parents=True, exist_ok=True)
        MAC_FILE.write_text(mac + "\n")


def tv_mac() -> str:
    return TV_MAC or (MAC_FILE.read_text().strip() if MAC_FILE.exists() else "")


def send_wake_packet() -> None:
    try:
        import wakeonlan  # only needed for `on`
    except ImportError:
        sys.exit('wakeonlan is missing. Install it with: pip install "samsungtvws[cli]"')
    if hasattr(wakeonlan, "wake"):  # wakeonlan 4.x
        wakeonlan.wake(tv_mac(), host=BROADCAST)
    else:  # wakeonlan 3.x
        wakeonlan.send_magic_packet(tv_mac(), ip_address=BROADCAST)


def cmd_info(_args) -> None:
    info = device_info()
    if info is None:
        through = f" through {TV_IFACE}" if TV_IFACE else ""
        sys.exit(f"Can't reach the TV at {TV_IP}{through}. Check the cable and the TV's IP settings.")
    for label, key in [
        ("Name", "name"),
        ("Model", "modelName"),
        ("Power", "PowerState"),
        ("Network", "networkType"),
        ("Reported MAC", "wifiMac"),
    ]:
        print(f"{label + ':':14} {html.unescape(str(info.get(key, 'n/a')))}")
    wired = wired_mac_from_arp()
    if wired:
        print(f"{'Wired MAC:':14} {wired}")
        remember_mac()
        if TV_MAC and wired.lower() != TV_MAC.lower():
            print(f"Note: TV_MAC is {TV_MAC}. Set it to the wired MAC above so `on` works.")


def cmd_on(_args) -> None:
    if power_state() == "on":
        print("TV is already on.")
        return
    if not tv_mac():
        sys.exit(
            "The TV's MAC address isn't known yet; `on` sends the wake packet to it. "
            "Run `tv info` while the TV is on to save it, or set TV_MAC."
        )
    for _ in range(3):
        send_wake_packet()
        time.sleep(0.5)
    pressed_power = False
    for _ in range(20):
        state = power_state()
        if state == "on":
            print("TV is on.")
            return
        # Some models wake only as far as network standby; one power press finishes the job.
        if state == "standby" and not pressed_power:
            connect().send_key("KEY_POWER")
            pressed_power = True
        time.sleep(1)
    sys.exit("Sent the wake packets, but the TV didn't report that it's on.")


def cmd_off(_args) -> None:
    if power_state() != "on":
        print("TV is already off.")
        return
    remember_mac()  # for turning it back on
    connect().send_key("KEY_POWER")  # KEY_POWER toggles, so only send it when the TV is on
    print("TV turned off.")


# The TV's quick-settings channel, used by Samsung's own phone app. It can list the
# inputs and switch straight to one (launch.extsource), with no key presses.
BFF_CHANNEL = "com.samsung.tv.mobilebff"
BFF_EVENT = "/sec/tv/appdata/mobilebff"


DEBUG = bool(os.environ.get("TV_DEBUG"))


def bff_request(request: str, params: dict | None = None, timeout: float = 5) -> dict | None:
    """Send one request on the quick-settings channel; return the TV's answer, or None
    if the channel opened but the TV didn't answer in time."""
    import base64
    import ssl

    import websocket  # installed with samsungtvws

    name = base64.b64encode(b"Mac").decode()  # same client name the TV already allowed
    url = f"wss://{TV_IP}:8002/api/v2/channels/{BFF_CHANNEL}?name={name}"
    if TOKEN_FILE.exists():
        url += f"&token={TOKEN_FILE.read_text().strip()}"
    ws = websocket.create_connection(url, timeout=timeout, sslopt={"cert_reqs": ssl.CERT_NONE})
    try:
        while True:  # wait until the TV accepts the channel
            event = json.loads(ws.recv()).get("event")
            if event == "ms.channel.connect":
                break
            if event in ("ms.channel.unauthorized", "ms.channel.timeOut", "ms.error"):
                raise ConnectionFailure({"event": event})
        seq = str(int(time.time() * 1000))  # the TV echoes this back in its answer
        inner = {"version": "0.2", "id": request, "seqId": seq, "params": params or {}}
        if DEBUG:
            print(f"-> {inner}", file=sys.stderr)
        ws.send(json.dumps({
            "method": "ms.channel.emit",
            "params": {"event": BFF_EVENT, "to": "host", "data": json.dumps(inner)},
        }))
        try:
            while True:  # the TV also pushes unrelated updates; wait for our answer
                raw = ws.recv()
                if DEBUG:
                    print(f"<- {raw[:400]}", file=sys.stderr)
                message = json.loads(raw)
                if message.get("event") != BFF_EVENT:
                    continue
                data = message.get("data")
                if isinstance(data, str):
                    data = json.loads(data)
                if isinstance(data, dict) and str(data.get("seqId")) == seq:
                    return data
        except websocket.WebSocketTimeoutException:
            return None
    finally:
        ws.close()


def input_name(source_id: str) -> str:
    """HDMI1 for s/source.layer.hdmi@HDMI1 or s/source.layer.hdmi@HDMI1/1."""
    return source_id.rpartition("@")[2].partition("/")[0]


def list_inputs() -> list[dict]:
    response = (bff_request("get.extsources") or {}).get("response")
    return [s for s in response if isinstance(s, dict)] if isinstance(response, list) else []


def current_input() -> str | None:
    for source in list_inputs():
        if str(source.get("currentSource")).lower() == "true":
            return input_name(str(source.get("sourceId", "")))
    return None


def answered_ok(answer: dict | None) -> bool:
    response = (answer or {}).get("response")
    return isinstance(response, dict) and response.get("status") == "ok"


def wait_for_input(target: str, seconds: float = 4) -> bool:
    """True once the TV reports `target` as its current input."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        if current_input() == target:
            return True
        time.sleep(0.5)
    return False


def switch_input_directly(number: int) -> bool:
    target = f"HDMI{number}"
    # Switch even if the TV calls this input current: it still does while the home
    # screen is drawn over it.
    sources = list_inputs()
    matches = [s for s in sources if input_name(str(s.get("sourceId", ""))) == target]
    source_id = matches[0]["sourceId"] if matches else f"s/source.layer.hdmi@{target}"
    answer = bff_request("launch.extsource", {"requestId": source_id})
    # An "ok" answer means the TV took it. With no answer, check whether it switched anyway.
    if answered_ok(answer) or (answer is None and wait_for_input(target)):
        return True
    # Some TVs list their inputs only as home-screen tiles; open the tile instead.
    tiles = (bff_request("get.apptiles") or {}).get("response")
    for tile in tiles if isinstance(tiles, list) else []:
        tile_id = tile.get("appId") if isinstance(tile, dict) else None
        if isinstance(tile_id, str) and tile_id.startswith("s/source.layer.") and input_name(tile_id) == target:
            answer = bff_request("launch.app", {"requestId": tile_id})
            return answered_ok(answer) or (answer is None and wait_for_input(target))
    return False


def cmd_toggle(_args) -> None:
    """Switch between HDMI 1 and HDMI 2 (the Mac and the Linux PC)."""
    args = argparse.Namespace(number=2 if current_input() == "HDMI1" else 1)
    cmd_hdmi(args)


def cmd_inputs(_args) -> None:
    sources = list_inputs()
    if not sources:
        print("The TV didn't list any inputs on its quick-settings channel.")
        return
    for source in sources:
        marker = "*" if str(source.get("currentSource")).lower() == "true" else " "
        print(f"{marker} {input_name(str(source.get('sourceId', ''))):8} {source.get('title', '')}")


def cmd_hdmi(args) -> None:
    try:
        if switch_input_directly(args.number):
            return
        print("The TV refused the direct switch; stepping through sources instead.", file=sys.stderr)
    except Exception as e:  # channel missing on this firmware, or no answer
        print(f"Direct switch unavailable ({e}); stepping through sources instead.", file=sys.stderr)
    tv = connect()
    tv.send_key("KEY_TV", key_press_delay=STEP_DELAY)  # known starting point
    tv.send_key("KEY_HDMI", times=HDMI_STEPS[args.number], key_press_delay=STEP_DELAY)


def cmd_next_hdmi(_args) -> None:
    connect().send_key("KEY_HDMI")  # steps to the next source, TV included


def cmd_power_toggle(args) -> None:
    (cmd_off if power_state() == "on" else cmd_on)(args)


def cmd_source(_args) -> None:
    connect().send_key("KEY_SOURCE")


def cmd_key(args) -> None:
    connect().send_key(args.name)


def set_game_mode(mode: str) -> None:
    # Note the input being watched, to go back to it afterwards.
    sources = list_inputs()
    current = [s for s in sources if str(s.get("currentSource")).lower() == "true"]
    tv = connect()
    for key in GAME_MODE_MENU_KEYS + GAME_MODE_CHOICE_KEYS[mode] + [("KEY_ENTER", 0.1)]:
        # samsungtvws waits a whole second after each key unless told otherwise.
        if isinstance(key, tuple):
            key, delay = key
        else:
            delay = MENU_OPEN_DELAY if key == "KEY_ENTER" else MENU_DELAY
        tv.send_key(key, key_press_delay=delay)
    GAME_MODE_FILE.parent.mkdir(parents=True, exist_ok=True)
    GAME_MODE_FILE.write_text(mode + "\n")
    if current:
        # Straight from the menu to the input, without KEY_EXIT, which would bring up
        # the home screen first. The TV still calls this input current; launch it anyway.
        bff_request("launch.extsource", {"requestId": current[0]["sourceId"]})
    else:
        tv.send_key("KEY_EXIT", key_press_delay=MENU_DELAY)


def cmd_game_mode(args) -> None:
    mode = args.mode
    if mode == "toggle":
        last = GAME_MODE_FILE.read_text().strip() if GAME_MODE_FILE.exists() else "off"
        mode = "off" if last == "on" else "on"
    set_game_mode(mode)
    print(f"Game Mode set to {mode}.")


# Seconds between keys sent by `serve`, and how long it keeps one connection: it is
# reopened (about 0.1 s) after sitting idle, or when old, rather than risk the TV
# having quietly dropped it.
SERVE_KEY_DELAY = 0.03
SERVE_IDLE, SERVE_MAX_AGE = 5, 30


class KeySender:
    """Sends remote keys over one connection kept open between presses, so a spin of
    a volume dial doesn't reconnect for every click."""

    def __init__(self) -> None:
        self.tv: SamsungTVWS | None = None
        self.opened = self.used = 0.0

    def close(self) -> None:
        if self.tv:
            with contextlib.suppress(Exception):
                self.tv.close()
        self.tv = None

    def send(self, key: str) -> None:
        now = time.monotonic()
        if now - self.used > SERVE_IDLE or now - self.opened > SERVE_MAX_AGE:
            self.close()
        fresh = self.tv is None
        try:
            self._send(key)
        except (OSError, ConnectionFailure, websocket_error()):
            self.close()
            if fresh:
                raise
            self._send(key)  # the kept connection had gone; once more on a new one
        self.used = time.monotonic()

    def _send(self, key: str) -> None:
        if self.tv is None:
            tv = connect(timeout=2)
            tv.open()
            self.tv, self.opened = tv, time.monotonic()
            remember_mac()
        self.tv.send_key(key, key_press_delay=SERVE_KEY_DELAY)


def websocket_error() -> type[Exception]:
    import websocket  # installed with samsungtvws

    return websocket.WebSocketException


def cmd_serve(_args) -> None:
    """Run commands from stdin, one per line and written as on the command line
    ("key KEY_VOLUP", "hdmi 2"). Answers each with a line of JSON: ok, and message."""
    parser = build_parser()
    keys = KeySender()
    for line in sys.stdin:
        words = line.split()
        if not words:
            continue
        output = io.StringIO()
        ok = True
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            try:
                if words[0] == "key" and len(words) == 2:
                    keys.send(words[1])
                else:
                    args = parser.parse_args(words)
                    args.func(args)
            except SystemExit as e:
                ok = not e.code
                if isinstance(e.code, str):
                    print(e.code)
            except Exception as e:
                ok = False
                print(f"{type(e).__name__}: {e}")
        print(json.dumps({"ok": ok, "message": output.getvalue().strip()}), flush=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Control a Samsung TV over the network.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("info").set_defaults(func=cmd_info)
    sub.add_parser("on").set_defaults(func=cmd_on)
    sub.add_parser("off").set_defaults(func=cmd_off)
    sub.add_parser("power-toggle").set_defaults(func=cmd_power_toggle)
    sub.add_parser("serve").set_defaults(func=cmd_serve)
    hdmi = sub.add_parser("hdmi")
    hdmi.add_argument("number", type=int, choices=[1, 2, 3, 4])
    hdmi.set_defaults(func=cmd_hdmi)
    sub.add_parser("next-hdmi").set_defaults(func=cmd_next_hdmi)
    sub.add_parser("source").set_defaults(func=cmd_source)
    sub.add_parser("inputs").set_defaults(func=cmd_inputs)
    sub.add_parser("toggle").set_defaults(func=cmd_toggle)
    key = sub.add_parser("key")
    key.add_argument("name")
    key.set_defaults(func=cmd_key)
    game = sub.add_parser("game-mode")
    game.add_argument("mode", choices=["on", "off", "toggle"])
    game.set_defaults(func=cmd_game_mode)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    require_tv_ip()
    pin_traffic_to_interface(TV_IFACE)
    try:
        args.func(args)
    except UnauthorizedError:
        sys.exit(
            "The TV refused the connection. On the TV, open Device Connection Manager > Device List, "
            "delete or allow 'Mac', and try again."
        )
    except ConnectionFailure as e:
        if "timeOut" in str(e):
            sys.exit(
                "The TV's Allow prompt wasn't answered in time (about 30 seconds). Run the command "
                "again with the TV remote in hand and press Allow when 'Mac' appears."
            )
        raise


if __name__ == "__main__":
    main()
