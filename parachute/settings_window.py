"""Parachute's Settings window (⌘,): General, Wake Word, Speech, Skydive and Advanced tabs over the settings.json
whitelist. Every control applies live, through the same functions the menu uses. OWNER: task G2.
TABS, values() and the helpers above the glue are pure and tested; the window is built once, on the main thread,
and never in tests."""
import re
import subprocess
import time
from pathlib import Path

from AppKit import (NSApplication, NSBox, NSBoxCustom, NSButton, NSColor, NSFont, NSImage, NSLayoutAttributeLeading,
                    NSLayoutAttributeWidth, NSLevelIndicator, NSLevelIndicatorStyleContinuousCapacity, NSMakeRect,
                    NSMenu, NSMenuItem, NSNoTitle, NSPopUpButton, NSSegmentedControl, NSStackView, NSSwitch,
                    NSTabViewController, NSTabViewControllerTabStyleToolbar, NSTabViewItem, NSTextField,
                    NSTokenField, NSView, NSViewController, NSWindow, NSWindowStyleMaskClosable,
                    NSWindowStyleMaskTitled, NSWindowToolbarStylePreference)

from parachute import config, menubar, settings
from parachute.setup import LOGIN_ENABLED

WIDTH = 520
OPTIONS = {  # popup and segment choices: (setting value, label)
    "skydive.delivery": (("voice", "Voice"), ("text", "Typed")),
    "stt.language": (("en", "English"), ("", "Automatic")),
    "skydive.busy_wake": (("listen", "Turn on its mic (listen)"), ("queue", "Queue my command")),
    **{key: tuple((v, f"{v:g} s") for v in values) for key, values in settings.TIMINGS.items()},
}
DELIVERY_NOTE = ("Say “{word}”, wait for the chime, then speak. Skydive hears you directly and Parachute mutes it the "
                 "moment you stop. Typed needs the keyboard helper and bills a few seconds less.")
RESET = ("Reset all settings?", "Parachute forgets every change made in Settings and its menu and goes back to "
         "config.toml, which stays as it is.", "Reset")
RESET_RESTART = ("Restart Parachute?", "The wake word and speech model from config.toml take effect after a restart.")
BARS = (("Saved", "saved_min", "green"), ("Billed", "billed_min", "orange"), ("Commands", "commands", "blue"))

# (tab, SF Symbol or None for Parachute's icon, groups); a group is (title, rows); a row is (kind, key, label, note).
# "buttons" rows: key is ((button key, title), ...) and the note sits on the left.
TABS = (
    ("General", "gearshape", (
        ("Startup", (("switch", "login", "Open Parachute when you log in", None),
                     ("switch", "paused", "Pause listening",
                      "Parachute ignores the wake word until you turn this off."))),
        ("Delivery", (("segment", "skydive.delivery", "How commands reach Skydive", None),
                      ("note", "delivery_note", None, None))),
        ("This week", (("bars", "week", None, None),)),
    )),
    ("Wake Word", "mic", (
        ("Wake word", (("text", "wake.word", "Wake word", None),
                       ("tokens", "wake.aliases", "Also accept", None),
                       ("buttons", (("save_wake", "Save and Restart"),), None,
                        "Takes effect after Parachute restarts."))),
        ("Stop phrases", (("tokens", "wake.stop_phrases", "Stop phrases",
                           "Say the wake word, then one of these, to stop Skydive."),)),
        ("Timing", (("popup", "capture.followup_wait_s", "Wait for a command after the wake word", None),
                    ("popup", "capture.end_silence_s", "Pause that ends a command", None))),
    )),
    ("Speech", "waveform", (
        ("Speech model · runs on your Mac", (("models", "stt.model", None, None),)),
        ("Recognition", (("popup", "stt.language", "Language", None),
                         ("note", "language_note", None, None),
                         ("tokens", "stt.initial_prompt", "Words to recognize",
                          "Names it should spell right. The wake word is added for you."),
                         ("switch", "stt.app_vocab", "Learn installed app names", None))),
    )),
    ("Skydive", None, (
        ("While Skydive works", (("switch", "skydive.mic_while_busy", "Mic on while Skydive works", None),
                                 ("popup", "skydive.busy_wake", "When you say the wake word", None))),
        ("After a task", (("popup", "skydive.done_grace_s", "Hide Skydive after a task ends", None),
                          ("popup", "skydive.reply_linger_s", "Keep answers on screen", None))),
        ("Skydive", (("switch", "skydive.prewarm", "Open Skydive early", None),
                     ("switch", "guard.enabled", "Mute Skydive if it listens on its own", None))),
    )),
    ("Advanced", "slider.horizontal.3", (
        ("Keyboard helper", (("label", "helper", "Keyboard helper", None),
                             ("buttons", (("install", "Install…"), ("uninstall", "Uninstall…")), None, None))),
        ("Logging", (("switch", "log.debug", menubar.DEBUG_LABEL, None),
                     ("buttons", (("show_log", "Show Log"), ("edit_config", "Edit config.toml…")), None, None))),
        ("Reset", (("buttons", (("reset", "Reset all settings…"),), None, None),)),
    )),
)
TEXTS = ("wake.word", "wake.aliases", "wake.stop_phrases", "stt.initial_prompt")  # synced only when shown or saved


def rows():
    for _, _, groups in TABS:
        for _, group in groups:
            yield from group


def prompt_words(prompt: str) -> list[str]:
    """stt.initial_prompt as the Words to recognize tokens."""
    return [w.strip() for w in re.split(r"[.,;]+", prompt) if w.strip()]


def words_prompt(words: list[str]) -> str:
    return ", ".join(words)


def switch_value(key: str, on: bool):
    return ("on" if on else "off") if key == "skydive.mic_while_busy" else on


def week_bars(rep: dict) -> list[tuple[str, float, str, str]]:
    """General's "This week": (label, bar fraction, value text, colour), on one scale (the largest is full)."""
    week = rep["last 7 days"]
    top = max(week[field] for _, field, _ in BARS) or 1
    return [(label, week[field] / top, str(week[field]) if field == "commands" else f"{week[field]:.0f} min", colour)
            for label, field, colour in BARS]


def helper_status(setup) -> str:
    if setup.job:
        return {"install": "Installing…", "uninstall": "Uninstalling…"}[setup.job]
    if setup.waiting:
        return "Driver approved: Install… finishes it" if setup.approved else "Waiting for you to approve the driver"
    if setup.helper:
        return "Installed"
    if setup.helper is None:
        return "Not checked"  # a dry run never asks the helper
    return "Not installed" if setup.team else "Not installed (needs a signed build)"


def values(cfg, status: dict, setup, rep: dict, supports_language: bool = True) -> dict:
    """Control key -> what it shows: a bool (switch), an option index (popup, segment, models; -1 for a config.toml
    value the window doesn't offer), a str or list (text, tokens, label, note), the bars; "disabled": greyed out."""
    out = {}
    for kind, key, _, _ in rows():
        if kind in ("switch", "popup", "segment", "models", "text", "tokens") and "." in key:
            value = menubar._get(cfg, key)
            options = list(menubar.MODELS) if kind == "models" else [v for v, _ in OPTIONS.get(key, ())]
            out[key] = (value in (True, "on") if kind == "switch" else
                        options.index(value) if value in options else -1 if options else value)
    shown = setup.view()
    word = cfg.wake.word.strip()
    return {**out,
            "login": setup.login == LOGIN_ENABLED,
            "paused": status["state"] == "paused",
            "stt.initial_prompt": prompt_words(cfg.stt.initial_prompt),
            **({} if supports_language else {"stt.language": 1}),  # Parakeet: always "Automatic"
            "delivery_note": DELIVERY_NOTE.format(word=word[:1].upper() + word[1:]),
            "language_note": "" if supports_language else (menubar.MODELS.get(cfg.stt.model, {}).get("language") or ""),
            "week": week_bars(rep),
            "helper": helper_status(setup),
            "disabled": {key for key, off in (
                ("login", setup.login is None), ("stt.language", not supports_language),
                ("skydive.busy_wake", cfg.skydive.mic_while_busy == "on"),  # mic on: there's no wake word to handle
                ("skydive.delivery=text", not menubar.typed_item(setup)[1]),
                ("install", shown["install"] is None), ("uninstall", shown["uninstall"] is None)) if off}}


# ---- AppKit glue: main thread only, never in tests ----

def install_edit_menu(app) -> None:
    """An accessory app shows no menu bar, but its main menu still gives the Settings fields ⌘X/⌘C/⌘V/⌘Z/⌘A, and ⌘W."""
    main, edit = NSMenu.alloc().init(), NSMenu.alloc().initWithTitle_("Edit")
    for title, action, key in (("Undo", "undo:", "z"), ("Redo", "redo:", "Z"), ("Cut", "cut:", "x"),
                               ("Copy", "copy:", "c"), ("Paste", "paste:", "v"), ("Select All", "selectAll:", "a"),
                               ("Close", "performClose:", "w")):
        edit.addItemWithTitle_action_keyEquivalent_(title, action, key)
    item = NSMenuItem.alloc().init()
    item.setSubmenu_(edit)
    main.addItem_(item)
    app.setMainMenu_(main)


def _label(text: str, size: float = 13.0, colour=None, wrap: bool = False):
    field = NSTextField.wrappingLabelWithString_(text) if wrap else NSTextField.labelWithString_(text)
    field.setFont_(NSFont.systemFontOfSize_(size))
    if colour:
        field.setTextColor_(colour())
    if wrap:
        field.setPreferredMaxLayoutWidth_(WIDTH - 100)
    return field


def _stack(views, vertical: bool, spacing: float = 8.0):
    stack = NSStackView.stackViewWithViews_(views)
    stack.setOrientation_(int(vertical))
    stack.setSpacing_(spacing)
    if vertical:
        stack.setAlignment_(NSLayoutAttributeWidth)  # rows stretch to the group's width
    return stack


def _pin(child, parent, inset: float, bottom: bool = True) -> None:
    child.setTranslatesAutoresizingMaskIntoConstraints_(False)
    parent.addSubview_(child)
    for a, b, d in ((child.topAnchor(), parent.topAnchor(), inset),
                    (child.leadingAnchor(), parent.leadingAnchor(), inset),
                    (parent.trailingAnchor(), child.trailingAnchor(), inset)):
        a.constraintEqualToAnchor_constant_(b, d).setActive_(True)
    end = parent.bottomAnchor().constraintEqualToAnchor_constant_ if bottom else \
        parent.bottomAnchor().constraintGreaterThanOrEqualToAnchor_constant_
    end(child.bottomAnchor(), inset).setActive_(True)


def _box(view):
    box = NSBox.alloc().init()
    box.setBoxType_(NSBoxCustom)
    box.setTitlePosition_(NSNoTitle)
    box.setCornerRadius_(8)
    box.setFillColor_(NSColor.controlBackgroundColor())
    box.setBorderColor_(NSColor.separatorColor())
    _pin(view, box.contentView(), 12)
    return box


def _width(view, points: float):
    view.widthAnchor().constraintEqualToConstant_(points).setActive_(True)
    return view


def _symbol(name):
    if name is None:  # the Skydive tab: Parachute's own glyph
        icon = NSImage.alloc().initWithContentsOfFile_(str(menubar.ICON))
        icon.setSize_((24, 24))
        icon.setTemplate_(True)
        return icon
    return NSImage.imageWithSystemSymbolName_accessibilityDescription_(name, None)


class _Window:
    def __init__(self, ctl, setup, config_path, restart):
        self.ctl, self.setup, self.config_path, self.restart = ctl, setup, config_path, restart
        self.controls, self.stats = {}, menubar.Stats(ctl.cfg.log.ledger)
        self.target = menubar._Target.alloc().init()
        self.target.actions = []
        tabs = NSTabViewController.alloc().init()
        tabs.setTabStyle_(NSTabViewControllerTabStyleToolbar)
        views = []
        for title, symbol, groups in TABS:
            vc = NSViewController.alloc().init()
            vc.setTitle_(title)
            vc.setView_(self._tab(groups))
            views.append(vc.view())
            item = NSTabViewItem.tabViewItemWithViewController_(vc)
            item.setLabel_(title)
            item.setImage_(_symbol(symbol))
            tabs.addTabViewItem_(item)
        self.sync(TEXTS)  # the notes' text first: their height counts
        height = max(v.fittingSize().height for v in views)  # one size for every tab: no jumping between them
        for v in views:
            v.setFrameSize_((WIDTH, height))
        self.window = NSWindow.windowWithContentViewController_(tabs)
        self.window.setStyleMask_(NSWindowStyleMaskTitled | NSWindowStyleMaskClosable)
        self.window.setToolbarStyle_(NSWindowToolbarStylePreference)
        self.window.setReleasedWhenClosed_(False)
        self.window.setContentSize_((WIDTH, height))
        self.window.center()

    # building

    def _bind(self, control, action):
        control.setTarget_(self.target)
        control.setAction_("act:")
        control.setTag_(len(self.target.actions))
        self.target.actions.append(action)
        return control

    def _tab(self, groups):
        parts = []
        for title, group in groups:
            parts.append(_label(title, 11, NSColor.secondaryLabelColor))
            parts.append(_box(_stack([self._row(*row) for row in group], True, 10)))
        stack = _stack(parts, True, 6)
        for box in parts[1::2][:-1]:
            stack.setCustomSpacing_afterView_(16, box)
        root = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, WIDTH, 100))
        _pin(_width(stack, WIDTH - 40), root, 20, bottom=False)
        return root

    def _row(self, kind, key, label, note):
        if kind == "note":
            self.controls[key] = control = _label("", 11, NSColor.secondaryLabelColor, wrap=True)
            return control
        if kind == "bars":
            return self._bars(key)
        if kind == "models":
            return self._models(key)
        if kind == "buttons":
            for k, title in key:
                self.controls[k] = self._bind(NSButton.buttonWithTitle_target_action_(title, None, None),
                                              lambda k=k: self._button(k))
            left, control = _label(note or "", 11, NSColor.secondaryLabelColor, wrap=bool(note)), \
                _stack([self.controls[k] for k, _ in key], False)
        else:
            control = self._control(kind, key)
            texts = [_label(label)] + ([_label(note, 11, NSColor.secondaryLabelColor, wrap=True)] if note else [])
            left = _stack(texts, True, 2)
            left.setAlignment_(NSLayoutAttributeLeading)
        left.setContentHuggingPriority_forOrientation_(1, 0)  # the label takes the slack: controls sit on the right
        return _stack([left, control], False, 12)

    def _control(self, kind, key):
        if kind == "switch":
            c = NSSwitch.alloc().init()
            self._bind(c, lambda: self._switch(key, bool(c.state())))
        elif kind == "popup":
            c = NSPopUpButton.alloc().initWithFrame_pullsDown_(NSMakeRect(0, 0, 160, 26), False)
            c.addItemsWithTitles_([label for _, label in OPTIONS[key]])
            self._bind(c, lambda: self._choose(key, c.indexOfSelectedItem()))
        elif kind == "segment":
            c = NSSegmentedControl.segmentedControlWithLabels_trackingMode_target_action_(
                [label for _, label in OPTIONS[key]], 0, None, None)
            self._bind(c, lambda: self._choose(key, c.selectedSegment()))
        elif kind == "label":
            c = _label("", colour=NSColor.secondaryLabelColor)
        else:  # text, tokens: saved when editing ends (the wake word only by Save and Restart)
            c = _width(NSTextField.textFieldWithString_("") if kind == "text" else NSTokenField.alloc().init(),
                       180 if kind == "text" else 260)
            c.cell().setSendsActionOnEndEditing_(True)
            self._bind(c, lambda: self._text(key))
        self.controls[key] = c
        return c

    def _bars(self, key):
        rows = []
        for label, _, colour in BARS:
            bar = NSLevelIndicator.alloc().init()
            bar.setLevelIndicatorStyle_(NSLevelIndicatorStyleContinuousCapacity)
            bar.setMaxValue_(1.0)
            bar.setFillColor_(menubar.COLOURS[colour]())
            text = _width(_label("", 12), 60)
            rows.append((bar, text))
        self.controls[key] = rows
        return _stack([_stack([_width(_label(label, 12), 70), bar, text], False) for (label, _, _), (bar, text)
                       in zip(BARS, rows)], True, 6)

    def _models(self, key):
        cards = []
        for model, texts in menubar.MODELS.items():
            radio = NSButton.radioButtonWithTitle_target_action_(texts["card"], None, None)
            radio.setFont_(NSFont.boldSystemFontOfSize_(13))
            self._bind(radio, lambda m=model: (menubar.set_model(self.ctl, m, self.restart), self.sync()))
            top = _stack([radio] + ([_label(texts["badge"], 10, NSColor.systemBlueColor)] if texts["badge"] else []),
                         False, 6)
            line = _label(texts["line"], 11, NSColor.secondaryLabelColor, wrap=True)
            line.setPreferredMaxLayoutWidth_(WIDTH / 2 - 60)  # half the row: two cards side by side
            cards.append((radio, _box(_stack([top, line, _label(" · ".join(texts["chips"]), 11,
                                                                NSColor.tertiaryLabelColor)], True, 3))))
        self.controls[key] = [radio for radio, _ in cards]
        row = _stack([box for _, box in cards], False, 10)
        row.setDistribution_(1)  # NSStackViewDistributionFillEqually: two equal cards
        return row

    # actions (each runs under menubar._run, then the window re-syncs)

    def _switch(self, key, on):
        ctl = self.ctl
        if key == "login":
            menubar._or_alert("Open at login not changed", self.setup.toggle_login)
        elif key == "log.debug":
            menubar.set_debug(ctl, on)
        else:
            menubar.change(ctl, key, switch_value(key, on))
            if key == "stt.app_vocab" and on:
                menubar._alert("Learn installed app names", "It can make recognition worse (see README).")
        self.sync()

    def _choose(self, key, index):
        value = OPTIONS[key][index][0]
        if key == "skydive.delivery" and value == "text":
            menubar.choose_typed(self.ctl, self.setup)  # the helper's install first, if it's missing
        else:
            menubar.change(self.ctl, key, value)
        self.sync()

    def _words(self, key) -> list[str]:
        return [str(t).strip() for t in (self.controls[key].objectValue() or ()) if str(t).strip()]

    def _text(self, key):
        ctl = self.ctl
        if key == "wake.stop_phrases" and self._words(key) != ctl.cfg.wake.stop_phrases:
            menubar._or_alert("Stop phrases not changed",
                              lambda: menubar.set_stop_phrases(ctl, ", ".join(self._words(key))))
            self.sync((key,))
        elif key == "stt.initial_prompt" and self._words(key) != prompt_words(ctl.cfg.stt.initial_prompt):
            menubar._or_alert("Words not changed", lambda: menubar.set_words(ctl, words_prompt(self._words(key))))
            self.sync((key,))

    def _button(self, key):
        ctl, setup = self.ctl, self.setup
        if key == "save_wake":
            word, aliases = str(self.controls["wake.word"].stringValue()), ", ".join(self._words("wake.aliases"))
            menubar._or_alert("Wake word not changed", lambda: menubar.set_wake_word(
                ctl, word, aliases, ", ".join(ctl.cfg.wake.aliases)))
        elif key in ("install", "uninstall"):
            menubar._confirm(key, getattr(setup, key))
        elif key == "show_log":
            subprocess.Popen(["open", "-t", str(config.LOG)])
        elif key == "edit_config":
            subprocess.Popen(["open", "-t", str(config.ensure_exists(Path(self.config_path).resolve()))])
        elif key == "reset" and menubar._alert(*RESET[:2], buttons=(RESET[2], "Cancel")):
            if menubar.reset_settings(ctl, self.config_path) and menubar._alert(
                    *RESET_RESTART, buttons=("Restart Now", "Later")):
                ctl.restart()
            self.sync(TEXTS)
        self.sync()

    # showing

    def sync(self, texts=()):
        """Every control from values(); text fields only when asked (never while you type)."""
        v = values(self.ctl.cfg, self.ctl.status(), self.setup, self.stats.get(time.time()),
                   self.ctl.stt.supports_language)
        off = v.pop("disabled")
        for kind, key, _, _ in rows():
            if kind == "buttons":
                for k, _ in key:
                    self.controls[k].setEnabled_(k not in off)
                continue
            c, value = self.controls[key], v[key]
            if kind == "switch":
                c.setState_(int(value))
            elif kind == "popup":
                c.selectItemAtIndex_(value)
            elif kind == "segment":
                c.setSelectedSegment_(value)
                c.setEnabled_forSegment_("skydive.delivery=text" not in off, 1)
            elif kind == "models":
                for i, radio in enumerate(c):
                    radio.setState_(int(i == value))
            elif kind in ("label", "note"):
                c.setStringValue_(value)
                c.setHidden_(not value)
            elif kind == "bars":
                for (bar, text), (_, fraction, shown, _) in zip(c, value):
                    bar.setDoubleValue_(fraction)
                    text.setStringValue_(shown)
            elif key in texts:
                c.setObjectValue_(value) if kind == "tokens" else c.setStringValue_(value)
            if kind in ("switch", "popup"):
                c.setEnabled_(key not in off)


_open: _Window | None = None


def show(ctl, setup, config_path, restart) -> None:
    """Settings… (⌘,): build the window the first time, then bring it to the front with fresh values."""
    global _open
    if _open is None:
        _open = _Window(ctl, setup, config_path, restart)
    _open.sync(TEXTS)
    _open.window.makeKeyAndOrderFront_(None)
    NSApplication.sharedApplication().activateIgnoringOtherApps_(True)  # an accessory app's window opens behind


def refresh() -> None:
    """The menu's 1 s tick: keep an open window in step with the menu and setup (never its text fields)."""
    if _open is not None and _open.window.isVisible():
        _open.sync()
