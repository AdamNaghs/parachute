"""Everything that touches the Skydive app. OWNER: task T3.

Skydive facts (verified 2026-12-16 on this Mac, Skydive 26.1214.1002552):
- App: ~/.codex/skydive/Skydive.app, bundle id com.openai.sky.dive.
  Agent service: com.openai.sky.CUAService. Both appear as CoreAudio client processes.
- Control+Space opens Skydive; pressing it again MINIMIZES (does not end the session).
- Skydive takes keyboard focus when it opens, but the user can click another app at any moment, so any
  other system-wide keystroke may land in the user's app. Everything except Control+Space goes through
  Accessibility (AX) on Skydive's own elements, which works whatever has focus.
- Billing: "Usage starts when you type or Skydive begins listening." Listening while you're
  silent is billed. Whether an open, idle, Typing-mode Skydive is billed is unknown.
- Probe v2: micwatch never sees Skydive's mic (it likely records via ScreenCaptureKit, shown as
  com.apple.replayd), so "listening" is read from the AX tree. Panel states (window "Skydive Launcher"):
  typing composer, voice connecting, voice listening, voice muted, and a voice pill the listening
  composer collapses into by itself after a few seconds. A task adds "Stop and hide composer".
- Live runs 1-3 (T10): 'Working' covers only planning; while Skydive acts, on-screen windows at CGWindow layers
  105/106 are up. Control+Space is ignored while busy; after a task ONE press hides the panel (~0.75 s).
NEVER post mouse events: any mouse movement hands control back from Skydive to the user.
"""
import contextlib
import math
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import Quartz
from AppKit import NSRunningApplication, NSWorkspace, NSWorkspaceOpenConfiguration
from ApplicationServices import (
    AXIsProcessTrusted,
    AXUIElementCopyActionNames,
    AXUIElementCopyAttributeValue,
    AXUIElementCreateApplication,
    AXUIElementCreateSystemWide,
    AXUIElementGetPid,
    AXUIElementPerformAction,
    AXUIElementSetAttributeValue,
    AXUIElementSetMessagingTimeout,
    AXValueGetValue,
    kAXValueCGPointType,
    kAXValueCGSizeType,
)

from parachute import clipboard, keyboard
from parachute.config import debug

BUNDLE_PREFIX = "com.openai.sky."
APP_BUNDLE_ID = "com.openai.sky.dive"
BUNDLE_IDS = (APP_BUNDLE_ID, APP_BUNDLE_ID + ".agent")  # the app and its SharedSupport/SkydiveHelper.app
# CGWindow layers of Skydive's on-screen windows (live runs 1-3, 2026-12-17). No AX or Screen Recording needed.
AGENT_LAYERS = (105, 106)  # agent cursor (28x40) and full-screen overlay: on screen exactly while Skydive acts
REPLY_LAYER = 102  # full-screen text overlay with answers/questions ("2+2=4"); hiding the panel removes it
PANEL_LAYER = 104  # the launcher and composer backdrop (the planner's window recorder, 2026-12-18)
HIDE_WAIT_S = 1.5  # after a hide: how long the panel gets to leave the screen

_PKG = Path(__file__).resolve().parent
_ROOT = _PKG.parent
# Parachute.app ships it next to the package (build_app.sh); a source checkout builds helpers/bin/micwatch.
_MICWATCH_PATHS = (_PKG / "bin" / "micwatch", _ROOT / "helpers/bin/micwatch")
_micwatch_missing_logged = False
_STARTED = time.monotonic()  # ~process start: an Accessibility grant after it may leave AX blind until relaunch
# Virtual key codes (HID-level, layout independent for these).
_SPACE = 49
_CTRL = Quartz.kCGEventFlagMaskControl

# Exact AX labels (Title/Description/Help, or Value of non-text nodes), lowercased, from probe v2 (2026-12-17).
LAUNCHER = "skydive launcher"  # window title; absent = panel hidden (AX can't see Skydive then)
BACKDROP = "skydive composer backdrop"  # window title: the composer, hanging below the launcher (T1b-3)
INSTRUCTIONS = "instructions"  # AXTextArea we put commands into (typing, connecting, listening, muted)
SPEAK = "speak to skydive"  # typing composer: starts voice
MUTE = "mute microphone"  # listening voice composer (value "Listening"); absent while connecting
UNMUTE = "unmute microphone"  # muted voice composer (value "Microphone muted")
MUTED = "microphone muted"
EXPAND = "expand voice input"  # voice pill (value "Listening"); may expand or stop listening (probe v3)
CANCEL = "cancel voice connection"  # voice connecting (value "Starting voice…")
STOP_AND_HIDE = "stop and hide composer"  # present while a task runs
WORKING = "working"  # brief AXStaticText during a task
STOP_SKYDIVE = "stop skydive"  # always present; effect unknown
DISMISS = "dismiss usage notice"
USAGE = "usage"  # the AXStaticText "Weekly usage · 10%" (help "Resets Tue 9:03 AM"), seen in Voice states
# Pressed in this order until AX stops showing "listening": pill -> Expand, then composer -> Mute.
STOP_LISTENING = (MUTE, CANCEL, EXPAND)
LISTENING_VALUES = ("listening", "starting voice")  # prefix of a non-text node's Value; the ellipsis varies
MUTED_VALUES = ("microphone muted",)  # prefix of a non-text node's Value (probe bc: "Microphone muted…")
NEVER_PRESS = (STOP_SKYDIVE, DISMISS, STOP_AND_HIDE)  # _press_named refuses these (the probe may press Stop and hide)
assert not any("unmute" in x or x in NEVER_PRESS + (SPEAK, UNMUTE) for x in STOP_LISTENING)
REPLAYD = "com.apple.replayd"
on_press = None  # optional callback(label) for every label this module presses; the probe logs with it
last_send = {"regrab_failed": False, "focus_retry": False, "paste_fallback": False,
             "clipboard_restore_failed": False}  # the last send_command; no text
last_hide = {"keyboard": "unknown", "hide_steps": [], "on_screen_after": False,
             "ax_hidden_after": False}  # P5: the last end_session's hide; fixed labels and booleans only
last_mute_buttons = None  # S1g: AXButton descriptions from the composer group when Unmute wasn't seen
_status_label_logged = False


def _wait(pred, timeout_s: float, step_s: float = 0.1) -> bool:
    """Poll pred() until true or timeout. Returns its last value."""
    end = time.monotonic() + timeout_s
    while not pred():
        if time.monotonic() >= end:
            return False
        time.sleep(step_s)
    return True


def _apps(bundle_id: str = APP_BUNDLE_ID) -> list:
    # Fresh without a run loop (T10 check: it saw a launch and a quit); NSWorkspace.runningApplications() doesn't.
    return list(NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle_id))


def is_running() -> bool:
    return any(not a.isTerminated() for a in _apps())


def _windows() -> list[dict]:
    """On-screen windows owned by Skydive (owner/bounds/layer only; no Screen Recording needed)."""
    pids = {a.processIdentifier() for a in _apps()}
    if not pids:
        return []
    infos = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID)
    return [dict(w) for w in infos or [] if w.get(Quartz.kCGWindowOwnerPID) in pids]


def _on_screen(layers) -> bool:
    return any(w.get(Quartz.kCGWindowLayer) in layers for w in _windows())


def reply_on_screen() -> bool:
    """True while Skydive's text overlay (an answer or question drawn on the screen) is up."""
    return _on_screen((REPLY_LAYER,))


def launcher_on_screen() -> bool:
    """P5: Skydive's panel is on screen, by the window server. AX can't tell: an app-hidden Skydive (AXHidden, so
    is_visible() is False) can keep its panel up. A Skydive window named "Skydive Launcher" when the window list
    gives names (other apps' window names need Screen Recording permission), else any Skydive window at
    PANEL_LAYER; a transparent one (alpha 0: the end of a fade) doesn't count. Passive: nothing pressed or focused."""
    for w in _windows():
        if not w.get(Quartz.kCGWindowAlpha, 1.0):
            continue
        name = w.get(Quartz.kCGWindowName)
        if str(name).lower() == LAUNCHER if name is not None else w.get(Quartz.kCGWindowLayer) == PANEL_LAYER:
            return True
    return False


def is_visible() -> bool:
    """True while AX shows the "Skydive Launcher" window (the panel). Other on-screen windows (overlays, the hide
    animation) don't count: they outlive the panel, and counting them made a second Control+Space re-open it.
    Always False without Accessibility permission, and while the app is hidden (T2's _hide_app)."""
    return any(str(_ax_attr(w, "AXTitle") or "").lower() == LAUNCHER for w in _ax_roots()) and not _app_hidden()


def _app_hidden() -> bool:
    """Skydive hidden as an app (Cmd-H style), read live from AX (NSRunningApplication.isHidden only changes with
    a run loop)."""
    return any(_ax_attr(AXUIElementCreateApplication(a.processIdentifier()), "AXHidden") is True for a in _apps())


def _keyboard_pid() -> int | None:
    """The process the user's next keystroke goes to: the owner of AX's system-wide focused element, else of the
    focused app. Passive AX reads; None if AX can't tell."""
    system = AXUIElementCreateSystemWide()
    AXUIElementSetMessagingTimeout(system, 1.0)
    for attr in ("AXFocusedUIElement", "AXFocusedApplication"):
        el = _ax_attr(system, attr)
        if el is not None:
            err, pid = AXUIElementGetPid(el, None)
            if err == 0:
                return pid
    return None


def keyboard_owner() -> str:
    """Who gets the user's next keystroke: "skydive", "other" or "unknown" (AX can't tell). T2's passive read."""
    pid = _keyboard_pid()
    return "unknown" if pid is None else "skydive" if pid in {a.processIdentifier() for a in _apps()} else "other"


def _frontmost_pid() -> int | None:
    """S1f: the frontmost app's pid (NSWorkspace; a passive read). None if there's none."""
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    return None if app is None else app.processIdentifier()


_draft_front = None  # S1f: _frontmost_pid() right after this draft's first char proved focus (type_draft); a clear
# ends the draft
OWNER_REREADS = 5  # S1f: an "unknown" keyboard owner is read again this many times, 50 ms apart (~0.25 s)


class NoKeyboard(RuntimeError):
    """S1f: a draft's keys or Return refused: Skydive may not get them. Why, in fixed words (the message and
    .flags, for the ledger): owner "other" | "unknown", frontmost_changed True | False."""

    def __init__(self, owner: str, frontmost_changed: bool):
        super().__init__(f"Skydive's composer doesn't have the keyboard (owner {owner}, frontmost_changed "
                         f"{str(frontmost_changed).lower()}); not submitted")
        self.flags = {"owner": owner, "frontmost_changed": frontmost_changed}


def _draft_keyboard() -> NoKeyboard | None:
    """S1f, before a draft's appended keys or its Return: None if Skydive gets them. T2's owner read: "skydive" → yes;
    "other" → no; "unknown" (AX often can't tell: 12 of 22 live session ends) → read again up to OWNER_REREADS times;
    still unknown → yes only if the frontmost app is the one recorded right after this draft's first char proved
    focus (_draft_front: switching apps changes it). No: the refusal, its reason in fixed words."""
    owner = keyboard_owner()
    for _ in range(OWNER_REREADS):
        if owner != "unknown":
            break
        time.sleep(0.05)
        owner = keyboard_owner()
    if owner == "skydive":
        return None
    changed = _draft_front is None or _frontmost_pid() != _draft_front
    return None if owner == "unknown" and not changed else NoKeyboard(owner, changed)


def has_keyboard() -> bool:
    """True if Skydive gets the user's next keystroke. False when another app does, or AX can't tell (T2: then
    Control+Space would first take the keyboard from the user's app)."""
    return keyboard_owner() == "skydive"


def _hide_app() -> None:
    """Hide Skydive like Cmd-H, with no key event and no activation (NSRunningApplication.hide), so the app the
    user is typing in keeps the keyboard. open() unhides it."""
    for app in _apps():
        app.hide()
    if on_press:
        on_press("hide app")


def _status_item():
    """Skydive's menu bar icon: the first AXMenuBarItem in its app's AXExtrasMenuBar (the app's, then its
    helper's). None if AX shows none."""
    for app in (a for b in BUNDLE_IDS for a in _apps(b)):
        el = AXUIElementCreateApplication(app.processIdentifier())
        AXUIElementSetMessagingTimeout(el, 1.0)
        bar = _ax_attr(el, "AXExtrasMenuBar")
        for item in (_ax_attr(bar, "AXChildren") or []) if bar is not None else []:
            if _ax_attr(item, "AXRole") == "AXMenuBarItem":
                return item
    return None


def _press_status_item(cancel=None) -> bool:
    """P5's last resort for a panel left on screen: AXPress Skydive's menu bar icon (the user's click on it
    minimizes the panel). An AX action: no mouse event, no key event. Its label (Skydive's own UI, never text) goes
    to stderr once per run. False if AX shows no such item, the press failed, or cancel (a HideCancel) was set."""
    global _status_label_logged
    item = _status_item()
    if not _status_label_logged:
        _status_label_logged = True
        label = "none" if item is None else _ax_label({k: _ax_attr(item, "AX" + k) for k in ("Title", "Description",
                                                                                          "Help")})
        print(f"skydive: status_item label={label[:60]!r}", file=sys.stderr, flush=True)
    if item is None:
        return False
    AXUIElementSetMessagingTimeout(item, 1.0)  # bounds the press, and so a cancel's wait for it
    with _unless(cancel) as go:
        if not go or _ax_press(item) != 0:
            return False
    if on_press:
        on_press("status item")
    return True


class HideCancel:
    """P5: stops the controller's hide tries. Every hide action (a Control+Space, an app hide, the icon's AXPress)
    checks it just before it starts, under its lock (_unless), so once set() returns no action is in flight and
    none can start. set() waits for at most the one action in flight: Control+Space ~0.03 s, an app hide (an
    asynchronous request) ~ms, the icon's AXPress at most its 1 s AX messaging timeout."""

    def __init__(self):
        self.lock, self._flag = threading.Lock(), threading.Event()

    def is_set(self) -> bool:
        return self._flag.is_set()

    def set(self) -> None:
        self._flag.set()
        with self.lock:  # the action in flight, if any, has returned
            pass


@contextlib.contextmanager
def _unless(cancel):
    """Around one hide action: yields False (don't act) once cancel is set; holds its lock while acting."""
    if cancel is None:
        yield True
        return
    with cancel.lock:
        yield not cancel.is_set()


def _parse_micwatch(text: str, prefix: str = BUNDLE_PREFIX) -> bool:
    """True if a micwatch line whose bundle id starts with `prefix` has input 1."""
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[1] == "1" and parts[2].startswith(prefix):
            return True
    return False


def _micwatch() -> Path | None:
    """The micwatch binary, bundled one first; None if there is none (never builds it)."""
    return next((p for p in _MICWATCH_PATHS if p.exists()), None)


def _replayd_input() -> bool:
    """micwatch: is com.apple.replayd (ScreenCaptureKit's daemon) capturing audio?"""
    global _micwatch_missing_logged
    path = _micwatch()
    build = _ROOT / "scripts/build_helpers.sh"
    try:
        if path is None:
            if ".app/Contents/" in str(_PKG) or not build.exists():  # inside Parachute.app: never compile
                if not _micwatch_missing_logged:
                    _micwatch_missing_logged = True
                    print("skydive: micwatch missing; replayd can't be read", file=sys.stderr, flush=True)
                return False
            subprocess.run([str(build)], check=True, capture_output=True)
            path = _MICWATCH_PATHS[1]
        out = subprocess.run([str(path)], check=True, capture_output=True, text=True, timeout=5).stdout
    except (subprocess.SubprocessError, OSError):  # micwatch sometimes hangs past its timeout
        return False
    return _parse_micwatch(out, REPLAYD)


def capturing() -> bool | None:
    """S1b: is Skydive's audio capture running (its mic "takes a second or two to start sometimes" after AX shows it
    listening)? micwatch's com.apple.replayd input: Skydive records through ScreenCaptureKit, so its own pid never
    shows; a proxy (any screen recorder trips it). None without micwatch: a passive read, never builds it."""
    return _replayd_input() if _micwatch() is not None else None


def mic_active() -> bool:
    """True if Skydive is listening: from its AX tree, or (only while its panel is hidden) replayd."""
    rows = _ax_rows()
    if _ax_listening(rows):
        return True
    # shortcut: replayd is an unconfirmed proxy (any screen recorder trips it); drop or keep after probe v3
    return is_running() and _ax_named(rows, LAUNCHER) is None and _replayd_input()


# --- Accessibility (AX) tree: read Skydive's state and press its buttons without keystrokes. Needs AX trust.
_AX_FIELDS = ("Role", "Subrole", "Title", "Description", "Help", "Value", "Enabled", "Focused")
_TEXT_ROLES = ("AXTextArea", "AXTextField")  # their Value is user text ("send mail"), never a control label


def frame() -> tuple[float, float, float, float] | None:
    """T1b: where the live transcript box goes, as an AX frame (x, y, w, h; top-left origin): the launcher window's,
    stretched down to the composer backdrop's bottom edge when that is lower (T1b-3: both float above the box), so
    the box sits centred on the launcher, below both. None while the launcher isn't up. A passive read: nothing
    pressed, focused or opened."""
    rects = {}
    for w in _ax_roots():
        title = str(_ax_attr(w, "AXTitle") or "").lower()
        if title in (LAUNCHER, BACKDROP) and title not in rects:
            pos, size = _ax_attr(w, "AXPosition"), _ax_attr(w, "AXSize")
            ok_p, p = AXValueGetValue(pos, kAXValueCGPointType, None) if pos else (False, None)
            ok_s, sz = AXValueGetValue(size, kAXValueCGSizeType, None) if size else (False, None)
            if ok_p and ok_s:
                rects[title] = float(p.x), float(p.y), float(sz.width), float(sz.height)
    if LAUNCHER not in rects:
        return None
    x, y, w, h = rects[LAUNCHER]
    if BACKDROP in rects:
        _, by, _, bh = rects[BACKDROP]
        h = max(h, by + bh - y)
    if not all(map(math.isfinite, (x, y, w, h))):  # AX can report inf: "not known", the box keeps its last spot
        return None
    return x, y, w, h


def _ax_attr(el, name: str):
    err, value = AXUIElementCopyAttributeValue(el, name, None)
    return value if err == 0 else None


def _ax_actions(el) -> list:
    err, names = AXUIElementCopyActionNames(el, None)
    return list(names or []) if err == 0 else []


def _ax_press(el, action: str = "AXPress") -> int:
    """Perform an AX action on the element (not a mouse event). Returns the AX error code, 0 = ok."""
    return AXUIElementPerformAction(el, action)


def _ax_set_value(el, text: str) -> int:
    return AXUIElementSetAttributeValue(el, "AXValue", text)


def focus_composer() -> bool:
    """Give keyboard focus back to Skydive's Instructions field, AX only: AXFrontmost on the app, then AXFocused
    on the field. Never Control+Space (on a visible panel it may hide it). True if AX accepted both; never
    raises. Not proof: send_command still checks the first char before typing or pasting the rest."""
    try:
        apps, field = _apps(), _ax_named(_ax_rows(), INSTRUCTIONS)
        if not apps or field is None:
            return False
        app = AXUIElementCreateApplication(apps[0].processIdentifier())
        return (AXUIElementSetAttributeValue(app, "AXFrontmost", True) == 0
                and AXUIElementSetAttributeValue(field[2], "AXFocused", True) == 0)
    except Exception:
        return False


def _ax_roots() -> list:
    """Windows (and menu-bar extras) of Skydive and its helper."""
    roots = []
    for app in (a for b in BUNDLE_IDS for a in _apps(b)):
        el = AXUIElementCreateApplication(app.processIdentifier())
        AXUIElementSetMessagingTimeout(el, 1.0)  # a busy Skydive must not hang us
        roots += list(_ax_attr(el, "AXWindows") or []) + [x for x in [_ax_attr(el, "AXExtrasMenuBar")] if x]
    return roots


def _ax_walk(roots, max_depth: int = 15, limit: int = 3000) -> list[tuple[int, dict, object]]:
    """Flatten AX subtrees into (depth, node, element) rows in document order."""
    rows, stack = [], [(0, r) for r in reversed(roots)]
    while stack and len(rows) < limit:
        depth, el = stack.pop()
        node = {k: _ax_attr(el, "AX" + k) for k in _AX_FIELDS}
        if node["Value"] is not None:
            node["Value"] = str(node["Value"])[:80]
        node["Actions"] = _ax_actions(el)
        rows.append((depth, node, el))
        if depth < max_depth:
            stack += [(depth + 1, c) for c in reversed(_ax_attr(el, "AXChildren") or [])]
    return rows


def _ax_label(node: dict) -> str:
    return " ".join(str(node[k]) for k in ("Title", "Description", "Help", "Value") if node.get(k))


def _ax_labels(rows) -> list[str]:
    """Every non-empty label in order: a compact, comparable view of the panel."""
    return [lb[:40] for _, n, _ in rows if (lb := _ax_label(n))]


def _ax_rows() -> list:
    """Skydive's AX tree. Empty without AX trust or when Skydive isn't running: never raises."""
    return _ax_walk(_ax_roots())


def _ax_named(rows, name: str):
    """First row whose Title, Description or Help (or Value, for non-text nodes) equals `name`, case-insensitive."""
    for row in rows:
        n = row[1]
        keys = ("Title", "Description", "Help") + (() if n["Role"] in _TEXT_ROLES else ("Value",))
        if any(str(n.get(k) or "").lower() == name for k in keys):
            return row
    return None


def _ax_listening(rows) -> bool:
    return any(str(n.get("Value") or "").lower().startswith(LISTENING_VALUES)
               for _, n, _ in rows if n["Role"] not in _TEXT_ROLES)


def _ax_muted(rows) -> bool:
    return (_ax_named(rows, UNMUTE) is not None
            or any(str(n.get("Value") or "").lower().startswith(MUTED_VALUES)
                   for _, n, _ in rows if n["Role"] not in _TEXT_ROLES))


def _composer_group_idx(rows) -> int | None:
    """S1g: index of the composer group (AXTextArea Instructions -> AXScrollArea -> non-window parent), else None."""
    field = _ax_named(rows, INSTRUCTIONS)
    if field is None or field[1]["Role"] != "AXTextArea":
        return None
    idx = next((i for i, r in enumerate(rows) if r is field), -1)
    if idx < 0:
        return None
    d = field[0]
    p1 = next((i for i in range(idx - 1, -1, -1) if rows[i][0] == d - 1), None)
    if p1 is None or rows[p1][1]["Role"] != "AXScrollArea":
        return None
    p2 = next((i for i in range(p1 - 1, -1, -1) if rows[i][0] == d - 2), None)
    if p2 is None or rows[p2][1]["Role"] in ("AXWindow", "AXApplication"):
        return None
    return p2


def _mute_buttons(rows) -> list[str]:
    """S1g: AXButton descriptions only from the composer group (never values, text or whole window)."""
    p2 = _composer_group_idx(rows)
    if p2 is None:
        return []
    base_depth, out = rows[p2][0], []
    for depth, n, _ in rows[p2 + 1:]:
        if depth <= base_depth:
            break
        if n["Role"] != "AXButton":
            continue
        desc = str(n.get("Description") or "").strip()[:60]
        if desc:
            out.append(desc)
            if len(out) >= 20:
                break
    return out


def _busy(rows) -> bool:
    """Planning ('Working' / 'Stop and hide composer' in AX) or acting (agent windows on screen). 'Working' alone
    misses acting: live it dropped 0.2 s before the agent windows came up, and some tasks never showed it."""
    return _ax_named(rows, STOP_AND_HIDE) is not None or _ax_named(rows, WORKING) is not None or \
        _on_screen(AGENT_LAYERS)


def _press_named(rows, name: str) -> bool:
    """AXPress the control labelled exactly `name`. False if it isn't there or the press failed."""
    if name in NEVER_PRESS:
        raise RuntimeError(f"refusing to press {name!r}")
    row = _ax_named(rows, name)
    if row is None or _ax_press(row[2]) != 0:
        return False
    if on_press:
        on_press(name)
    return True


def _check_accessibility() -> None:
    if not AXIsProcessTrusted():
        raise PermissionError(
            "Parachute needs Accessibility permission to control Skydive. Open System Settings > "
            "Privacy & Security > Accessibility, enable the app Parachute runs in (e.g. "
            "Terminal), then restart that app."
        )


def _post(key: int, down: bool, flags: int = 0) -> None:
    ev = Quartz.CGEventCreateKeyboardEvent(None, key, down)
    Quartz.CGEventSetFlags(ev, flags)  # explicit flags so a held physical modifier can't leak in
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)  # HID tap so the global Control+Space hotkey fires


def _press(key: int, flags: int = 0) -> None:
    """System-wide key press. Only Control+Space (a global hotkey) is allowed: focus can't be relied on."""
    if (key, flags) != (_SPACE, _CTRL):
        raise RuntimeError("refusing system-wide keystroke other than Control+Space: Skydive may not have "
                           "keyboard focus, so it could land in the user's app")
    _check_accessibility()
    _post(key, True, flags)
    _post(key, False, flags)
    time.sleep(0.03)


def open(cancelled=None) -> None:
    """Launch Skydive if needed and make its panel visible (Control+Space only if not visible).
    cancelled(): checked between steps and inside waits; once true, returns without starting the next step."""
    stopped = cancelled or (lambda: False)
    if stopped():
        return
    _check_accessibility()
    if not is_running():
        ws = NSWorkspace.sharedWorkspace()
        url = ws.URLForApplicationWithBundleIdentifier_(APP_BUNDLE_ID)
        if url is None:
            raise RuntimeError(f"{APP_BUNDLE_ID} is not installed")
        if stopped():
            return
        ws.openApplicationAtURL_configuration_completionHandler_(url, NSWorkspaceOpenConfiguration.configuration(), None)
        if not _wait(lambda: stopped() or is_running(), 10):
            raise RuntimeError("Skydive did not start within 10 s")
        if stopped():
            return
        _wait(lambda: stopped() or is_visible(), 2)  # it may show its panel by itself on launch
    if stopped():
        return
    visible = is_visible()
    if stopped():
        return
    if not visible and _app_hidden():  # _hide_app hid it: show it the same way, then press only if needed
        for app in _apps():
            if stopped():
                return
            app.unhide()
        _wait(lambda: stopped() or is_visible(), 1)
    if stopped():
        return
    visible = is_visible()
    if stopped():
        return
    if not visible:
        _press(_SPACE, _CTRL)
        if not _wait(lambda: stopped() or is_visible(), 2):
            if stopped():
                return
            print(f"skydive: open_failed {_ax_diagnostic()}", file=sys.stderr, flush=True)
            raise RuntimeError("Skydive panel did not appear after Control+Space")
    if stopped():
        return
    # the panel renders lazily, and may open straight into the voice pill or "connecting"
    _wait(lambda: stopped() or any(_ax_named(rows, x) for rows in [_ax_rows()] for x in (INSTRUCTIONS, EXPAND, CANCEL)), 2)


def _ax_diagnostic() -> str:
    """Why AX didn't see the panel: per Skydive process, the AXWindows read's error and each window's role/title.
    Titles, roles, counts and error codes only: never values or field text."""
    parts = []
    for b in BUNDLE_IDS:
        for app in _apps(b):
            pid = app.processIdentifier()
            err, wins = AXUIElementCopyAttributeValue(AXUIElementCreateApplication(pid), "AXWindows", None)
            wins = list(wins or []) if err == 0 else []  # raw AXError: -25211 API disabled, -25204 cannot complete
            titles = ", ".join(f"{_ax_attr(w, 'AXRole')} {_ax_attr(w, 'AXTitle')!r}" for w in wins)
            parts.append(f"{b} pid={pid} windows_err={err} n_windows={len(wins)} titles=[{titles}]")
    return (f"trusted={bool(AXIsProcessTrusted())} uptime_s={round(time.monotonic() - _STARTED)} "
            f"roots={len(_ax_roots())} " + ("; ".join(parts) or "no Skydive process"))


def _listening() -> tuple[bool | None, str]:
    """(listening, signal). None: can't tell (no Skydive window for AX and no micwatch)."""
    rows = _ax_rows()
    if _ax_listening(rows):
        return True, "ax"
    if _micwatch() is not None:
        return _replayd_input(), "replayd"  # shortcut: any screen recorder trips it (then we quit Skydive)
    if any(d == 0 and n["Role"] == "AXWindow" for d, n, _ in rows):
        return False, "ax"
    return None, "no_ax_window_no_micwatch"


def failsafe() -> str:
    """After a session ends on an error (we may have pressed Control+Space and lost track of the panel): make sure
    Skydive isn't listening. Check; else ensure_typing; else hide; else quit. Never touches a busy Skydive.
    One pass, no loop. Returns the step that settled it."""
    def say(step, listening=None, signal=""):
        print(f"skydive: failsafe step={step} listening={listening} {signal}".rstrip(), file=sys.stderr, flush=True)
    if not is_running():
        say("not_running", False)
        return "not_running"
    for step, act in (("check", None), ("ensure_typing", ensure_typing), ("hide", _hide)):
        if busy():
            say("skip_busy")
            return "skip_busy"
        if act:
            try:
                act()
            except (RuntimeError, PermissionError) as e:
                say(f"{step}_failed ({type(e).__name__})")
        listening, signal = _listening()
        say(step, listening, signal)
        if listening is False:
            return step
    quit()
    say("quit")
    return "quit"


def ensure_typing(timeout_s: float = 4.0) -> bool:
    """Make Skydive stop listening (the end state may be muted Voice, not Typing). True if not listening.

    Presses the STOP_LISTENING labels in order until AX no longer shows "listening": the voice pill
    first expands (or stops), then the listening composer gets Mute; "connecting" gets Cancel.
    """
    if not mic_active():
        return True
    if not is_visible():
        if busy():  # open() is Control+Space: never on a busy Skydive, not even at exit
            print("skydive: mic_left_on reason=busy_hidden", file=sys.stderr, flush=True)
            return False
        if not has_keyboard():  # T2: open() would take the keyboard from the app the user is typing in
            print("skydive: mic_left_on reason=keyboard_elsewhere", file=sys.stderr, flush=True)
            return False
        open()
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        rows = _ax_rows()
        if not _ax_listening(rows):
            return True
        name = next((x for x in STOP_LISTENING if _ax_named(rows, x)), None)
        if name and _press_named(rows, name):
            before = _ax_labels(rows)
            _wait(lambda: _ax_labels(_ax_rows()) != before, 1)  # noqa: B023 (called right here)
        else:
            time.sleep(0.2)  # the panel animates between states
    return not _ax_listening(_ax_rows())


def _press_voice(rows, cancelled=None) -> str | None:
    """AXPress "Unmute microphone" (muted), else "Speak to Skydive" (typing, or working: busy_listen presses it
    there): the label pressed, else None."""
    for name in (UNMUTE, SPEAK):
        if cancelled and cancelled():
            return None
        if _press_named(rows, name):
            return name
    return None


def ensure_voice(timeout_s: float = 1.5, cancelled=None) -> bool:
    """If Skydive isn't listening, AXPress "Unmute microphone" (muted) or "Speak to Skydive" (typing)
    and wait for AX to show it listening. True if listening. cancelled(): stops before opening or pressing."""
    stopped = cancelled or (lambda: False)
    if stopped():
        return False
    if mic_active():
        return True
    if not is_visible():
        open(cancelled=stopped)
    if stopped():
        return False
    if not _press_voice(_ax_rows(), stopped):
        return False
    return _wait(lambda: stopped() or _ax_listening(_ax_rows()), timeout_s) and not stopped()


def _connecting(rows) -> bool:
    """S1e: Skydive's voice session still connecting: "Cancel voice connection" (exact label), or a label starting
    "Starting voice" (its ellipsis, "…" or "...", may vary). Not capturing yet; Mute isn't there."""
    return (_ax_named(rows, CANCEL) is not None
            or any(lb.lower().startswith("starting voice") for lb in _ax_labels(rows)))


def voice_state() -> str:
    """S1f/S1g: one AX read of the voice panel after a failed mute: "muted" (Unmute or MUTED_VALUES), "connecting",
    "listening" or "unknown" (none of those, or the read failed)."""
    try:
        rows = _ax_rows()
    except (RuntimeError, PermissionError):
        return "unknown"
    if _ax_muted(rows):
        return "muted"
    if _connecting(rows):  # before listening: a chime over a voice that isn't capturing would lose the command
        return "connecting"
    return "listening" if _ax_listening(rows) else "unknown"


def mute(timeout_s: float = 3.0, connect_cap_s: float = 8.0, cancelled=lambda: False,
         confirm_s: float = 2.0, max_presses: int = 3) -> tuple[str | None, float, int]:
    """S1c/S1e/S1f/S1g: AXPress "Mute microphone" (exact label) the moment it's there, then wait up to confirm_s
    for AX to show muted (_ax_muted: Unmute or MUTED_VALUES); "Mute microphone" still shown: pressed again (Skydive
    ignored it), at most max_presses presses, each before connect_cap_s after the start (the last one's wait may run
    up to confirm_s past it). If confirm expires with Mute gone (or max_presses/cap reached), a successful non-empty
    read showing neither listening nor connecting counts as muted; an exception stays "no_confirm". When Unmute wasn't
    seen, last_mute_buttons records AXButton descriptions from the composer group. Polled every 50 ms
    until min(connect_cap_s after the start, timeout_s after the last read that showed Skydive connecting (_connecting;
    never connecting: the start)): a slow voice connection isn't capturing, so waiting through it loses nothing. Never
    presses "Cancel voice connection" (it ends the voice session). cancelled(): read before each poll and press and
    during each wait; once true, nothing more is pressed. Returns (fail, connect_s, presses): fail None (muted),
    "no_button" (Mute never showed), "no_confirm" (pressed, not confirmed) or "cancelled"; connect_s: the start to
    the last read that showed it connecting. No keys, no Control+Space."""
    global last_mute_buttons
    last_mute_buttons = None
    start = time.monotonic()
    seen, presses = start, 0  # the last read that showed it connecting; Mute presses
    while not cancelled():
        rows = _ax_rows()
        now = time.monotonic()
        if _press_named(rows, MUTE):
            presses += 1
            seen_rows = []

            def muted_now():
                if cancelled():
                    return True
                cur = _ax_rows()
                seen_rows[:] = cur
                return _ax_muted(cur)

            confirmed = _wait(muted_now, confirm_s)
            if cancelled():
                break
            if confirmed:
                if _ax_named(seen_rows, UNMUTE) is None:
                    last_mute_buttons = _mute_buttons(seen_rows)
                return None, seen - start, presses
            try:
                after = _ax_rows()
            except (RuntimeError, PermissionError):
                last_mute_buttons = []
                return "no_confirm", seen - start, presses
            if (presses >= max_presses or time.monotonic() >= start + connect_cap_s
                    or _ax_named(after, MUTE) is None):
                if _ax_named(after, UNMUTE) is None:
                    last_mute_buttons = _mute_buttons(after)
                if after and not _ax_listening(after) and not _connecting(after):
                    return None, seen - start, presses
                return "no_confirm", seen - start, presses
            continue  # Mute still shown: press it again
        if _connecting(rows):
            seen = now
        if now >= min(start + connect_cap_s, seen + timeout_s):
            return "no_button", seen - start, presses
        time.sleep(0.05)
    return "cancelled", seen - start, presses


def confirm_listening(timeout_s: float = 1.0, cancelled=lambda: False) -> bool:
    """S1h: poll AX after a fast unmute press until Skydive shows listening (or cancelled/timeout)."""
    return _wait(lambda: cancelled() or _ax_listening(_ax_rows()), timeout_s) and not cancelled()


def unmute(timeout_s: float = 1.0, cancelled=lambda: False, confirm: bool = True) -> tuple[str, bool]:
    """S1c/S1h: after the typed start's Return: ensure_voice's press (_press_voice) the moment a button shows, for up
    to timeout_s: "Unmute microphone", else "Speak to Skydive" (probe v2's working panel shows Speak, not Unmute; a
    new voice session). If confirm, waits up to timeout_s for AX to show it listening (bare-wake path); else returns
    immediately after the press (S1h fast handover). No keys, no Control+Space. Returns (the button pressed:
    "unmute", "speak" or "none"; listening/pressed). cancelled(): read before each press and on each poll; once
    true, no press and no more waiting (the caller checks it again and mutes what a press raced)."""
    pressed = None

    def press():
        nonlocal pressed
        pressed = _press_voice(_ax_rows(), cancelled)
        return pressed or cancelled()
    ok = _wait(press, timeout_s, 0.05) and pressed is not None
    listening = ok and (confirm_listening(timeout_s, cancelled) if confirm else True)
    return {UNMUTE: "unmute", SPEAK: "speak"}.get(pressed, "none"), listening


class NoComposer(RuntimeError):
    """The panel came up as the voice pill and Expand didn't bring the text box. Fixed text: safe for the menu."""

    def __init__(self):
        super().__init__("Skydive opened as the voice pill; Parachute couldn't reach its text box")


def ensure_composer(timeout_s: float = 1.5) -> bool:
    """True if the Instructions field is there. On the voice pill: AXPress the first Expand once, wait for the
    field, then stop Skydive listening if it still is (the pill listens). No retry loop. Never while busy:
    send_command checks that first."""
    rows = _ax_rows()
    if _ax_named(rows, INSTRUCTIONS):
        return True
    if _press_named(rows, EXPAND):
        _wait(lambda: _ax_named(_ax_rows(), INSTRUCTIONS) is not None, timeout_s)
    if mic_active():
        ensure_typing()
    rows = _ax_rows()
    if _ax_named(rows, INSTRUCTIONS):
        return True
    labels = [lb[:40] for _, n, _ in rows if n["Role"] not in _TEXT_ROLES and (lb := _ax_label(n))]  # never text
    print(f"skydive: no_composer labels={labels}", file=sys.stderr, flush=True)
    return False


def _field_text() -> str | None:
    """The Instructions field's full text, read fresh (a stale AX element can't be trusted); None if absent or its
    AXValue can't be read (unknown, never "")."""
    row = _ax_named(_ax_rows(), INSTRUCTIONS)
    value = None if row is None else _ax_attr(row[2], "AXValue")
    return None if value is None else str(value)


_owned = None  # S1f: the field value Parachute last verified there (exact read-back), else None. To clear only
# Parachute's own draft (S1, item 9's early open), call clear_draft(owned=True): never anyone else's text.
_writing = None  # the text of a write that started against a verified field: its keys may have landed in part


def _is_owned(held: str | None, exact: bool = False) -> bool:
    """S1f: the field (held: read fresh; None: unknown) is Parachute's: exactly the verified value, or (unless exact)
    a start of the write in flight (what its keys left)."""
    return held is not None and (held == _owned or (not exact and _writing is not None and _writing.startswith(held)))


def drop_writing() -> None:
    """S1f (A1 #6): expire any in-flight partial-write authority when a wake attempt exits."""
    global _writing
    _writing = None


def clear_draft(owned: bool = False, exact: bool = False) -> int:
    """AX-clear the Instructions field (drafts survive hide and open). Returns how many characters it held, never
    the text; RuntimeError if the field is missing or won't clear (removal needs a read of ""). owned (S1): only
    Parachute's own value (_is_owned); an empty field is left as it is; unknown or anyone else's text →
    RuntimeError, nothing cleared. Ownership goes only with a confirmed clear."""
    global _owned, _writing, _draft_front
    field = _ax_named(_ax_rows(), INSTRUCTIONS)
    if field is None:  # e.g. the voice pill; ensure_typing() expands it
        raise RuntimeError("Skydive's Instructions field not found in its Accessibility tree")
    held = _ax_attr(field[2], "AXValue")
    held = None if held is None else str(held)
    if owned and held == "":
        _owned = _writing = None
        return 0
    if owned and not _is_owned(held, exact=exact):
        raise RuntimeError("Skydive's field holds text Parachute didn't type, or can't be read; not cleared")
    err = _ax_set_value(field[2], "")
    if err or not _wait(lambda: _field_text() == "", 0.5):
        raise RuntimeError(f"couldn't clear Skydive's Instructions field (AX error {err})")
    _owned = _writing = _draft_front = None
    return len(held or "")


def _type_first(c: str, owned: bool = False) -> bool:
    """AX-clear the Instructions field and type `c`. True if it landed there; else Backspace (it went to the
    front app) and False. owned (S1): exact-match owned clear only, aborting on foreign/unreadable text."""
    clear_draft(owned=True, exact=True) if owned else clear_draft()
    keyboard.type_text(c)
    if _wait(lambda: _field_text() == c, 1):
        return True
    keyboard.key("backspace")
    return False


def send_command(text: str) -> None:
    """Put `text` into Skydive's Instructions field and press Return. Sets `last_send` (no text in it).

    Skydive ignores synthetic key events, so keys go through the root keyboard helper (parachute.keyboard), which
    types into whatever has keyboard focus. The first char is typed alone to prove the composer has focus; if it
    misses (a visible panel left unfocused), one Control+Space focuses the panel (or hides it: then open() brings
    it back focused) and the first char is retried once. Never presses while Skydive is busy. Only then does the
    rest go on the clipboard (this Mac only, marked transient) and get pasted with Command-V, so a command is never
    pasted into the wrong app; the user's clipboard is put back afterwards. If the clipboard holds something that
    can't be read back (so couldn't be restored), it is left alone and the rest is typed instead. The field must
    then match exactly, or this raises RuntimeError without pressing Return. Error messages never contain the
    command text.
    """
    last_send.update(regrab_failed=False, focus_retry=False, paste_fallback=False, clipboard_restore_failed=False)
    text = keyboard.normalize(text)
    if not text:
        raise RuntimeError("command is empty after converting it to plain ASCII")
    if busy():  # it's driving another app: no focus grab, no keys, no clipboard
        raise RuntimeError("Skydive is busy; not typing")
    if not is_visible():
        raise RuntimeError("Skydive panel is not visible; call open() first")
    if not ensure_composer():  # the voice pill has no text box; the caller ends the session (end_action)
        raise NoComposer()
    last_send["regrab_failed"] = not focus_composer()  # the user may have clicked elsewhere since it opened
    if not _type_first(text[0]):
        last_send["focus_retry"] = True
        if busy():  # Skydive ignores Control+Space while busy
            raise RuntimeError("Skydive's composer didn't have keyboard focus")
        # shortcut: one focus retry per command; add more only if live runs show a 2nd miss that a retry fixes
        _press(_SPACE, _CTRL)  # checks AX trust; on a visible-but-unfocused panel it focuses it (live run 2)
        if _wait(lambda: not is_visible(), 0.8):  # it hid the panel instead
            open()
        if not _type_first(text[0]):
            raise RuntimeError("Skydive's composer didn't have keyboard focus")
    if len(text) > 1:
        try:
            with clipboard.holding(text[1:]):
                # shortcut: Command-V goes out at the US V-key position; on other layouts the exact match catches it
                keyboard.key("paste")
                matched = _wait(lambda: _field_text() == text, 1.5)  # still holding: Skydive reads it on Command-V
        except clipboard.Unreadable:  # raised before any clipboard write: type instead (~12 ms/char)
            last_send["paste_fallback"] = True
            keyboard.type_text(text[1:])
            matched = _wait(lambda: _field_text() == text, 1.5)
        finally:
            last_send["clipboard_restore_failed"] = clipboard.restore_failed
        if not matched:
            raise RuntimeError(f"command ({len(text)} chars) didn't match Skydive's field; not submitted")
    keyboard.key("return")


def type_draft(text: str) -> None:
    """S1d (start_while_talking): make the Instructions field read `text`, with no Return, through the keyboard helper
    (TYPE only). Never a mode switch (ensure_typing / Command+D would turn the mic off), never Control+Space, never
    the clipboard. The field (read back fresh) must be empty or Parachute's own (_is_owned); else RuntimeError,
    nothing typed or cleared (unknown, or someone else's edit). If it already starts what `text` says and Skydive
    has the keyboard, only the rest is typed; else (the first round, or a longer decode revised an earlier word) the
    field is AX-cleared and retyped, its first char alone to prove the field has focus. The field must then match
    exactly: then it is Parachute's (_owned); else RuntimeError. A refusal before any key claims nothing. Never
    clears on a failure: the caller's one clear does (S1: _early_clear, only Parachute's own value)."""
    text = keyboard.normalize(text)
    if not text:
        raise RuntimeError("draft is empty after converting it to plain ASCII")
    if busy():
        raise RuntimeError("Skydive is busy; not typing")
    if _ax_named(_ax_rows(), INSTRUCTIONS) is None:  # ensure_composer would mute a listening pill: never here
        raise NoComposer()
    global _owned, _writing, _draft_front
    held = _field_text()
    if held == text and _is_owned(held, exact=True):
        return
    if held != "" and not _is_owned(held):  # S1f: unknown, or someone else's text: never typed over or cleared
        raise RuntimeError("Skydive's field holds text Parachute didn't type, or can't be read; not typing")
    if held and text.startswith(held) and _draft_keyboard() is None:  # T2: never keys for the user's own app
        _writing = text
        keyboard.type_text(text[len(held):])
    else:
        focus_composer()  # AX only
        before_front = _frontmost_pid()  # A1 #1: sample before the proof key, not only after read-back
        if not _type_first(text[0], owned=True):  # A1 #6: exact owned clear after refocusing
            raise RuntimeError("Skydive's composer didn't have keyboard focus")
        after_front = _frontmost_pid()
        if before_front is None or after_front != before_front:
            _owned, _writing, _draft_front = text[0], None, None
            raise RuntimeError("Skydive's composer lost focus during first-char proof; not typing")
        _writing, _draft_front = text, before_front  # stable non-null baseline for "unknown" later
        if len(text) > 1:
            keyboard.type_text(text[1:])
    if not _wait(lambda: _field_text() == text, 1.5):
        raise RuntimeError(f"draft ({len(text)} chars) didn't match Skydive's field")
    _owned, _writing = text, None


def submit_draft(text: str, ready=None) -> bool | None:
    """S1: press Return on the Instructions field, only if Skydive is up, not busy, the field reads exactly `text`
    (normalized) and Skydive gets the keyboard (S1f's _draft_keyboard: else NoKeyboard, its reason in fixed words.
    Not the field's AXFocused: probe run 1 read it False with the caret in the field). The slow window walk (is_visible) first, then
    as late as AX allows: a fresh busy read, the full field value, the owner, then ready() (the controller's
    in-memory veto), then the key. AX has no atomic snapshot: any change seen → RuntimeError, nothing pressed. ready()
    False → None, nothing pressed. False if Return failed. Never clears: the caller's one clear does."""
    if not is_visible():
        raise RuntimeError("Skydive's composer doesn't have the keyboard; not submitted")
    rows = _ax_rows()
    if _busy(rows):
        raise RuntimeError("Skydive is busy; not submitted")
    field = _ax_named(rows, INSTRUCTIONS)
    # shortcut: sequential AX reads (busy, value, owner), no atomic snapshot: a change in their ms gap still sends;
    # re-validate through dispatch only if the ledger ever shows a Return on a changed field (A1 #5, accepted)
    if field is None or _ax_attr(field[2], "AXValue") != keyboard.normalize(text):
        raise RuntimeError("Skydive's field changed before Return; not submitted")
    refused = _draft_keyboard()  # a Return must never land in another app
    if refused:
        raise refused
    if ready is not None and not ready():
        return None
    try:
        keyboard.key("return")
    except RuntimeError:
        return False
    global _owned, _writing
    _owned = _writing = None  # sent: Skydive takes the field's text
    return True


def send_prefix(text: str, ready=None) -> bool | None:
    """S1: type_draft(text), then submit_draft(text): `text` typed (or what the field holds finished), then Return,
    while Skydive is muted. RuntimeError if it couldn't be typed or submitted; None if ready() said no; False if
    Return failed. What it typed is left for the caller's one clear."""
    type_draft(text)
    return submit_draft(text, ready)


def stop_task() -> None:
    """If Skydive is working, AXPress "Stop Skydive" (exact label); otherwise do nothing (it did nothing idle)."""
    # shortcut: unverified during a task (probe g blocked by submit); re-check after the next probe
    rows = _ax_rows()
    row = _ax_named(rows, STOP_SKYDIVE) if _busy(rows) else None
    if row is not None:
        _ax_press(row[2])  # the only press of "Stop Skydive"; _press_named still refuses it


_USAGE_TEXT = re.compile(r"\s*([\w-]+)\s+usage\s*\W*\s*(\d{1,3})\s*%\s*", re.IGNORECASE)
_usage_unknown: set[str] = set()  # raw texts already logged (debug): one line per unknown shape


def parse_usage(value, help=None) -> dict | None:
    """Skydive's "<Window> usage · N%" (+ help "Resets <when>") -> {"window", "used_pct", "resets"}; None for any
    other shape. N% is read as used (an assumption from probe v2: 10% early in the week)."""
    m = _USAGE_TEXT.fullmatch(str(value or ""))
    if not m:
        raw = str(value or "")[:80]  # Skydive's UI text, never the user's speech
        if raw not in _usage_unknown:
            _usage_unknown.add(raw)
            debug(lambda: f"skydive: usage text in an unknown shape: {raw!r}")
        return None
    resets = re.sub(r"^\s*resets\s+", "", str(help or ""), flags=re.IGNORECASE).strip() or None
    return {"window": m[1].lower(), "used_pct": min(int(m[2]), 100), "resets": resets}


def _resets_near(rows, i: int) -> str | None:
    """A sibling of rows[i] (same depth, same parent) labelled "Resets …": the reset time if Skydive splits it out."""
    depth = rows[i][0]
    for step in (-1, 1):
        j = i + step
        while 0 <= j < len(rows) and rows[j][0] >= depth:
            n = rows[j][1]
            if rows[j][0] == depth and n["Role"] not in _TEXT_ROLES:
                for k in ("Value", "Title", "Description", "Help"):
                    if str(n.get(k) or "").lower().startswith("resets "):
                        return str(n[k])
            j += step
    return None


def usage() -> dict | None:
    """Skydive's usage notice, wherever its windows show one: the first node (any window of either process, within
    _ax_walk's caps) whose value, title or description reads "<window> usage · N%"; resets from its help or a
    "Resets …" sibling. Attribute reads only: never opens Skydive, switches modes or presses anything (that would
    bill), never presses "Dismiss usage notice" (NEVER_PRESS). Text fields are skipped: their value is the user's."""
    rows = _ax_rows()
    for i, (_, n, _) in enumerate(rows):
        if n["Role"] in _TEXT_ROLES:
            continue
        for k in ("Value", "Title", "Description"):
            text = str(n.get(k) or "")
            if "%" in text and "usage" in text.lower():  # cheap filter: parse_usage only on likely notices
                help_ = n.get("Help") if str(n.get("Help") or "").lower().startswith("resets") else None
                if u := parse_usage(text, help_ or _resets_near(rows, i)):
                    return u
    return None


def busy() -> bool:
    """True while Skydive plans or acts ('Working'/'Stop and hide composer' in AX, or its agent windows)."""
    return _busy(_ax_rows())


def _state(rows) -> str:
    if _busy(rows):
        return "working"
    if _ax_listening(rows):
        return "listening"
    if _ax_named(rows, MUTED):
        return "muted"
    if _ax_named(rows, SPEAK):
        return "idle_typing"
    if _ax_named(rows, LAUNCHER) is None and not (is_running() and _replayd_input()):
        return "hidden"
    return "unknown"


def state() -> str:
    """working, listening, muted, idle_typing, hidden or unknown, from Skydive's AX tree (+ replayd when hidden)."""
    return _state(_ax_rows())


def _hide(report: dict | None = None, cancel=None) -> bool:
    """Make the launcher go away without taking the user's keyboard. Control+Space only while Skydive has the
    keyboard, at most twice (the 2nd for a panel the 1st only focused). When another app has it, a press would
    FOCUS the panel first and the user's typing would land in Skydive (T2), so hide the app instead (no key
    event); if that doesn't hide it, it stays up rather than take the keyboard (end_session checks what's left).
    Gone means off screen (P5: launcher_on_screen(), not AX: an app-hidden panel can stay up). Never presses while
    the launcher is gone (that re-opens it), while AX can't see it, or while Skydive is busy (it ignores
    Control+Space then). False if Skydive is busy (nothing pressed then); never waits for that, so the caller's poll
    loop and wake word keep running. report (P5): gets the keyboard owner and each step ("ctrl_space", "app_hide").
    cancel (P5's retries, a HideCancel): checked just before each action, which then can't start; the waits end."""
    stopped = cancel.is_set if cancel is not None else (lambda: False)

    def gone():
        return stopped() or not launcher_on_screen()

    def note(step):
        if report is not None:
            report["hide_steps"].append(step)
    for _ in range(2):
        if stopped() or not launcher_on_screen():
            return True
        if busy():
            return False
        owner = keyboard_owner()
        if report is not None and not report["hide_steps"]:
            report["keyboard"] = owner
        if owner != "skydive":
            with _unless(cancel) as go:
                if not go:
                    return True
                _hide_app()
            note("app_hide")
            _wait(gone, HIDE_WAIT_S)
            return True
        if not is_visible():  # on screen, but AX doesn't see the panel: a press could re-open it, not hide it
            return True
        with _unless(cancel) as go:
            if not go:
                return True
            _press(_SPACE, _CTRL)
        note("ctrl_space")
        _wait(gone, HIDE_WAIT_S)  # live: one press hides it in ~0.75 s
    return True


def hide_again(cancel=None, status_item: bool = False) -> dict:
    """P5: one more try at a panel end_session left on screen, on the controller's worker thread: _hide() again
    (the same keyboard rules), or (status_item, the last resort) AXPress Skydive's menu bar icon. Nothing is pressed
    while Skydive is busy, and nothing starts once cancel (a HideCancel) is set; it never quits Skydive. Returns
    what's left: {"busy", "on_screen", "ax_hidden"}; once cancelled, {"cancelled": True}, with nothing read."""
    stopped = cancel.is_set if cancel is not None else (lambda: False)
    is_busy = not stopped() and busy()
    if not (stopped() or is_busy):
        if not status_item:
            is_busy = not _hide(cancel=cancel)
        elif _press_status_item(cancel):
            _wait(lambda: stopped() or not launcher_on_screen(), HIDE_WAIT_S)
    if stopped():
        return {"cancelled": True}
    return {"busy": is_busy, "on_screen": launcher_on_screen(), "ax_hidden": _app_hidden()}


def end_session(end_action: str) -> str:
    """Stop Skydive from billing. Returns the step that ended it; last_hide says how the hide went (P5).

    minimize: _hide() -> "minimize", or "visible_idle" if the panel is still on screen.
    minimize_verified: stop listening (AX needs the panel visible; a hidden one is never opened while another app
        has the keyboard), then _hide(). Off screen: "minimize" once AX/replayd show it not listening, else quit ->
        "quit".
    _hide() presses Control+Space only while Skydive has the keyboard; otherwise it hides the app with no key event,
    so the app the user is typing in keeps every keystroke (T2).
        Still on screen (P5: by the window server; an app-hidden panel can stay up): quit -> "quit" if the voice
        session is open (replayd), else "visible_idle" (an idle Typing composer; usage starts only when you type
        or it listens). The controller then tries again (hide_again); it never quits for this.
        Without Accessibility permission nothing can be pressed -> "no_accessibility".
    Both minimize actions: Skydive busy -> "busy" at once, nothing pressed; call again once it's done.
    quit: terminate com.openai.sky.dive -> "quit".
    """
    last_hide.update(keyboard="unknown", hide_steps=[], on_screen_after=False, ax_hidden_after=False)
    if end_action == "quit":
        quit()
        return "quit"
    if end_action not in ("minimize", "minimize_verified"):
        raise ValueError(f"unknown end_action {end_action!r}")
    if not AXIsProcessTrusted():
        return "no_accessibility"
    if end_action == "minimize_verified":
        ensure_typing()
    if not _hide(last_hide):
        return "busy"
    up = launcher_on_screen()
    last_hide.update(on_screen_after=up, ax_hidden_after=_app_hidden())
    if end_action == "minimize":
        return "visible_idle" if up else "minimize"
    if not up:
        if _wait(lambda: not mic_active(), 1.5):
            return "minimize"
    elif not _replayd_input():
        return "visible_idle"
    quit()
    return "quit"


def quit() -> None:
    for app in _apps():
        app.terminate()
    if not _wait(lambda: not is_running(), 3):
        for app in _apps():
            app.forceTerminate()
        _wait(lambda: not is_running(), 2)
