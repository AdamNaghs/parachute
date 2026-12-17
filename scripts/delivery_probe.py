"""N1 delivery probe: can Parachute deliver a command to Skydive WITHOUT the virtual keyboard? THE PLANNER RUNS THIS
with the user watching (Accessibility only: no keyboard helper, no root). Quit Parachute.app first.

    uv run python scripts/delivery_probe.py --plan         # print the steps, variants and costs; touches nothing
    uv run python scripts/delivery_probe.py                # interactive: Enter runs a step, s skips it
    uv run python scripts/delivery_probe.py --steps ab     # only these steps
    uv run python scripts/delivery_probe.py --steps A5,C3  # only these tries
    uv run python scripts/delivery_probe.py --auto         # no prompts: A without A0/A4, B; C skipped (voice)

A: AX-put the command in Skydive's field, then post a synthetic Return that looks hardware-sourced (A1-A4), with
   THIS terminal frontmost (a stray Return lands here and is drained). A0 first records one physical key press.
B: AX-only submit routes (B1 field menu, B2 AXReplaceRangeWithText, B3 value + CR, B4 AXSelectedText CR).
C: voice delivery: Skydive hears the command itself (C1 mute at speech end +0/+1/+2 s; C2 from the wake word).
Each try starts fresh (Skydive open, typing, field AX-cleared). Log: ~/.parachute/delivery-<timestamp>.txt
(delivery-latest.txt holds its path). Numbers, states and labels only: never audio, transcripts or typed keys.
"""
import argparse
import subprocess
import sys
import time
from pathlib import Path

CMD = "What is 7 plus 5?"
SAY = "What is 7 plus 5"
RETURN = 36  # kVK_Return
OUT_DIR = Path.home() / ".parachute"
APP_PROCESS = "/Applications/Parachute.app/Contents/MacOS/Parachute"
TERMINALS = {"com.apple.Terminal", "com.googlecode.iterm2", "dev.warp.Warp-Stable", "com.mitchellh.ghostty",
             "net.kovidgoyal.kitty", "org.alacritty", "io.alacritty", "com.github.wez.wezterm"}
SUBMIT_WAIT_S = 3.0
SEND_TITLES = ("send", "submit")  # B1 presses a menu item only if its title is exactly one of these

# A: how the synthetic Return is made and posted.
VARIANTS = (
    {"name": "A1", "tap": "hid", "zero_source": False, "keyboard_type": False},
    {"name": "A2", "tap": "hid", "zero_source": True, "keyboard_type": False},
    {"name": "A3", "tap": "session", "zero_source": True, "keyboard_type": False},
    {"name": "A4", "tap": "hid", "zero_source": True, "keyboard_type": True},  # needs A0's physical keyboard type
    # run 1: the synthetic Return carried Control (0x40000 | 0x20000000) left in the HID state by Control+Space
    {"name": "A5", "tap": "hid", "zero_source": True, "keyboard_type": False, "clean_flags": True},
)
CLEAN_FLAGS = 0x100  # what a physical Return read back as (kCGEventFlagMaskNonCoalesced only)
B_ROUTES = (("B1", "AXShowMenu on the field; press only an item titled Send/Submit"),
            ("B2", "AXReplaceRangeWithText '\\n' at the end of the field"),
            ("B3", "AXValue = command + '\\r'"),
            ("B4", "AXSelectedText = '\\r' at the end of the field"))
C_DELAYS = (0, 1, 2)  # C1: mute this long after the VAD hears the end of speech
TAP_FIELDS = ("keycode", "source_pid", "source_state_id", "keyboard_type", "user_data", "flags")

C_TRIES = ("C1", "C2", "C3")
TRIES = tuple(v["name"] for v in VARIANTS) + tuple(n for n, _ in B_ROUTES) + C_TRIES
# Estimated billed Skydive seconds per try (typing into it or it listening, plus its answer): typical, worst.
# shortcut: guesses (run 1: C2 billed 4.9 s listening); an answer ~10 s. Update after the next run.
TRY_COST = {**{n: (4, 4) for n in TRIES if n[0] in "AB"},  # field set + 3 s wait
            "C1": (3 * 16, 3 * 25), "C2": (18, 30), "C3": (18, 30)}  # listening ~6 s + answer ~10 s
ANSWER_S = 15  # A or B: the try that submits makes Skydive answer (once per step: it stops at the first)
STEPS = "abc"


# --- pure helpers (unit-tested)

def select(spec: str) -> list[str]:
    """--steps: step letters (a, b, c; "abc" works too) and/or try names (A5, C3), comma or space separated.
    Returns the tries in run order."""
    chosen = set()
    for token in spec.replace(",", " ").split():
        if token.upper() in TRIES:
            chosen.add(token.upper())
        elif set(token) <= set(STEPS):
            chosen |= {t for t in TRIES if t[0].lower() in token}
        else:
            raise ValueError(f"unknown step {token!r}: use {STEPS} or {', '.join(TRIES)}")
    if not chosen:
        raise ValueError("no steps selected")
    return [t for t in TRIES if t in chosen]


def estimate(tries) -> tuple[int, int]:
    """(typical, worst) billed seconds for these tries."""
    typical = sum(TRY_COST[t][0] for t in tries)
    worst = sum(TRY_COST[t][1] for t in tries) + ANSWER_S * len({t[0] for t in tries if t[0] in "AB"})
    return typical, worst


def plan_lines(tries=TRIES) -> list[str]:
    def head(step: str, what: str) -> list[str]:
        mine = [t for t in tries if t[0] == step]
        return [f"{step} ({'-'.join(map(str, estimate(mine)))} s billed): {what}"] if mine else []
    lines = head("A", "synthetic Return, stop at the first that submits")
    if "A4" in tries:
        lines.append("  A0: you press Return once in this terminal; a listen-only tap records its numeric fields")
    lines += [f"  {v['name']}: {describe(v)}" for v in VARIANTS if v["name"] in tries]
    lines += head("B", "AX-only routes, stop at the first that submits")
    lines += [f"  {name}: {what}" for name, what in B_ROUTES if name in tries]
    lines += head("C", "voice")
    if "C1" in tries:
        lines += [f"  C1+{d}s: you say {SAY!r} after the chime; Speak to Skydive, VAD end of speech, mute after {d} s"
                  for d in C_DELAYS]
    if "C2" in tries:
        lines.append("  C2: you say 'Computah, what is 7 plus 5' in one breath; Skydive's mic opens at the wake word")
    if "C3" in tries:
        lines.append("  C3: as C2 from a HIDDEN Skydive: wake -> Control+Space -> visible -> Speak -> listening, "
                     "mute at speech end")
    typical, worst = estimate(tries)
    lines.append(f"Total billed Skydive time: ~{typical} s typical, ~{worst} s worst")
    return lines


C3_STAGES = (("control_space", "Control+Space"), ("visible", "visible"), ("speak", "Speak"),
             ("listening", "listening"))


def c3_line(t: dict) -> str:
    """Each interval from the previous stage, then the total wake -> listening. A stage that never came: 'never'."""
    parts, prev = [], t["wake"]
    for key, label in C3_STAGES:
        if prev is not None and key in t:
            parts.append(f"{label} +{t[key] - prev:.2f} s")
            prev = t[key]
        else:
            parts.append(f"{label} never")
            prev = None
    total = f"{t['listening'] - t['wake']:.2f} s" if "listening" in t else "never"
    return "C3: wake -> " + " -> ".join(parts) + f"; total {total}"


def describe(v: dict) -> str:
    parts = ["source HIDSystemState", f"posted at {'kCGHIDEventTap' if v['tap'] == 'hid' else 'kCGSessionEventTap'}"]
    if v["zero_source"]:
        parts.append("source pid + user data = 0")
    if v["keyboard_type"]:
        parts.append("keyboard type = A0's")
    if v.get("clean_flags"):
        parts.append(f"flags = {CLEAN_FLAGS:#x} (no Control) right before each post")
    return ", ".join(parts)


def fmt_fields(fields: dict) -> str:
    """Numbers only: a tap record never carries characters."""
    return " ".join(f"{k}={int(fields[k])}" for k in TAP_FIELDS if k in fields)


def diff_fields(synthetic: dict, physical: dict) -> str:
    diffs = [f"{k}: synthetic={synthetic[k]} physical={physical[k]}" for k in TAP_FIELDS
             if k in synthetic and k in physical and synthetic[k] != physical[k]]
    return "; ".join(diffs) or "same fields"


def verdict(field_after, working: bool, sent: str) -> str:
    """'submitted' if Skydive started working or cleared the field; 'not submitted' if what we put there stayed."""
    if working or field_after == "":
        return "submitted"
    if field_after is not None and field_after.rstrip("\r\n") == sent.rstrip("\r\n"):
        return "not submitted"
    return "unclear (field gone)" if field_after is None else "unclear (field changed)"


def field_state(value) -> str:
    """The field for the log: never its text."""
    return "absent" if value is None else "empty" if value == "" else f"cmd ({len(value)} chars)" \
        if value.rstrip("\r\n") == CMD else f"other ({len(value)} chars)"


def is_terminal(bundle_id: str | None) -> bool:
    return bundle_id in TERMINALS


# --- live run (never imported by --plan or the tests' pure checks)

class Live:
    def __init__(self, log, auto: bool):
        import AppKit
        import Quartz

        from parachute import skydive
        self.AppKit, self.Q, self.sky, self.log, self.auto = AppKit, Quartz, skydive, log, auto
        self.terminal = self.front_app()
        self.physical: dict | None = None
        self.tap_ok = True

    # front app and stdin

    def front_app(self) -> str | None:
        A = self.AppKit
        A.NSRunLoop.currentRunLoop().runUntilDate_(A.NSDate.dateWithTimeIntervalSinceNow_(0.1))  # fresh workspace
        app = A.NSWorkspace.sharedWorkspace().frontmostApplication()
        return app.bundleIdentifier() if app else None

    def terminal_front(self) -> bool:
        """Bring this terminal to the front, then check it really is (both ways) before any post."""
        A = self.AppKit
        apps = A.NSRunningApplication.runningApplicationsWithBundleIdentifier_(self.terminal)
        if apps:
            apps[0].activateWithOptions_(A.NSApplicationActivateIgnoringOtherApps)
        end = time.monotonic() + 1.0
        while time.monotonic() < end:
            if self.front_app() == self.terminal and apps and apps[0].isActive():
                return True
            time.sleep(0.1)
        return False

    def drain(self) -> None:
        import termios
        try:
            termios.tcflush(sys.stdin, termios.TCIFLUSH)  # a stray Return that reached this terminal
        except (termios.error, OSError, ValueError):
            pass

    # Skydive state

    def state(self, label: str) -> None:
        rows = self.sky._ax_rows()
        self.log(f"  [{label}] field={field_state(self.sky._field_text())} working={self.sky._busy(rows)} "
                 f"listening={self.sky._ax_listening(rows)} reply={self.sky.reply_on_screen()} front={self.front_app()}")

    def wait_idle(self, cap_s: float = 40) -> None:
        if not self.sky._wait(lambda: not self.sky.busy(), cap_s, 0.5):
            self.log(f"  Skydive still busy after {cap_s} s")

    def fresh(self) -> object:
        """Skydive open, typing, field AX-cleared. Returns the field element."""
        self.wait_idle()
        self.sky.open()
        self.sky.ensure_typing()
        if not self.sky.ensure_composer():
            raise RuntimeError("no Instructions field (voice pill?)")
        field = self.sky._ax_named(self.sky._ax_rows(), self.sky.INSTRUCTIONS)[2]
        self.sky._ax_set_value(field, "")
        return field

    def put(self, text: str) -> object:
        field = self.fresh()
        err = self.sky._ax_set_value(field, text)
        self.log(f"  AXValue set err={err}")
        return field

    def check(self, label: str, sent: str) -> bool:
        time.sleep(SUBMIT_WAIT_S)
        rows = self.sky._ax_rows()
        v = verdict(self.sky._field_text(), self.sky._busy(rows), sent)
        self.log(f"  {label}: {v}")
        self.state(f"after {label}")
        if v == "submitted":
            self.wait_idle()
        return v == "submitted"

    # listen-only tap: numbers only, only while measuring, removed right after

    def tap(self, seconds: float, until_one: bool, during=None) -> list[dict]:
        Q, seen = self.Q, []

        def cb(proxy, type_, event, refcon):
            if type_ == Q.kCGEventKeyDown:
                get = Q.CGEventGetIntegerValueField
                seen.append({"keycode": get(event, Q.kCGKeyboardEventKeycode),
                             "source_pid": get(event, Q.kCGEventSourceUnixProcessID),
                             "source_state_id": get(event, Q.kCGEventSourceStateID),
                             "keyboard_type": get(event, Q.kCGKeyboardEventKeyboardType),
                             "user_data": get(event, Q.kCGEventSourceUserData),
                             "flags": Q.CGEventGetFlags(event)})
            return event
        port = Q.CGEventTapCreate(Q.kCGSessionEventTap, Q.kCGHeadInsertEventTap, Q.kCGEventTapOptionListenOnly,
                                  Q.CGEventMaskBit(Q.kCGEventKeyDown), cb, None)
        if port is None:
            if self.tap_ok:
                self.log(f"  needs Input Monitoring for {self.terminal}: continuing without the field diff")
            self.tap_ok = False
            if during:
                during()
            return []
        src = Q.CFMachPortCreateRunLoopSource(None, port, 0)
        loop = Q.CFRunLoopGetCurrent()
        Q.CFRunLoopAddSource(loop, src, Q.kCFRunLoopCommonModes)
        Q.CGEventTapEnable(port, True)
        try:
            if during:
                during()
            end = time.monotonic() + seconds
            while time.monotonic() < end and not (until_one and seen):
                Q.CFRunLoopRunInMode(Q.kCFRunLoopDefaultMode, 0.1, False)
        finally:
            Q.CGEventTapEnable(port, False)
            Q.CFRunLoopRemoveSource(loop, src, Q.kCFRunLoopCommonModes)
            Q.CFMachPortInvalidate(port)
        return seen

    # step A

    def post_return(self, v: dict) -> None:
        Q = self.Q
        src = Q.CGEventSourceCreate(Q.kCGEventSourceStateHIDSystemState)
        for down in (True, False):
            ev = Q.CGEventCreateKeyboardEvent(src, RETURN, down)
            if v["zero_source"]:
                Q.CGEventSetIntegerValueField(ev, Q.kCGEventSourceUnixProcessID, 0)
                Q.CGEventSetIntegerValueField(ev, Q.kCGEventSourceUserData, 0)
            if v["keyboard_type"]:
                Q.CGEventSetIntegerValueField(ev, Q.kCGKeyboardEventKeyboardType, self.physical["keyboard_type"])
            if v.get("clean_flags"):
                Q.CGEventSetFlags(ev, CLEAN_FLAGS)
            Q.CGEventPost(Q.kCGHIDEventTap if v["tap"] == "hid" else Q.kCGSessionEventTap, ev)

    def step_a(self, tries) -> str | None:
        if "A4" in tries and not self.auto:
            self.log("  A0: press Return ONCE now, in this terminal (Skydive is not open yet). Waiting 15 s...")
            got = self.tap(15, until_one=True)
            self.drain()
            self.physical = got[0] if got else None
            self.log(f"  A0 physical: {fmt_fields(self.physical) if self.physical else 'none recorded'}")
        self.log("  Hands off the mouse and keyboard until A is done.")
        for v in (v for v in VARIANTS if v["name"] in tries):
            if v["keyboard_type"] and not self.physical:
                self.log(f"  {v['name']}: skipped (no physical keyboard type from A0)")
                continue
            self.log(f"  {v['name']}: {describe(v)}")
            if self.attempt(v["name"], lambda v=v: self.try_variant(v)):
                return v["name"]
        return None

    def attempt(self, name: str, fn) -> bool:
        """One try; an error (e.g. an AX call Skydive rejects) is logged and the next try runs."""
        try:
            return bool(fn())
        except (RuntimeError, PermissionError, TypeError, ValueError, AttributeError) as e:
            self.log(f"  {name}: error {type(e).__name__}: {e}")
            return False

    def try_variant(self, v: dict) -> bool:
        self.put(CMD)
        if not self.terminal_front():
            self.log(f"  {v['name']}: skipped: front app is {self.front_app()}")
            return False
        got = self.tap(0.5, until_one=False, during=lambda: self.post_return(v))
        self.drain()
        syn = next((e for e in got if e["keycode"] == RETURN), None)
        if syn:
            self.log(f"  {v['name']} tap: {fmt_fields(syn)}")
            if v.get("clean_flags"):
                self.log(f"  {v['name']} flags: set {CLEAN_FLAGS:#x}, read back {int(syn['flags']):#x} "
                         f"({'stuck' if int(syn['flags']) == CLEAN_FLAGS else 'changed'})")
            if self.physical:
                self.log(f"  {v['name']} vs physical: {diff_fields(syn, self.physical)}")
        return self.check(v["name"], CMD)

    # step B

    def step_b(self, tries) -> str | None:
        for name, what in (r for r in B_ROUTES if r[0] in tries):
            self.log(f"  {name}: {what}")
            if self.attempt(name, lambda name=name: self.try_route(name)):
                return name
        return None

    def try_route(self, name: str) -> bool:
        field = self.put(CMD)
        sent = CMD
        if name == "B1":
            self.b1_menu(field)
        elif name == "B2":
            self.b2(field)
        elif name == "B3":
            sent = CMD + "\r"
            self.log(f"  AXValue+CR err={self.sky._ax_set_value(field, sent)}")
        elif name == "B4":
            self.select_end(field)
            from ApplicationServices import AXUIElementSetAttributeValue
            self.log(f"  AXSelectedText err={AXUIElementSetAttributeValue(field, 'AXSelectedText', chr(13))}")
        return self.check(name, sent)

    def select_end(self, field) -> int:
        from ApplicationServices import AXUIElementSetAttributeValue, AXValueCreate, kAXValueCFRangeType
        return AXUIElementSetAttributeValue(field, "AXSelectedTextRange",
                                            AXValueCreate(kAXValueCFRangeType, (len(CMD), 0)))

    def b1_menu(self, field) -> None:
        sky = self.sky
        self.log(f"  AXShowMenu err={sky._ax_press(field, 'AXShowMenu')} (field actions: {sky._ax_actions(field)})")
        time.sleep(0.5)
        rows = sky._ax_rows()
        items = [(n["Role"], str(n.get("Title") or ""), n["Actions"], el) for _, n, el in rows
                 if n["Role"] in ("AXMenu", "AXMenuItem")]
        self.log(f"  menu: {[(r, t, a) for r, t, a, _ in items]}")
        send = next((el for r, t, _, el in items if r == "AXMenuItem" and t.strip().lower() in SEND_TITLES), None)
        if send is not None:
            self.log(f"  pressing the Send/Submit item: err={sky._ax_press(send)}")
            return
        for r, _, _, el in items:
            if r == "AXMenu":
                self.log(f"  no Send/Submit item: AXCancel err={sky._ax_press(el, 'AXCancel')}")  # AX only, no keys

    def b2(self, field) -> None:
        from ApplicationServices import AXUIElementCopyParameterizedAttributeNames
        err, names = AXUIElementCopyParameterizedAttributeNames(field, None)
        names = list(names or [])
        self.log(f"  parameterized attributes: err={err} {names}")
        if "AXReplaceRangeWithText" not in names:
            self.log("  B2: field has no AXReplaceRangeWithText: skipped")
            return
        from ApplicationServices import AXUIElementCopyParameterizedAttributeValue, AXValueCreate, kAXValueCFRangeType
        rng = AXValueCreate(kAXValueCFRangeType, (len(CMD), 0))
        err, _ = AXUIElementCopyParameterizedAttributeValue(field, "AXReplaceRangeWithText", [rng, "\n"], None)
        self.log(f"  AXReplaceRangeWithText err={err}")

    # step C: never saves audio, never transcribes

    def chime(self) -> None:
        subprocess.run(["afplay", "/System/Library/Sounds/Tink.aiff"], check=False)

    def open_mic_in_skydive(self) -> float | None:
        """AXPress Speak/Unmute; seconds until AX shows Skydive listening (None if it never did)."""
        sky, t = self.sky, time.monotonic()
        rows = sky._ax_rows()
        if not (sky._press_named(rows, sky.SPEAK) or sky._press_named(rows, sky.UNMUTE)):
            self.log("  no Speak/Unmute control")
            return None
        ok = sky._wait(lambda: sky._ax_listening(sky._ax_rows()), 4)
        return round(time.monotonic() - t, 2) if ok else None

    def mute(self) -> None:
        if not self.sky._press_named(self.sky._ax_rows(), "mute microphone"):
            self.sky.ensure_typing()

    def outcome(self, label: str, listening_since: float | None) -> None:
        """After the mute: billed listening seconds, then 20 s watching whether Skydive answered or acted."""
        billed = round(time.monotonic() - listening_since, 1) if listening_since else 0.0
        answered = self.sky._wait(lambda: self.sky.busy() or self.sky.reply_on_screen(), 20, 0.5)
        self.log(f"  {label}: listening_billed_s={billed} answered_or_acted={answered}")
        self.state(f"after {label}")
        self.wait_idle()

    def step_c(self, mic, vad, tries) -> None:
        if "C1" in tries:
            for d in C_DELAYS:
                self.attempt(f"C1+{d}s", lambda d=d: self.c1(mic, vad, d))
        if "C2" in tries:
            self.attempt("C2", lambda: self.step_c2(mic, vad))
        if "C3" in tries:
            self.attempt("C3", lambda: self.c3(mic, vad))

    def wait_wake(self, mic, label: str) -> bool:
        from parachute.config import Wake
        from parachute.wake import WakeSpotter
        spotter = WakeSpotter(Wake())
        self.chime()
        mic.drain()
        end = time.monotonic() + 15
        for block in mic.blocks():
            if spotter.feed(block):
                return True
            if time.monotonic() > end:
                break
        self.log(f"  {label}: wake word not heard in 15 s")
        return False

    def c1(self, mic, vad, d: int) -> None:
        from parachute.audio import record_utterance, wait_for_speech
        label = f"C1+{d}s"
        self.fresh()
        self.log(f"  {label}: after the chime, say: {SAY!r}")
        self.chime()
        mic.drain()
        took = self.open_mic_in_skydive()
        since = time.monotonic() if took is not None else None
        self.log(f"  {label}: AXPress -> listening {took} s")
        if since is None or not wait_for_speech(mic, vad, 8):
            self.log(f"  {label}: {'no speech heard' if since else 'Skydive never listened'}")
            self.mute()
            return self.outcome(label, since)
        heard = time.monotonic()
        record_utterance(mic, vad, 0.8, 15)  # returned audio is dropped at once: only the timing matters
        self.log(f"  {label}: speech {round(time.monotonic() - heard, 1)} s; muting in {d} s")
        time.sleep(d)
        self.mute()
        self.outcome(label, since)

    def step_c2(self, mic, vad) -> None:
        from parachute.audio import record_utterance
        self.fresh()
        self.log("  C2: after the chime, say in ONE breath: 'Computah, what is 7 plus 5'")
        if not self.wait_wake(mic, "C2"):
            return
        took = self.open_mic_in_skydive()
        since = time.monotonic() if took is not None else None
        self.log(f"  C2: wake -> Skydive listening {took} s (that much of the command Skydive can't hear)")
        record_utterance(mic, vad, 0.8, 15)  # dropped: timing only
        time.sleep(1)
        self.mute()
        self.outcome("C2", since)

    def c3(self, mic, vad) -> None:
        """One breath from a HIDDEN Skydive: wake -> Control+Space -> visible -> Speak -> listening; mute at +0 s."""
        from parachute.audio import record_utterance
        sky = self.sky
        self.wait_idle()
        if sky.is_visible():
            sky.ensure_typing()
            sky._hide()
            sky._wait(lambda: not sky.is_visible(), 2)
        if sky.is_visible():
            self.log("  C3: couldn't hide Skydive first: skipped")
            return
        self.log("  C3: Skydive is hidden. After the chime, say in ONE breath: 'Computah, what is 7 plus 5'")
        if not self.wait_wake(mic, "C3"):
            return
        t = {"wake": time.monotonic()}
        if sky.busy():  # never Control+Space a busy Skydive
            self.log("  C3: Skydive busy at the wake word: skipped")
            return
        sky._press(sky._SPACE, sky._CTRL)
        t["control_space"] = time.monotonic()
        if sky._wait(sky.is_visible, 2, 0.02):
            t["visible"] = time.monotonic()
            controls = (sky.SPEAK, sky.UNMUTE)
            sky._wait(lambda: any(sky._ax_named(sky._ax_rows(), x) for x in controls), 1.5, 0.02)  # renders lazily
            rows = sky._ax_rows()
            if sky._press_named(rows, sky.SPEAK) or sky._press_named(rows, sky.UNMUTE):
                t["speak"] = time.monotonic()
                if sky._wait(lambda: sky._ax_listening(sky._ax_rows()), 4, 0.02):
                    t["listening"] = time.monotonic()
            elif sky._ax_listening(rows):
                self.log("  C3: it opened already listening (no Speak/Unmute to press)")
        self.log("  " + c3_line(t))
        if "listening" in t:
            record_utterance(mic, vad, 0.8, 15)  # dropped: timing only
        self.mute()
        self.outcome("C3", t.get("listening"))

    def cleanup(self) -> None:
        if self.sky.busy():  # as in run 1: never Control+Space a busy Skydive
            self.log("  cleanup: Skydive busy, minimize skipped")
            steps = (("stop listening", self.sky.ensure_typing),)
        else:
            steps = (("stop listening", self.sky.ensure_typing), ("minimize", self.sky._hide),
                     ("verify", self.sky.failsafe))
        for label, fn in steps:
            try:
                self.log(f"  cleanup {label}: {fn()}")
            except Exception as e:  # cleanup must keep going
                self.log(f"  cleanup {label} failed: {type(e).__name__}")


def app_running() -> bool:
    return subprocess.run(["pgrep", "-f", APP_PROCESS], capture_output=True).returncode == 0


def run(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Try delivering a command to Skydive without the virtual keyboard.")
    p.add_argument("--plan", action="store_true", help="print the steps, variants and costs; touch nothing")
    p.add_argument("--auto", action="store_true", help="no prompts; skips A0, A4 and the voice step C")
    p.add_argument("--steps", default=STEPS, help=f"steps ({STEPS}) and/or tries ({', '.join(TRIES)}), comma "
                                                   f"separated, e.g. A5,C3 (default {STEPS}: everything)")
    args = p.parse_args(argv)
    try:
        tries = select(args.steps)
    except ValueError as e:
        p.error(str(e))
    if args.plan:
        print("\n".join(plan_lines(tries)))
        print("Needs: Accessibility for your terminal; Input Monitoring for the A field diff (optional); "
              "Microphone for C. Quit Parachute.app first.")
        return 0
    print("Quit Parachute.app first (menu → Quit Parachute).")
    if app_running():
        print("Parachute.app is still running: quit it from its menu, then run this again.")
        return 2
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / f"delivery-{time.strftime('%Y%m%d-%H%M%S')}.txt"
    f = path.open("w", buffering=1)

    def log(msg: str) -> None:
        f.write(msg + "\n")
        print(msg)

    code, live, results, touched = 1, None, {}, False
    try:
        live = Live(log, args.auto)
        live.sky._check_accessibility()
        log(f"terminal: {live.terminal}" + ("" if is_terminal(live.terminal) else " (not a known terminal app)"))
        if not is_terminal(live.terminal):
            log("Run this from Terminal (or iTerm etc.) so stray keys land in it; stopping.")
            return 2
        for key in "ABC":
            mine = [t for t in tries if t[0] == key]
            if not mine:
                continue
            if key == "C" and args.auto:
                log("\nC: skipped (needs your voice)")
                continue
            lo, hi = estimate(mine)
            log(f"\n{key} ({', '.join(mine)}): ~{lo} s billed, worst ~{hi} s")
            if not args.auto and input("  Enter to run, s to skip: ").strip().lower() == "s":
                live.drain()
                continue
            touched = True
            if key == "A":
                results["a"] = live.step_a(mine)
            elif key == "B":
                results["b"] = live.step_b(mine)
            else:
                from parachute.audio import Mic, Vad
                with Mic(2.0) as mic:  # the mic is open only during C
                    live.step_c(mic, Vad(), mine)
            live.state(f"end of {key}")
        code = 0
    except PermissionError as e:
        log(str(e))
        code = 2
    except KeyboardInterrupt:
        log("\ninterrupted")
        code = 130
    except Exception as e:
        log(f"error: {type(e).__name__}: {e}")
    finally:
        if touched:  # only once a step may have opened Skydive or its mic
            log("\nCleaning up")
            live.cleanup()
        log(f"\nSUMMARY: A submitted by {results.get('a')}; B submitted by {results.get('b')}")
        log(f"DELIVERY PROBE DONE exit={code}")
        f.close()
        (OUT_DIR / "delivery-latest.txt").write_text(f"{path}\n")
        print(f"\nFull log: {path}")
    return code


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    sys.exit(run())
