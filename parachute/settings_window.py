"""Parachute's Settings window (⌘,): General, Wake Word, Speech, Skydive and Advanced tabs over the settings.json
whitelist. Every control applies live, through the same functions the menu uses. OWNER: task G2.
TABS, values() and the helpers above the glue are pure and tested; the window is built once, on the main thread
(the layout tests build it offscreen and never show it)."""
import re
import subprocess
import time
from pathlib import Path

import objc
from AppKit import (NSApplication, NSBox, NSBoxCustom, NSBoxSeparator, NSButton, NSColor, NSFont, NSImage,
                    NSLayoutAttributeLeading, NSLayoutAttributeTop, NSLevelIndicator,
                    NSLevelIndicatorStyleContinuousCapacity, NSMakeRect, NSMenu, NSMenuItem, NSNoTitle, NSPopUpButton,
                    NSSegmentedControl, NSStackView, NSSwitch, NSTabViewController, NSTabViewControllerTabStyleToolbar,
                    NSTabViewItem, NSTextField, NSTokenField, NSView, NSViewController, NSWindow,
                    NSWindowStyleMaskClosable, NSWindowStyleMaskTitled, NSWindowToolbarStylePreference)

from parachute import config, menubar, settings
from parachute.setup import LOGIN_ENABLED

WIDTH = 520
GROUP, ROW = WIDTH - 40, 40  # a group's width (20 pt margins), a one-line row's height
BAR_LABEL = 120  # This week's label column: wide enough for "Skydive allowance"
TOKEN_PAD, TOKEN_LINE, TOKEN_LINES = 5, 16, 5  # a token field: bezel, one line of 13 pt tokens (measured), most
OPTIONS = {  # popup and segment choices: (setting value, label)
    "skydive.delivery": (("voice", "Voice"), ("text", "Typed")),
    "stt.language": (("en", "English"), ("", "Automatic")),
    "skydive.busy_wake": (("listen", "Turn on its mic (listen)"), ("queue", "Queue my command")),
    **{key: tuple((v, f"{v:g} s") for v in values) for key, values in settings.TIMINGS.items()},
}
DELIVERY_NOTE = {  # General's Delivery note: the selected mode's text, then one sentence for while Skydive works
    "voice": "Say “{word}”, wait for the chime, then speak: Skydive hears you, and Parachute mutes it the moment you "
             "stop. Say it in one breath (“{word}, open Safari”) and Parachute types it instead, if the keyboard "
             "helper is installed.",
    "text": "Parachute hears your command, transcribes it on your Mac and types it into Skydive, so Skydive never "
            "listens and bills a few seconds less. Commands are sent as one line of plain text. Needs the keyboard "
            "helper.",
    "on": "While Skydive works, its microphone stays on, so just talk to add to the task.",  # skydive.mic_while_busy
    "listen": "If you want Skydive to hear you during the task, repeat the wake word and Parachute will unmute "
              "Skydive.",  # skydive.busy_wake (mic_while_busy off)
    "queue": "If you say the wake word during a task, Parachute sends your command when the task is done.",
}
RESET = ("Reset all settings?", "Parachute forgets every change made in Settings and its menu and goes back to "
         "config.toml, which stays as it is.", "Reset")
RESET_RESTART = ("Restart Parachute?", "The wake word and speech model from config.toml take effect after a restart.")
NOT_SEEN = ("Parachute reads this when Skydive shows its usage notice during a command. It never opens Skydive just "
            "to check.", None, "Not seen yet", None)  # the allowance row before Skydive's first reading
BARS = (("Saved", "saved_min", "green"), ("Billed", "billed_min", "orange"), ("Commands", "commands", "blue"))

# (tab, SF Symbol or None for Parachute's icon, groups); a group is (title or None, rows); a row is (kind, key, label,
# note). "buttons", "helper" and "plain" rows: key is ((button key, title), ...). "helper" shows only the button
# setup offers; "models" and "plain" rows aren't drawn in a group: the cards are their own, the button stands alone.
TABS = (
    ("General", "gearshape", (
        ("Startup", (("switch", "login", "Open Parachute when you log in", None),
                     ("switch", "paused", "Pause listening",
                      "Parachute ignores the wake word until you turn this off."))),
        ("Delivery", (("segment", "skydive.delivery", "How commands reach Skydive", None),
                      ("note", "delivery_note", None, None),
                      ("switch", "skydive.start_while_talking", "Let Skydive start while you're talking",
                       "For commands said in one breath in Voice mode, Skydive starts listening right after the wake "
                       "word, and Parachute types the first words it missed. Skydive may start on those words before "
                       "it hears the rest. Needs the keyboard helper and Parakeet."),
                      ("switch", "stt.live_transcript", "Show what you say",
                       "A box below Skydive shows your words as you speak. Typed mode always shows it."))),
        ("This week", (("bars", "week", None, None), ("allowance", "usage", "Skydive allowance", None))),
    )),
    ("Wake Word", "mic", (
        ("Wake word", (("text", "wake.word", "Wake word", None),
                       ("tokens", "wake.aliases", "Also accept", None),
                       ("buttons", (("save_wake", "Save and Restart"),), None,
                        "Takes effect after Parachute restarts."))),
        (None, (("tokens", "wake.stop_phrases", "Stop phrases",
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
        (None, (("helper", (("install", "Install…"), ("uninstall", "Uninstall…")), "Keyboard helper", None),)),
        ("Logging", (("switch", "log.debug", menubar.DEBUG_LABEL, None),
                     ("buttons", (("show_log", "Show Log"), ("edit_config", "Edit config.toml…")), None, None))),
        (None, (("plain", (("reset", "Reset all settings…"),), None, None),)),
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


def delivery_note(cfg) -> str:
    """General's Delivery note for the selected mode, the running wake word and what happens while Skydive works."""
    word, sky = cfg.wake.word.strip(), cfg.skydive
    busy = "on" if sky.mic_while_busy == "on" else "listen" if sky.busy_wake == "listen" else "queue"
    return f"{DELIVERY_NOTE[sky.delivery].format(word=word[:1].upper() + word[1:])} {DELIVERY_NOTE[busy]}"


def helper_button(shown: dict) -> str | None:
    """Advanced's Keyboard helper row: the one button setup.view() offers, none while it installs or uninstalls."""
    if shown.get("installing") or shown.get("uninstalling"):
        return None
    return "install" if shown["install"] else "uninstall" if shown["uninstall"] else None


def token_height(lines: int) -> float:
    """A token field's height for its wrapped lines: one line at least, TOKEN_LINES at most (then it scrolls)."""
    return TOKEN_PAD + TOKEN_LINE * min(max(lines, 1), TOKEN_LINES)


def regrow(field, refit) -> None:
    """A token field's tokens changed: measure it again, then fit the window to the tab."""
    field.invalidateIntrinsicContentSize()
    refit()


def allowance(usage: dict | None, now: float):
    """This week's Skydive allowance row: (text, used fraction or None for no bar, used text, colour)."""
    line = menubar.usage_line(usage, now)
    if line is None:
        return NOT_SEEN  # shown anyway: a hidden row reads as a missing feature
    used = usage["used_pct"]
    return line, used / 100, f"{used}% used", "red" if used >= 90 else "orange" if used >= 75 else "green"


def values(cfg, status: dict, setup, rep: dict, supports_language: bool = True, now: float = 0.0) -> dict:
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
    typed = cfg.skydive.delivery == "text"
    return {**out,
            "login": setup.login == LOGIN_ENABLED,
            "paused": status["state"] == "paused",
            "stt.initial_prompt": prompt_words(cfg.stt.initial_prompt),
            **({"stt.live_transcript": True} if typed else {}),  # V1: Typed mode always shows the box
            **({} if supports_language else {"stt.language": 1}),  # Parakeet: always "Automatic"
            "delivery_note": delivery_note(cfg),
            "language_note": "" if supports_language else (menubar.MODELS.get(cfg.stt.model, {}).get("language") or ""),
            "week": week_bars(rep),
            "usage": allowance(status.get("usage"), now),
            "helper": helper_status(setup),
            "helper_button": helper_button(shown),
            "disabled": {key for key, off in (
                ("login", setup.login is None), ("stt.language", not supports_language),
                ("skydive.busy_wake", cfg.skydive.mic_while_busy == "on"),  # mic on: there's no wake word to handle
                ("skydive.start_while_talking", cfg.skydive.delivery != "voice"),  # Voice mode only
                ("stt.live_transcript", typed),  # V1: always on in Typed mode
                ("skydive.delivery=text", not menubar.typed_item(setup)[1])) if off}}


# ---- AppKit glue: main thread only; tests build it offscreen, never on screen ----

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


def _label(text: str, size: float = 13.0, colour=None, wrap: float = 0):
    """A label; wrap: the width it wraps at, so its height counts every line."""
    field = NSTextField.wrappingLabelWithString_(text) if wrap else NSTextField.labelWithString_(text)
    field.setFont_(NSFont.systemFontOfSize_(size))
    if colour:
        field.setTextColor_(colour())
    if wrap:
        field.setPreferredMaxLayoutWidth_(wrap)
    return field


def _stack(views, vertical: bool, spacing: float = 8.0, align=None):
    stack = NSStackView.stackViewWithViews_(views)
    stack.setOrientation_(int(vertical))
    stack.setSpacing_(spacing)
    if align is not None:
        stack.setAlignment_(align)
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


def _width(view, points: float):
    view.widthAnchor().constraintEqualToConstant_(points).setActive_(True)
    return view


def _box(view, width: float, inset: float):
    """A System Settings group: a rounded fill that follows light and dark, no outline."""
    box = NSBox.alloc().init()
    box.setBoxType_(NSBoxCustom)
    box.setTitlePosition_(NSNoTitle)
    box.setBorderWidth_(0)
    box.setCornerRadius_(10)
    box.setFillColor_(NSColor.quaternarySystemFillColor())
    box.setContentViewMargins_((0, 0))
    _pin(view, box.contentView(), inset, bottom=False)
    return _width(box, width)


def _line(views, spacing: float = 12.0):
    """A row of a group: full width, at least ROW tall, 12 pt in from the group's edges, its views centred."""
    row = _width(_stack(views, False, spacing), GROUP)
    row.setEdgeInsets_((8, 12, 8, 12))
    row.heightAnchor().constraintGreaterThanOrEqualToConstant_(ROW).setActive_(True)
    for view in views:  # the stack alone lets a two-line label touch the separators
        row.heightAnchor().constraintGreaterThanOrEqualToAnchor_constant_(view.heightAnchor(), 16).setActive_(True)
    return row


def _level():
    bar = NSLevelIndicator.alloc().init()
    bar.setLevelIndicatorStyle_(NSLevelIndicatorStyleContinuousCapacity)
    bar.setMaxValue_(1.0)
    return bar


def _separator():
    line = NSBox.alloc().init()
    line.setBoxType_(NSBoxSeparator)
    return _width(line, GROUP - 24)  # centred in the group: inset 12 pt on each side


def _symbol(name):
    if name is None:  # the Skydive tab: Parachute's own glyph
        icon = NSImage.alloc().initWithContentsOfFile_(str(menubar.ICON))
        icon.setSize_((24, 24))
        icon.setTemplate_(True)
        return icon
    return NSImage.imageWithSystemSymbolName_accessibilityDescription_(name, None)


def _size(tab):
    """A tab's size: its groups and their 20 pt margins (in a window, the tab's own fittingSize is its frame)."""
    return WIDTH, tab.subviews()[0].fittingSize().height + 40


def _fit(tabs, animate: bool) -> None:
    """The window to the selected tab's size, its top edge where it was."""
    vc, window = tabs.tabViewItems()[tabs.selectedTabViewItemIndex()].viewController(), tabs.view().window()
    size = _size(vc.view())
    vc.setPreferredContentSize_(size)
    if window is None or tuple(window.contentView().frame().size) == tuple(size):
        return  # typing within a line: nothing moves
    old = window.frame()
    new = window.frameRectForContentRect_(((old.origin.x, 0), size))
    new.origin.y = old.origin.y + old.size.height - new.size.height
    window.setFrame_display_animate_(new, True, animate and window.isVisible())


class _Tabs(NSTabViewController):
    def tabView_didSelectTabViewItem_(self, view, item):
        objc.super(_Tabs, self).tabView_didSelectTabViewItem_(view, item)
        _fit(self, True)

    def controlTextDidChange_(self, note):  # the token fields' delegate: they grow and shrink as you type
        regrow(note.object(), lambda: _fit(self, False))


class _Tokens(NSTokenField):
    def intrinsicContentSize(self):  # NSTokenField's ignores wrapping: as tall as its wrapped tokens instead
        needed = self.cell().cellSizeForBounds_(((0, 0), (GROUP - 24, 10_000))).height
        return (-1, token_height(round((needed - TOKEN_PAD) / TOKEN_LINE)))  # -1: NSViewNoIntrinsicMetric


class _Window:
    def __init__(self, ctl, setup, config_path, restart):
        self.ctl, self.setup, self.config_path, self.restart = ctl, setup, config_path, restart
        self.controls, self.stats = {}, menubar.Stats(ctl.cfg.log.ledger)
        self.titles, self.groups, self.notes, self.above = [], [], [], {}  # above: a row's separator
        self.window = None
        self.target = menubar._Target.alloc().init()
        self.target.actions = []
        tabs = _Tabs.alloc().init()
        tabs.setTabStyle_(NSTabViewControllerTabStyleToolbar)
        self.views = []
        for title, symbol, groups in TABS:
            vc = NSViewController.alloc().init()
            vc.setTitle_(title)
            vc.setView_(self._tab(groups))
            self.views.append(vc.view())
            item = NSTabViewItem.tabViewItemWithViewController_(vc)
            item.setLabel_(title)
            item.setImage_(_symbol(symbol))
            tabs.addTabViewItem_(item)
        self.sync(TEXTS)  # the notes' text first: their height counts
        for item, v in zip(tabs.tabViewItems(), self.views):  # each tab its own height, like System Settings
            item.viewController().setPreferredContentSize_(_size(v))
        self.window = NSWindow.windowWithContentViewController_(tabs)
        self.window.setStyleMask_(NSWindowStyleMaskTitled | NSWindowStyleMaskClosable)
        self.window.setToolbarStyle_(NSWindowToolbarStylePreference)
        self.window.setReleasedWhenClosed_(False)
        for kind, key, _, _ in rows():
            if kind == "tokens":
                self.controls[key].setDelegate_(tabs)
        _fit(tabs, False)
        self.window.center()

    # building

    def _bind(self, control, action):
        control.setTarget_(self.target)
        control.setAction_("act:")
        control.setTag_(len(self.target.actions))
        self.target.actions.append(action)
        return control

    def _tab(self, groups):
        parts, gaps = [], []  # gaps: (view, space after it)
        for title, group in groups:
            if title:
                heading = _width(_label(title, 12, NSColor.secondaryLabelColor), GROUP)
                self.titles.append(heading)
                parts.append(heading)
                gaps.append((heading, 6))
            rows = [self._row(*row) for row in group]
            if group[0][0] in ("models", "plain"):
                body = rows[0]
            else:
                lines = [rows[0]]
                for (_, key, _, _), row in zip(group[1:], rows[1:]):
                    self.above[key] = line = _separator()
                    lines += [line, row]
                body = _box(_stack(lines, True, 0), GROUP, 0)
            if group[0][0] != "plain":
                self.groups.append(body)
            parts.append(body)
            gaps.append((body, 18))
        stack = _stack(parts, True, 0, NSLayoutAttributeLeading)
        for view, space in gaps:
            stack.setCustomSpacing_afterView_(space, view)
        root = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, WIDTH, 100))
        _pin(_width(stack, GROUP), root, 20)
        return root

    def _buttons(self, keys):
        for k, title in keys:
            self.controls[k] = self._bind(NSButton.buttonWithTitle_target_action_(title, None, None),
                                          lambda k=k: self._button(k))
        return _stack([self.controls[k] for k, _ in keys], False)

    def _row(self, kind, key, label, note):
        if kind == "plain":
            return self._buttons(key)
        if kind == "models":
            return self._models(key)
        if kind == "bars":
            return _line([self._bars(key)])
        if kind == "allowance":
            bar, used, text = _level(), _label("", 12), _label("", 11, NSColor.secondaryLabelColor, GROUP - 24)
            used.widthAnchor().constraintGreaterThanOrEqualToConstant_(60).setActive_(True)  # the week bars' column
            used.setContentHuggingPriority_forOrientation_(751, 0)  # the bar takes the width
            row = _line([_stack([_width(_stack([_width(_label(label, 12), BAR_LABEL), bar, used], False), GROUP - 24),
                                 text], True, 4, NSLayoutAttributeLeading)])
            self.controls[key] = row, bar, used, text
            return row
        if kind == "note":
            self.controls[key] = control = _label("", 11, NSColor.secondaryLabelColor, GROUP - 24)
            self.notes.append(control)
            return _line([control])
        control = self._buttons(key) if kind in ("buttons", "helper") else self._control(kind, key)
        # what the control leaves the notes; a token field goes under them, full width, with room to wrap
        wrap = GROUP - 24 if kind == "tokens" else GROUP - 36 - control.fittingSize().width
        texts = [_label(label or "", wrap=wrap)] if label or not note else []
        if note:
            texts.append(_label(note, 11, NSColor.secondaryLabelColor, wrap))
            self.notes.append(texts[-1])
        if kind == "helper":
            self.controls["helper"] = texts[0]  # "Keyboard helper — <status>"
        left = _stack(texts, True, 2, NSLayoutAttributeLeading)
        if kind == "tokens":
            return _line([_stack([left, control], True, 6, NSLayoutAttributeLeading)])
        left.setHuggingPriority_forOrientation_(1, 0)  # the label takes the slack: controls sit on the right edge
        return _line([left, control])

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
        else:  # text, tokens: saved when editing ends (the wake word only by Save and Restart)
            c = _width(NSTextField.textFieldWithString_("") if kind == "text" else _Tokens.alloc().init(),
                       180 if kind == "text" else GROUP - 24)
            c.cell().setSendsActionOnEndEditing_(True)
            self._bind(c, lambda: self._text(key))
        c.setContentHuggingPriority_forOrientation_(751, 0)
        self.controls[key] = c
        return c

    def _bars(self, key):
        rows = []
        for label, _, colour in BARS:
            bar = _level()
            bar.setFillColor_(menubar.COLOURS[colour]())
            text = _width(_label("", 12), 60)
            rows.append((bar, text))
        self.controls[key] = rows
        return _stack([_width(_stack([_width(_label(label, 12), BAR_LABEL), bar, text], False), GROUP - 24)
                       for (label, _, _), (bar, text) in zip(BARS, rows)], True, 6)

    def _models(self, key):
        cards, width = [], (GROUP - 10) / 2  # two cards side by side, 10 pt apart
        for model, texts in menubar.MODELS.items():
            radio = NSButton.radioButtonWithTitle_target_action_(texts["card"], None, None)
            radio.setFont_(NSFont.boldSystemFontOfSize_(13))
            self._bind(radio, lambda m=model: (menubar.set_model(self.ctl, m, self.restart), self.sync()))
            top = _stack([radio] + ([_label(texts["badge"], 10, NSColor.systemBlueColor)] if texts["badge"] else []),
                         False, 6)
            body = _stack([top, _label(texts["line"], 11, NSColor.secondaryLabelColor, width - 24),
                           _label(" · ".join(texts["chips"]), 11, NSColor.tertiaryLabelColor)],
                          True, 4, NSLayoutAttributeLeading)
            cards.append((radio, _box(body, width, 12)))
        self.controls[key] = [radio for radio, _ in cards]
        boxes = [box for _, box in cards]
        row = _width(_stack(boxes, False, 10, NSLayoutAttributeTop), GROUP)
        boxes[1].heightAnchor().constraintEqualToAnchor_(boxes[0].heightAnchor()).setActive_(True)  # equal cards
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
        now = time.time()
        v = values(self.ctl.cfg, self.ctl.status(), self.setup, self.stats.get(now), self.ctl.stt.supports_language, now)
        off = v.pop("disabled")
        for kind, key, label, _ in rows():
            if kind in ("buttons", "helper", "plain"):
                for k, _ in key:
                    self.controls[k].setHidden_(kind == "helper" and k != v["helper_button"])
                if kind == "helper":
                    self.controls["helper"].setStringValue_(f"{label} — {v['helper']}")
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
            elif kind == "note":
                c.setStringValue_(value)
                c.superview().setHidden_(not value)  # the row, and the separator above it
                self.above[key].setHidden_(not value)
            elif kind == "allowance":
                (_, bar, used, text), (line, fraction, shown, colour) = c, value
                text.setStringValue_(line)
                used.setStringValue_(shown)
                bar.setHidden_(fraction is None)  # not seen yet: no bar
                if fraction is not None:
                    bar.setDoubleValue_(fraction)
                    bar.setFillColor_(menubar.COLOURS[colour]())
            elif kind == "bars":
                for (bar, text), (_, fraction, shown, _) in zip(c, value):
                    bar.setDoubleValue_(fraction)
                    text.setStringValue_(shown)
            elif key in texts:
                c.setObjectValue_(value) if kind == "tokens" else c.setStringValue_(value)
                c.invalidateIntrinsicContentSize()
            if kind in ("switch", "popup"):
                c.setEnabled_(key not in off)
        if self.window:  # new tokens, another Delivery note: the tab may be taller or shorter now
            _fit(self.window.contentViewController(), False)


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
