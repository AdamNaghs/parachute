"""Probe how Skydive reacts to parachute. THE USER RUNS THIS (it spends about 2 minutes of Skydive time).

    uv run python scripts/skydive_probe.py

Steps wait for Enter (s skips). Ctrl+C at any point still leaves Skydive minimized with its mic off (or quits it).
The full log, including Accessibility (AX) tree dumps, goes to ~/.parachute/probe-<timestamp>.txt.
Paste the short SUMMARY block at the end back to the planner (and attach the log if asked).
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import Quartz  # noqa: E402
from AppKit import NSRunningApplication, NSWorkspace  # noqa: E402
from ApplicationServices import (  # noqa: E402
    AXUIElementCopyAttributeValue,
    AXUIElementCreateSystemWide,
    AXUIElementGetPid,
    kAXFocusedApplicationAttribute,
    kAXFocusedUIElementAttribute,
    kAXFocusedWindowAttribute,
    kAXRoleAttribute,
)

from parachute import skydive  # noqa: E402

TASK = "Open the Calculator app, then quit it"
STOP_TASK = "Open the Calculator app, compute 123 times 456 by clicking its buttons, then quit it"
# Estimated Skydive seconds (listening or acting) per step; the full run should stay under ~150 s.
COST = {"open": 6, "round_trips": 10, "ax_mic": 10, "timeline": 35, "posttopid": 10, "self_mute": 15,
        "ax_stop": 12, "end": 2, "minimize": 6}

summary: dict[str, object] = {}
ready = False  # only clean up once we are allowed to send keys
spent = 0
log_file = None


def log(msg: str, console: bool = True) -> None:
    log_file.write(msg + "\n")
    if console:
        print(msg)


def front() -> str | None:
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    return app.bundleIdentifier() if app else None


def ax_focus() -> str:
    """Who has keyboard focus, via the Accessibility API (works here: the probe requires AX trust)."""
    err, app = AXUIElementCopyAttributeValue(AXUIElementCreateSystemWide(), kAXFocusedApplicationAttribute, None)
    if err or app is None:
        return f"ax_error={err}"
    pid = AXUIElementGetPid(app, None)[1]
    running = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    window = AXUIElementCopyAttributeValue(app, kAXFocusedWindowAttribute, None)[1]
    el = AXUIElementCopyAttributeValue(app, kAXFocusedUIElementAttribute, None)[1]
    role = AXUIElementCopyAttributeValue(el, kAXRoleAttribute, None)[1] if el is not None else None
    return f"app={running.bundleIdentifier() if running else pid} key_window={window is not None} role={role}"


def post_to_pid(pid: int, key: int = 0, text: str | None = None) -> None:
    """Deliver one key straight to `pid` (CGEventPostToPid), bypassing whatever app has focus."""
    for down in (True, False):
        ev = Quartz.CGEventCreateKeyboardEvent(None, key, down)
        Quartz.CGEventSetFlags(ev, 0)
        if text:
            Quartz.CGEventKeyboardSetUnicodeString(ev, len(text), text)
        Quartz.CGEventPostToPid(pid, ev)
    time.sleep(0.05)


def ax_line(depth: int, node: dict) -> str:
    parts = [f"{node['Role']}/{node['Subrole']}" if node["Subrole"] else str(node["Role"])]
    parts += [f"{k.lower()}={node[k]!r}" for k in ("Title", "Description", "Help", "Value") if node[k]]
    parts += [f"{k.lower()}={node[k]}" for k in ("Enabled", "Focused") if node[k] is not None]
    if node["Actions"]:
        parts.append(f"actions={','.join(node['Actions'])}")
    return "  " * depth + " ".join(parts)


def ax_dump(label: str) -> list:
    """Write the full AX tree of every com.openai.sky.* window to the log; print a one-line summary."""
    t = time.monotonic()
    rows = skydive._ax_walk(skydive._ax_roots())
    log(f"--- AX snapshot: {label} ({len(rows)} nodes, {time.monotonic() - t:.2f}s) ---", console=False)
    for depth, node, _ in rows:
        log(ax_line(depth, node), console=False)
    log(f"  [{label}] AX {len(rows)} nodes: {skydive._ax_summary(rows)}")
    return rows


def state(label: str) -> bool:
    mic = skydive.mic_active()
    wins = [(w.get("kCGWindowLayer"), dict(w.get("kCGWindowBounds") or {})) for w in skydive._windows()]
    log(f"  [{label}] running={skydive.is_running()} visible={skydive.is_visible()} mic={mic} "
        f"frontmost={front()} windows={wins}")
    return mic


def step(prompt: str, cost: str) -> bool:
    """Show the cost, wait for Enter. Typing s skips the step."""
    global spent
    est = COST[cost]
    log(f"\n{prompt}\n  cost: ~{est}s of Skydive time (running total ~{spent + est}s of ~{sum(COST.values())}s)")
    run = input("  Enter to run, s to skip: ").strip().lower() != "s"
    log(f"  -> {'run' if run else 'skipped'}", console=False)
    spent += est if run else 0
    return run


def ask(question: str) -> str:
    answer = input(f"  {question} ").strip()
    log(f"  Q: {question} A: {answer}", console=False)
    return answer


def timed(fn) -> tuple[object, float]:
    t = time.monotonic()
    result = fn()
    return result, round(time.monotonic() - t, 2)


def settled(t: float, last_change: float, changed: bool, summary_text: str) -> bool:
    """Timeline end: something changed, then nothing for 5 s with no enabled Stop button; or 60 s cap."""
    return t >= 60 or (changed and t - last_change >= 5 and "stop_enabled=True" not in summary_text)


def sample(t0: float) -> tuple[float, tuple]:
    rows = skydive._ax_walk(skydive._ax_roots())
    return round(time.monotonic() - t0, 1), (skydive.mic_active(), skydive._ax_summary(rows), skydive.is_visible())


def press_mic(label: str) -> tuple[str | None, bool]:
    """AXPress Skydive's mic/mute button. Returns (its label before, mic state 1.5 s after)."""
    row = skydive._ax_find(skydive._ax_walk(skydive._ax_roots()), ("mute", "microphone"))
    if row is None:
        log(f"  [{label}] no mic/mute button found in the AX tree")
        return None, skydive.mic_active()
    err = skydive._ax_press(row[2])
    time.sleep(1.5)
    mic = skydive.mic_active()
    log(f"  [{label}] pressed {skydive._ax_label(row[1])!r} err={err} -> mic={mic}")
    return skydive._ax_label(row[1]), mic


def main() -> None:
    global ready
    try:
        skydive._check_accessibility()
    except PermissionError as e:
        sys.exit(str(e))
    ready = True
    log("Accessibility: OK")
    state("start")

    if step("1. Open Skydive, snapshot its AX tree, then switch to Typing.", "open"):
        _, summary["open_s"] = timed(skydive.open)
        mic = state("after open")
        summary["starts_in"] = "voice" if mic else "typing"
        summary["frontmost_after_open"] = front()
        summary["ax_focus_after_open"] = ax_focus()
        ax_dump("after open (" + summary["starts_in"] + ")")
        summary["ensure_typing"], summary["ensure_typing_s"] = timed(skydive.ensure_typing)
        state("after ensure_typing")
        ax_dump("typing")
        summary["text_field_focused_after_open"] = ask("When the panel appeared, was the cursor in its text field? [y/n]")

    if step("2. Command+D reliability: 3 Voice/Typing round trips, AX snapshot in Voice.", "round_trips"):
        flips = []
        for i in range(3):
            on, t_on = timed(skydive.ensure_voice)
            if i == 0:
                ax_dump("voice (listening)")
            off, t_off = timed(skydive.ensure_typing)
            flips.append(f"voice={on}/{t_on}s typing={off}/{t_off}s")
            log(f"  round {i + 1}: {flips[-1]}")
        summary["cmd_d_round_trips"] = flips

    if step("3. Mic via AX: in Voice, AXPress the mic/mute button, then press it again to restore.", "ax_mic"):
        skydive.ensure_voice()
        before = skydive._ax_summary(ax_dump("voice, before AX mic press"))
        label1, mic1 = press_mic("AX mic press 1")
        after = skydive._ax_summary(ax_dump("after AX mic press 1"))
        label2, mic2 = press_mic("AX mic press 2")
        ax_dump("after AX mic press 2")
        summary["b_mic_button"] = f"{label1!r} -> after press: {label2!r}"
        summary["b_press1_turns_mic_off"] = None if label1 is None else not mic1
        summary["b_press2_turns_mic_on"] = None if label2 is None else mic2
        summary["b_ax_labels_change"] = before != after
        skydive.ensure_typing()
        state("after AX mic test")

    if step(f"4. Working timeline: send {TASK!r}, sample every 0.5 s until it settles (max 60 s).", "timeline"):
        skydive.open()  # no-op if visible; send_command needs the panel
        skydive.ensure_typing()
        skydive.send_command(TASK)
        t0, last, last_change, changed, seen = time.monotonic(), None, 0.0, False, []
        while True:
            t, sig = sample(t0)
            log(f"  t={t:5.1f}s mic={sig[0]} visible={sig[2]} {sig[1]}", console=sig != last)
            if sig != last:
                if last is not None:
                    changed, last_change = True, t
                    ax_dump(f"timeline t={t}s")
                last = sig
                seen.append(f"{t}s mic={int(sig[0])} {sig[1]}"[:160])
            if settled(t, last_change, changed, sig[1]):
                break
            time.sleep(max(0.0, 0.5 - (time.monotonic() - t0 - t)))
        summary["c_timeline"] = seen
        summary["c_settled_after_s"] = t
        summary["c_task_done"] = ask("Did Skydive open and then quit Calculator? [y/n]")

    if step("5. CGEventPostToPid: type into Skydive while ANOTHER app is frontmost (one short command).",
            "posttopid"):
        if not skydive.is_visible():
            skydive.open()
        ask("Click on a Finder window (Desktop is fine; NOT Skydive) so Finder is frontmost, then press Enter.")
        summary["posttopid_frontmost"] = front()
        summary["posttopid_panel_visible"] = skydive.is_visible()
        summary["posttopid_ax_focus"] = ax_focus()
        state("other app frontmost")
        pid = skydive._apps()[0].processIdentifier()
        post_to_pid(pid, text="What is 2 plus 2?")  # 17 chars: one event, under the 20-char limit
        summary["posttopid_text_reached_field"] = ask("Did 'What is 2 plus 2?' appear in Skydive's field? [y/n]")
        post_to_pid(pid, key=skydive._RETURN)
        time.sleep(1)
        summary["posttopid_return_submitted"] = ask("Did Return submit it to Skydive? [y/n]")
        summary["posttopid_leaked_elsewhere"] = ask("Did any text or action show up in Finder instead? [y/n]")
        ask("Click back into THIS terminal window (so later keys don't go to Finder), then press Enter.")

    if step("6. Self-mute: in Voice, SAY 'stop listening' to Skydive; then try to resume.", "self_mute"):
        skydive.ensure_voice()
        input("  Skydive is listening. Press Enter, then say 'stop listening' out loud. Sampling 6 s.")
        t0 = time.monotonic()
        while (t := time.monotonic() - t0) < 6:
            _, sig = sample(t0)
            log(f"  t={t:4.1f}s mic={sig[0]} {sig[1]}")
            time.sleep(0.5)
        summary["d_mic_after_self_mute"] = skydive.mic_active()
        summary["d_state_after_self_mute"] = skydive._ax_summary(ax_dump("after self-mute"))
        resumed = "not needed (mic still on)"
        if not summary["d_mic_after_self_mute"]:
            if press_mic("resume via AX")[1]:
                resumed = "ax_press"
            else:
                resumed = "command_d" if skydive.ensure_voice() else "failed"
        summary["d_resume_by"] = resumed
        summary["d_state_after_resume"] = skydive._ax_summary(ax_dump("after resume attempt"))
        skydive.ensure_typing()
        state("after self-mute test")

    if step(f"7. (optional) Stop via AX: send {STOP_TASK!r}, AXPress Stop while it works.", "ax_stop"):
        skydive.open()  # no-op if visible; send_command needs the panel
        skydive.ensure_typing()
        skydive.send_command(STOP_TASK)
        t0 = time.monotonic()
        while time.monotonic() - t0 < 8 and "stop_enabled=True" not in sample(t0)[1][1]:
            time.sleep(0.5)
        row = skydive._ax_find(ax_dump("working, before AX Stop"), ("stop",), ("hide", "listening"))
        summary["e_stop_button"] = skydive._ax_label(row[1]) if row else None
        summary["e_press_err"] = skydive._ax_press(row[2]) if row else None
        time.sleep(5)
        summary["e_mic_after_stop"] = skydive.mic_active()
        summary["e_state_after_stop"] = skydive._ax_summary(ax_dump("5 s after AX Stop"))
        summary["e_task_stopped"] = ask("Did Skydive stop the task (Calculator left mid-way)? [y/n]")
        skydive.ensure_typing()

    if step("8. end_session('minimize_verified').", "end"):
        summary["end_session_step"] = skydive.end_session("minimize_verified")
        state("after end_session")

    if step("9. Does minimizing stop the mic? open -> ensure_voice -> minimize -> check mic after 1.5 s.", "minimize"):
        skydive.open()
        skydive.ensure_voice()
        state("voice on, visible")
        skydive._minimize()
        time.sleep(1.5)
        summary["minimize_stops_mic"] = not state("1.5 s after minimize")
        summary["mic_on_while_minimized_note"] = ask("Any note (e.g. menu-bar mic indicator still lit)?")


if __name__ == "__main__":
    out_dir = Path.home() / ".parachute"
    out_dir.mkdir(exist_ok=True)
    log_path = out_dir / f"probe-{time.strftime('%Y%m%d-%H%M%S')}.txt"
    log_file = log_path.open("w", buffering=1)  # line-buffered: Ctrl+C still leaves a usable file
    try:
        main()
    except KeyboardInterrupt:
        log("\ninterrupted")
    finally:
        try:
            if ready:
                if skydive.is_running():
                    log("\nCleaning up: end_session('minimize_verified')")
                    summary["cleanup_step"] = skydive.end_session("minimize_verified")
                    state("final")
                log(f"\n=== SUMMARY (paste this back; estimated Skydive time ~{spent}s) ===")
                for k, v in summary.items():
                    log(f"{k}: {v}")
        finally:
            log_file.close()
            print(f"\nFull log: {log_path}")
