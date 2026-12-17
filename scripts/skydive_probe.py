"""Probe v2: drive Skydive through Accessibility only. THE USER RUNS THIS (about 45-80 s of Skydive time).

    uv run python scripts/skydive_probe.py

Uses only Control+Space and Accessibility (AX) actions on Skydive's own elements, plus at most one Return sent
to Skydive's own process. No other keystrokes, and nothing depends on Skydive having keyboard focus: stay in
this Terminal the whole run. Steps wait for Enter (s skips). Ctrl+C at any point still
minimizes Skydive and turns its mic off (or quits it). The full log, with AX tree dumps, goes to
~/.parachute/probe-<timestamp>.txt. Paste the short SUMMARY block back to the planner.
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from parachute import skydive  # noqa: E402

TASK = "What is 2 plus 2?"
STOP_TASK = "Open the Calculator app, compute 123 times 456 by clicking its buttons, then quit it"
# Estimated Skydive seconds (listening or acting) per step; worst case adds ~33 s if the timeline hits 45 s.
COST = {"a": 2, "b": 5, "c": 3, "d": 3, "e": 12, "f": 14, "g": 6, "h": 1}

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


def labels(rows) -> list[str]:
    """Every non-empty label in the tree, in order (the compact AX summary)."""
    return [lb[:40] for _, n, _ in rows if (lb := skydive._ax_label(n))]


def ax_dump(label: str) -> list:
    """Write the full AX tree to the log; print a one-line summary."""
    rows = skydive._ax_rows()
    log(f"--- AX snapshot: {label} ({len(rows)} nodes) ---", console=False)
    for depth, node, _ in rows:
        log(ax_line(depth, node), console=False)
    log(f"  [{label}] mic={skydive.mic_active()} visible={skydive.is_visible()} labels={labels(rows)}")
    return rows


def step(key: str, prompt: str) -> bool:
    """Show the cost, wait for Enter. Typing s skips the step."""
    global spent
    log(f"\n{key}. {prompt}\n  cost: ~{COST[key]}s of Skydive time "
        f"(running total ~{spent + COST[key]}s of ~{sum(COST.values())}s)")
    run = input("  Enter to run, s to skip: ").strip().lower() != "s"
    log(f"  -> {'run' if run else 'skipped'}", console=False)
    spent += COST[key] if run else 0
    return run


def ask(question: str) -> str:
    answer = input(f"  {question} ").strip().lower()
    log(f"  Q: {question} A: {answer}", console=False)
    return answer


def settled(t: float, last_change: float, changed: bool) -> bool:
    """Timeline end: something changed and then nothing for 5 s; or the 45 s cap."""
    return t >= 45 or (changed and t - last_change >= 5)


def timeline(label: str) -> list[str]:
    """Every 0.5 s: mic + AX labels, until stable for 5 s (max 45 s). Returns the distinct states."""
    t0, last, last_change, changed, seen = time.monotonic(), None, 0.0, False, []
    while True:
        t = round(time.monotonic() - t0, 1)
        sig = (skydive.mic_active(), labels(skydive._ax_rows()))
        log(f"  {label} t={t:4.1f}s mic={sig[0]} labels={sig[1]}", console=sig != last)
        if sig != last:
            if last is not None:
                changed, last_change = True, t
            last = sig
            seen.append(f"{t}s mic={int(sig[0])} {sig[1]}"[:200])
        if settled(t, last_change, changed):
            return seen
        time.sleep(max(0.0, 0.5 - (time.monotonic() - t0 - t)))


def set_instructions(text: str):
    """Put text in the Instructions field via AXValue. Returns (rows, field row) or None on failure."""
    rows = skydive._ax_rows()
    field = skydive._ax_named(rows, skydive.INSTRUCTIONS)
    err = skydive._ax_set_value(field[2], text) if field else "not found"
    log(f"  set Instructions={text!r}: err={err}")
    return (rows, field) if err == 0 else None


def main() -> None:
    global ready
    try:
        skydive._check_accessibility()
    except PermissionError as e:
        sys.exit(str(e))
    ready = True
    log("Stay in this Terminal window the whole time; don't click Skydive.")
    log(f"Accessibility: OK. running={skydive.is_running()} visible={skydive.is_visible()} mic={skydive.mic_active()}")

    if step("a", "Open Skydive (Control+Space only if hidden), wait for its Instructions field, snapshot."):
        t = time.monotonic()
        skydive.open()
        summary["a_open_s"] = round(time.monotonic() - t, 2)
        summary["a_instructions_found"] = skydive._ax_named(ax_dump("after open"), skydive.INSTRUCTIONS) is not None
        summary["a_mic_after_open"] = skydive.mic_active()

    if step("b", "AXPress 'Speak to Skydive' -> does the mic come on? Snapshot in Voice."):
        summary["b_mic_on"] = skydive.ensure_voice(timeout_s=3)
        summary["b_labels_in_voice"] = labels(ax_dump("after Speak to Skydive"))

    if step("c", "Press the stop-listening control found by label -> does the mic go off?"):
        row = skydive._ax_find(skydive._ax_rows(), skydive.STOP_LISTENING_WORDS, skydive.STOP_LISTENING_EXCLUDE)
        summary["c_control"] = skydive._ax_label(row[1]) if row else None
        summary["c_mic_off"] = skydive.ensure_typing(timeout_s=3)
        summary["c_labels_after"] = labels(ax_dump("after stop-listening"))
        if not summary["c_mic_off"]:  # never leave it listening between steps
            skydive._minimize()
            time.sleep(1.5)
            summary["c_minimize_stops_mic"] = not skydive.mic_active()
            if not summary["c_minimize_stops_mic"]:
                skydive.quit()
                summary["c_quit"] = True

    method = None
    if step("d", f"Set Instructions to {TASK!r} via AXValue, then try submit methods {skydive.SUBMIT_ORDER}."):
        skydive.open()
        got = set_instructions(TASK)
        summary["d_set_value_ok"] = got is not None
        if got:
            rows, field = got
            before = labels(ax_dump("text set, before submit"))
            tried = []
            for m in skydive.SUBMIT_ORDER:
                ok = skydive._submit(m, rows, field)
                # AX evidence first: the field clears or the labels change. Ask only if AX shows nothing.
                seen = ok and skydive._wait(lambda: labels(skydive._ax_rows()) != before, 3)
                tried.append(f"{m}={'n/a' if not ok else 'ax_changed' if seen else 'no_ax_change'}")
                if seen or (ok and ask(f"AX shows no change after {m!r}. Did Skydive visibly start working? [y/n]")
                            == "y"):
                    method = m
                    break
            summary["d_submit_tried"] = tried
        summary["d_submit_method"] = method

    if method and step("e", f"Working timeline for {TASK!r}: mic + AX labels every 0.5 s until stable (max 45 s)."):
        summary["e_timeline"] = timeline("task")
        summary["e_mic_after"] = skydive.mic_active()

    if step("f", "Self-mute: switch to Voice, you SAY 'stop listening', 6 s of samples, resume via AX."):
        skydive.ensure_voice(timeout_s=3)
        input("  Press Enter, then say 'stop listening' out loud. Sampling 6 s.")
        t0 = time.monotonic()
        while (t := time.monotonic() - t0) < 6:
            log(f"  self-mute t={t:4.1f}s mic={skydive.mic_active()} labels={labels(skydive._ax_rows())}")
            time.sleep(0.5)
        summary["f_mic_after_self_mute"] = skydive.mic_active()
        summary["f_labels_after_self_mute"] = labels(ax_dump("after self-mute"))
        if not summary["f_mic_after_self_mute"]:
            summary["f_resume_via_speak"] = skydive.ensure_voice(timeout_s=3)
            ax_dump("after resume")
        summary["f_back_to_typing"] = skydive.ensure_typing(timeout_s=3)
        if not summary["f_back_to_typing"]:
            skydive._minimize()  # don't leave it listening while the user reads the next step

    if method and step("g", f"'Stop Skydive': send {STOP_TASK!r}, AXPress 'Stop Skydive' after 2 s."):
        skydive.open()
        got = set_instructions(STOP_TASK)
        if got and skydive._submit(method, *got):
            time.sleep(2)
            ax_dump("working, before Stop Skydive")
            rows = skydive._ax_rows()
            row = skydive._ax_named(rows, skydive.STOP_SKYDIVE)
            summary["g_press_err"] = skydive._ax_press(row[2]) if row else "not found"
            time.sleep(2)
            summary["g_after"] = (f"running={skydive.is_running()} visible={skydive.is_visible()} "
                                  f"mic={skydive.mic_active()}")
            summary["g_panel_closed"] = not skydive.is_visible()
            summary["g_labels_changed"] = labels(ax_dump("2 s after Stop Skydive")) != labels(rows)
            summary["g_task_stopped"] = ask("Did the task visibly stop (Calculator left mid-way or never opened)? [y/n]")

    if step("h", "End: Control+Space to minimize, then check the mic after 1.5 s."):
        skydive._minimize()
        time.sleep(1.5)
        summary["h_mic_after_minimize"] = skydive.mic_active()


def cleanup() -> None:
    """Minimize; if the mic is still on, AX stop-listening; if still on, quit. Each step is tried even if
    an earlier one raised."""
    def attempt(label, fn):
        try:
            return fn()
        except Exception as e:  # cleanup must keep going
            log(f"  cleanup {label} failed: {e!r}")
            return None

    if attempt("is_running", skydive.is_running) is False:
        return
    attempt("minimize", skydive._minimize)
    if attempt("mic check", skydive.mic_active) is False:
        summary["cleanup"] = "minimized, mic off"
        return
    attempt("AX stop listening", lambda: skydive.ensure_typing(timeout_s=3))
    attempt("minimize again", skydive._minimize)
    if attempt("mic check", skydive.mic_active) is False:
        summary["cleanup"] = "AX stop listening + minimized, mic off"
        return
    attempt("quit", skydive.quit)
    summary["cleanup"] = "quit"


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
                log("\nCleaning up")
                cleanup()
                log(f"\n=== SUMMARY v2 (paste this back; estimated Skydive time ~{spent}s) ===")
                for k, v in summary.items():
                    log(f"{k}: {v}")
        finally:
            log_file.close()
            print(f"\nFull log: {log_path}")
