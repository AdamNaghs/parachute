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
  composer collapses into by itself after a few seconds. A task adds "Stop and hide composer"; when it
  finishes, every Skydive window disappears.
NEVER post mouse events: any mouse movement hands control back from Skydive to the user.
"""
import subprocess
import time
from pathlib import Path

import Quartz
from AppKit import NSRunningApplication, NSWorkspace, NSWorkspaceOpenConfiguration
from ApplicationServices import (
    AXIsProcessTrusted,
    AXUIElementCopyActionNames,
    AXUIElementCopyAttributeValue,
    AXUIElementCreateApplication,
    AXUIElementPerformAction,
    AXUIElementSetAttributeValue,
    AXUIElementSetMessagingTimeout,
)

from parachute import keyboard

BUNDLE_PREFIX = "com.openai.sky."
APP_BUNDLE_ID = "com.openai.sky.dive"

_ROOT = Path(__file__).resolve().parent.parent
_MICWATCH = _ROOT / "helpers/bin/micwatch"
# Virtual key codes (HID-level, layout independent for these).
_SPACE = 49
_CTRL = Quartz.kCGEventFlagMaskControl

# Exact AX labels (Title/Description/Help, or Value of non-text nodes), lowercased, from probe v2 (2026-12-17).
LAUNCHER = "skydive launcher"  # window title; absent = panel hidden (AX can't see Skydive then)
INSTRUCTIONS = "instructions"  # AXTextArea we put commands into (typing, connecting, listening, muted)
SPEAK = "speak to skydive"  # typing composer: starts voice
UNMUTE = "unmute microphone"  # muted voice composer (value "Microphone muted")
MUTED = "microphone muted"
EXPAND = "expand voice input"  # voice pill (value "Listening"); may expand or stop listening (probe v3)
CANCEL = "cancel voice connection"  # voice connecting (value "Starting voice…")
STOP_AND_HIDE = "stop and hide composer"  # present while a task runs
WORKING = "working"  # brief AXStaticText during a task
STOP_SKYDIVE = "stop skydive"  # always present; effect unknown
DISMISS = "dismiss usage notice"
# Pressed in this order until AX stops showing "listening": pill -> Expand, then composer -> Mute.
STOP_LISTENING = ("mute microphone", CANCEL, EXPAND)
LISTENING_VALUES = ("listening", "starting voice")  # prefix of a non-text node's Value; the ellipsis varies
NEVER_PRESS = (STOP_SKYDIVE, DISMISS, STOP_AND_HIDE)  # _press_named refuses these (the probe may press Stop and hide)
assert not any("unmute" in x or x in NEVER_PRESS + (SPEAK, UNMUTE) for x in STOP_LISTENING)
REPLAYD = "com.apple.replayd"
on_press = None  # optional callback(label) for every label this module presses; the probe logs with it


def _wait(pred, timeout_s: float, step_s: float = 0.1) -> bool:
    """Poll pred() until true or timeout. Returns its last value."""
    end = time.monotonic() + timeout_s
    while not pred():
        if time.monotonic() >= end:
            return False
        time.sleep(step_s)
    return True


def _apps():
    return list(NSRunningApplication.runningApplicationsWithBundleIdentifier_(APP_BUNDLE_ID))


def is_running() -> bool:
    return any(not a.isTerminated() for a in _apps())


def _windows() -> list[dict]:
    """On-screen windows owned by Skydive (owner/bounds/layer only; no Screen Recording needed)."""
    pids = {a.processIdentifier() for a in _apps()}
    if not pids:
        return []
    infos = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID)
    return [dict(w) for w in infos or [] if w.get(Quartz.kCGWindowOwnerPID) in pids]


def is_visible() -> bool:
    """True if a Skydive window is on screen (CGWindowList, no Screen Recording needed)."""
    # shortcut: any on-screen window counts; if the probe shows a persistent minimized orb, filter by size/layer.
    return bool(_windows())


def _parse_micwatch(text: str, prefix: str = BUNDLE_PREFIX) -> bool:
    """True if a micwatch line whose bundle id starts with `prefix` has input 1."""
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[1] == "1" and parts[2].startswith(prefix):
            return True
    return False


def _replayd_input() -> bool:
    """micwatch: is com.apple.replayd (ScreenCaptureKit's daemon) capturing audio?"""
    try:
        if not _MICWATCH.exists():
            subprocess.run([str(_ROOT / "scripts/build_helpers.sh")], check=True, capture_output=True)
        out = subprocess.run([str(_MICWATCH)], check=True, capture_output=True, text=True, timeout=5).stdout
    except (subprocess.SubprocessError, OSError):  # micwatch sometimes hangs past its timeout
        return False
    return _parse_micwatch(out, REPLAYD)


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


def _ax_roots() -> list:
    """Windows (and menu-bar extras) of every com.openai.sky.* process."""
    roots = []
    for app in NSWorkspace.sharedWorkspace().runningApplications():
        if (app.bundleIdentifier() or "").startswith(BUNDLE_PREFIX):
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


def _busy(rows) -> bool:
    return _ax_named(rows, STOP_AND_HIDE) is not None or _ax_named(rows, WORKING) is not None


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
            "parachute needs Accessibility permission to control Skydive. Open System Settings > "
            "Privacy & Security > Accessibility, enable the app parachute runs in (e.g. "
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


def open() -> None:
    """Launch Skydive if needed and make its panel visible (Control+Space only if not visible)."""
    _check_accessibility()
    if not is_running():
        ws = NSWorkspace.sharedWorkspace()
        url = ws.URLForApplicationWithBundleIdentifier_(APP_BUNDLE_ID)
        if url is None:
            raise RuntimeError(f"{APP_BUNDLE_ID} is not installed")
        ws.openApplicationAtURL_configuration_completionHandler_(url, NSWorkspaceOpenConfiguration.configuration(), None)
        if not _wait(is_running, 10):
            raise RuntimeError("Skydive did not start within 10 s")
        _wait(is_visible, 2)  # it may show its panel by itself on launch
    if not is_visible():
        _press(_SPACE, _CTRL)
        if not _wait(is_visible, 2):
            raise RuntimeError("Skydive panel did not appear after Control+Space")
    # the panel renders lazily, and may open straight into the voice pill or "connecting"
    _wait(lambda: any(_ax_named(rows, x) for rows in [_ax_rows()] for x in (INSTRUCTIONS, EXPAND, CANCEL)), 2)


def ensure_typing(timeout_s: float = 4.0) -> bool:
    """Make Skydive stop listening (the end state may be muted Voice, not Typing). True if not listening.

    Presses the STOP_LISTENING labels in order until AX no longer shows "listening": the voice pill
    first expands (or stops), then the listening composer gets Mute; "connecting" gets Cancel.
    """
    if not mic_active():
        return True
    if not is_visible():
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


def ensure_voice(timeout_s: float = 1.5) -> bool:
    """If Skydive isn't listening, AXPress "Unmute microphone" (muted) or "Speak to Skydive" (typing)
    and wait for AX to show it listening. True if listening."""
    if mic_active():
        return True
    if not is_visible():
        open()
    rows = _ax_rows()
    if not (_press_named(rows, UNMUTE) or _press_named(rows, SPEAK)):
        return False
    return _wait(lambda: _ax_listening(_ax_rows()), timeout_s)


def _field_text() -> str | None:
    """The Instructions field's full text, read fresh (a stale AX element can't be trusted); None if absent."""
    row = _ax_named(_ax_rows(), INSTRUCTIONS)
    return None if row is None else str(_ax_attr(row[2], "AXValue") or "")


def send_command(text: str) -> None:
    """Type `text` into Skydive's Instructions field through the virtual HID keyboard, then press Return.

    Skydive ignores synthetic key events, so keys go through the root keyboard helper (parachute.keyboard), which
    types into whatever has keyboard focus. Each stage is checked in the field via AX; on any mismatch this raises
    RuntimeError without pressing Return. Error messages never contain the command text.
    """
    text = keyboard.normalize(text)
    if not text:
        raise RuntimeError("command is empty after converting it to plain ASCII")
    if not is_visible():
        raise RuntimeError("Skydive panel is not visible; call open() first")
    field = _ax_named(_ax_rows(), INSTRUCTIONS)
    if field is None:  # e.g. the voice pill; ensure_typing() expands it
        raise RuntimeError("Skydive's Instructions field not found in its Accessibility tree")
    err = _ax_set_value(field[2], "")
    if err or not _wait(lambda: _field_text() == "", 0.5):
        raise RuntimeError(f"couldn't clear Skydive's Instructions field (AX error {err})")
    keyboard.type_text(text[0])  # one char first: proves the composer has focus before typing the rest
    if not _wait(lambda: _field_text() == text[0], 1):
        keyboard.key("backspace")  # the char went to whichever app had focus: take it back there
        # shortcut: no focus retry yet; the controller ends the session. Add a retry once a focus fix exists.
        raise RuntimeError("Skydive's composer didn't have keyboard focus")
    if len(text) > 1:
        keyboard.type_text(text[1:])
    if not _wait(lambda: _field_text() == text, 1.5):
        # shortcut: only the US keyboard layout is supported (the helper sends US key positions)
        raise RuntimeError(f"typed command ({len(text)} chars) didn't match Skydive's field; not submitted "
                           "(non-US keyboard layouts mistype)")
    keyboard.key("return")


def stop_task() -> None:
    """If Skydive is working, AXPress "Stop Skydive" (exact label); otherwise do nothing (it did nothing idle)."""
    # shortcut: unverified during a task (probe g blocked by submit); re-check after the next probe
    rows = _ax_rows()
    row = _ax_named(rows, STOP_SKYDIVE) if _busy(rows) else None
    if row is not None:
        _ax_press(row[2])  # the only press of "Stop Skydive"; _press_named still refuses it


def busy() -> bool:
    """True while Skydive is acting ("Stop and hide composer" or "Working" in its AX tree)."""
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


def _minimize() -> None:
    if is_visible():
        _press(_SPACE, _CTRL)
        _wait(lambda: not is_visible(), 1)


def end_session(end_action: str) -> str:
    """Stop Skydive from billing. Returns the step that ended it.

    minimize: Control+Space if visible -> "minimize".
    minimize_verified: stop listening (AX needs the panel visible), then Control+Space (twice if the first
        didn't hide it). Hidden: "minimize" once AX/replayd show it not listening, else quit -> "quit".
        Still visible: quit -> "quit" if the voice session is open (replayd), else "visible_idle" (an idle
        Typing composer; usage starts only when you type or it listens).
        Without Accessibility permission nothing can be pressed -> "no_accessibility".
    quit: terminate com.openai.sky.dive -> "quit".
    """
    if end_action == "quit":
        quit()
        return "quit"
    if end_action not in ("minimize", "minimize_verified"):
        raise ValueError(f"unknown end_action {end_action!r}")
    if not AXIsProcessTrusted():
        return "no_accessibility"
    if end_action == "minimize_verified":
        ensure_typing()
    _minimize()
    if end_action == "minimize":
        return "minimize"
    if is_visible():
        # shortcut: hypothesis that the 1st press only focuses the panel; the planner is testing it
        time.sleep(0.5)
        _press(_SPACE, _CTRL)
        _wait(lambda: not is_visible(), 1)
    if not is_visible():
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
