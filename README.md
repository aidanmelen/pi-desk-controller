# samsung-tv-controller

Control a Samsung TV over the local network (or a direct Ethernet link) with
[`samsungtvws`](https://github.com/xchwarze/samsung-tv-ws-api).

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
```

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
| `TV_API_KEY`    | unset              | API only: shared secret clients send as `X-API-Key`.          |
| `TV_PIN`        | generated          | API only: PIN clients send as `X-PIN`. `off` disables it.     |
| `TV_PIN_MAX_FAILURES` | `5`          | API only: bad attempts from one address before a lockout.     |
| `TV_PIN_LOCKOUT_SECONDS` | `300`     | API only: how long that lockout lasts.                        |
| `TV_PIN_IFACE`  | unset              | API only: set to `1` to pin sockets to `TV_IFACE` on macOS.   |

Set `TV_IFACE` on macOS if an always-on VPN swallows the route to the TV: the
script then pins its IPv4 traffic to that port with `IP_BOUND_IF`, the same
thing `curl --interface en9` does. Left unset, the routing table decides.

`hdmi N` first tries a direct switch over the TV's quick-settings channel
(`com.samsung.tv.mobilebff`, the one Samsung's phone app uses). If the firmware
refuses it, it falls back to `KEY_TV` plus `HDMI_STEPS[N]` presses of `KEY_HDMI`
— adjust `HDMI_STEPS` if your source order differs.

## HTTP API

`api.py` is a FastAPI app wrapping the same functions, meant to run on a
Raspberry Pi that reaches the TV over LAN. The machines plugged into the TV's
HDMI ports then control it over HTTP instead of needing their own pairing.

```sh
uv run uvicorn api:app --host 0.0.0.0 --port 8000
```

Interactive docs live at `/docs`.

| Method | Path                 | Does                                             |
| ------ | -------------------- | ------------------------------------------------ |
| GET    | `/health`            | Liveness check; does not touch the TV.            |
| GET    | `/info`              | Model, power state, MAC addresses.                |
| GET    | `/power`             | Current power state.                              |
| POST   | `/power/on`          | Wake-on-LAN, then wait for the TV to report `on`. |
| POST   | `/power/off`         | Turn the TV off.                                  |
| GET    | `/inputs`            | List inputs, flagging the current one.            |
| GET    | `/inputs/current`    | The input the TV is showing.                      |
| POST   | `/inputs/hdmi/{1-4}` | Switch to that HDMI input.                        |
| POST   | `/inputs/toggle`     | Switch between HDMI 1 and HDMI 2.                 |
| POST   | `/inputs/next`       | Step to the next source.                          |
| POST   | `/source`            | Open the TV's input menu.                         |
| POST   | `/key/{KEY_NAME}`    | Send any remote key, e.g. `KEY_VOLUP`.            |

```sh
curl -H "X-PIN: $TV_PIN" http://pi.local:8000/inputs
curl -H "X-PIN: $TV_PIN" -X POST http://pi.local:8000/inputs/hdmi/2
curl -H "X-PIN: $TV_PIN" -X POST http://pi.local:8000/key/KEY_VOLUP
```

Responses are JSON. Failures come back as `503` when the TV is unreachable,
`502` when the TV refuses or rejects the connection, `504` when it never
reports itself on after the wake packets or never answers its own Allow
prompt, `400` for a key name that is not `KEY_SOMETHING`, `401` for bad
credentials, `429` while an address is locked out, and `422` for an HDMI
number outside 1-4.

The TV accepts one control connection at a time, so the app serialises requests
behind a lock. `POST /power/on` blocks for up to ~25 seconds while the TV boots.

### Authentication

Every endpoint except `/health` is authenticated. Two credentials, checked
independently; whichever ones are configured must *all* match.

**PIN, on by default.** On first start the server generates a six-digit PIN,
saves it to `~/.config/samsungtv/api_pin`, and prints it once:

```
Generated API PIN 123456, saved to /home/pi/.config/samsungtv/api_pin. Send it as the X-PIN header.
```

It is reused across restarts, so clients keep working. Set `TV_PIN` to choose
your own, or `TV_PIN=off` to drop the check. Because six digits are guessable,
an address that fails `TV_PIN_MAX_FAILURES` times in a row is locked out for
`TV_PIN_LOCKOUT_SECONDS` and gets `429` with a `Retry-After` header until it
expires — correct credentials included.

**API key, optional.** Set `TV_API_KEY` and clients must also send `X-API-Key`.
Use it for machine clients, where a long random string is easier to keep in a
systemd unit than a PIN is to type.

```sh
export TV_API_KEY=...        # same name the server uses, to avoid mixing it up
curl -H "X-PIN: $TV_PIN" -H "X-API-Key: $TV_API_KEY" http://pi.local:8000/inputs
```

Both credentials are compared with `secrets.compare_digest`, so a wrong guess
takes the same time as a right one. They still cross the LAN in cleartext over
plain HTTP, so this stops other devices on your network, not someone
positioned on the wire. The `X-PIN` header is unrelated to the TV's own Allow
pairing, which lives in `~/.config/samsungtv/token`.

`TV_PIN_IFACE=1` turns on the macOS `IP_BOUND_IF` pinning that `tv.py` always
does. Leave it off on the Pi: pinning every socket to one port would also pin
the server's own listening socket.

### Claiming the TV on startup

`examples/switch-input-on-start/` is a worked example of a client: a one-shot
that runs when a machine starts and, if the TV is on and showing something
else, switches it to that machine's HDMI input. It never turns the TV on or
off. Ships as a launchd agent for macOS and a systemd unit for Linux, both
reading the same env file, and talks to this API over HTTP so the machine
never pairs with the TV itself. See the README in that directory.

### Run it as a service on the Pi

```sh
sudo rsync -a --exclude .venv ./ /opt/samsung-tv-controller/
cd /opt/samsung-tv-controller && sudo uv sync --frozen
sudo cp deploy/samsung-tv-api.service /etc/systemd/system/
sudo systemctl enable --now samsung-tv-api
```

`--frozen` installs exactly what `uv.lock` records, so the Pi runs the versions
you tested here. The unit starts `.venv/bin/uvicorn` directly and does not need
`uv` on its PATH.

Edit the unit's `Environment=` lines for your TV's IP and MAC first. The very
first request that controls the TV shows an Allow prompt on the TV itself —
accept it with the remote within 60 seconds, and the token is saved under the
service user's `~/.config/samsungtv/token` for every later request.
