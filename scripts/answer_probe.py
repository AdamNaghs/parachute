"""B6 probe, answer frames (#6). THE USER RUNS THIS (~10 s of Skydive time; Parachute.app quit):

    uv run python scripts/answer_probe.py

Step 2 is by hand (you type the question in Skydive), so there is no --auto mode. The probe never uses the keyboard
helper (the release helper only accepts a notarized /Applications/Parachute.app as its peer, so it refuses a
Terminal run).

Where does Skydive draw its answer, as Accessibility sees it? The live box goes below Skydive's launcher and
composer, yet an answer on screen covers it, and Parachute finds the answer only as the full-screen layer-102
window (skydive.reply_on_screen), whose bounds can't place the box. Frames only, never text:

1. Opens Skydive (typing mode) and records the frames below with no answer up.
2. You press Enter here, then ask Skydive a question it answers on screen; you never come back to Terminal while
   the answer shows. From Enter it records them every 2 s for 40 s (21 records, t+0 to t+40 s), each labelled with
   its time since Enter and reply_on_screen(), so the log shows when the answer appeared and went.
3. Stops listening and minimizes (skydive_probe's cleanup).

Each record: reply_on_screen(), Parachute's anchor (skydive.frame(), which finds its two windows by title as
Parachute does), Skydive's on-screen CGWindows (layer and bounds), every AX element under Skydive's windows and the
app's other children (depth, role/subrole, AXPosition/AXSize: AXRole, AXSubrole, AXPosition, AXSize and AXChildren
are the only attributes this file reads), and AX hit-tests below the launcher (role/subrole and frame of the
element there). No AXValue, AXTitle, AXDescription, AXHelp or window name is read or written. The log goes to
~/.parachute/answer-probe-<timestamp>.txt; its last line is "ANSWER PROBE DONE exit=<code>" (2 = no Accessibility).
"""
import math
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import skydive_probe as probe  # noqa: E402  (it puts the repo root on sys.path)
from ApplicationServices import AXUIElementCopyElementAtPosition, AXUIElementCreateApplication  # noqa: E402

from parachute import skydive  # noqa: E402

HIT_STEPS = range(10, 410, 25)  # points this far below the launcher's bottom edge, on its centre line
ASK = ("Press Enter, then within 10 s ask Skydive something it answers on screen (e.g. type What is 2 plus 2? and "
       "press Return). Don't come back here; the probe records for 40 s.")
RECORD_EVERY_S, RECORD_FOR_S = 2, 40  # step 2: t+0 s to t+40 s, 21 records


def frame_of(el) -> tuple | None:
    pos, size = skydive._ax_attr(el, "AXPosition"), skydive._ax_attr(el, "AXSize")
    ok_p, p = skydive.AXValueGetValue(pos, skydive.kAXValueCGPointType, None) if pos else (False, None)
    ok_s, s = skydive.AXValueGetValue(size, skydive.kAXValueCGSizeType, None) if size else (False, None)
    if not (ok_p and ok_s):
        return None
    values = (p.x, p.y, s.width, s.height)
    return tuple(map(round, values)) if all(map(math.isfinite, values)) else None  # AX may report inf: no frame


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
    probe.log("Hands off mouse and keyboard until it asks you to type")
    time.sleep(3)
    skydive.open()
    skydive.ensure_typing()
    time.sleep(1)
    before = record("r_before")
    probe.log(ASK)
    input("  Enter, then ask Skydive: ")
    t0, most = time.monotonic(), []
    for i in range(RECORD_FOR_S // RECORD_EVERY_S + 1):
        time.sleep(max(0.0, t0 + i * RECORD_EVERY_S - time.monotonic()))  # on a 2 s grid; a slow record catches up
        label = f"t+{time.monotonic() - t0:.1f}s"  # the time since Enter, as measured; record() adds reply_on_screen
        new = new_lines(before, record(label))
        probe.summary[f"{label}_new"] = len(new)
        most = max(most, new, key=len)
    probe.summary["r_new"] = most[:40]  # the record with the most elements that weren't there before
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
                probe.cleanup()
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
