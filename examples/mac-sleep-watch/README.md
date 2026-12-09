# Mac sleep/wake example

Keeps the TV in step with a Mac that is plugged into one of its HDMI ports:

- **On sleep** the TV is turned off. By default only when the TV is actually
  showing this Mac, so a Linux box on another input is left alone.
- **On wake** the TV is turned on if it is off, and switched to this Mac's
  input if it is showing something else.

The Mac talks to `api.py` over HTTP, so it never pairs with the TV itself and
never needs the TV's address — only the API's.

## How it hears about sleep and wake

macOS posts `NSWorkspaceWillSleepNotification` and
`NSWorkspaceDidWakeNotification` to the session's workspace notification
centre. The watcher subscribes to both and otherwise sits idle in an event
loop. There is no launchd key for sleep and wake, which is why this runs as a
long-lived agent rather than an on-demand job.

Sleep notifications come with a deadline: macOS waits only a few seconds for
listeners before going to sleep anyway, so the sleep path uses short timeouts
and asks the API at most twice. Wake is the opposite problem — the
notification arrives before the network is back, so the watcher polls
`/health` for up to `TV_WAKE_GRACE` seconds before doing anything.

## Install

Install the extra that pulls in PyObjC, from the repository root:

```sh
uv sync --extra mac
```

Copy the agent into place and edit the two paths and the settings in it:

```sh
cp examples/mac-sleep-watch/com.samsung-tv-controller.sleep-watch.plist ~/Library/LaunchAgents/
$EDITOR ~/Library/LaunchAgents/com.samsung-tv-controller.sleep-watch.plist
```

`ProgramArguments` needs absolute paths to this repository's `.venv/bin/python`
and to `tv_sleep_watch.py`; launchd starts with a bare environment and will not
find them otherwise. Then load it:

```sh
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.samsung-tv-controller.sleep-watch.plist
launchctl print gui/$UID/com.samsung-tv-controller.sleep-watch | head
tail -f /tmp/tv-sleep-watch.log
```

Close the lid and open it again; the log shows what it decided and why.

To stop it:

```sh
launchctl bootout gui/$UID/com.samsung-tv-controller.sleep-watch
```

## Settings

All read from the environment, which for the agent means the
`EnvironmentVariables` block in the plist.

| Variable          | Default                 | Meaning                                                   |
| ----------------- | ----------------------- | --------------------------------------------------------- |
| `TV_API`          | `http://127.0.0.1:8000` | Base URL of the machine running `api.py`.                  |
| `TV_PIN`          | unset                   | Sent as `X-PIN`. Needed unless the API runs `TV_PIN=off`.  |
| `TV_API_KEY`      | unset                   | Sent as `X-API-Key`, if the API has one set.               |
| `TV_HDMI`         | `1`                     | The HDMI port this Mac is plugged into.                    |
| `TV_OFF_ON_SLEEP` | `if-mine`               | `always`, `if-mine`, or `never`.                           |
| `TV_WAKE_GRACE`   | `20`                    | Seconds to wait for the network after waking.              |

`if-mine` is the polite default for a shared TV. Use `always` when the TV is
yours alone, and `never` if you only want the input switching.

## Running it by hand

Useful for watching the log while you test:

```sh
TV_API=http://192.168.1.219:8000 TV_PIN=208109 TV_HDMI=1 \
  .venv/bin/python examples/mac-sleep-watch/tv_sleep_watch.py
```

It prints one line at startup and then one line per sleep or wake. Failures are
logged and swallowed: a TV that is unplugged or an API that is down never stops
the Mac from sleeping.
