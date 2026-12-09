# Switch the TV to this machine on startup

One command, run once when the machine starts: if the TV is on and showing
something else, it switches to this machine's HDMI input. It never turns the
TV on or off — a TV that is off is left off.

It talks to `api.py` over HTTP, so this machine never pairs with the TV.

## Settings

Put these in an env file the service reads: `~/.config/samsungtv/client.env` on
macOS, `/etc/samsungtv/client.env` on Linux. Keep it mode 600.

```sh
TV_API=http://tv-pi.local:8000
TV_PIN=123456
TV_HDMI=1
```

`TV_API_KEY` too, if the API has one set. `TV_WAIT` (default 60) is how long to
keep retrying while the network comes up.

## macOS

```sh
cp examples/switch-input-on-start/com.samsung-tv-controller.switch-input.plist ~/Library/LaunchAgents/
$EDITOR ~/Library/LaunchAgents/com.samsung-tv-controller.switch-input.plist   # fix the two paths
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.samsung-tv-controller.switch-input.plist
cat /tmp/tv-switch-input.log
```

It runs at login and exits. To run it again without logging out:

```sh
launchctl kickstart gui/$UID/com.samsung-tv-controller.switch-input
```

## Linux

```sh
sudo cp examples/switch-input-on-start/tv-switch-input.service /etc/systemd/system/
sudo systemctl enable --now tv-switch-input
journalctl -u tv-switch-input
```

Adjust the paths in the unit if the repository is not at
`/opt/samsung-tv-controller`.

## Running it by hand

```sh
set -a && . ~/.config/samsungtv/client.env && set +a
.venv/bin/python examples/switch-input-on-start/tv_switch_input.py
```
