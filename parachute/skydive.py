"""Everything that touches the Skydive app. OWNER: task T3.

Skydive facts (verified 2026-12-16 on this Mac, Skydive 26.1214.1002552):
- App: ~/.codex/skydive/Skydive.app, bundle id com.openai.sky.dive.
  Agent service: com.openai.sky.CUAService. Both appear as CoreAudio client processes.
- Control+Space opens Skydive; pressing it again MINIMIZES (does not end the session).
- Command+D switches Voice <-> Typing. Esc twice within 1 s stops the current task.
- Billing: "Usage starts when you type or Skydive begins listening." Listening while you're
  silent is billed. Whether an open, idle, Typing-mode Skydive is billed is unknown.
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
    AXUIElementSetMessagingTimeout,
)

BUNDLE_PREFIX = "com.openai.sky."
APP_BUNDLE_ID = "com.openai.sky.dive"

_ROOT = Path(__file__).resolve().parent.parent
_MICWATCH = _ROOT / "helpers/bin/micwatch"
# Virtual key codes (US layout positions; HID-level codes are layout independent for these).
_SPACE, _D, _ESC, _RETURN = 49, 2, 53, 36
_CTRL, _CMD = Quartz.kCGEventFlagMaskControl, Quartz.kCGEventFlagMaskCommand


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


def _parse_micwatch(text: str) -> bool:
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[1] == "1" and parts[2].startswith(BUNDLE_PREFIX):
            return True
    return False


def mic_active() -> bool:
    """True if any com.openai.sky.* process is capturing the mic (helpers/bin/micwatch)."""
    if not _MICWATCH.exists():
        subprocess.run([str(_ROOT / "scripts/build_helpers.sh")], check=True, capture_output=True)
    out = subprocess.run([str(_MICWATCH)], check=True, capture_output=True, text=True, timeout=5).stdout
    return _parse_micwatch(out)


# --- Accessibility (AX) tree: read Skydive's state and press its buttons without keystrokes. Needs AX trust.
_AX_FIELDS = ("Role", "Subrole", "Title", "Description", "Help", "Value", "Enabled", "Focused")
_STATE_WORDS = ("listen", "mute", "microphone", "voice", "pause", "working", "stop", "review", "think")


def _ax_attr(el, name: str):
    err, value = AXUIElementCopyAttributeValue(el, name, None)
    return value if err == 0 else None


def _ax_actions(el) -> list:
    err, names = AXUIElementCopyActionNames(el, None)
    return list(names or []) if err == 0 else []


def _ax_press(el) -> int:
    """AXPress the element (an Accessibility action, not a mouse event). Returns the AX error code, 0 = ok."""
    return AXUIElementPerformAction(el, "AXPress")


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


def _ax_find(rows, words, exclude=()):
    """First pressable row whose label contains any of `words` and none of `exclude` (case-insensitive)."""
    for row in rows:
        label = _ax_label(row[1]).lower()
        if "AXPress" in row[1]["Actions"] and any(w in label for w in words) and not any(x in label for x in exclude):
            return row
    return None


def _ax_summary(rows) -> str:
    """Compact, comparable state: state-ish labels present and whether a Stop button is enabled."""
    labels = sorted({lb[:40] for _, n, _ in rows if (lb := _ax_label(n)) and any(w in lb.lower() for w in _STATE_WORDS)})
    stop = _ax_find(rows, ("stop",), ("hide", "listening"))
    return f"labels={labels} stop_enabled={bool(stop and stop[1]['Enabled'])}"


def _check_accessibility() -> None:
    if not AXIsProcessTrusted():
        raise PermissionError(
            "parachute needs Accessibility permission to send keystrokes. Open System Settings > "
            "Privacy & Security > Accessibility, enable the app you run parachute from (Terminal, "
            "iTerm, Nimbalyst, ...), then restart that app."
        )


def _post(key: int, down: bool, flags: int = 0, text: str | None = None) -> None:
    ev = Quartz.CGEventCreateKeyboardEvent(None, key, down)
    Quartz.CGEventSetFlags(ev, flags)  # explicit flags so a held physical modifier can't leak in
    if text is not None:
        Quartz.CGEventKeyboardSetUnicodeString(ev, len(text.encode("utf-16-le")) // 2, text)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)  # HID tap so global shortcuts (Control+Space) fire


def _press(key: int, flags: int = 0) -> None:
    _check_accessibility()
    _post(key, True, flags)
    _post(key, False, flags)
    time.sleep(0.03)


def open() -> None:
    """Launch Skydive if needed and make its panel visible (Control+Space only if not visible)."""
    if not is_running():
        ws = NSWorkspace.sharedWorkspace()
        url = ws.URLForApplicationWithBundleIdentifier_(APP_BUNDLE_ID)
        if url is None:
            raise RuntimeError(f"{APP_BUNDLE_ID} is not installed")
        ws.openApplicationAtURL_configuration_completionHandler_(url, NSWorkspaceOpenConfiguration.configuration(), None)
        if not _wait(is_running, 10):
            raise RuntimeError("Skydive did not start within 10 s")
        if _wait(is_visible, 2):  # it may show its panel by itself on launch
            return
    if not is_visible():
        _press(_SPACE, _CTRL)
        if not _wait(is_visible, 2):
            raise RuntimeError("Skydive panel did not appear after Control+Space")


def _toggle_mode(want_mic: bool, timeout_s: float) -> bool:
    if mic_active() == want_mic:
        return True
    if not is_visible():
        open()  # Command+D only works with the panel showing; Control+Space is skipped if visible
    _press(_D, _CMD)
    return _wait(lambda: mic_active() == want_mic, timeout_s)


def ensure_typing(timeout_s: float = 1.5) -> bool:
    """If Skydive's mic is on, press Command+D and wait for it to go off. True if mic is off."""
    return _toggle_mode(False, timeout_s)


def ensure_voice(timeout_s: float = 1.5) -> bool:
    """If Skydive's mic is off, press Command+D and wait for it to come on. True if mic is on."""
    return _toggle_mode(True, timeout_s)


def send_command(text: str) -> None:
    """Type `text` into Skydive's text field and press Return."""
    # shortcut: keys go to whatever has keyboard focus; we only check the panel is up. Tighten once the probe
    # tells us whether Skydive becomes the frontmost app after open().
    if not is_visible():
        raise RuntimeError("Skydive panel is not visible; call open() first")
    _check_accessibility()
    for i in range(0, len(text), 20):  # macOS drops characters past ~20 per event
        chunk = text[i:i + 20]
        _post(0, True, text=chunk)
        _post(0, False, text=chunk)
        time.sleep(0.01)
    _press(_RETURN)


def stop_task() -> None:
    """Esc twice within 1 s: stops the running task without closing Skydive."""
    if not is_visible():
        return  # Esc would go to whatever app has focus
    _press(_ESC)
    time.sleep(0.2)
    _press(_ESC)


def _minimize() -> None:
    if is_visible():
        _press(_SPACE, _CTRL)
        _wait(lambda: not is_visible(), 1)


def end_session(end_action: str) -> str:
    """Stop Skydive from billing. Returns the step that left its mic off.

    minimize: Control+Space if visible -> "minimize".
    minimize_verified: minimize; if mic still on, ensure_typing() -> "typing"; if still on, quit -> "quit".
    quit: terminate com.openai.sky.dive -> "quit".
    """
    if end_action == "quit":
        quit()
        return "quit"
    if end_action not in ("minimize", "minimize_verified"):
        raise ValueError(f"unknown end_action {end_action!r}")
    _minimize()
    if end_action == "minimize" or _wait(lambda: not mic_active(), 1):
        return "minimize"
    if ensure_typing():
        _minimize()  # ensure_typing may have reopened the panel
        if not mic_active():
            return "typing"
    quit()
    return "quit"


def quit() -> None:
    for app in _apps():
        app.terminate()
    if not _wait(lambda: not is_running(), 3):
        for app in _apps():
            app.forceTerminate()
        _wait(lambda: not is_running(), 2)
