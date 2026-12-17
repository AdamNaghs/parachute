"""Menu bar item (`parachute app`): what parachute is doing, Skydive time saved and billed, common settings.
OWNER: task T16. Pure functions build every string and check mark; run_menubar is thin AppKit glue."""
import signal
import subprocess
import time
from pathlib import Path

from AppKit import (NSAlert, NSAlertFirstButtonReturn, NSApplication, NSApplicationActivationPolicyAccessory,
                    NSImage, NSMakeRect, NSMenu, NSMenuItem, NSStatusBar, NSTextField, NSVariableStatusItemLength)
from Foundation import NSObject, NSRunLoop, NSRunLoopCommonModes, NSTimer

from parachute import ledger, settings

LINGERS = (0, 5, 10, 20)
ERROR_S = 60  # the status line shows an error this long
ICON = Path(__file__).parent / "assets" / "parachute.svg"


def _error(status: dict, now: float) -> str | None:
    ts = status["last_error_ts"]
    return status["last_error"] if ts is not None and now - ts < ERROR_S else None


def status_line(status: dict, now: float) -> str:
    if err := _error(status, now):
        return f"Error: {err}"[:80]
    return {"paused": "Paused", "busy": "Skydive working…", "session": "Skydive session open"}.get(
        status["state"], f'Listening for "{status["wake_word"]}"')


def stats_line(label: str, b: dict) -> str:
    return f"{label}  {b['commands']} commands · saved {b['saved_min']:.1f} min · billed {b['billed_min']:.1f} min"


def view(status: dict, cfg, rep: dict, now: float) -> dict:
    """Menu item key -> its title (str) or check mark (bool); "dimmed" greys out the menu bar icon."""
    sd = cfg.skydive
    return {
        "dimmed": status["state"] == "paused",
        "status": status_line(status, now),
        "today": stats_line("Today:", rep["today"]),
        "week": stats_line("7 days:", rep["last 7 days"]),
        "outside": f"Skydive listening outside parachute today: {rep['today']['outside_min']:.1f} min",
        "paused": status["state"] == "paused",
        "listen": sd.busy_wake == "listen",
        "queue": sd.busy_wake == "queue",
        "mic_busy": sd.mic_while_busy == "on",
        "prewarm": sd.prewarm,
        **{f"linger{n}": sd.reply_linger_s == n for n in LINGERS},
        "wake": f'Wake word: "{cfg.wake.word}"…',
    }


def change(ctl, key: str, value) -> None:
    """Every menu setting: write settings.json, then the controller re-reads it."""
    settings.save(key, value)
    ctl.apply_settings()


def toggle_mic_while_busy(ctl) -> None:
    change(ctl, "skydive.mic_while_busy", "off" if ctl.cfg.skydive.mic_while_busy == "on" else "on")


class Stats:
    """ledger.report, re-read at most every `every` s (the timer ticks each second)."""

    def __init__(self, path: str, every: float = 5.0):
        self.path, self.every, self.at, self.rep = path, every, None, None

    def get(self, now: float) -> dict:
        if self.at is None or now - self.at >= self.every:
            self.at = now  # set first: a bad ledger is retried every `every` s, not every tick
            self.rep = ledger.report(self.path, now)
        return self.rep


_last_err = None


def _run(fn) -> None:
    """An exception escaping a menu action or the timer would take the app down: log it (once) instead."""
    global _last_err
    try:
        fn()
    except Exception as e:
        if repr(e) != _last_err:
            _last_err = repr(e)
            print(f"menubar: {e!r}", flush=True)


class _Target(NSObject):
    """AppKit calls an object + selector; this one forwards to Python callables (menu item tag -> action)."""

    def act_(self, sender):
        _run(self.actions[sender.tag()])

    def tick_(self, timer):
        _run(self.refresh)


def _alert(text: str, info: str, field=None) -> bool:
    alert = NSAlert.alloc().init()
    alert.setMessageText_(text)
    alert.setInformativeText_(info)
    if field is not None:
        alert.setAccessoryView_(field)
        alert.addButtonWithTitle_("Save")
        alert.addButtonWithTitle_("Cancel")
    NSApplication.sharedApplication().activateIgnoringOtherApps_(True)  # accessory apps' alerts open behind
    return alert.runModal() == NSAlertFirstButtonReturn


def _ask_wake_word(ctl) -> None:
    field = NSTextField.alloc().initWithFrame_(NSMakeRect(0, 0, 220, 24))
    field.setStringValue_(ctl.cfg.wake.word)
    if _alert("Wake word", "Letters and spaces, up to 20. Takes effect after you restart parachute.", field):
        try:
            change(ctl, "wake.word", field.stringValue().strip())
        except ValueError:
            _alert("Wake word not changed", "Use 1 to 20 letters and spaces.")


def run_menubar(controller, config_path: str = "config.toml") -> None:
    """Take over the main thread with NSApplication; the controller loop must already run in another thread."""
    ctl, app = controller, NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)  # menu bar only, no Dock icon
    target, items, stats = _Target.alloc().init(), {}, Stats(ctl.cfg.log.ledger)
    target.actions = []

    def quit_(*_):
        ctl.shutdown()
        app.terminate_(None)

    def add(menu, key, label, action=None):
        item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(label, "act:" if action else None, "")
        item.setEnabled_(action is not None)
        if action:
            item.setTarget_(target)
            item.setTag_(len(target.actions))
            target.actions.append(action)
        menu.addItem_(item)
        items[key] = item
        return item

    def submenu(menu, label):
        sub = NSMenu.alloc().init()
        sub.setAutoenablesItems_(False)
        add(menu, label, label, None).setEnabled_(True)
        items[label].setSubmenu_(sub)
        return sub

    menu = NSMenu.alloc().init()
    menu.setAutoenablesItems_(False)
    sep = NSMenuItem.separatorItem
    add(menu, "status", "")
    menu.addItem_(sep())
    for key in ("today", "week", "outside"):
        add(menu, key, "")
    menu.addItem_(sep())
    add(menu, "paused", "Pause listening", lambda: change(ctl, "paused", ctl.status()["state"] != "paused"))
    busy = submenu(menu, "When Skydive is busy")
    add(busy, "listen", "Turn on its mic (listen)", lambda: change(ctl, "skydive.busy_wake", "listen"))
    add(busy, "queue", "Queue my command", lambda: change(ctl, "skydive.busy_wake", "queue"))
    add(menu, "mic_busy", "Mic on while Skydive works", lambda: toggle_mic_while_busy(ctl))
    add(menu, "prewarm", "Open Skydive early (prewarm)",
        lambda: change(ctl, "skydive.prewarm", not ctl.cfg.skydive.prewarm))
    linger = submenu(menu, "Keep answers on screen")
    for n in LINGERS:
        add(linger, f"linger{n}", f"{n} s", lambda n=n: change(ctl, "skydive.reply_linger_s", n))
    add(menu, "wake", "Wake word…", lambda: _ask_wake_word(ctl))
    path = str(Path(config_path).resolve())
    add(menu, "edit", "Edit config.toml…", lambda: subprocess.Popen(["open", "-t", path]))
    menu.addItem_(sep())
    add(menu, "restart", "Restart parachute", ctl.restart)
    add(menu, "quit", "Quit parachute", quit_)

    status_item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
    status_item.setMenu_(menu)
    icon = NSImage.alloc().initWithContentsOfFile_(str(ICON))  # the SVG loads natively; template = tinted per menu bar
    icon.setSize_((18, 18))
    icon.setTemplate_(True)
    icon.setAccessibilityDescription_("parachute")
    status_item.button().setImage_(icon)

    def refresh():
        now = time.time()
        for key, value in view(ctl.status(), ctl.cfg, stats.get(now), now).items():
            if key == "dimmed":
                status_item.button().setAppearsDisabled_(value)
            elif isinstance(value, bool):
                items[key].setState_(int(value))
            else:
                items[key].setTitle_(value)

    target.refresh = refresh
    _run(refresh)
    timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(1.0, target, "tick:", None, True)
    NSRunLoop.currentRunLoop().addTimer_forMode_(timer, NSRunLoopCommonModes)  # common: keeps ticking with the menu open
    signal.signal(signal.SIGINT, quit_)  # Ctrl+C in the terminal; Python handlers run on the next tick
    app.run()
