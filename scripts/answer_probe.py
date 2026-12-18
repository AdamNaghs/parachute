"""B6 probe, answer frames (#6). THE USER RUNS THIS, by hand (Parachute.app quit; a few s of Skydive time):

    uv run python scripts/answer_probe.py

Interactive only: you open Skydive and type the question yourself, so there is no --auto mode. The probe sends no
keystroke or mouse event and doesn't use the keyboard helper (the release helper only accepts a notarized
/Applications/Parachute.app as its peer, so it refuses a Terminal run).

Where does Skydive draw its answer, as Accessibility sees it? The live box goes below Skydive's launcher and
composer, yet an answer on screen covers it, and Parachute finds the answer only as the full-screen layer-102
window (skydive.reply_on_screen), whose bounds can't place the box. Frames only, never text:

1. You open Skydive's panel (Control+Space) in typing mode, no answer on screen, and press Enter here: a record.
2. You type a question it answers on screen and press Return in Skydive; once the answer shows, press Enter here:
   a record, and another 3 s later (the card may grow).
3. Cleanup with AX and NSRunningApplication only: Mute if Skydive's panel is up and it's listening, hide the app (no
   key event), and quit it as a last resort if its mic is still on.

Each record: reply_on_screen(), Parachute's anchor (skydive.frame(), which finds its two windows by title as
Parachute does), Skydive's on-screen CGWindows (layer and bounds), every AX element under Skydive's windows and the
app's other children (depth, role/subrole, AXPosition/AXSize: AXRole, AXSubrole, AXPosition, AXSize and AXChildren
are the only attributes this file reads), and AX hit-tests below the launcher (role/subrole and frame of the
element there). No AXValue, AXTitle, AXDescription, AXHelp or window name is read or written. The log goes to
~/.parachute/answer-probe-<timestamp>.txt; its last line is "ANSWER PROBE DONE exit=<code>" (2 = no Accessibility).
"""
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import skydive_probe as probe  # noqa: E402  (it puts the repo root on sys.path)
from ApplicationServices import AXUIElementCopyElementAtPosition, AXUIElementCreateApplication  # noqa: E402

from parachute import skydive  # noqa: E402

HIT_STEPS = range(10, 410, 25)  # points this far below the launcher's bottom edge, on its centre line
OPEN = ("Open Skydive yourself (Control+Space) so its panel shows in typing mode, with no answer on screen. Then "
        "come back here and press Enter.")
ASK = ("In Skydive, type a question it answers on screen (e.g. What is 2 plus 2?) and press Return. When the answer "
       "is showing, come back here and press Enter.")


def frame_of(el) -> tuple | None:
    pos, size = skydive._ax_attr(el, "AXPosition"), skydive._ax_attr(el, "AXSize")
    ok_p, p = skydive.AXValueGetValue(pos, skydive.kAXValueCGPointType, None) if pos else (False, None)
    ok_s, s = skydive.AXValueGetValue(size, skydive.kAXValueCGSizeType, None) if size else (False, None)
    return (round(p.x), round(p.y), round(s.width), round(s.height)) if ok_p and ok_s else None


def role(el) -> str:
    r, sub = skydive._ax_attr(el, "AXRole"), skydive._ax_attr(el, "AXSubrole")
    return f"{r}/{sub}" if sub else str(r)


def frames(roots, max_depth: int = 15, limit: int = 3000) -> list[str]:
    """One line per element under roots: indent (depth), role/subrole, frame. No text attribute is read."""
    lines, stack = [], [(0, r) for r in reversed(roots)]
    while stack and len(lines) < limit:
        depth, el = stack.pop()
        lines.append(f"{'  ' * depth}{role(el)} {frame_of(el)}")
        if depth < max_depth:
            stack += [(depth + 1, c) for c in reversed(skydive._ax_attr(el, "AXChildren") or [])]
    return lines


def apps() -> list:
    out = []
    for app in (a for b in skydive.BUNDLE_IDS for a in skydive._apps(b)):
        el = AXUIElementCreateApplication(app.processIdentifier())
        skydive.AXUIElementSetMessagingTimeout(el, 1.0)
        out.append(el)
    return out


def roots(app_els) -> list:
    """Each app's AX windows, then its other children but the menu bar (the 102 overlay may not be an AXWindow).
    shortcut: an element in both lists may show twice (no reliable AX identity here); fine for a by-hand read."""
    out = []
    for el in app_els:
        wins = list(skydive._ax_attr(el, "AXWindows") or [])
        out += wins + [c for c in skydive._ax_attr(el, "AXChildren") or []
                       if c not in wins and skydive._ax_attr(c, "AXRole") != "AXMenuBar"]
    return out


def hits(app_els, anchor) -> list[str]:
    """The element of Skydive's at points straight below the anchor (where the box goes): role/subrole, frame."""
    if anchor is None:
        return ["no anchor: the launcher isn't up"]
    x, y, w, h = anchor
    out = []
    for dy in HIT_STEPS:
        found = []
        for el in app_els:
            err, hit = AXUIElementCopyElementAtPosition(el, x + w / 2, y + h + dy, None)
            found.append(f"{role(hit)} {frame_of(hit)}" if err == 0 and hit is not None else f"err={err}")
        out.append(f"+{dy}: " + " | ".join(found))
    return out


def record(label: str) -> list[str]:
    """Log one record; returns its AX lines (to diff)."""
    app_els, anchor = apps(), skydive.frame()
    cg = [(w.get(skydive.Quartz.kCGWindowLayer), {k: round(v) for k, v in dict(w.get(skydive.Quartz.kCGWindowBounds)
                                                                                  or {}).items()})
          for w in skydive._windows()]
    lines = frames(roots(app_els))
    probe.log(f"--- {label}: reply_on_screen={skydive.reply_on_screen()} busy={skydive.busy()} anchor={anchor} "
              f"ax_elements={len(lines)} cg_windows={cg}")
    for line in lines:
        probe.log("    " + line, console=False)
    for line in hits(app_els, anchor):
        probe.log("    hit " + line)
    probe.summary[f"{label}_reply_on_screen"] = skydive.reply_on_screen()
    return lines


def new_lines(before: list[str], after: list[str]) -> list[str]:
    """AX lines (role and frame, stripped of indent) in `after` that weren't in `before`: the answer's candidates."""
    seen = {s.strip() for s in before}
    return [s.strip() for s in after if s.strip() not in seen]


def wait_for_user(prompt: str) -> None:
    probe.log(prompt)
    input("  Enter when ready: ")


def cleanup() -> None:
    """skydive_probe's cleanup without key events: Mute by AX (only while the panel is up: ensure_typing would open
    a hidden one with Control+Space), hide the app (NSRunningApplication.hide), quit if its mic is still on. Each
    step runs even if an earlier one raised."""
    def attempt(label, fn):
        try:
            return fn()
        except Exception as e:  # cleanup must keep going
            probe.log(f"  cleanup {label} failed: {e!r}")
            return None

    if attempt("is_running", skydive.is_running) is False:
        return
    if attempt("visible", skydive.is_visible):
        attempt("stop listening", skydive.ensure_typing)
        attempt("hide app", skydive._hide_app)
    if attempt("verify", lambda: skydive._wait(lambda: not skydive.mic_active(), 1.5)):
        probe.summary["cleanup"] = "not listening"
        return
    attempt("quit", skydive.quit)
    probe.summary["cleanup"] = "quit"


def main() -> int:
    try:
        skydive._check_accessibility()
    except PermissionError as e:
        probe.log(str(e))
        return 2
    if probe.app_running():
        probe.log("Parachute.app is running: quit it from its menu (it would fight the probe over Skydive)")
        return 2
    probe.ready = True
    wait_for_user(OPEN)
    before = record("r_before")
    wait_for_user(ASK)
    after = record("r_answer")
    time.sleep(3)
    later = record("r_answer_3s")
    for label, lines in (("r_new", new_lines(before, after)), ("r_new_3s", new_lines(before, later))):
        probe.summary[label] = lines[:40]
    return 0


def run() -> int:
    probe.OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = probe.OUT_DIR / f"answer-probe-{time.strftime('%Y%m%d-%H%M%S')}.txt"
    probe.log_file, probe.ready, code = path.open("w", buffering=1), False, 1
    probe.summary.clear()
    try:
        code = main()
    except KeyboardInterrupt:
        probe.log("\ninterrupted")
        code = 130
    except Exception:
        probe.log(traceback.format_exc())
    finally:
        try:
            if probe.ready:
                probe.log("\nCleaning up")
                cleanup()
                probe.log("\n=== SUMMARY B6 (paste this back) ===")
                for k, v in probe.summary.items():
                    probe.log(f"{k}: {v}")
        finally:
            probe.log(f"ANSWER PROBE DONE exit={code}")
            probe.log_file.close()
            print(f"\nFull log: {path}")
    return code


if __name__ == "__main__":
    sys.exit(run())
