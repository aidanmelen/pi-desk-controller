# Point the TV at this machine

Whenever this machine comes back — login, waking from sleep, waking the screen,
unlocking — the TV is turned on if it is off and switched to this machine's
HDMI input. It never turns the TV off, and it does nothing when the TV is
already showing this machine.

It talks to `api.py` over HTTP, so this machine never pairs with the TV.

On macOS this runs as a small resident agent, because macOS has no launchd
trigger for waking. The agent listens for three notifications — system wake,
screen wake and screen unlock — with a ten second debounce, since they often
arrive together. Screen wake matters more than you would expect: a laptop
driving the TV as an external display goes into clamshell mode rather than
sleeping, so the system wake notification never fires.

On Linux it is a plain oneshot unit that runs at boot. Add a
`/usr/lib/systemd/system-sleep/` hook calling the same script if you want it on
resume too.

## Settings

Put these in an env file the service reads: `~/.config/samsungtv/client.env` on
macOS, `/etc/samsungtv/client.env` on Linux. Keep it mode 600.

```sh
TV_API=http://tv-pi.local:8000
TV_PIN=123456
TV_HDMI=1
```

`TV_API_KEY` too, if the API has one set. `TV_WAIT` (default 60) is how long to
keep retrying while the network comes up, and `TV_POWER_ON=0` leaves a sleeping
TV alone instead of waking it.

The script reads this file itself, so the service does not need a shell wrapper
— macOS would otherwise list the background item as "sh", which is both
confusing and easy to deny by mistake. `TV_ENV_FILE` overrides the location.

## macOS

```sh
cp examples/switch-input-on-start/com.samsung-tv-controller.switch-input.plist ~/Library/LaunchAgents/
$EDITOR ~/Library/LaunchAgents/com.samsung-tv-controller.switch-input.plist   # fix the two paths
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.samsung-tv-controller.switch-input.plist
cat /tmp/tv-switch-input.log
```

It claims the TV at login and then stays resident waiting for wake. To make it
run again on demand:

```sh
launchctl kickstart -k gui/$UID/com.samsung-tv-controller.switch-input
```

macOS lists it under System Settings > General > Login Items & Extensions, as
the Python interpreter it runs. It has to stay allowed there.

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
.venv/bin/python examples/switch-input-on-start/tv_switch_input.py
```

That performs one switch and exits, which is also what the Linux unit does.
`tv_wake_watch.py` is the macOS wrapper that runs it on each wake.
