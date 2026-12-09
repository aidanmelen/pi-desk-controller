#!/usr/bin/env python3
"""Run the input switch at login and whenever this machine comes back.

macOS has no launchd trigger for any of this, so the watcher sits in the
session and listens for three things:

  * the system waking from sleep
  * the screens waking, which is what a clamshell Mac driving an external
    display does instead of sleeping
  * the screen being unlocked

It adds no logic of its own: each event runs tv_switch_input, which still only
ever changes which input an already-on TV is showing.
"""

import time

from AppKit import NSWorkspace
from Foundation import NSDistributedNotificationCenter, NSObject
from PyObjCTools import AppHelper

import tv_switch_input as switcher

# The three events often arrive together; one switch per burst is enough.
QUIET_SECONDS = 10
last_run = 0.0


class WakeObserver(NSObject):
    def wokeUp_(self, notification) -> None:
        global last_run
        name = str(notification.name())
        if time.time() - last_run < QUIET_SECONDS:
            switcher.log(f"{name}: ignored, just ran")
            return
        last_run = time.time()
        switcher.log(f"{name}: claiming the TV")
        switcher.main()


def main() -> None:
    observer = WakeObserver.alloc().init()
    workspace = NSWorkspace.sharedWorkspace().notificationCenter()
    for name in ("NSWorkspaceDidWakeNotification", "NSWorkspaceScreensDidWakeNotification"):
        workspace.addObserver_selector_name_object_(observer, "wokeUp:", name, None)
    # Unlocking is posted on the distributed centre, not the workspace one.
    NSDistributedNotificationCenter.defaultCenter().addObserver_selector_name_object_(
        observer, "wokeUp:", "com.apple.screenIsUnlocked", None
    )
    switcher.main()  # claim the TV at login too
    switcher.log("watching for wake, screen wake and unlock")
    AppHelper.runConsoleEventLoop(installInterrupt=True)


if __name__ == "__main__":
    main()
