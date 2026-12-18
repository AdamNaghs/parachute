"""Probe v3.1: Skydive's listening states, the voice pill, task end, and minimize. THE USER RUNS THIS
(about 81 s of Skydive time, worst case ~173 s; --auto skips f: ~72 s, worst ~164 s).

    uv run python scripts/skydive_probe.py                 # interactive: Enter runs a step, s skips it
    uv run python scripts/skydive_probe.py --auto          # unattended: no prompts, step f skipped
    uv run python scripts/skydive_probe.py --steps abch    # only these steps (works with --auto too)
    uv run python scripts/skydive_probe.py --steps p       # voice pill recovery (P1): you open Skydive as the pill;
                                                           # Parachute.app must be quit; not in the default run
    uv run python scripts/skydive_probe.py --steps t       # focus (T2): x's typed into TextEdit while a session
                                                           # ends must all land there; not in the default run

Uses Control+Space, Accessibility (AX) actions on Skydive's own elements, and skydive.send_command, which types
through the virtual-keyboard helper into whatever has keyboard focus (it checks the field first).
Steps wait for Enter (s skips).
Ctrl+C at any point still stops Skydive listening and minimizes it (or quits it). Every sample shows
listening=<from AX> and replayd=<micwatch input of com.apple.replayd> so the two can be compared.
The full log, with AX tree dumps, goes to ~/.parachute/probe-<timestamp>.txt; ~/.parachute/probe-latest.txt
holds its path, and its last line is "PROBE DONE exit=<code>" (2 = no Accessibility permission).
"""
import argparse
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from AppKit import NSRunningApplication  # noqa: E402

from parachute import skydive  # noqa: E402

TASK = "What is 2 plus 2?"
STOP_TASK = "Open Calculator and compute 12345 times 678"
CALCULATOR = "com.apple.calculator"  # read-only: the probe only checks whether it runs
TEXTEDIT = "com.apple.TextEdit"  # step t types x's into a new temp document there
TYPED = 40  # x's step t types, one every 50 ms (~2 s), while the session ends
# Estimated Skydive seconds (listening or acting) per prompt: typical, and worst case (task timeline / idle wait
# hitting their caps).
COST = {"p": 20, "a": 3, "bc": 18, "de": 25, "f": 9, "g": 18, "h": 8, "t": 8}
WORST = {**COST, "p": 75, "de": 65, "g": 70}  # p: the pill listens from when you open it until the end of p

STEPS = "abcdefgh"  # the default run; "p" only when asked for (it needs you to open the pill)
EXTRA = "pt"  # t: the T2 focus check
APP_PROCESS = "/Applications/Parachute.app/Contents/MacOS/Parachute"
OUT_DIR = Path.home() / ".parachute"
AUTO = False  # --auto: never call input()
SELECTED = set(STEPS)  # --steps
summary: dict[str, object] = {}
ready = False  # only clean up once we are allowed to drive Skydive
spent = 0
log_file = None


def log(msg: str, console: bool = True) -> None:
    log_file.write(msg + "\n")
    if console:
        print(msg)


def ax_line(depth: int, node: dict) -> str:
    parts = [f"{node['Role']}/{node['Subrole']}" if node["Subrole"] else str(node["Role"])]
    parts += [f"{k.lower()}={node[k]!r}" for k in ("Title", "Description", "Help", "Value") if node[k]]
    parts += [f"{k.lower()}={node[k]}" for k in ("Enabled", "Focused") if node[k] is not None]
    if node["Actions"]:
        parts.append(f"actions={','.join(node['Actions'])}")
    return "  " * depth + " ".join(parts)


def is_pill(rows) -> bool:
    return skydive._ax_named(rows, skydive.EXPAND) is not None and skydive._ax_named(rows, skydive.INSTRUCTIONS) is None


def sample() -> tuple:
    """(listening, replayd, AX windows, state, labels): everything a sample line shows."""
    rows = skydive._ax_rows()
    windows = sum(1 for d, _, _ in rows if d == 0)
    return (skydive._ax_listening(rows), int(skydive._replayd_input()), windows, skydive._state(rows),
            skydive._ax_labels(rows))


def fmt(sig: tuple) -> str:
    return f"listening={sig[0]} replayd={sig[1]} windows={sig[2]} state={sig[3]} labels={sig[4]}"


def ax_dump(label: str) -> list:
    """Write the full AX tree to the log; print a one-line summary."""
    rows = skydive._ax_rows()
    log(f"--- AX snapshot: {label} ({len(rows)} nodes) ---", console=False)
    for depth, node, _ in rows:
        log(ax_line(depth, node), console=False)
    log(f"  [{label}] listening={skydive._ax_listening(rows)} replayd={int(skydive._replayd_input())} "
        f"state={skydive._state(rows)} labels={skydive._ax_labels(rows)}")
    return rows


def runnable(keys: str) -> bool:
    """A step group runs if any of its letters was selected; --auto can't run the voice steps f and p."""
    return bool(set(keys) & SELECTED) and not (AUTO and keys in ("f", "p"))


def app_running() -> bool:
    """Parachute.app would fight the probe over Skydive. Read-only: never kills it."""
    return subprocess.run(["pgrep", "-f", APP_PROCESS], capture_output=True).returncode == 0


def pill_dump(label: str) -> list:
    """ax_dump without text-field values (they can hold what the user typed)."""
    rows = skydive._ax_rows()
    log(f"--- AX snapshot: {label} ({len(rows)} nodes) ---", console=False)
    for depth, node, _ in rows:
        log(ax_line(depth, {**node, "Value": None} if node["Role"] in skydive._TEXT_ROLES else node), console=False)
    labels = [lb[:40] for _, n, _ in rows if n["Role"] not in skydive._TEXT_ROLES and (lb := skydive._ax_label(n))]
    log(f"  [{label}] listening={skydive._ax_listening(rows)} replayd={int(skydive._replayd_input())} "
        f"composer={skydive._ax_named(rows, skydive.INSTRUCTIONS) is not None} pill={is_pill(rows)} labels={labels}")
    return rows


def expand_buttons(rows) -> list:
    """Every "Expand voice input" element, in tree order (the pill has two)."""
    return [el for _, n, el in rows if skydive.EXPAND in (str(n.get(k) or "").lower() for k in ("Title", "Description",
                                                                                                 "Help", "Value"))]


def press_expand(index: int) -> str:
    buttons = expand_buttons(skydive._ax_rows())
    if len(buttons) <= index:
        return f"no Expand #{index + 1} (found {len(buttons)})"
    return f"AXPress Expand #{index + 1} err={skydive._ax_press(buttons[index])}"


def hide_and_reopen() -> str:
    if skydive.busy():
        return "skipped: Skydive busy (never Control+Space it)"
    hidden = skydive._hide() and skydive._wait(lambda: not skydive.is_visible(), 1.5)
    skydive.open()
    rows = skydive._ax_rows()
    return f"hidden={hidden} reopened_as={'composer' if skydive._ax_named(rows, skydive.INSTRUCTIONS) else 'pill' if is_pill(rows) else skydive._state(rows)}"


def show_menu() -> str:
    buttons = expand_buttons(skydive._ax_rows())
    if not buttons:
        return "no Expand to open a menu on"
    err = skydive._ax_press(buttons[0], "AXShowMenu")
    time.sleep(0.5)
    rows = skydive._ax_rows()
    items = [(n["Role"], skydive._ax_label(n), n["Actions"]) for _, n, _ in rows if "Menu" in str(n["Role"])]
    log(f"  menu items: {items}")
    for _, n, el in rows:
        if n["Role"] == "AXMenu":
            skydive._ax_press(el, "AXCancel")  # AX only: no Escape key
    return f"AXShowMenu err={err} items={len(items)}"


RECOVERY = (("R1", lambda: press_expand(0)), ("R2", lambda: press_expand(1)), ("R3", lambda: press_expand(0)),
            ("R4", hide_and_reopen), ("R5", show_menu))


def step(keys: str, prompt: str) -> bool:
    """Show the cost, wait for Enter (not in --auto). Typing s skips the step."""
    global spent
    if not runnable(keys):
        if AUTO and keys == "f" and "f" in SELECTED:
            summary["f"] = "skipped (needs voice)"
            log("\nf: skipped (needs voice)")
        return False
    total = sum(c for k, c in COST.items() if runnable(k))
    worst = sum(c for k, c in WORST.items() if runnable(k))
    log(f"\n{keys}. {prompt}\n  cost: ~{COST[keys]}s of Skydive time, worst ~{WORST[keys]}s "
        f"(running total ~{spent + COST[keys]}s of ~{total}s; worst ~{worst}s)")
    run = AUTO or input("  Enter to run, s to skip: ").strip().lower() != "s"
    log(f"  -> {'run' if run else 'skipped'}", console=False)
    spent += COST[keys] if run else 0
    return run


def watch(label: str, seconds: float, stop=None, t0: float | None = None) -> list[str]:
    """Sample every 0.5 s from t0 (default now) for `seconds`, or until stop(t, sig) is true. Every sample goes to
    the log, changes also to the console. Returns the distinct states."""
    t0, last, seen = time.monotonic() if t0 is None else t0, None, []
    while (t := round(time.monotonic() - t0, 1)) < seconds:
        sig = sample()
        log(f"  {label} t={t:4.1f}s {fmt(sig)}", console=sig != last)
        if sig != last:
            seen.append(f"{t}s {fmt(sig)}"[:220])
            last = sig
        if stop and stop(t, sig):
            break
        time.sleep(max(0.0, 0.5 - (time.monotonic() - t0 - t)))
    return seen


def task_done(t: float, last_change: float) -> bool:
    """Task timeline end: at least 10 s, and nothing changed for 15 s; or the 60 s cap."""
    return t >= 60 or (t >= 10 and t - last_change >= 15)


def idle(t: float, last_change: float, busy: bool) -> bool:
    """Idle: not busy, and labels and window count unchanged for 5 s."""
    return not busy and t - last_change >= 5


def calc_running() -> bool:
    return bool(NSRunningApplication.runningApplicationsWithBundleIdentifier_(CALCULATOR))


def bundle_of(pid) -> str | None:
    app = None if pid is None else NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    return str(app.bundleIdentifier()) if app else None


def keyboard_owner() -> str | None:
    """Bundle id of the app the next keystroke goes to (skydive's own passive AX read)."""
    return bundle_of(skydive._keyboard_pid())


def textedit_text() -> str:
    """The focused text in TextEdit (the probe's own temp document: only its x's)."""
    apps = NSRunningApplication.runningApplicationsWithBundleIdentifier_(TEXTEDIT)
    if not apps:
        return ""
    el = skydive._ax_attr(skydive.AXUIElementCreateApplication(apps[0].processIdentifier()), "AXFocusedUIElement")
    return str(skydive._ax_attr(el, "AXValue") or "") if el is not None else ""


def focus_verdict(typed: int, in_textedit: int, in_skydive: int, owners) -> str:
    """T2's pass rule: every x typed landed in TextEdit, none in Skydive, and TextEdit had the keyboard for each."""
    bad = [f"TextEdit got {in_textedit}/{typed}"] if in_textedit != typed else []
    bad += [f"Skydive got {in_skydive}"] if in_skydive else []
    others = sorted({str(o) for o in owners} - {TEXTEDIT})
    bad += [f"keyboard also at {others}"] if others else []
    return "PASS" if not bad else "FAIL: " + "; ".join(bad)


def focus_check(pressed: list[str]) -> None:
    """Step t: Skydive's panel up but unfocused, TextEdit in front; type x's into TextEdit while ending the session
    the way Parachute does, then count where they landed."""
    skydive.open()
    skydive.ensure_typing()
    if not skydive.ensure_composer():  # the voice pill has no field to count in
        log("  setup failed: no Instructions field; nothing typed")
        return
    skydive.clear_draft()  # so anything that lands in Skydive's field is counted
    doc = tempfile.mkstemp(prefix="parachute-t2-", suffix=".txt")[1]  # $TMPDIR, empty
    subprocess.run(["open", "-a", "TextEdit", doc], check=False)
    front = skydive._wait(lambda: keyboard_owner() == TEXTEDIT, 5)
    summary["t_setup"] = f"textedit_front={front} skydive_visible={skydive.is_visible()} doc={doc}"
    if not (front and skydive.is_visible()):
        log("  setup failed: needs TextEdit in front with Skydive's panel still up; nothing typed")
        return
    presses, real_press, owners, typed = [], skydive._press, [], [0]

    def counted_press(key, flags=0):
        presses.append("control+space")
        real_press(key, flags)

    def typist():
        for _ in range(TYPED):
            owners.append(owner := keyboard_owner())
            if owner not in (TEXTEDIT, skydive.APP_BUNDLE_ID):  # never type into any other app
                break
            skydive.keyboard.type_text("x")
            typed[0] += 1
            time.sleep(0.05)
    skydive._press, pressed[:] = counted_press, []
    th = threading.Thread(target=typist)
    th.start()
    time.sleep(0.3)  # typing is under way when the session ends
    try:
        summary["t_end_step"] = skydive.end_session("minimize_verified")  # Parachute's default end_action
    finally:
        th.join()
        skydive._press = real_press
    time.sleep(0.5)
    summary["t_pressed"] = presses + list(pressed)
    summary["t_owners"] = sorted({str(o) for o in owners})
    summary["t_after"] = (f"visible={skydive.is_visible()} app_hidden={skydive._app_hidden()} "
                          f"mic={skydive.mic_active()} front={keyboard_owner()}")
    in_textedit = textedit_text().count("x")
    skydive.open()  # the next wake word: unhides an app-hidden Skydive first
    summary["t_reopen"] = f"visible={skydive.is_visible()} state={skydive.state()}"
    in_skydive = len(skydive._field_text() or "")
    summary["t_verdict"] = focus_verdict(typed[0], in_textedit, in_skydive, owners)
    if in_skydive:
        skydive.clear_draft()
    # The user's own Control+Space after Parachute hid the app: does one press bring the panel back?
    skydive._hide_app()
    if skydive._wait(lambda: not skydive.is_visible(), 1.5):
        skydive._press(skydive._SPACE, skydive._CTRL)
        summary["t_ctrl_space_after_app_hide"] = "shows" if skydive._wait(skydive.is_visible, 2) else "nothing"


def field_value():
    row = skydive._ax_named(skydive._ax_rows(), skydive.INSTRUCTIONS)
    return row[1]["Value"] if row else None


def submit(prefix: str, text: str) -> tuple | None:
    """Stop listening, then skydive.send_command (virtual keyboard: types, checks the field, presses Return).
    Returns the sample taken just before Return, or None (with <prefix>_submit_err recorded) if it failed."""
    skydive.open()
    skydive.ensure_typing()
    before, key = [], skydive.keyboard.key

    def sample_then_key(name):  # sample right before Return, so follow() sees Skydive's first reaction
        if name == "return":
            before.append(sample())
        key(name)
    skydive.keyboard.key = sample_then_key
    try:
        skydive.send_command(text)
    except RuntimeError as e:
        log(f"  send {text!r}: {e}")
        summary[f"{prefix}_submit_err"] = str(e)
        return None
    finally:
        skydive.keyboard.key = key
    log(f"  sent {text!r}")
    return before[0]


def follow(prefix: str, before: tuple, seconds: float, until) -> list[str]:
    """Watch from Return until until(t, last_change) or `seconds`. Records <prefix>_field_after_return,
    _field_after_1s, _first_change_s and _busy_seen; dumps the AX tree on the first label change and whenever
    the AX window count changes (Skydive's on-screen notes may be extra windows)."""
    t0 = time.monotonic()
    summary[f"{prefix}_field_after_return"] = field_value()
    summary[f"{prefix}_first_change_s"], summary[f"{prefix}_busy_seen"] = None, False
    m = {"change": 0.0, "last": None, "windows": before[2]}

    def stop(t, sig):
        if t >= 1 and f"{prefix}_field_after_1s" not in summary:
            summary[f"{prefix}_field_after_1s"] = field_value()
        if sig[3] == "working":
            summary[f"{prefix}_busy_seen"] = True
        if sig[4] != before[4] and summary[f"{prefix}_first_change_s"] is None:
            summary[f"{prefix}_first_change_s"] = t
            ax_dump(f"{prefix} first change t={t}s")
        if sig[2] != m["windows"]:
            m["windows"] = sig[2]
            ax_dump(f"{prefix} window count {sig[2]} t={t}s")
        if sig != m["last"]:
            m["change"], m["last"] = t, sig
        return until(t, m["change"])
    return watch(prefix, seconds, stop, t0)


def main() -> int:
    global ready
    try:
        skydive._check_accessibility()
    except PermissionError as e:
        log(str(e))
        return 2
    ready = True
    pressed: list[str] = []
    skydive.on_press = pressed.append
    log("Stay in this Terminal window the whole time; don't click Skydive.")
    if AUTO:
        log("Hands off mouse and keyboard until PROBE DONE")
        time.sleep(5)
    log(f"Accessibility: OK. running={skydive.is_running()} visible={skydive.is_visible()} {fmt(sample())}")

    if step("p", "Voice pill recovery: you open Skydive as the voice pill; then one action at a time "
                 "(R1 Expand, R2 2nd Expand, R3 Expand again, R4 hide + reopen, R5 AXShowMenu) until its text box "
                 "shows."):
        log("  If Skydive is showing, hide it now (press Control+Space yourself). Then open it AS THE VOICE PILL: "
            "the small 'Listening' pill, by your own Control+Space or by voice. Waiting up to 60 s...")
        if not skydive._wait(lambda: is_pill(skydive._ax_rows()), 60, 0.5):
            summary["p_pill"] = "not seen in 60 s"
            log("  no pill within 60 s: skipping the recovery actions")
        else:
            summary["p_pill"] = True
            pill_dump("pill")
            summary["p_mic_active"], summary["p_replayd"] = skydive.mic_active(), skydive._replayd_input()
            summary["p_works"] = None
            for name, action in RECOVERY:
                summary[f"p_{name}"] = action()
                watch(f"p {name}", 2)
                rows = pill_dump(f"after {name}")
                if skydive._ax_named(rows, skydive.INSTRUCTIONS):
                    summary["p_works"] = name
                    break
        pressed.clear()
        summary["p_ensure_typing"] = skydive.ensure_typing()
        summary["p_pressed"] = list(pressed)
        summary["p_left_listening"] = skydive.mic_active()

    if step("a", "Open Skydive, snapshot, report the state it opened in, then stop it listening if it is."):
        t = time.monotonic()
        skydive.open()
        summary["a_open_s"] = round(time.monotonic() - t, 2)
        summary["a_state"] = skydive._state(ax_dump("after open"))
        pressed.clear()
        summary["a_ensure_typing"] = skydive.ensure_typing()
        summary["a_pressed"] = list(pressed)

    if step("bc", "Voice timeline: start listening, sample 12 s (does it collapse to the pill?), then the "
                  "pill test: AXPress 'Expand voice input' once, then stop listening."):
        skydive.open()
        summary["b_voice_on"] = skydive.ensure_voice(timeout_s=4)
        pill_at = []

        def first_pill(t, sig):
            if not pill_at and is_pill(skydive._ax_rows()):
                pill_at.append(t)
            return False
        summary["b_timeline"] = watch("voice", 12, first_pill)
        summary["b_pill_after_s"] = pill_at[0] if pill_at else None
        rows = ax_dump("end of voice timeline")
        summary["c_pill_shown"] = is_pill(rows)
        if summary["c_pill_shown"]:
            summary["c_expand_err"] = skydive._ax_press(skydive._ax_named(rows, skydive.EXPAND)[2])
            time.sleep(1)
            after = ax_dump("1 s after Expand voice input")
            summary["c_after_expand"] = f"state={skydive._state(after)} listening={skydive._ax_listening(after)}"
        pressed.clear()
        summary["c_stopped"] = skydive.ensure_typing()
        summary["c_pressed"] = list(pressed)
        summary["c_state_after"] = skydive._state(ax_dump("after ensure_typing"))
        watch("muted", 4)  # does replayd drop to 0 while muted?
        summary["c_replayd_after_mute_4s"] = sample()[1]

    if step("de", f"Submit {TASK!r} (send_command: virtual keyboard), then a task timeline from Return "
                  "(at least 10 s, until nothing changes for 15 s, max 60 s). Don't touch the mouse."):
        before = submit("d", TASK)
        if before:
            t0 = time.monotonic()
            summary["e_timeline"] = follow("d", before, 61, task_done)
            summary["e_seconds"] = round(time.monotonic() - t0, 1)
            final = sample()
            summary["e_state_after"], summary["e_replayd_after"], summary["e_ax_windows_after"] = (
                final[3], final[1], final[2])

    if step("f", "Self-mute: start listening, then you SAY 'stop listening'; 6 s of samples."):
        input("  Press Enter, then say 'stop listening' out loud as soon as it says 'Speak now'.")
        skydive.open()
        skydive.ensure_voice(timeout_s=4)
        log("  Speak now.")
        summary["f_timeline"] = watch("self-mute", 6)
        final = sample()
        summary["f_state_after"], summary["f_listening_after"], summary["f_replayd_after"] = final[3], final[0], final[1]
        pressed.clear()
        skydive.ensure_typing()
        summary["f_cleanup_pressed"] = list(pressed)

    if step("g", f"Stop control: wait until Skydive is idle (max 40 s), submit {STOP_TASK!r}, and once it is "
                 "busy AXPress 'Stop and hide composer' and sample 8 s. Don't touch the mouse."):
        t0, m = time.monotonic(), {"change": 0.0, "last": None}

        def settled_idle(t, sig):
            if (sig[2], sig[4]) != m["last"]:
                m["change"], m["last"] = t, (sig[2], sig[4])
            return idle(t, m["change"], sig[3] == "working")
        watch("idle wait", 40, settled_idle)
        summary["g_waited_s"] = round(time.monotonic() - t0, 1)
        summary["g_calc_before"] = calc_before = calc_running()
        before = submit("g", STOP_TASK)
        if before:
            summary["g_timeline"] = follow("g", before, 20,
                                           lambda t, c: summary["g_busy_seen"] or (calc_running() and not calc_before))
            summary["g_calc_started"] = calc_running() and not calc_before
            if summary["g_busy_seen"]:
                time.sleep(2)
                row = skydive._ax_named(ax_dump("working, before Stop and hide composer"), skydive.STOP_AND_HIDE)
                summary["g_press_err"] = skydive._ax_press(row[2]) if row else "not found"  # probe-only press
                summary["g_after_stop"] = watch("after stop", 8)
                final = sample()
                summary["g_busy_cleared"] = final[3] != "working"
                summary["g_panel_hidden"] = final[2] == 0
                summary["g_state_after"], summary["g_listening_after"], summary["g_replayd_after"] = (
                    final[3], final[0], final[1])
            elif summary["g_calc_started"]:
                summary["g_busy_signal_missing"] = True

    if step("h", "Minimize while listening: start listening, Control+Space, sample 5 s (does it keep listening?)."):
        skydive.open()
        summary["h_voice_on"] = skydive.ensure_voice(timeout_s=4)
        skydive._hide()
        summary["h_timeline"] = watch("minimized", 5)
        summary["h_replayd_any"] = any(" replayd=1 " in s for s in summary["h_timeline"])
        summary["h_ax_windows_while_minimized"] = any(" windows=0 " not in s for s in summary["h_timeline"])

    if step("t", f"Focus (T2): Skydive up but unfocused, TextEdit in front with a new temp document; the probe "
                 f"types {TYPED} x's into TextEdit while it ends the session as Parachute does. Every x must land "
                 "in TextEdit, none in Skydive. Hands off the keyboard and mouse."):
        focus_check(pressed)
    return 0


def cleanup() -> None:
    """Stop listening while the panel is visible, minimize, verify; quit as a last resort. Each step is tried
    even if an earlier one raised."""
    def attempt(label, fn):
        try:
            return fn()
        except Exception as e:  # cleanup must keep going
            log(f"  cleanup {label} failed: {e!r}")
            return None

    if attempt("is_running", skydive.is_running) is False:
        return
    if attempt("visible", skydive.is_visible) is False and attempt("replayd", skydive._replayd_input):
        attempt("open", skydive.open)  # AX can only stop listening on a visible panel
    attempt("stop listening", skydive.ensure_typing)
    attempt("minimize", skydive._hide)
    if attempt("verify", lambda: skydive._wait(lambda: not skydive.mic_active(), 1.5)):
        summary["cleanup"] = "stopped listening, minimized"
        return
    attempt("quit", skydive.quit)
    summary["cleanup"] = "quit"


def run(argv: list[str] | None = None) -> int:
    """Parse flags, run the probe, clean up, and always finish the log and probe-latest.txt. Returns the exit code."""
    global AUTO, SELECTED, ready, spent, log_file
    p = argparse.ArgumentParser(description="Probe how Skydive reacts to parachute (the user runs this).")
    p.add_argument("--auto", action="store_true", help="no prompts; skip the voice step f")
    p.add_argument("--steps", default=STEPS, help=f"letters of the steps to run (default {STEPS}; p = voice pill)")
    args = p.parse_args(argv)
    if set(args.steps) - set(STEPS + EXTRA):
        p.error(f"--steps takes letters from {STEPS + EXTRA}")
    if set(args.steps) & set(EXTRA):  # p and t drive Skydive the way Parachute.app would: it must be quit
        print("Quit Parachute.app first (menu → Quit Parachute).")
        if app_running():
            print("Parachute.app is still running: quit it from its menu, then run this again.")
            return 2
    AUTO, SELECTED, ready, spent = args.auto, set(args.steps), False, 0
    summary.clear()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    log_path = OUT_DIR / f"probe-{time.strftime('%Y%m%d-%H%M%S')}.txt"
    log_file = log_path.open("w", buffering=1)  # line-buffered: Ctrl+C still leaves a usable file
    code = 1
    try:
        code = main()
    except KeyboardInterrupt:
        log("\ninterrupted")
        code = 130
    except Exception:
        log(traceback.format_exc())
    finally:
        try:
            if ready:
                log("\nCleaning up")
                cleanup()
                log(f"\n=== SUMMARY v3 (paste this back; estimated Skydive time ~{spent}s) ===")
                for k, v in summary.items():
                    log(f"{k}: {v}")
        finally:
            log(f"PROBE DONE exit={code}")
            log_file.close()
            (OUT_DIR / "probe-latest.txt").write_text(f"{log_path}\n")
            print(f"\nFull log: {log_path}")
    return code


if __name__ == "__main__":
    sys.exit(run())
