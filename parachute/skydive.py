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

BUNDLE_PREFIX = "com.openai.sky."
APP_BUNDLE_ID = "com.openai.sky.dive"

_ROOT = Path(__file__).resolve().parent.parent
_MICWATCH = _ROOT / "helpers/bin/micwatch"
# Virtual key codes (HID-level, layout independent for these).
_SPACE, _RETURN = 49, 36
_CTRL = Quartz.kCGEventFlagMaskControl

# AX labels (Title/Description/Help, case-insensitive) from probe run 1. Tune these after probe v2.
INSTRUCTIONS = "instructions"  # the AXTextArea we put commands into
SPEAK = "speak to skydive"  # starts listening
STOP_SKYDIVE = "stop skydive"
STOP_LISTENING_WORDS = ("mute", "stop speaking", "stop listening", "microphone", "speak")
STOP_LISTENING_EXCLUDE = (STOP_SKYDIVE, SPEAK)  # never press these to stop listening
SEND_WORDS = ("send", "submit")
SUBMIT_ORDER = ("confirm", "send_button", "return")  # first applicable method wins; reorder after probe v2
# shortcut: state labels are guesses from the app binary's strings; replace with what probe v2 shows.
STATE_LABELS = (("review", ("review",)), ("working", ("working",)), ("voice_paused", ("voice paused",)),
                ("muted", ("microphone muted", "unmute")), ("listening", ("listening",)))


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
_TEXT_ROLES = ("AXTextArea", "AXTextField")  # their Value is user text ("send mail"), never a control label
_STATE_WORDS = ("listen", "mute", "microphone", "voice", "pause", "working", "stop", "review", "think")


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


def _ax_rows() -> list:
    return _ax_walk(_ax_roots())


def _ax_named(rows, name: str):
    """First row whose Title, Description or Help equals `name` (case-insensitive)."""
    for row in rows:
        if any(str(row[1].get(k) or "").lower() == name for k in ("Title", "Description", "Help")):
            return row
    return None


def _ax_find(rows, words, exclude=()):
    """First pressable non-text row whose label contains any of `words` and none of `exclude` (case-insensitive)."""
    for row in rows:
        if row[1]["Role"] in _TEXT_ROLES:
            continue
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
            "parachute needs Accessibility permission to control Skydive. Open System Settings > "
            "Privacy & Security > Accessibility, enable the app you run parachute from (Terminal, "
            "iTerm, Nimbalyst, ...), then restart that app."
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


def _return_to_skydive() -> None:
    """Return delivered only to Skydive's own process (CGEventPostToPid), never system-wide."""
    pid = _apps()[0].processIdentifier()
    for down in (True, False):
        ev = Quartz.CGEventCreateKeyboardEvent(None, _RETURN, down)
        Quartz.CGEventSetFlags(ev, 0)
        Quartz.CGEventPostToPid(pid, ev)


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
    _wait(lambda: _ax_named(_ax_rows(), INSTRUCTIONS) is not None, 2)  # the panel renders its controls lazily


def ensure_typing(timeout_s: float = 1.5) -> bool:
    """If Skydive's mic is on, AXPress its stop-listening control and wait for the mic to go off. True if off."""
    if not mic_active():
        return True
    if not is_visible():
        open()
    row = _ax_find(_ax_rows(), STOP_LISTENING_WORDS, STOP_LISTENING_EXCLUDE)
    if row is None or _ax_press(row[2]) != 0:
        return False
    return _wait(lambda: not mic_active(), timeout_s)


def ensure_voice(timeout_s: float = 1.5) -> bool:
    """If Skydive's mic is off, AXPress "Speak to Skydive" and wait for the mic to come on. True if on."""
    if mic_active():
        return True
    if not is_visible():
        open()
    row = _ax_named(_ax_rows(), SPEAK)
    if row is None or _ax_press(row[2]) != 0:
        return False
    return _wait(mic_active, timeout_s)


def _submit(method: str, rows, field) -> bool:
    """Try one submit method. True if it applied and reported success."""
    if method == "confirm":
        return "AXConfirm" in field[1]["Actions"] and _ax_press(field[2], "AXConfirm") == 0
    if method == "send_button":
        row = _ax_find(rows, SEND_WORDS)
        return row is not None and _ax_press(row[2]) == 0
    if method == "return":
        _return_to_skydive()
        return True
    raise ValueError(f"unknown submit method {method!r}")


def send_command(text: str) -> None:
    """Put `text` into Skydive's Instructions field (AXValue) and submit it. No system-wide keystrokes."""
    if not is_visible():
        raise RuntimeError("Skydive panel is not visible; call open() first")
    rows = _ax_rows()
    field = _ax_named(rows, INSTRUCTIONS)
    if field is None:
        raise RuntimeError("Skydive's Instructions field not found in its Accessibility tree")
    err = _ax_set_value(field[2], text)
    if err:
        raise RuntimeError(f"setting Skydive's Instructions text failed (AX error {err})")
    if not any(_submit(m, rows, field) for m in SUBMIT_ORDER):
        raise RuntimeError("no submit method worked")


def stop_task() -> None:
    """Stop the running task without closing Skydive."""
    # shortcut: does nothing until probe v2 shows whether AXPress on "Stop Skydive" stops the task or closes
    # Skydive; then press it here. Callers follow with end_session(), which stops billing anyway.
    return


def state() -> str:
    """Best effort: hidden, idle_typing, listening, muted, voice_paused, working or review (AX labels + micwatch)."""
    mic = mic_active()
    if not is_visible() and not mic:
        return "hidden"
    labels = " | ".join(_ax_label(n).lower() for _, n, _ in _ax_rows() if n["Role"] not in _TEXT_ROLES)
    for name, words in STATE_LABELS:
        if any(w in labels for w in words):
            return name
    return "listening" if mic else "idle_typing"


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
