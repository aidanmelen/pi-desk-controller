# pi-desk-controller

Control the things on a desk from one USB shortcut remote plugged into a
Raspberry Pi: a Samsung TV over HDMI-CEC and the local network, and a Logitech
Litra light over USB (see [Shortcut keyboard](#shortcut-keyboard)). The TV can
also be driven from the command line with
[`samsungtvws`](https://github.com/xchwarze/samsung-tv-ws-api), over the local
network or a direct Ethernet link.

The TV never needs internet access. That is the point of this project: the TV
stays off the internet, talks only to the host it is cabled to, and is driven
entirely from the local network — no Samsung account, no cloud round trip, no
phone app.

## TV setup

Tested on a Samsung S90H (QN55S90HAEXZA). Two things have to be set on the TV
itself before anything here works.

**1. Turn on IP control.** Network > Expert Settings > IP Remote, set to on.
This is what lets the TV accept the websocket connection these commands use.

**2. Give the TV a fixed address.** Go to Network > Network Settings > Wired.
While the TV runs its connection test, press **Cancel**. That lands on the
"Connection verification canceled" screen, which is the only place the manual
address fields are reachable. Choose **IP Settings** there and set the IP
address, subnet mask, gateway and DNS server to match the host the TV is
cabled to.

### What to put in those fields

The TV insists on all four, even where some have nothing real to point at.
Which values depend on how the TV is wired.

**TV on the same LAN as the host** (both plugged into the same router or
switch). Read the host's own settings and reuse them:

```sh
ipconfig getifaddr en0                              # macOS: host IP
ipconfig getoption en0 subnet_mask                  # macOS: subnet mask
route -n get default | awk '/gateway/{print $2}'    # macOS: gateway
hostname -I                                         # Linux/Pi: host IP
ip route | awk '/default/{print $3}'                # Linux/Pi: gateway
```

Give the TV a free address in that same subnet — same first three octets as
the host, a last octet nothing else uses and outside the router's DHCP pool.
With a host at `192.168.1.21/24` and a router at `192.168.1.1`, the TV might
take `192.168.1.50`, mask `255.255.255.0`, gateway `192.168.1.1`. For DNS, put
the host's address rather than the router's if you want the TV to have no path
off the LAN at all.

**TV cabled straight to the host**, with no router anywhere. Nothing hands out
addresses, so pick a link-local pair yourself and set both ends by hand: the
TV from the screen above, the host in its own network settings. Point the TV's
gateway and DNS at the host, since there is nothing else to point them at.
An example pair, nothing special about these numbers:

| Field       | TV             | Host           |
| ----------- | -------------- | -------------- |
| IP address  | `169.254.1.2`  | `169.254.1.1`  |
| Subnet mask | `255.255.0.0`  | `255.255.0.0`  |
| Gateway     | `169.254.1.1`  | —              |
| DNS server  | `169.254.1.1`  | —              |

Either way, set `TV_IP` to the address you gave the TV — it is the one setting
with no default, because only you know what you typed in. The TV itself shows
what it ended up with under Network > Network Status, which is also where to
look if the TV is already on your LAN and you only want to read its address
rather than change it. From the host, `arp -an | grep -i <tv-mac>` finds it
too, once something has talked to the TV.

The TV complains that it cannot reach the internet from this screen. That is
expected and does not stop anything here from working.

Confirm the TV answers with `uv run tv info` before going further; everything
else depends on it.

## Install

Managed with [uv](https://docs.astral.sh/uv/). It reads `.python-version`,
fetches Python 3.12 if needed, and creates `.venv` from the locked versions in
`uv.lock`.

```sh
uv sync
```

## Usage

```sh
uv run tv info          # model, power state and MAC addresses (also a connection test)
uv run tv on            # wake the TV with Wake-on-LAN
uv run tv off           # turn the TV off (does nothing if it is already off)
uv run tv hdmi N        # switch straight to HDMI input N (1-4)
uv run tv inputs        # list the TV's inputs; * marks the current one
uv run tv toggle        # switch between HDMI 1 and HDMI 2
uv run tv next-hdmi     # step to the next source
uv run tv source        # open the TV's input menu
uv run tv key KEY_NAME  # send any remote key, e.g. KEY_VOLUP
uv run tv game-mode on  # Game Mode on, off, or toggle between them
```

`game-mode` steps through the TV's settings menu (Menu > Advanced Features >
Game Mode Settings > Game Mode), since there is no remote key or API call for it:
Samsung's Game key only ever sets Auto, which reacts to consoles but not PCs. It
takes about eight seconds and the menu flashes up on screen; leaving the menu
lands on the home screen, so it then switches back to the input that was showing. The TV can't be
asked what Game Mode is set to, so `toggle` remembers the last setting in
`~/.config/samsungtv/game-mode`; if it gets out of step, run `on` or `off`
once. Change `GAME_MODE_MENU_KEYS` in `tv.py` if a firmware update moves the
menu.

`uv sync` also puts the `tv` command in `.venv/bin`, so `.venv/bin/tv info`
works without the `uv run` prefix.

The first command you run pops a permission prompt on the TV asking whether to
let the new device control it over the LAN. Pick **Allow** with the TV remote
and you are good to go — the pairing token is saved to
`~/.config/samsungtv/token` and every later run connects silently.

The prompt waits about 60 seconds and only appears for commands that control
the TV; `tv info` reads the unauthenticated info endpoint, so it answers
without pairing. If you ever need to redo the pairing, delete the token file
and, on the TV, remove the device under Device Connection Manager > Device
List.

## Configuration

`TV_IP` has no default — it is whatever address you gave the TV, so there is
nothing sensible to guess. The others are either universal or safe to leave
alone; set them at the top of `tv.py` or in the environment.

```sh
export TV_IP=192.168.1.50
uv run tv info
```

| Variable        | Default            | Meaning                                                      |
| --------------- | ------------------ | ------------------------------------------------------------ |
| `TV_IP`         | **required**       | The TV's address. Nothing runs without it.                    |
| `TV_MAC`        | **required for `on`** | The TV's wired MAC. `tv info` prints it.                   |
| `TV_BROADCAST`  | `255.255.255.255`  | Where the Wake-on-LAN packet goes.                            |
| `TV_IFACE`      | unset              | macOS only: pin traffic to this port, e.g. `en9`, past a VPN. |
| `TV_STEP_DELAY` | `1.5`              | Seconds between key presses when stepping through sources.    |
| `TV_DEBUG`      | unset              | Set to any value to print the quick-settings channel traffic. |
| `TV_MENU_DELAY` | `0.15`             | Seconds between arrow presses in the settings menu (`game-mode`). |
| `TV_MENU_OPEN_DELAY` | `0.8`         | Seconds to wait after a key that opens a menu, before the next press. |
| `TV_KEYBOARD`   | XP-Pen remote      | Keyboard only: input devices to read, a glob under `/dev/input/by-id/`; all matches are read. |
| `TV_CEC_DEVICE` | `/dev/cec0`        | Keyboard only: CEC device for the HDMI port the TV is on.     |
| `TV_CEC_NAME`   | `Raspberry Pi`     | Keyboard only: name the TV shows for the Pi.                  |
| `TV_UNASSIGNED_BUTTON` | `mute`      | Keyboard only: what the dial's centre button does; empty for nothing. |
| `TV_COMMAND`    | `.venv/bin/tv`     | Keyboard only: the `tv` command used for Game Mode.           |
| `TV_LIGHT_LUMENS` | `120`            | Keyboard only: brightness the light button turns a Litra on at (20-250). |
| `TV_PAUSE_SECONDS` | `5`             | Keyboard only: how long the pause button ignores TV commands. |

Set `TV_IFACE` on macOS if an always-on VPN swallows the route to the TV: the
script then pins its IPv4 traffic to that port with `IP_BOUND_IF`, the same
thing `curl --interface en9` does. Left unset, the routing table decides.

`hdmi N` first tries a direct switch over the TV's quick-settings channel
(`com.samsung.tv.mobilebff`, the one Samsung's phone app uses). If the firmware
refuses it, it falls back to `KEY_TV` plus `HDMI_STEPS[N]` presses of `KEY_HDMI`
— adjust `HDMI_STEPS` if your source order differs.

## Shortcut keyboard

`keyboard.py` turns a USB shortcut keyboard plugged into the Raspberry Pi into
a TV remote. It is set up for the XP-Pen ACK05 wireless shortcut remote, which
Linux lists as "Hanvon Ugee Shortcut Remote".

| Control             | Sends              | Does                          |
| ------------------- | ------------------ | ----------------------------- |
| Dial clockwise      | Ctrl + keypad +    | Volume up                     |
| Dial anticlockwise  | Ctrl + keypad -    | Volume down                   |
| Dial centre button  | nothing (see below) | Mute toggle                  |
| Button              | Ctrl + S           | Power: off if on, on if off   |
| Button              | Shift, alone       | Switch to HDMI 1              |
| Button              | Ctrl + O           | Switch to HDMI 2              |
| Button              | Ctrl, alone        | Switch to HDMI 3              |
| Button              | Ctrl + N           | Switch to HDMI 4              |
| Button              | Ctrl + Z           | Game Mode: on if off, off if on |
| Button              | Ctrl + Shift + Z   | Pause: stop all TV commands for 5 s |
| Button              | Space              | Litra light: on at 120 lm, or off |

The "Sends" column is what the remote sends out of the box, which is how
`keyboard.py` tells the buttons apart; reassigning them in XP-Pen's own
software changes it.

Power asks the TV whether it is on before sending standby or wake, which is
more reliable than CEC's own power-toggle button. The TV doesn't always answer
that over CEC, so when it stays silent the question goes over the network
instead, if `TV_IP` is set. Input switching announces the
chosen port's address as the active source, and the TV follows that whether or
not the device on that port speaks CEC.

It talks to the TV over HDMI-CEC through the HDMI cable the Pi already uses,
not over the network, so none of the TV setup above is needed for it: no
`TV_IP`, no IP Remote, no Allow prompt. The exceptions are Game Mode, which
CEC can't reach, and the `back` action (not on a button by default), which the
TV ignores over CEC in its own menus: they run `tv game-mode toggle` and
`tv key KEY_RETURN` over the network, so they need `TV_IP` set, the Pi paired with the TV, and `uv sync` run
next to `keyboard.py`. Back takes about a second that way.

The pause button is for when presses pile up or a Game Mode menu walk goes
wrong: it drops every TV command still waiting, stops the one running (the
menu walk halts where it is), and ignores TV buttons for the next 5 seconds.
The light button keeps working.

While `keyboard.py` is not running, the remote is just a keyboard, and its
buttons reach whatever window has focus. In a terminal the Game Mode button's
Ctrl + Z suspends the program running there (`fg` brings it back), and the
power button's Ctrl + S freezes the terminal's output (Ctrl + Q undoes it). Samsung calls CEC Anynet+, and it is on
by default. It uses only the Python standard library plus `cec-ctl`, which
ships with Raspberry Pi OS (`sudo apt install v4l-utils` elsewhere).

```sh
python3 keyboard.py           # run it
python3 keyboard.py --learn   # also print key releases and raw HID reports
```

While it runs it grabs the keyboard, so the keys reach only `keyboard.py` and
not the desktop; the dial sends Ctrl + keypad +/-, which would otherwise zoom
the window in focus. It reads every device matching `TV_KEYBOARD` at once, so
the remote works over its wireless receiver and its USB cable alike, and picks
up either when it is plugged in later. Unplugging the receiver is fine: it
waits for the keyboard to come back.

Every key press is printed as it arrives, to the millisecond, with the
command it triggers, and each command sent to the TV is printed with how long
it waited behind earlier ones and how long CEC took. To bind another button,
press it, and add the modifiers and key code it prints
(`pressed ctrl+keypad+ (code 78)`) to `BINDINGS` at the top of `keyboard.py`.
A button that sends a modifier on its own (`tapped left shift alone (code
42)`) is bound with no modifiers held, and acts when it is let go. `ACTIONS`
lists what a binding can do: volume, mute, back, power, `hdmi-1` to `hdmi-4`,
`game-mode` and `light-toggle`, plus `pause`;
`press()` sends any other TV remote button `cec-ctl` knows as a `ui-cmd`.

The dial's centre button has no key assigned in the remote, so Linux sees no
key press from it at all. The remote only sends an empty keyboard report on its
raw HID channel, and `keyboard.py` reads that channel to catch it: an empty
report that does not end a key press is the centre button.
`UNASSIGNED_BUTTON` (or `TV_UNASSIGNED_BUTTON`) sets what it does; empty turns
it off.

The user running it needs the `input` group to read the keyboard and the
`video` group for `/dev/cec0`. The default Raspberry Pi OS user has both. The
raw HID channel is root-only by default, so install the udev rule once to let
the `input` group read it too:

```sh
sudo cp deploy/70-xppen-shortcut-remote.rules /etc/udev/rules.d/
sudo udevadm control --reload && sudo udevadm trigger --subsystem-match=hidraw
```

Without it everything except the centre button still works.

The light button drives a Logitech Litra Glow (or Beam) plugged into the Pi by
USB, over its HID channel, which is also root-only by default. A Litra plugged
into the TV or a charger gets power but no commands. Install its rule too:

```sh
sudo cp deploy/71-logitech-litra.rules /etc/udev/rules.d/
sudo udevadm control --reload && sudo udevadm trigger --subsystem-match=hidraw
```

The light can't be asked whether it is on, so the button remembers what it
last did, starting from off; after switching the light by hand, one extra
press brings it back in step.

### Run it as a service on the Pi

```sh
sudo rsync -a --exclude .venv ./ /opt/pi-desk-controller/
(cd /opt/pi-desk-controller && sudo uv sync)  # the `tv` command, for Game Mode
sudo cp deploy/70-xppen-shortcut-remote.rules deploy/71-logitech-litra.rules /etc/udev/rules.d/
sudo udevadm control --reload && sudo udevadm trigger --subsystem-match=hidraw
sudo cp deploy/pi-desk-controller.service /etc/systemd/system/
sudo systemctl enable --now pi-desk-controller
journalctl -u pi-desk-controller -f
```

Change `User=` in the unit if the Pi's user is not `pi`, and set `TV_IP` in it
for the Game Mode button. The pairing token is read from that user's
`~/.config/samsungtv/token`.
