"""Menu bar item (`parachute app`): status, usage, the switches people use often; the rest is in Settings (⌘,).
OWNER: tasks T16, G2. Pure functions build every string and check mark; run_menubar is thin AppKit glue."""
import re
import signal
import subprocess
import time
from dataclasses import replace
from pathlib import Path

from AppKit import (NSAlert, NSAlertFirstButtonReturn, NSApplication, NSApplicationActivationPolicyAccessory, NSColor,
                    NSFont, NSFontAttributeName, NSForegroundColorAttributeName, NSImage, NSMenu, NSMenuItem,
                    NSMutableAttributedString, NSMutableParagraphStyle, NSParagraphStyleAttributeName, NSStatusBar,
                    NSTextAlignmentRight, NSTextTab, NSVariableStatusItemLength)
from Foundation import NSAttributedString, NSObject, NSRunLoop, NSRunLoopCommonModes, NSTimer

from parachute import config, ledger, settings, wake
from parachute.setup import CONFIRM, outcome

ERROR_S = 60  # the status line shows an error this long
RESTART_TO_FINISH = "Restart Parachute to finish setup"
_modal = 0  # our alerts open right now (the timer keeps ticking under runModal)
ICON = Path(__file__).parent / "assets" / "parachute.svg"
DEBUG_LABEL = "Debug logging (records what you say)"
DEBUG_LOG = {True: "parachute: debug logging on (the log now records what you say)",
             False: "parachute: debug logging off"}  # constants: never any user text
DELIVERY = {"voice": ("Voice", "Skydive hears you after the chime. No install needed. Can be instant with the keyboard "
                      "helper."),
            "text": ("Typed", "Parachute transcribes and types every command. Needs the keyboard helper."),
            "unsigned": ("Typed", "Parachute types it. Needs a signed build.")}  # disabled: no helper to install
MODELS = {  # every speech-model text, menu and Settings, in the order shown; the menu label before " (" is the short name
    "mlx-community/parakeet-tdt-0.6b-v3": {
        "menu": "Parakeet v3 (fastest)", "card": "Parakeet v3", "badge": "Default",
        "line": "NVIDIA · about 3× faster, less accurate with strong accents", "chips": ("2.5 GB download", "1 GB memory"),
        "language": "Parakeet picks the language by itself (English and 24 European languages)"},
    "mlx-community/whisper-large-v3-turbo": {
        "menu": "Whisper (most accurate)", "card": "Whisper large-v3-turbo", "badge": None,
        "line": "OpenAI · most accurate, 99 languages", "chips": ("1.6 GB download", "1.8 GB memory"), "language": None},
}
MODEL_RESTARTS = "Changing the model restarts Parachute"
SETUP_WHY = {"Accessibility": "Parachute can't open Skydive yet", "Microphone": "Parachute can't hear you yet",
             "": "Typed delivery needs the keyboard helper"}  # the setup-needed subtitle, for the first need
SYMBOLS = {"paused": "pause", "delivery": "paperplane", "model": "waveform", "settings": "gearshape",
           "log": "doc.text", "restart": "arrow.clockwise", "quit": "power", "setup": "exclamationmark.circle"}


def model_name(model: str) -> str:
    return MODELS[model]["menu"].split(" (")[0] if model in MODELS else Path(model).name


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
        status["state"], f"Listening for “{status['wake_word']}”")


def status_row(status: dict, cfg, now: float, setup=None) -> tuple[str, str, str]:
    """The menu's first row: (bold title, grey subtitle, dot colour). A stopped listener and a pending restart
    outrank setup, which outranks everything else (status_line)."""
    restart = bool(setup and setup.restart_hint)
    if status["state"] != "stopped" and not restart and setup and setup.steps_left():
        needs = setup.needs()
        return "Setup needed", SETUP_WHY.get(needs[0] if needs else "", SETUP_WHY[""]), "orange"
    title = status_line(status, now, (), restart)
    colour = ("red" if status["state"] == "stopped" or title.startswith("Error") else "orange" if restart
              else "grey" if status["state"] in ("paused", "loading") else "green")
    return title, f"{DELIVERY[cfg.skydive.delivery][0]} delivery · {model_name(cfg.stt.model)}", colour


def usage_rows(rep: dict) -> list[str]:
    """The usage table: a header and Today / 7 days, tab-separated (the glue lines them up with tab stops)."""
    def row(label, b):
        return f"{label}\t{b['commands']}\t{b['saved_min']:.0f} min\t{b['billed_min']:.0f} min"
    return ["\tCommands\tSaved\tBilled", row("Today", rep["today"]), row("7 days", rep["last 7 days"])]


def _ago(seconds: float) -> str:
    return f"{seconds // 86400:.0f} d" if seconds >= 86400 else f"{seconds // 3600:.0f} h" if seconds >= 3600 \
        else f"{seconds // 60:.0f} min"


def usage_line(usage: dict | None, now: float) -> str | None:
    """Skydive's own limit as its panel last showed it (status["usage"]); None: never seen, so nothing to show."""
    if not usage:
        return None
    line = f"Skydive: {100 - usage['used_pct']}% of {usage['window']} limit left"
    if usage.get("resets"):
        line += f" · resets {usage['resets']}"
    if now - usage["seen_at"] > 3600:  # loaded from disk at startup: say how old it is
        line += f" (as of {_ago(now - usage['seen_at'])} ago)"
    return line


def view(status: dict, cfg, rep: dict, now: float, setup=None) -> dict:
    """Menu item key -> its title (str), a (title, right-hand value) pair, or a check mark (bool); None hides it.
    "status" is status_row; "dimmed" greys out the menu bar icon. setup: a parachute.setup.Setup."""
    left = 0 if setup is None or status["state"] == "stopped" else setup.steps_left()
    head, today, week = usage_rows(rep)
    return {
        "dimmed": status["state"] in ("paused", "stopped", "loading") or bool(left),
        "status": status_row(status, cfg, now, setup),
        "setup": ("Finish Setup…", f"{left} step{'s' * (left != 1)} left") if left else None,
        "head": None if left else head,
        "today": None if left else today,
        "week": None if left else week,
        "usage": None if left else usage_line(status.get("usage"), now),
        "paused": status["state"] == "paused",
        "delivery": ("Delivery", DELIVERY[cfg.skydive.delivery][0]),
        **{f"skydive.delivery={v}": cfg.skydive.delivery == v for v in ("voice", "text")},
        "model": ("Speech Model", model_name(cfg.stt.model)),
        **{f"stt.model={m}": cfg.stt.model == m for m in MODELS},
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


def set_debug(ctl, on: bool) -> None:
    change(ctl, "log.debug", on)
    print(DEBUG_LOG[on], flush=True)


def set_model(ctl, model: str, restart) -> None:
    """The speech model is loaded once, at startup (S1a): another one is saved, then `restart` (Restart Parachute's
    own action) runs, and the new process's status row shows "Downloading speech model…" or "Loading…". The model
    already in use does nothing."""
    if model != ctl.cfg.stt.model:
        change(ctl, "stt.model", model)
        restart()


def reset_settings(ctl, config_path) -> bool:
    """Reset all settings: settings.json goes, config.toml's values apply live. True if a restart must finish it."""
    restart = settings.reset(ctl.cfg, config.load(config_path))
    ctl.apply_settings()  # "paused" too
    return restart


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


def typed_item(setup) -> tuple[tuple[str, str], bool]:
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


def setup_tick(ctl, setup, quit_) -> None:
    """Setup's part of every 1 s tick (main thread): a finished job's alert, Typed's switch after its install, and
    setup.step()/do() (G3: without them the first-run window and the relaunch never happen)."""
    _finished(setup)
    _switch_when_installed(ctl, setup)
    _guide(setup, quit_)


def _guide(setup, quit_=None) -> None:
    """setup.step()'s next action (G3): "window" opens the setup window (setup.do does it); "relaunch" restarts
    Parachute for Accessibility, never while one of our alerts is up."""
    action = setup.step()
    if action is None or action == "relaunch" and _modal:
        return
    setup.do(action)  # marked done before anything else: a tick under it never repeats it
    if action == "relaunch" and setup.relaunch_now():
        quit_()


COLOURS = {"green": NSColor.systemGreenColor, "orange": NSColor.systemOrangeColor, "red": NSColor.systemRedColor,
           "grey": NSColor.tertiaryLabelColor, "blue": NSColor.systemBlueColor}


def _text(s: str, size: float = 13.0, colour=None, bold: bool = False, tabs=()) -> NSMutableAttributedString:
    """Attributed menu text; tabs: right-aligned tab stops (points) that line up the usage table and right values."""
    style = NSMutableParagraphStyle.alloc().init()
    style.setTabStops_([NSTextTab.alloc().initWithTextAlignment_location_options_(NSTextAlignmentRight, x, {})
                        for x in tabs])
    font = NSFont.boldSystemFontOfSize_(size) if bold else NSFont.menuFontOfSize_(size)
    return NSMutableAttributedString.alloc().initWithString_attributes_(s, {
        NSFontAttributeName: font, NSParagraphStyleAttributeName: style,
        NSForegroundColorAttributeName: (colour or NSColor.labelColor)()})


def _join(*parts) -> NSMutableAttributedString:
    out = NSMutableAttributedString.alloc().init()
    for part in parts:
        out.appendAttributedString_(part)
    return out


def _status_title(title: str, subtitle: str, colour: str) -> NSAttributedString:
    return _join(_text("● ", colour=COLOURS[colour]), _text(title, bold=True), _text("\n    " + subtitle, 11.5,
                                                                                    NSColor.secondaryLabelColor))


def _right_title(title: str, value: str, colour=None) -> NSAttributedString:
    return _join(_text(title, colour=colour), _text("\t" + value, 11.5, NSColor.secondaryLabelColor, tabs=(250,)))


def _two_line(title: str, note: str) -> NSAttributedString:
    return _join(_text(title), _text("\n" + note, 11, NSColor.secondaryLabelColor))


def _table_row(row: str, header: bool) -> NSAttributedString:
    tabs = (120, 180, 240)
    if header:
        return _text(row.upper(), 9.5, NSColor.tertiaryLabelColor, tabs=tabs)
    return _text(row, 12, tabs=tabs)


def run_menubar(controller, config_path: str, setup) -> None:
    """Take over the main thread with NSApplication; the controller loop and setup's poller must already run in
    other threads."""
    from parachute import settings_window  # lazy: it imports this module

    ctl, app = controller, NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)  # menu bar only, no Dock icon
    settings_window.install_edit_menu(app)
    target, items, stats = _Target.alloc().init(), {}, Stats(ctl.cfg.log.ledger)
    target.actions = []

    def quit_(*_):
        ctl.shutdown()
        app.terminate_(None)

    def add(menu, key, label, action=None, shortcut=""):
        item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(label, "act:" if action else None, shortcut)
        item.setEnabled_(action is not None)
        if action:
            item.setTarget_(target)
            item.setTag_(len(target.actions))
            target.actions.append(action)
        if key in SYMBOLS:
            item.setImage_(NSImage.imageWithSystemSymbolName_accessibilityDescription_(SYMBOLS[key], None))
        menu.addItem_(item)
        items[key] = item
        return item

    def submenu(menu, key, label):
        sub = NSMenu.alloc().init()
        sub.setAutoenablesItems_(False)
        add(menu, key, label).setEnabled_(True)
        items[key].setSubmenu_(sub)
        return sub

    menu = NSMenu.alloc().init()
    menu.setAutoenablesItems_(False)
    sep = NSMenuItem.separatorItem
    add(menu, "status", "")
    add(menu, "setup", "Finish Setup…", setup.show_window)
    for key in ("head", "today", "week", "usage"):
        add(menu, key, "")
    menu.addItem_(sep())
    add(menu, "paused", "Pause Listening", lambda: change(ctl, "paused", ctl.status()["state"] != "paused"))
    sub = submenu(menu, "delivery", "Delivery")
    add(sub, "skydive.delivery=voice", "", lambda: change(ctl, "skydive.delivery", "voice"))
    items["skydive.delivery=voice"].setAttributedTitle_(_two_line(*DELIVERY["voice"]))
    typed, enabled = typed_item(setup)
    add(sub, "skydive.delivery=text", "", (lambda: choose_typed(ctl, setup)) if enabled else None)
    items["skydive.delivery=text"].setAttributedTitle_(_two_line(*typed))
    sub = submenu(menu, "model", "Speech Model")
    def restart():  # Restart Parachute, also after a model change
        _restart(ctl, setup, quit_)

    for model, texts in MODELS.items():
        add(sub, f"stt.model={model}", texts["menu"], lambda m=model: set_model(ctl, m, restart))
    add(sub, "model_note", MODEL_RESTARTS)
    menu.addItem_(sep())
    add(menu, "settings", "Settings…", lambda: settings_window.show(ctl, setup, config_path, restart), ",")
    add(menu, "log", "Show Log", lambda: subprocess.Popen(["open", "-t", str(config.LOG)]))
    menu.addItem_(sep())
    add(menu, "restart", "Restart Parachute", restart)
    add(menu, "quit", "Quit Parachute", quit_, "q")

    status_item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
    status_item.setMenu_(menu)
    icon = NSImage.alloc().initWithContentsOfFile_(str(ICON))  # the SVG loads natively; template = tinted per menu bar
    icon.setSize_((18, 18))
    icon.setTemplate_(True)
    icon.setAccessibilityDescription_("Parachute")
    status_item.button().setImage_(icon)

    def refresh():
        now = time.time()
        v = view(ctl.status(), ctl.cfg, stats.get(now), now, setup)
        status_item.button().setAppearsDisabled_(v.pop("dimmed"))
        items["status"].setAttributedTitle_(_status_title(*v.pop("status")))
        items["paused"].setEnabled_(v["setup"] is None)  # setup needed: nothing to pause yet
        for key, value in v.items():
            item = items[key]
            item.setHidden_(value is None)
            if isinstance(value, bool):
                item.setState_(int(value))
            elif isinstance(value, tuple):
                item.setAttributedTitle_(_right_title(*value, NSColor.systemOrangeColor if key == "setup" else None))
            elif value is not None:
                item.setAttributedTitle_(_table_row(value, key == "head"))
        settings_window.refresh()
        setup_tick(ctl, setup, quit_)

    target.refresh = refresh
    _run(refresh)
    timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(1.0, target, "tick:", None, True)
    NSRunLoop.currentRunLoop().addTimer_forMode_(timer, NSRunLoopCommonModes)  # common: keeps ticking with the menu open
    signal.signal(signal.SIGINT, quit_)  # Ctrl+C in the terminal; Python handlers run on the next tick
    app.run()
