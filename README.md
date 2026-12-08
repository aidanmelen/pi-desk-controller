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

The TV needs all four fields, even on a direct cable where some of them have
nothing real to point at. What this repo was tested against:

| Field       | Value            | Notes                                               |
| ----------- | ---------------- | --------------------------------------------------- |
| IP address  | `169.254.77.2`   | The `TV_IP` default. Any fixed address works.        |
| Subnet mask | `255.255.0.0`    | Matches the link-local range.                        |
| Gateway     | the host's address | No router on a direct link, so point it at the host. |
| DNS server  | the host's address | Same; the TV never needs real DNS for this.          |

Point `TV_IP` at whatever you chose. The host reaches a `169.254.x.x` TV over
whichever interface carries the `169.254.0.0/16` route — on a direct cable that
is the Ethernet port, which is what `TV_IFACE` pins traffic to on macOS.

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

Defaults live at the top of `tv.py` and can be overridden with environment
variables.

| Variable        | Default            | Meaning                                                      |
| --------------- | ------------------ | ------------------------------------------------------------ |
| `TV_IP`         | `169.254.77.2`     | The TV's address.                                             |
| `TV_MAC`        | `60:95:78:f4:3c:49`| The TV's wired MAC, needed only for `on`. `tv info` shows it. |
| `TV_BROADCAST`  | `169.254.255.255`  | Broadcast address for the Wake-on-LAN packet.                 |
| `TV_IFACE`      | `en9`              | Network port the TV cable is plugged into (macOS only).       |
| `TV_STEP_DELAY` | `1.5`              | Seconds between key presses when stepping through sources.    |
| `TV_DEBUG`      | unset              | Set to any value to print the quick-settings channel traffic. |
| `TV_API_KEY`    | unset              | API only: shared secret clients send as `X-API-Key`.          |
| `TV_PIN_IFACE`  | unset              | API only: set to `1` to pin sockets to `TV_IFACE` on macOS.   |

On macOS the script pins its IPv4 traffic to `TV_IFACE` with `IP_BOUND_IF`, so an
always-on VPN does not swallow the link-local route to the TV.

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
curl http://pi.local:8000/inputs
curl -X POST http://pi.local:8000/inputs/hdmi/2
curl -X POST http://pi.local:8000/key/KEY_VOLUP
```

Responses are JSON. Failures come back as `503` when the TV is unreachable,
`504` when it never reports itself on after the wake packets, `400` for a key
name that is not `KEY_SOMETHING`, `401` for a bad `X-API-Key`, and `422` for an
HDMI number outside 1-4.

The TV accepts one control connection at a time, so the app serialises requests
behind a lock. `POST /power/on` blocks for up to ~25 seconds while the TV boots.

Set `TV_API_KEY` to require a shared secret; clients then send it as the
`X-API-Key` header. Without it the API is open to anything that can reach the
port, so keep it on a trusted LAN.

`TV_PIN_IFACE=1` turns on the macOS `IP_BOUND_IF` pinning that `tv.py` always
does. Leave it off on the Pi: pinning every socket to one port would also pin
the server's own listening socket.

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
