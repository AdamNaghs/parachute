"""Menu bar item (`parachute app`): what parachute is doing, Skydive time saved and billed, common settings.
OWNER: task T16. Pure functions build every string, check mark and settings change; run_menubar is thin AppKit glue."""
import re
import signal
import subprocess
import time
from dataclasses import replace
from pathlib import Path

from AppKit import (NSAlert, NSAlertFirstButtonReturn, NSApplication, NSApplicationActivationPolicyAccessory, NSButton,
                    NSImage, NSMakeRect, NSMenu, NSMenuItem, NSStatusBar, NSTextField, NSVariableStatusItemLength, NSView)
from Foundation import NSObject, NSRunLoop, NSRunLoopCommonModes, NSTimer

from parachute import config, ledger, settings, wake
from parachute.setup import ASK_LOGIN, CONFIRM, LOGIN_BOX, WELCOME_TITLE, outcome, ready_text, welcome_text

ERROR_S = 60  # the status line shows an error this long
RESTART_TO_FINISH = "Restart Parachute to finish setup"
_modal = 0  # our alerts open right now (the timer keeps ticking under runModal)
ICON = Path(__file__).parent / "assets" / "parachute.svg"
TIMING_LABELS = {
    "capture.end_silence_s": "Pause that ends a command",
    "capture.followup_wait_s": "Wait for a command after the wake word",
    "skydive.done_grace_s": "Hide Skydive after a task ends",
    "skydive.reply_linger_s": "Keep answers on screen",
}
DEBUG_LABEL = "Debug logging (records what you say)"
DEBUG_LOG = {True: "parachute: debug logging on (the log now records what you say)",
             False: "parachute: debug logging off"}  # constants: never any user text
CHOICES = {"skydive.busy_wake": ("listen", "queue"), "skydive.delivery": ("voice", "text"),
           "stt.language": ("en", ""), **settings.TIMINGS}
DELIVERY = {"voice": "Voice: Skydive hears your command (no install)",
            "text": "Typed: Parachute types it (needs the keyboard helper)",
            "unsigned": "Typed: Parachute types it (needs a signed build)"}  # disabled, like "Install needs a signed build"


def _get(cfg, key: str):
    section, name = key.split(".")
    return getattr(getattr(cfg, section), name)


def _error(status: dict, now: float) -> str | None:
    ts = status["last_error_ts"]
    return status["last_error"] if ts is not None and now - ts < ERROR_S else None


def status_line(status: dict, now: float, needs: list[str] = (), restart: bool = False) -> str:
    if status["state"] == "stopped":  # the listener thread died: never expires, never looks like "Listening"
        return f"Stopped: {(status['last_error'] or 'listener stopped')[:60]}. Choose Restart Parachute."
    if restart:  # Accessibility was granted, but this process couldn't relaunch itself to apply it
        return RESTART_TO_FINISH
    if needs:
        return f"Setup needed: {', '.join(needs)}"
    if status["state"] == "loading":
        return status["loading"]
    if status.get("notice"):  # e.g. "Say your command again after the chime": fixed text, while it applies
        return status["notice"]
    if err := _error(status, now):
        return f"Error: {err}"[:80]
    return {"paused": "Paused", "busy": "Skydive working…", "session": "Skydive session open"}.get(
        status["state"], f'Listening for "{status["wake_word"]}"')


def stats_line(label: str, b: dict) -> str:
    return f"{label}  {b['commands']} commands · saved {b['saved_min']:.1f} min · billed {b['billed_min']:.1f} min"


def view(status: dict, cfg, rep: dict, now: float, setup=None) -> dict:
    """Menu item key -> its title (str) or check mark (bool), None hides it; "dimmed" greys out the menu bar icon.
    Choice items are keyed "<setting>=<value>". setup: a parachute.setup.Setup for the Setup items."""
    return {
        "dimmed": status["state"] in ("paused", "stopped", "loading"),
        "status": status_line(status, now, setup.needs() if setup else (), bool(setup and setup.restart_hint)),
        "today": stats_line("Today:", rep["today"]),
        "week": stats_line("7 days:", rep["last 7 days"]),
        "outside": f"Skydive listening outside Parachute today: {rep['today']['outside_min']:.1f} min",
        "paused": status["state"] == "paused",
        "mic_busy": cfg.skydive.mic_while_busy == "on",
        "prewarm": cfg.skydive.prewarm,
        "app_vocab": cfg.stt.app_vocab,
        "guard": cfg.guard.enabled,
        "debug": cfg.log.debug,
        **{f"{key}={v}": _get(cfg, key) == v for key, values in CHOICES.items() for v in values},
        "wake": f'Wake word: "{cfg.wake.word}"…',
        **(setup.view() if setup else {}),
    }


def change(ctl, key: str, value) -> None:
    """Every live menu setting: write settings.json, then the controller re-reads it."""
    settings.save(key, value)
    ctl.apply_settings()


def save_and_restart(ctl, changes: dict) -> None:
    """Settings read at startup: one write (nothing if any value is bad), then restart, never after a failed save.
    Only for what needs it: a restart drops an open session and leaves a busy Skydive unwatched."""
    settings.save_many(changes)
    ctl.apply_settings()
    ctl.restart()


def set_wake_word(ctl, word_text: str, aliases_text: str, shown_aliases: str) -> None:
    """The one item that restarts: the spotter tokenizes the wake word and aliases only at startup."""
    save_and_restart(ctl, wake_changes(ctl.cfg.wake, word_text, aliases_text, shown_aliases))


def set_stop_phrases(ctl, text: str) -> None:
    change(ctl, "wake.stop_phrases", parse_list(text, "wake.stop_phrases"))


def set_words(ctl, text: str) -> None:
    text = text.strip()
    if not settings.VALID["stt.initial_prompt"](text):
        raise ValueError("Use up to 300 characters on one line.")
    change(ctl, "stt.initial_prompt", text)


def toggle_app_vocab(ctl) -> bool:
    on = not ctl.cfg.stt.app_vocab
    change(ctl, "stt.app_vocab", on)
    return on


def toggle_debug(ctl) -> None:
    on = not ctl.cfg.log.debug
    change(ctl, "log.debug", on)
    print(DEBUG_LOG[on], flush=True)


def toggle_mic_while_busy(ctl) -> None:
    change(ctl, "skydive.mic_while_busy", "off" if ctl.cfg.skydive.mic_while_busy == "on" else "on")


def parse_list(text: str, key: str) -> list[str]:
    """Comma-separated field -> list for wake.aliases / wake.stop_phrases: strip, drop empties and repeats.
    Raises ValueError naming the problem; the caller then saves nothing."""
    out = []
    for s in (p.strip() for p in text.split(",")):
        if s and s.casefold() not in [o.casefold() for o in out]:
            out.append(s)
    if bad := [s for s in out if not re.fullmatch(settings.PHRASE, s)]:
        raise ValueError(f'"{bad[0]}": use only letters, spaces and apostrophes, up to 30 characters.')
    if not settings.VALID[key](out):
        raise ValueError("Use at most 10, separated by commas." if out else "Keep at least one stop phrase.")
    return out


def wake_changes(w, word_text: str, aliases_text: str, shown_aliases: str) -> dict:
    """The wake word dialog's settings. A new word with the aliases field untouched drops the old word's
    aliases ("computer" must not keep waking a renamed parachute). Raises ValueError naming the problem."""
    word = word_text.strip()
    if not settings.VALID["wake.word"](word):
        raise ValueError("Use 1 to 20 letters and spaces for the wake word.")
    renamed = word.casefold() != w.word.casefold()
    aliases = [] if renamed and aliases_text == shown_aliases else parse_list(aliases_text, "wake.aliases")
    try:  # keyword_lines writes one line per word or alias that tokenizes, skips the rest, raises only if none do
        ok = len(wake.keyword_lines(replace(w, word=word, aliases=aliases)).splitlines()) == 1 + len(aliases)
    except ValueError:
        ok = False
    if not ok:
        raise ValueError("Parachute can't listen for that word or one of its aliases; try another spelling.")
    return {"wake.word": word, "wake.aliases": aliases}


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
            print(f"menubar: {type(e).__name__} in a menu action or refresh: {e}", flush=True)


class _Target(NSObject):
    """AppKit calls an object + selector; this one forwards to Python callables (menu item tag -> action)."""

    def act_(self, sender):
        _run(self.actions[sender.tag()])

    def tick_(self, timer):
        _run(self.refresh)


def _alert(text: str, info: str, view=None, buttons=()) -> bool:
    """Modal alert; True if its first button was pressed."""
    alert = NSAlert.alloc().init()
    alert.setMessageText_(text)
    alert.setInformativeText_(info)
    if view is not None:
        alert.setAccessoryView_(view)
    for b in buttons:
        alert.addButtonWithTitle_(b)
    NSApplication.sharedApplication().activateIgnoringOtherApps_(True)  # accessory apps' alerts open behind
    global _modal
    _modal += 1
    try:
        return alert.runModal() == NSAlertFirstButtonReturn
    finally:
        _modal -= 1


def _ask(text: str, info: str, *rows, button: str = "Save") -> list[str] | None:
    """Alert with a labelled text field per (label, value) row: the fields' text, or None on Cancel."""
    box = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, 300, 50 * len(rows)))
    fields = []
    for i, (label, value) in enumerate(rows):
        y = 50 * (len(rows) - 1 - i)
        caption = NSTextField.labelWithString_(label)
        caption.setFrame_(NSMakeRect(0, y + 28, 300, 18))
        field = NSTextField.alloc().initWithFrame_(NSMakeRect(0, y + 2, 300, 24))
        field.setStringValue_(value)
        box.addSubview_(caption)
        box.addSubview_(field)
        fields.append(field)
    if _alert(text, info, box, (button, "Cancel")):
        return [str(f.stringValue()) for f in fields]
    return None


def alert_already_running() -> None:
    """A second `parachute app` says so once, then exits."""
    _alert("Parachute is already running", "Find it in the menu bar.")


def _or_alert(title: str, action) -> None:
    """Run a dialog's save; a ValueError (bad input, nothing saved) becomes an alert naming the problem."""
    try:
        action()
    except ValueError as e:
        _alert(title, str(e))


def _confirm(job: str, action) -> None:
    title, text, button = CONFIRM[job]
    if _alert(title, text, buttons=(button, "Cancel")):
        action()


def _finished(setup) -> None:
    """The alert for an install/uninstall the setup thread finished (alerts belong on the main thread)."""
    done, setup.done = setup.done, None  # cleared first: the timer keeps ticking while the alert is up
    if done and (shown := outcome(*done)):
        title, text, button, open_args = shown
        if button is None:  # the guide's exit 2: System Settings opens first, the alert explains
            setup.sys.open(*open_args)
            _alert(title, text)
        elif _alert(title, text, buttons=(button, "OK")):
            setup.sys.open(*open_args)


def _checkbox(title: str):
    box = NSButton.checkboxWithTitle_target_action_(title, None, None)
    box.setState_(1)  # checked by default
    box.sizeToFit()
    return box


def typed_item(setup) -> tuple[str, bool]:
    """The Typed delivery item's label, and whether it's enabled: only a signed build can install the helper."""
    return (DELIVERY["text"], True) if setup.team else (DELIVERY["unsigned"], False)


def choose_typed(ctl, setup) -> None:
    """Typed delivery: at once if the helper answers (or in a dry run, which never types). Otherwise the install
    confirm, then the install; delivery becomes "text" only once that succeeds (_switch_when_installed)."""
    if setup.helper or not setup.check_helper:
        change(ctl, "skydive.delivery", "text")
    elif setup.job is None:
        _confirm("install", setup.install_for_typed)


def _switch_when_installed(ctl, setup) -> None:
    """Typed was chosen and its install just succeeded (setup thread): switch, here on the main thread."""
    if setup.switch_typed:
        setup.switch_typed = False
        change(ctl, "skydive.delivery", "text")


def _restart(ctl, setup, quit_) -> None:
    """Restart Parachute: in the app (not a dry run) a new process via open -n, so it also picks up permissions
    granted since launch; otherwise, or if that can't start, the same command again via exec."""
    if setup.can_relaunch and setup.sys.relaunch():
        quit_()
    else:
        ctl.restart()


def _guide(setup, word: str, quit_=None) -> None:
    """The first-run guide's next action (setup.step decides; signed app only). setup.do marks it done before any
    alert, so a tick while the alert is up never shows it twice. "relaunch" waits until no alert of ours is up."""
    action = setup.step()
    if action is None or action == "relaunch" and _modal:
        return
    setup.do(action)
    if action == "relaunch":
        if setup.relaunch_now():
            quit_()
        return
    if action == "welcome":
        box = _checkbox(LOGIN_BOX) if setup.login_question() else None
        set_up = _alert(WELCOME_TITLE, welcome_text(setup.welcome_items()), box, ("Set Up", "Later"))
        setup.answer_welcome(set_up, bool(box.state()) if box is not None else None)
    elif action == "ask_login":
        setup.answer_login(_alert(*ASK_LOGIN, buttons=("Open at Login", "Not Now")))
    elif action == "ready":
        _alert(*ready_text(word))


def _ask_wake_word(ctl) -> None:
    w = ctl.cfg.wake
    shown = ", ".join(w.aliases)
    got = _ask("Wake word", "Letters and spaces, up to 20. Takes effect after Parachute restarts.",
               ("Wake word", w.word), ("Also accept (comma-separated)", shown), button="Save and restart")
    if got:
        _or_alert("Wake word not changed", lambda: set_wake_word(ctl, *got, shown))


def _ask_stop_phrases(ctl) -> None:
    got = _ask("Stop phrases", "Say the wake word, then one of these, to stop Skydive.",
               ("Stop phrases (comma-separated)", ", ".join(ctl.cfg.wake.stop_phrases)))
    if got:
        _or_alert("Stop phrases not changed", lambda: set_stop_phrases(ctl, got[0]))


def _ask_words(ctl) -> None:
    got = _ask("Words to recognize", "Names and jargon Whisper should spell right, comma-separated.",
               ("Words", ctl.cfg.stt.initial_prompt))
    if got:
        _or_alert("Words not changed", lambda: set_words(ctl, got[0]))


def run_menubar(controller, config_path: str, setup) -> None:
    """Take over the main thread with NSApplication; the controller loop and setup's poller must already run in
    other threads."""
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

    def choice(menu, key, value, label):
        add(menu, f"{key}={value}", label, lambda: change(ctl, key, value))

    def app_vocab():
        if toggle_app_vocab(ctl):
            _alert("Learn installed app names", "It can make recognition worse (see README).")

    menu = NSMenu.alloc().init()
    menu.setAutoenablesItems_(False)
    sep = NSMenuItem.separatorItem
    add(menu, "status", "")
    add(menu, "ax", "", setup.allow_accessibility)  # the Setup items: shown only while something is missing
    add(menu, "mic", "", setup.allow_microphone)
    add(menu, "install", "", lambda: _confirm("install", setup.install))
    add(menu, "installing", "")
    add(menu, "unsigned", "")
    menu.addItem_(sep())
    for key in ("today", "week", "outside"):
        add(menu, key, "")
    menu.addItem_(sep())
    add(menu, "paused", "Pause listening", lambda: change(ctl, "paused", ctl.status()["state"] != "paused"))

    sub = submenu(menu, "Delivery")
    choice(sub, "skydive.delivery", "voice", DELIVERY["voice"])
    label, enabled = typed_item(setup)
    add(sub, "skydive.delivery=text", label, (lambda: choose_typed(ctl, setup)) if enabled else None)

    sub = submenu(menu, "Wake word")
    add(sub, "wake", "Wake word…", lambda: _ask_wake_word(ctl))
    add(sub, "stop", "Stop phrases…", lambda: _ask_stop_phrases(ctl))

    sub = submenu(menu, "While Skydive works")
    add(sub, "mic_busy", "Mic on while Skydive works", lambda: toggle_mic_while_busy(ctl))
    sub.addItem_(sep())
    add(sub, "busy_header", "When you say the wake word:")
    choice(sub, "skydive.busy_wake", "listen", "Turn on its mic (listen)")
    choice(sub, "skydive.busy_wake", "queue", "Queue my command")

    sub = submenu(menu, "Timing")
    for key, label in TIMING_LABELS.items():
        times = submenu(sub, label)
        for v in settings.TIMINGS[key]:
            choice(times, key, v, f"{v:g} s")

    sub = submenu(menu, "Speech recognition")
    choice(sub, "stt.language", "en", "English")
    choice(sub, "stt.language", "", "Detect automatically")
    sub.addItem_(sep())
    add(sub, "words", "Words to recognize…", lambda: _ask_words(ctl))
    add(sub, "app_vocab", "Learn installed app names", app_vocab)

    add(menu, "prewarm", "Open Skydive early (prewarm)",
        lambda: change(ctl, "skydive.prewarm", not ctl.cfg.skydive.prewarm))
    add(menu, "guard", "Mute Skydive if it listens on its own",
        lambda: change(ctl, "guard.enabled", not ctl.cfg.guard.enabled))
    add(menu, "login", "Open at login", lambda: _or_alert("Open at login not changed", setup.toggle_login))
    path = Path(config_path).resolve()
    add(menu, "edit", "Edit config.toml…", lambda: subprocess.Popen(["open", "-t", str(config.ensure_exists(path))]))
    add(menu, "log", "Show log", lambda: subprocess.Popen(["open", "-t", str(config.LOG)]))
    add(menu, "debug", DEBUG_LABEL, lambda: toggle_debug(ctl))
    menu.addItem_(sep())
    add(menu, "uninstall", "", lambda: _confirm("uninstall", setup.uninstall))
    add(menu, "uninstalling", "")
    add(menu, "restart", "Restart Parachute", lambda: _restart(ctl, setup, quit_))
    add(menu, "quit", "Quit Parachute", quit_)

    status_item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
    status_item.setMenu_(menu)
    icon = NSImage.alloc().initWithContentsOfFile_(str(ICON))  # the SVG loads natively; template = tinted per menu bar
    icon.setSize_((18, 18))
    icon.setTemplate_(True)
    icon.setAccessibilityDescription_("Parachute")
    status_item.button().setImage_(icon)

    def refresh():
        now = time.time()
        for key, value in view(ctl.status(), ctl.cfg, stats.get(now), now, setup).items():
            if key == "dimmed":
                status_item.button().setAppearsDisabled_(value)
                continue
            items[key].setHidden_(value is None)
            if isinstance(value, bool):
                items[key].setState_(int(value))
            elif value is not None:
                items[key].setTitle_(value)
        _finished(setup)
        _switch_when_installed(ctl, setup)
        _guide(setup, ctl.cfg.wake.word, quit_)

    target.refresh = refresh
    _run(refresh)
    timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(1.0, target, "tick:", None, True)
    NSRunLoop.currentRunLoop().addTimer_forMode_(timer, NSRunLoopCommonModes)  # common: keeps ticking with the menu open
    signal.signal(signal.SIGINT, quit_)  # Ctrl+C in the terminal; Python handlers run on the next tick
    app.run()
