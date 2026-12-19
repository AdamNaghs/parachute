"""Pure-logic tests for parachute.skydive. Nothing here sends keys or touches Skydive: AX is faked."""
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from parachute import skydive

MICWATCH = "349\t0\tcom.apple.mediaremoted\n402\t0\t\n9001\t0\tcom.openai.sky.dive\n692\t{r}\tcom.apple.replayd\n"
REAL_CAPTURING = skydive.capturing  # conftest guards it; the S1b unit test fakes what it reads


def test_parse_micwatch():
    assert not skydive._parse_micwatch(MICWATCH.format(r=1))  # Skydive itself never shows input 1
    assert skydive._parse_micwatch(MICWATCH.format(r=1), skydive.REPLAYD)
    assert not skydive._parse_micwatch(MICWATCH.format(r=0), skydive.REPLAYD)
    assert not skydive._parse_micwatch("")


# --- Skydive's panel states, with the exact labels and values from probe v2.
def node(role, desc=None, value=None, title=None, press=False):
    return {"Role": role, "Subrole": None, "Title": title, "Description": desc, "Help": desc, "Value": value,
            "Enabled": True, "Focused": False, "Actions": ["AXPress"] if press else []}


def btn(desc, value=None):
    return node("AXButton", desc, value, press=True)


def text(value):
    return node("AXStaticText", value=value)


FIELD = node("AXTextArea", "Instructions", press=True)
STOP, DISMISS, USAGE = btn("Stop Skydive"), btn("Dismiss usage notice"), node("AXStaticText", "Usage", "Weekly usage · 10%")
PANELS = {
    "typing": [text("Control computer"), FIELD, STOP, btn("Speak to Skydive")],
    "connecting": [text("Starting voice…"), FIELD, STOP, btn("Cancel voice connection", "Starting voice…"),
                   DISMISS, USAGE],
    "listening": [text("Talk or type"), FIELD, btn("Mute microphone", "Listening"), STOP, DISMISS, USAGE],
    "muted": [text("Control computer"), FIELD, btn("Unmute microphone", "Microphone muted"), STOP],
    "pill": [btn("Expand voice input", "Listening"), STOP, btn("Expand voice input", "Listening"), DISMISS, USAGE],
    "working": [btn("Stop and hide composer"), FIELD, btn("Speak to Skydive"), STOP],
    "working_listening": [btn("Stop and hide composer"), FIELD, btn("Mute microphone", "Listening"), STOP,
                          text("Working")],
}
FORBIDDEN = {"Stop Skydive", "Dismiss usage notice", "Stop and hide composer"}
VOICE_ONLY = {"Speak to Skydive", "Unmute microphone"}  # only ensure_voice (and S1c's unmute) may press these


class FakeSkydive:
    """A panel state machine. `panel` is the current state, or "hidden" with `last` the state Control+Space
    restores (Skydive resumes its last mode). `replayd` models micwatch's com.apple.replayd line. `layers` are
    the CGWindow layers of Skydive's other on-screen windows (105/106 agent, 102 reply overlay). `front`: who gets
    the user's keystrokes, "skydive" or another app ("TextEdit"); `hidden_app`: hidden with _hide_app (Cmd-H).
    P5: `stuck`: the panel's window is still on screen though AX sees no panel (window_stays: _hide_app does that);
    `ignore`: how many hides (Control+Space or _hide_app) Skydive ignores, still finishing; `status_works`: a press
    on its menu bar icon (`icon`: AX shows one) takes the panel off screen."""

    def __init__(self, monkeypatch, panel, expand_to="listening", minimize_stops_listening=True, set_value_err=0,
                 sticky=False, focus=True, mangle=False, unfocused=False, layers=(), regrab_works=True,
                 front="skydive", app_hide_works=True, window_stays=False, ignore=0, icon=True, status_works=True):
        self.sticky = sticky  # Control+Space never hides the panel
        self.unfocused, self.layers = unfocused, list(layers)  # unfocused: the 1st Control+Space only focuses it
        self.focus, self.mangle, self.on_return = focus, mangle, None  # fake virtual keyboard
        self.regrab_works = regrab_works  # AXFocused on the field really moves keyboard focus there
        self.panel, self.last, self.running, self.replayd = panel, panel, True, False
        self.front, self.app_hide_works, self.hidden_app = front, app_hide_works, False
        self.window_stays, self.stuck, self.ignore, self.icon, self.status_works = (window_stays, False, ignore, icon,
                                                                                  status_works)
        self.moves = {("pill", "Expand voice input"): expand_to, ("listening", "Mute microphone"): "muted",
                      ("connecting", "Cancel voice connection"): "typing",
                      ("muted", "Unmute microphone"): "listening", ("typing", "Speak to Skydive"): "listening"}
        self.minimize_stops_listening, self.set_value_err = minimize_stops_listening, set_value_err
        self.keys, self.rows_calls, self.replayd_calls, self.value = [], 0, 0, ""  # S1f: None reads as unknown
        for name in ("_owned", "_writing", "_draft_front"):  # S1f: no ownership left by another test
            monkeypatch.setattr(skydive, name, None, raising=False)
        if panel == "hidden":
            self.last = "typing"
        monkeypatch.setattr(skydive, "is_visible", lambda: self.panel != "hidden")
        monkeypatch.setattr(skydive, "is_running", lambda: self.running)
        monkeypatch.setattr(skydive, "_apps", lambda *a: [SimpleNamespace(processIdentifier=lambda: 4242,
                                                                          hide=self.hide_app, unhide=self.unhide)]
                            if self.running else [])
        monkeypatch.setattr(skydive, "_keyboard_pid", lambda: 4242 if self.front == "skydive" else 77)  # never AX
        self.frontmost = 4242  # S1f: NSWorkspace's frontmost app (pid); never the real one
        monkeypatch.setattr(skydive, "_frontmost_pid", lambda: self.frontmost, raising=False)
        monkeypatch.setattr(skydive, "AXUIElementCreateApplication", lambda pid: "app")
        monkeypatch.setattr(skydive, "AXUIElementSetAttributeValue", self.ax_set)  # focus_composer's AX writes
        monkeypatch.setattr(skydive, "_windows", lambda: [{skydive.Quartz.kCGWindowLayer: n} for n in self.layers])
        monkeypatch.setattr(skydive, "_replayd_input", self.replayd_input)
        monkeypatch.setattr(skydive, "_check_accessibility", lambda: None)
        monkeypatch.setattr(skydive, "AXIsProcessTrusted", lambda: True)
        monkeypatch.setattr(skydive, "NSWorkspace", None)  # a real launch of Skydive would fail loudly
        monkeypatch.setattr(skydive, "_press", self.press)
        monkeypatch.setattr(skydive, "_ax_rows", self.rows)
        monkeypatch.setattr(skydive, "_ax_press", self.ax_press)
        monkeypatch.setattr(skydive, "_ax_set_value", self.set_value)
        monkeypatch.setattr(skydive, "_ax_attr", lambda el, name: self.value if (el, name) == ("Instructions",
                                                                                                "AXValue")
                            else self.hidden_app if (el, name) == ("app", "AXHidden")
                            else "Skydive" if (el, name) == ("icon", "AXDescription") else None)
        monkeypatch.setattr(skydive, "launcher_on_screen", lambda: self.panel != "hidden" or self.stuck)
        monkeypatch.setattr(skydive, "_status_item", lambda: "icon" if self.icon else None)
        monkeypatch.setattr(skydive, "_press_status_item", REAL_PRESS_STATUS)
        monkeypatch.setattr(skydive, "AXUIElementSetMessagingTimeout", lambda el, s: 0)
        monkeypatch.setattr(skydive.keyboard, "type_text", self.type_text)
        monkeypatch.setattr(skydive.keyboard, "key", self.key)
        self.pb = skydive.clipboard._pasteboard()  # conftest's fake: never the user's clipboard
        self.pb.log = type("Log", (), {"append": lambda _, x: self.keys.append(x)})()  # interleave with keys
        monkeypatch.setattr(skydive, "quit", self.quit)
        monkeypatch.setattr(skydive.time, "sleep", lambda s: None)

    def rows(self):
        self.rows_calls += 1
        if self.panel == "hidden":
            return []
        window = node("AXWindow", title="Skydive Launcher")
        nodes = [{**n, "Value": self.value} if n is FIELD else n for n in PANELS[self.panel]]
        return [(0, window, "window")] + [(1, n, n["Description"] or n["Value"]) for n in nodes]

    def replayd_input(self):
        self.replayd_calls += 1
        return self.replayd

    def press(self, key, flags=0):
        assert (key, flags) == MIN  # only Control+Space ever goes system-wide
        self.keys.append(MIN)
        if self.ignore and self.panel != "hidden":
            self.ignore -= 1
            return
        if self.sticky or self.panel.startswith("working") or {105, 106} & set(self.layers):
            return  # live: Skydive ignores Control+Space while busy
        if self.unfocused and self.panel != "hidden":
            self.unfocused, self.focus, self.front = False, True, "skydive"  # the press focuses the panel
            return
        if self.panel == "hidden":
            self.panel, self.replayd, self.focus, self.front = self.last, False, True, "skydive"  # opening takes it
        else:
            listening = self.panel in ("listening", "pill", "connecting", "working_listening")
            self.last, self.panel = self.panel, "hidden"
            self.layers = [n for n in self.layers if n != skydive.REPLY_LAYER]  # hiding removes the overlay
            self.replayd = listening and not self.minimize_stops_listening

    def ax_press(self, el, action="AXPress"):
        self.keys.append(el)
        if el == "icon" and self.status_works:  # the panel goes, as when the user clicks the icon
            if self.panel != "hidden":
                self.last, self.panel = self.panel, "hidden"
            self.stuck = False
        self.panel = self.moves.get((self.panel, el), self.panel)
        return 0

    def set_value(self, el, value):
        self.keys.append(("set", el, value))
        self.value = value
        return self.set_value_err

    def hide_app(self):
        self.keys.append("hide app")
        if self.ignore and self.panel != "hidden":
            self.ignore -= 1
        elif self.app_hide_works and self.panel != "hidden":
            self.last, self.panel, self.hidden_app = self.panel, "hidden", True  # the keyboard stays where it is
            self.stuck = self.window_stays  # AXHidden, yet the window may stay on screen
        return True

    def unhide(self):
        self.keys.append("unhide")
        if self.hidden_app:
            self.panel, self.hidden_app, self.stuck = self.last, False, False  # back as it was; doesn't activate it
        return True

    def ax_set(self, el, attr, value):
        self.keys.append(("ax", attr))
        if attr == "AXFrontmost":
            self.front = "skydive"
        if attr == "AXFocused" and self.regrab_works and self.panel != "hidden":
            self.focus = True
        return 0

    def type_text(self, t):
        self.keys.append(("type", t))
        if self.focus and self.panel != "hidden":
            self.value = (self.value or "") + t

    def key(self, name):
        self.keys.append(("key", name))
        if name == "paste" and self.focus and self.panel != "hidden":
            t = self.pb.text()
            self.value = (self.value or "") + (t[:-1] if self.mangle else t)  # mangle: the paste loses a char
        if name == "backspace" and self.focus and self.value:
            self.value = self.value[:-1]
        if name == "return" and self.on_return:
            self.on_return()

    def quit(self):
        self.keys.append("quit")
        self.running, self.panel, self.replayd = False, "hidden", False


@pytest.fixture
def fast_clock(monkeypatch):
    t = [0.0]

    def tick():
        t[0] += 0.1
        return t[0]
    monkeypatch.setattr(skydive.time, "monotonic", tick)


MIN = (skydive._SPACE, skydive._CTRL)
REAL_IS_VISIBLE, REAL_PRESS, REAL_CHECK = skydive.is_visible, skydive._press, skydive._check_accessibility
REAL_ON_SCREEN, REAL_PRESS_STATUS, REAL_STATUS_ITEM = (skydive.launcher_on_screen, skydive._press_status_item,
                                                       skydive._status_item)


def test_press_refuses_everything_but_control_space(monkeypatch):
    posted = []
    monkeypatch.setattr(skydive, "_check_accessibility", lambda: None)
    monkeypatch.setattr(skydive, "_post", lambda key, down, flags=0: posted.append((key, down, flags)))
    monkeypatch.setattr(skydive.time, "sleep", lambda s: None)
    cmd = int(skydive.Quartz.kCGEventFlagMaskCommand)
    for key, flags in [(36, 0), (skydive._SPACE, 0), (2, cmd), (53, 0), (0, 0), (skydive._SPACE, cmd)]:
        with pytest.raises(RuntimeError, match="Control\\+Space"):
            skydive._press(key, flags)
    assert posted == []
    skydive._press(skydive._SPACE, skydive._CTRL)
    assert posted == [(skydive._SPACE, True, skydive._CTRL), (skydive._SPACE, False, skydive._CTRL)]


def test_stop_listening_labels_are_safe():
    assert not any("unmute" in x for x in skydive.STOP_LISTENING)
    assert not {x.lower() for x in FORBIDDEN | VOICE_ONLY} & set(skydive.STOP_LISTENING)
    for name in skydive.NEVER_PRESS:
        with pytest.raises(RuntimeError, match="refusing"):
            skydive._press_named([], name)


def test_listening_values_prefix_match():
    rows = lambda v: [(0, btn("x", v), "x")]  # noqa: E731
    assert skydive._ax_listening(rows("Listening"))
    assert skydive._ax_listening(rows("Starting voice…")) and skydive._ax_listening(rows("Starting voice..."))
    assert not skydive._ax_listening(rows("Microphone muted"))
    field = [(0, node("AXTextArea", "Instructions", "listening to music"), "f")]
    assert not skydive._ax_listening(field)  # the user's command text is never a state


@pytest.mark.parametrize("expand_to, pressed", [
    ("listening", ["Expand voice input", "Mute microphone"]),  # Expand only expands the composer
    ("typing", ["Expand voice input"]),  # Expand stops listening by itself
])
def test_ensure_typing_from_pill(monkeypatch, fast_clock, expand_to, pressed):
    f = FakeSkydive(monkeypatch, "pill", expand_to=expand_to)
    assert skydive.ensure_typing()
    assert f.keys == pressed and not skydive.mic_active()


def test_ensure_typing_from_connecting_and_listening(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "connecting")
    assert skydive.ensure_typing() and f.keys == ["Cancel voice connection"]
    f.panel, f.keys = "listening", []
    assert skydive.ensure_typing() and f.keys == ["Mute microphone"] and f.panel == "muted"


@pytest.mark.parametrize("panel", ["muted", "typing", "working"])
def test_ensure_typing_presses_nothing_when_not_listening(monkeypatch, fast_clock, panel):
    f = FakeSkydive(monkeypatch, panel)
    assert skydive.ensure_typing()
    assert f.keys == []  # the old substring search pressed "Unmute microphone" here


def test_ensure_typing_never_control_spaces_a_busy_hidden_skydive(monkeypatch, fast_clock, capsys):
    f = FakeSkydive(monkeypatch, "hidden", layers=[105])  # acting: agent windows on screen, panel hidden
    f.replayd = True  # its mic still on
    assert not skydive.ensure_typing()
    assert f.keys == [] and f.panel == "hidden"  # no Control+Space, nothing pressed
    assert "mic_left_on reason=busy_hidden" in capsys.readouterr().err


def test_ensure_typing_on_a_busy_visible_skydive_only_mutes(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "working_listening")
    f.moves[("working_listening", "Mute microphone")] = "working"
    assert skydive.ensure_typing()
    assert f.keys == ["Mute microphone"] and f.panel == "working"  # never Control+Space or Stop Skydive


def test_ensure_typing_still_opens_a_hidden_idle_skydive(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "hidden")
    f.last, f.replayd = "listening", True  # hidden while listening, not busy
    assert skydive.ensure_typing()
    assert f.keys == [MIN, "Mute microphone"]  # open() (Control+Space) as before, then Mute


def test_ensure_typing_gives_up_without_a_known_control(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "listening")
    f.moves = {}  # Mute does nothing
    assert not skydive.ensure_typing(timeout_s=1)
    assert set(f.keys) == {"Mute microphone"}


@pytest.mark.parametrize("panel, pressed", [("muted", "Unmute microphone"), ("typing", "Speak to Skydive")])
def test_ensure_voice(monkeypatch, fast_clock, panel, pressed):
    f = FakeSkydive(monkeypatch, panel)
    assert skydive.ensure_voice() and f.keys == [pressed]
    assert skydive.ensure_voice() and f.keys == [pressed]  # already listening: nothing more


def sim_clock(monkeypatch):
    """S1e: a clock only sleep() moves (skydive's time.monotonic and time.sleep): each wait takes its stated time.
    Call it after FakeSkydive (which makes sleep a no-op)."""
    t = [0.0]
    monkeypatch.setattr(skydive.time, "monotonic", lambda: t[0])
    monkeypatch.setattr(skydive.time, "sleep", lambda s: t.__setitem__(0, t[0] + s))
    return t


def connects_until(monkeypatch, f, t, at, then):
    """Skydive reads "connecting" until t >= at, then `then` (listening: Mute shows; typing: no Mute)."""
    rows = f.rows

    def read():
        if t[0] >= at - 1e-9 and f.panel == "connecting":
            f.panel = then
        return rows()
    monkeypatch.setattr(skydive, "_ax_rows", read)


@pytest.mark.parametrize("ends, then, fail, connect_s, took", [
    (4.0, "listening", None, 3.95, 3.95),  # connecting 4 s, then Mute: pressed at once, muted (not S1b)
    (99, None, "no_button", 8.0, 8.0),  # still connecting at 8 s: the cap, nothing pressed
    (0.0, "typing", "no_button", 0.0, 3.0),  # never connecting, no Mute: 3 s, as before S1e
    (2.0, "typing", "no_button", 1.95, 4.95),  # connected at 2 s, no Mute: 3 s after its last connecting read
    (6.0, "typing", "no_button", 5.95, 8.0)])  # connected at 6 s: the 8 s cap comes first
def test_mute_waits_through_a_slow_connection_up_to_8_s(monkeypatch, ends, then, fail, connect_s, took):
    """S1e: Mute is waited for until min(8 s after the start, 3 s after the last read showing "Starting voice…" or
    "Cancel voice connection"); polled every 50 ms. Never presses Cancel voice connection (it ends the session)."""
    f = FakeSkydive(monkeypatch, "connecting")
    t = sim_clock(monkeypatch)
    connects_until(monkeypatch, f, t, ends, then)
    got, seen, presses = skydive.mute()
    poll = 0.06  # one 50 ms poll, either way (the clock sums 0.05 s steps)
    assert got == fail and seen == pytest.approx(connect_s, abs=poll) and t[0] == pytest.approx(took, abs=poll)
    assert presses == (fail is None)
    assert f.keys == (["Mute microphone"] if fail is None else []) and "Cancel voice connection" not in f.keys
    assert f.panel == ("muted" if fail is None else then or "connecting")


def test_mute_reads_starting_voice_with_three_dots_as_connecting(monkeypatch):
    """The label is matched as a prefix, "Starting voice": "…" or "..." alike. Without the Cancel button, 5 s of it
    is still waited through (else: no_button at 3 s)."""
    monkeypatch.setitem(PANELS, "connecting", [text("Starting voice..."), FIELD, STOP])
    f = FakeSkydive(monkeypatch, "connecting")
    t = sim_clock(monkeypatch)
    connects_until(monkeypatch, f, t, 5.0, "listening")
    assert skydive.mute() == (None, pytest.approx(4.95, abs=0.06), 1) and f.keys == ["Mute microphone"]


@pytest.mark.parametrize("mute_at, presses, took", [(0.0, 3, 6.0),  # 3 presses, 2 s each
                                                    (5.0, 2, 9.0)])  # Mute at 5 s: presses at 5 and 7 s, not 9
def test_mute_pressed_without_unmute_showing_is_no_confirm(monkeypatch, mute_at, presses, took):
    """S1f: each press waits up to 2 s for Unmute; "Mute microphone" still shown: pressed again, at most 3 presses,
    each inside the 8 s cap. Never Cancel voice connection."""
    f = FakeSkydive(monkeypatch, "connecting")
    f.moves[("listening", "Mute microphone")] = "listening"  # every press lands, AX never shows Unmute
    t = sim_clock(monkeypatch)
    connects_until(monkeypatch, f, t, mute_at, "listening")
    fail, _, n = skydive.mute()
    assert (fail, n) == ("no_confirm", presses) and f.keys == ["Mute microphone"] * presses
    assert t[0] == pytest.approx(took, abs=0.3)  # each 2 s wait polls in 0.1 s steps: up to ~2.1 s


def test_mute_cancelled_mid_connect_presses_nothing(monkeypatch):
    f = FakeSkydive(monkeypatch, "connecting")
    t = sim_clock(monkeypatch)
    connects_until(monkeypatch, f, t, 99, None)
    assert skydive.mute(cancelled=lambda: t[0] >= 1.0) == ("cancelled", pytest.approx(0.95, abs=0.06), 0)
    assert f.keys == [] and t[0] == pytest.approx(1.0, abs=0.06) and f.panel == "connecting"


@pytest.mark.parametrize("panel, via, ok, after", [
    ("muted", "unmute", True, "listening"),
    ("working", "speak", True, "working_listening"),  # after the typed Return: Speak shows, not Unmute
    ("connecting", "none", False, "connecting")])  # neither within the waits: nothing pressed (never Cancel)
def test_unmute_presses_unmute_else_speak(monkeypatch, fast_clock, panel, via, ok, after):
    f = FakeSkydive(monkeypatch, panel)
    f.moves[("working", "Speak to Skydive")] = "working_listening"  # voice on while Skydive works (busy_listen)
    assert skydive.unmute() == (via, ok)
    assert f.keys == {"unmute": ["Unmute microphone"], "speak": ["Speak to Skydive"], "none": []}[via]
    assert f.panel == after


@pytest.mark.parametrize("panel, expected", [
    ("typing", "idle_typing"), ("connecting", "listening"), ("listening", "listening"), ("muted", "muted"),
    ("pill", "listening"), ("working", "working"), ("working_listening", "working"), ("hidden", "hidden"),
])
def test_state_and_busy(monkeypatch, fast_clock, panel, expected):
    FakeSkydive(monkeypatch, panel)
    assert skydive.state() == expected
    assert skydive.busy() == (expected == "working")


def test_state_hidden_needs_replayd_off(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "hidden")
    f.replayd = True
    assert skydive.state() == "unknown"
    f.running = False
    assert skydive.state() == "hidden"


def test_mic_active_uses_replayd_only_when_hidden(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "muted")
    f.replayd = True  # e.g. a screen recorder
    assert not skydive.mic_active() and f.replayd_calls == 0  # panel visible: AX is the truth
    f.panel = "pill"
    assert skydive.mic_active() and f.replayd_calls == 0
    f.panel = "hidden"
    assert skydive.mic_active() and f.replayd_calls == 1
    f.running = False
    assert not skydive.mic_active() and f.replayd_calls == 1  # not running: no micwatch subprocess


def test_open_returns_promptly_on_pill(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "pill")
    f.panel = "hidden"
    skydive.open()
    assert f.keys == [MIN] and f.panel == "pill" and f.rows_calls == 1  # no 2 s wait for Instructions


def test_open_skips_control_space_when_visible(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing")
    skydive.open()
    assert f.keys == []


def test_end_session_stops_listening_before_minimize(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "pill")
    assert skydive.end_session("minimize_verified") == "minimize"
    assert f.keys == ["Expand voice input", "Mute microphone", MIN]


def test_end_session_quits_if_hidden_skydive_keeps_listening(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "listening", minimize_stops_listening=False)
    f.moves = {}  # stop-listening controls don't work
    assert skydive.end_session("minimize_verified") == "quit"
    assert f.keys[-2:] == [MIN, "quit"]


def test_end_session_minimize_and_quit(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "listening")
    assert skydive.end_session("minimize") == "minimize" and f.keys == [MIN]
    assert skydive.end_session("minimize") == "minimize" and f.keys == [MIN]  # hidden: pressing would reopen
    assert skydive.end_session("quit") == "quit" and f.keys[-1] == "quit"
    with pytest.raises(ValueError):
        skydive.end_session("nap")


CLEAR = ("set", "Instructions", "")


REGRAB = [("ax", "AXFrontmost"), ("ax", "AXFocused")]  # focus_composer: AX only, before the first char
PASTE = ["clipboard_write", ("key", "paste"), "clipboard_clear"]  # then "clipboard_restore" if anything was saved


def test_send_command_types_first_char_then_pastes(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "muted")
    f.value = "stale draft"
    f.pb.seed({"public.utf8-plain-text": b"the user's copy"})
    skydive.send_command("open Safari")
    assert f.keys == REGRAB + [CLEAR, ("type", "o")] + PASTE + ["clipboard_restore", ("key", "return")]
    assert f.value == "open Safari" and f.pb.text() == "the user's copy"
    assert skydive.last_send == {"regrab_failed": False, "focus_retry": False, "paste_fallback": False,
                                 "clipboard_restore_failed": False}
    f.keys.clear()
    f.value = None
    skydive.send_command(" \u201ccaf\u00e9\u201d\n\U0001F680 ")  # normalized to plain ASCII first
    assert f.value == '"cafe"' and f.keys == REGRAB + [CLEAR, ("type", '"')] + PASTE + ["clipboard_restore", ("key", "return")]
    f.keys.clear()
    f.value = None
    skydive.send_command("x")  # one char: nothing to paste, the clipboard is untouched
    assert f.keys == REGRAB + [CLEAR, ("type", "x"), ("key", "return")]


def test_send_command_types_the_rest_when_the_clipboard_is_unreadable(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing")
    f.pb.seed({"public.utf8-plain-text": b"the user's copy", "com.example.promised": None})
    count = f.pb.changeCount()
    skydive.send_command("open Safari")
    assert f.keys == REGRAB + [CLEAR, ("type", "o"), ("type", "pen Safari"), ("key", "return")]  # no clipboard calls
    assert f.pb.changeCount() == count and f.pb.options == [] and f.value == "open Safari"
    assert skydive.last_send["paste_fallback"] and not skydive.last_send["clipboard_restore_failed"]
    f.keys.clear()
    f.value = None
    f.pb.seed({"public.utf8-plain-text": b"the user's copy"})  # readable again: paste
    skydive.send_command("open Safari")
    assert ("key", "paste") in f.keys and not skydive.last_send["paste_fallback"]


def test_send_command_paste_mismatch_restores_and_never_returns(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing", mangle=True)
    f.pb.seed({"public.utf8-plain-text": b"the user's copy"})
    with pytest.raises(RuntimeError, match="didn't match") as e:
        skydive.send_command("secret plan")
    assert "secret" not in str(e.value) and "plan" not in str(e.value)
    assert f.keys == REGRAB + [CLEAR, ("type", "s")] + PASTE + ["clipboard_restore"] and f.pb.text() == "the user's copy"


@pytest.mark.parametrize("fail", ["paste", "wait"])
def test_send_command_restores_when_paste_or_match_raises(monkeypatch, fast_clock, fail):
    f = FakeSkydive(monkeypatch, "typing")
    f.pb.seed({"public.utf8-plain-text": b"the user's copy"})
    key = f.key

    def broken_key(name):
        if name == "paste" and fail == "paste":
            raise RuntimeError("keyboard helper: ERR bad_request")
        key(name)
    monkeypatch.setattr(skydive.keyboard, "key", broken_key)
    if fail == "wait":
        field_text = skydive._field_text
        monkeypatch.setattr(skydive, "_field_text", lambda: 1 / 0 if f.value and len(f.value) > 1 else field_text())
    with pytest.raises(RuntimeError if fail == "paste" else ZeroDivisionError):
        skydive.send_command("open Safari")
    assert f.keys[-1] == "clipboard_restore" and f.pb.text() == "the user's copy" and ("key", "return") not in f.keys


def test_send_command_restore_failure_is_flagged_not_raised(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing")
    f.pb.seed({"public.utf8-plain-text": b"the user's copy"})
    f.pb.writeObjects_ = lambda objs: 1 / 0
    skydive.send_command("open Safari")
    assert skydive.last_send["clipboard_restore_failed"] and f.keys[-1] == ("key", "return")


def test_send_command_never_clobbers_a_copy_made_meanwhile(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing")
    f.pb.seed({"public.utf8-plain-text": b"old"})
    key = f.key

    def key_then_user_copies(name):
        key(name)
        if name == "paste":
            f.pb.clearContents()
            f.pb.setString_forType_("the user's new copy", "public.utf8-plain-text")
    monkeypatch.setattr(skydive.keyboard, "key", key_then_user_copies)
    skydive.send_command("open Safari")
    assert f.pb.text() == "the user's new copy" and "clipboard_restore" not in f.keys and f.keys[-1] == ("key", "return")


MISS = [CLEAR, ("type", "o"), ("key", "backspace")]  # first char went to the front app: take it back
REST = [CLEAR, ("type", "o")] + PASTE + [("key", "return")]


def test_send_command_regrabs_focus_on_a_visible_panel_without_control_space(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing", focus=False)  # visible, but the user clicked into another app
    skydive.send_command("open Safari")
    assert f.keys == REGRAB + REST and MIN not in f.keys  # regrabbed before the first TYPE; never Control+Space
    assert not skydive.last_send["focus_retry"] and not skydive.last_send["regrab_failed"]


def test_send_command_after_open_from_hidden_regrabs_then_types(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "hidden")
    skydive.open()
    skydive.send_command("open Safari")
    assert f.keys == [MIN] + REGRAB + REST  # Control+Space only to open the hidden panel


@pytest.mark.parametrize("how", ["raises", "ax_error"])
def test_failed_regrab_falls_back_to_the_verified_retry_path(monkeypatch, fast_clock, how):
    f = FakeSkydive(monkeypatch, "typing", focus=False, sticky=True)  # and Control+Space can't fix it either

    def ax_set(el, attr, value):
        f.keys.append(("ax", attr))
        if how == "raises":
            raise RuntimeError("AX went away")
        return -25200
    monkeypatch.setattr(skydive, "AXUIElementSetAttributeValue", ax_set)
    with pytest.raises(RuntimeError, match="keyboard focus"):
        skydive.send_command("open Safari")
    assert f.keys == [("ax", "AXFrontmost")] + MISS + [MIN] + MISS  # verified first char only: nothing pasted
    assert skydive.last_send["regrab_failed"] and ("key", "paste") not in f.keys
    assert not [k for k in f.keys if str(k).startswith("clipboard")]  # the clipboard was never touched


def test_focus_composer_without_a_field_writes_nothing(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "pill")  # the voice pill has no Instructions field
    assert skydive.focus_composer() is False and f.keys == []


def test_send_command_focus_retry_focuses_the_panel(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing", focus=False, regrab_works=False, unfocused=True)  # visible, but another app has focus
    skydive.send_command("open Safari")
    assert f.keys == REGRAB + MISS + [MIN] + REST and f.panel == "typing" and skydive.last_send["focus_retry"]


def test_send_command_focus_retry_reopens_a_panel_the_press_hid(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing", focus=False, regrab_works=False)
    skydive.send_command("open Safari")
    assert f.keys == REGRAB + MISS + [MIN, MIN] + REST  # the retry press hid it; open() brought it back focused


def test_send_command_focus_retry_only_once(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing", focus=False, regrab_works=False, sticky=True)  # Control+Space changes nothing
    with pytest.raises(RuntimeError, match="keyboard focus"):
        skydive.send_command("open Safari")
    assert f.keys == REGRAB + MISS + [MIN] + MISS
    assert f.keys.count(("key", "backspace")) == 2 and ("key", "return") not in f.keys


@pytest.mark.parametrize("panel, layers", [("working", []), ("typing", [105, 106])])
def test_send_command_refuses_while_busy_before_touching_anything(monkeypatch, fast_clock, panel, layers):
    f = FakeSkydive(monkeypatch, panel, layers=layers)
    f.pb.seed({"public.utf8-plain-text": b"the user's copy"})
    with pytest.raises(RuntimeError, match="Skydive is busy"):
        skydive.send_command("open Safari")
    assert f.keys == []  # no regrab (AXFrontmost/AXFocused), no TYPE, no KEY, no clipboard, no Control+Space
    assert f.pb.changeCount() == 0 and f.pb.text() == "the user's copy"


def test_send_command_never_presses_for_focus_when_busy_starts_at_the_miss(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing", focus=False, regrab_works=False, unfocused=True)
    type_text = f.type_text
    monkeypatch.setattr(skydive.keyboard, "type_text", lambda t: (type_text(t), f.layers.append(105)))
    with pytest.raises(RuntimeError, match="keyboard focus"):
        skydive.send_command("open Safari")
    assert f.keys == REGRAB + MISS


def test_send_command_focus_retry_needs_accessibility(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing", focus=False, regrab_works=False, unfocused=True)
    posted = []
    monkeypatch.setattr(skydive, "_press", REAL_PRESS)  # the real press path, posting into a list
    monkeypatch.setattr(skydive, "_post", lambda *a: posted.append(a))
    monkeypatch.setattr(skydive, "_check_accessibility", REAL_CHECK)
    monkeypatch.setattr(skydive, "AXIsProcessTrusted", lambda: False)
    with pytest.raises(PermissionError):
        skydive.send_command("open Safari")
    assert f.keys == REGRAB + MISS and posted == []


def test_send_command_errors_type_nothing(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing", set_value_err=-25205)
    with pytest.raises(RuntimeError, match="-25205"):
        skydive.send_command("x")
    assert f.keys == REGRAB + [CLEAR]
    f.set_value_err, f.keys = 0, []
    with pytest.raises(RuntimeError, match="empty"):
        skydive.send_command("\U0001F680\n")
    f.panel = "hidden"  # the voice pill: test_send_command_on_a_pill_that_stays_gives_up_once
    with pytest.raises(RuntimeError):
        skydive.send_command("x")
    assert f.keys == []


def test_capturing_reads_replayd_only_with_micwatch(monkeypatch):
    """S1b: the capture signal is micwatch's replayd line; with no micwatch, None (can't tell), never built."""
    monkeypatch.setattr(skydive, "_replayd_input", lambda: True)
    monkeypatch.setattr(skydive, "_micwatch", lambda: None)
    assert REAL_CAPTURING() is None
    monkeypatch.setattr(skydive, "_micwatch", lambda: Path("/nonexistent/micwatch"))
    assert REAL_CAPTURING() is True


def test_replayd_input_false_when_micwatch_hangs(monkeypatch):
    def hang(*a, **k):
        raise skydive.subprocess.TimeoutExpired("micwatch", 5)
    monkeypatch.setattr(skydive.subprocess, "run", hang)
    assert skydive._replayd_input() is False


@pytest.mark.parametrize("panel", list(PANELS) + ["hidden"])
def test_stop_task_presses_stop_skydive_only_when_busy(monkeypatch, fast_clock, panel):
    f = FakeSkydive(monkeypatch, panel)
    skydive.stop_task()
    assert f.keys == (["Stop Skydive"] if panel.startswith("working") else [])


def test_only_stop_task_may_press_stop_skydive(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "working_listening")
    with pytest.raises(RuntimeError, match="refusing"):
        skydive._press_named(f.rows(), "stop skydive")
    skydive.ensure_typing()
    skydive.ensure_voice()
    assert "Stop Skydive" not in f.keys


def test_end_session_visible_after_two_presses(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "muted", sticky=True)
    assert skydive.end_session("minimize_verified") == "visible_idle"
    assert f.keys == [MIN, MIN]
    f.keys, f.replayd = [], True  # muted voice session still open
    assert skydive.end_session("minimize_verified") == "quit"
    assert f.keys == [MIN, MIN, "quit"]


def test_is_visible_only_from_the_launcher_window(monkeypatch):
    titles = {"panel": "Skydive Launcher", "overlay": None, "anim": ""}
    monkeypatch.setattr(skydive, "_ax_attr", lambda el, name: titles[el] if name == "AXTitle" else None)
    monkeypatch.setattr(skydive, "_windows", lambda: pytest.fail("on-screen windows don't make it visible"))
    hidden = [False]
    monkeypatch.setattr(skydive, "_app_hidden", lambda: hidden[0])
    roots = ["overlay", "anim", "panel"]
    monkeypatch.setattr(skydive, "_ax_roots", lambda: roots)
    assert skydive.is_visible()
    hidden[0] = True  # T2: hidden as an app (Cmd-H), AX may still list its window
    assert not skydive.is_visible()
    hidden[0] = False
    roots.remove("panel")  # live: the hide animation (L104) outlives the launcher by ~0.7 s
    assert not skydive.is_visible()
    roots.clear()  # hidden, or no Accessibility permission (AX shows nothing)
    assert not skydive.is_visible()


def test_agent_windows_mean_busy_without_working(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing", layers=[104])
    assert not skydive.busy() and skydive.state() == "idle_typing" and not skydive.reply_on_screen()
    for layers in ([105], [106], [102, 104, 105, 106]):
        f.layers = layers
        assert skydive.busy() and skydive.state() == "working"
    f.layers = [102, 104]
    assert not skydive.busy() and skydive.reply_on_screen()
    f.layers = [104, 105]
    skydive.stop_task()  # acting counts as busy for Stop too
    assert f.keys == ["Stop Skydive"]


@pytest.mark.parametrize("action", ["minimize", "minimize_verified"])
def test_end_session_never_presses_while_busy(monkeypatch, fast_clock, action):
    f = FakeSkydive(monkeypatch, "working")
    assert skydive.end_session(action) == "busy" and MIN not in f.keys
    f = FakeSkydive(monkeypatch, "typing", layers=[105, 106])  # acting: no 'Working' in AX
    assert skydive.end_session(action) == "busy" and f.keys == []
    f.layers = []  # acting ended: the next call hides it
    assert skydive.end_session(action) == "minimize" and f.keys == [MIN]


def test_end_session_returns_busy_without_waiting(monkeypatch, fast_clock):
    FakeSkydive(monkeypatch, "typing", layers=[105])
    monkeypatch.setattr(skydive.time, "sleep", lambda s: pytest.fail("end_session waited while busy"))
    t0 = skydive.time.monotonic()
    assert skydive.end_session("minimize_verified") == "busy" and skydive.end_session("minimize") == "busy"
    assert skydive.time.monotonic() - t0 < 1  # fake clock: only a few reads, no polling loop


def test_end_session_never_presses_when_the_launcher_is_gone(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "hidden", layers=[102, 104])  # leftover overlay/animation windows
    assert skydive.end_session("minimize") == "minimize"
    assert skydive.end_session("minimize_verified") == "minimize"
    assert f.keys == []


def test_end_session_second_press_only_for_an_unfocused_idle_panel(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing", layers=[102])
    assert skydive.end_session("minimize_verified") == "minimize"
    assert f.keys == [MIN] and f.panel == "hidden" and f.layers == []  # one press hides it and its reply
    f = FakeSkydive(monkeypatch, "typing", unfocused=True)
    assert skydive.end_session("minimize_verified") == "minimize" and f.keys == [MIN, MIN]
    f = FakeSkydive(monkeypatch, "typing", unfocused=True)
    real = f.press

    def press(key, flags=0):
        real(key, flags)
        f.layers = [105]  # Skydive started acting again: still up, but busy
    monkeypatch.setattr(skydive, "_press", press)
    assert skydive.end_session("minimize_verified") == "busy" and f.keys == [MIN]


# --- T2: ending a session never takes the keyboard from the app the user is typing in

@pytest.mark.parametrize("action", ["minimize", "minimize_verified"])
def test_end_session_never_takes_the_keyboard_from_another_app(monkeypatch, fast_clock, action):
    f = FakeSkydive(monkeypatch, "typing", front="TextEdit")  # the user clicked into TextEdit and types
    assert skydive.end_session(action) == "minimize"
    assert f.keys == ["hide app"] and f.panel == "hidden" and f.front == "TextEdit"  # no Control+Space


def test_end_session_mutes_by_ax_then_hides_the_app(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "listening", front="TextEdit")
    assert skydive.end_session("minimize_verified") == "minimize"
    assert f.keys == ["Mute microphone", "hide app"] and f.front == "TextEdit"  # muted while visible, then hidden


def test_hide_presses_control_space_only_while_skydive_has_the_keyboard(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing")
    assert skydive._hide() and f.keys == [MIN]
    f = FakeSkydive(monkeypatch, "typing", unfocused=True, front="TextEdit")  # a press would FOCUS it first
    assert skydive._hide() and f.keys == ["hide app"] and f.front == "TextEdit"
    f = FakeSkydive(monkeypatch, "typing", front="TextEdit")
    monkeypatch.setattr(skydive, "_keyboard_pid", lambda: None)  # AX can't tell who has it: never press
    assert skydive._hide() and f.keys == ["hide app"]


def test_hide_app_that_doesnt_hide_is_left_up_never_pressed(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "muted", front="TextEdit", app_hide_works=False)
    assert skydive.end_session("minimize_verified") == "visible_idle" and f.keys == ["hide app"]
    f.keys, f.replayd = [], True  # its voice session still open: quit (terminating never activates it)
    assert skydive.end_session("minimize_verified") == "quit" and f.keys == ["hide app", "quit"]


def test_ensure_typing_never_opens_a_hidden_skydive_while_another_app_has_the_keyboard(monkeypatch, fast_clock,
                                                                                       capsys):
    f = FakeSkydive(monkeypatch, "hidden", front="TextEdit")
    f.last, f.replayd = "listening", True  # hidden while listening
    assert not skydive.ensure_typing()
    assert f.keys == [] and f.front == "TextEdit"
    assert "mic_left_on reason=keyboard_elsewhere" in capsys.readouterr().err
    assert skydive.end_session("minimize_verified") == "quit" and f.keys == ["quit"]  # still muted: quit


def test_failsafe_quits_rather_than_take_the_keyboard(monkeypatch, fast_clock):
    f = failsafe_env(monkeypatch, "hidden", replayd=True)
    f.front = "TextEdit"
    assert skydive.failsafe() == "quit" and f.keys == ["quit"] and f.front == "TextEdit"


def test_open_unhides_an_app_hidden_skydive_before_any_press(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing", front="TextEdit")
    skydive._hide()
    assert f.hidden_app and f.panel == "hidden"
    f.keys = []
    skydive.open()  # the next wake word
    assert f.keys == ["unhide"] and f.panel == "typing"


def test_has_keyboard_is_skydives_pid_only(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing")
    assert skydive.has_keyboard()
    f.front = "TextEdit"
    assert not skydive.has_keyboard()
    monkeypatch.setattr(skydive, "_keyboard_pid", lambda: None)
    assert not skydive.has_keyboard()


def test_no_accessibility_never_presses_control_space(monkeypatch, fast_clock):
    check = skydive._check_accessibility
    f = FakeSkydive(monkeypatch, "hidden")
    monkeypatch.setattr(skydive, "_check_accessibility", check)
    monkeypatch.setattr(skydive, "AXIsProcessTrusted", lambda: False)
    monkeypatch.setattr(skydive, "_ax_roots", lambda: [])  # untrusted: AX shows no windows
    monkeypatch.setattr(skydive, "is_visible", REAL_IS_VISIBLE)
    assert not skydive.is_visible()
    with pytest.raises(PermissionError):
        skydive.open()
    for action in ("minimize", "minimize_verified"):
        assert skydive.end_session(action) == "no_accessibility"
    assert f.keys == []


def test_end_session_hidden_but_replayd_quits(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "muted")
    real = f.press

    def press(key, flags=0):
        real(key, flags)
        f.replayd = True  # hidden, yet the voice session stays open
    monkeypatch.setattr(skydive, "_press", press)
    assert skydive.end_session("minimize_verified") == "quit"
    assert f.keys == [MIN, "quit"]


def test_end_session_without_accessibility_does_nothing(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "listening")
    monkeypatch.setattr(skydive, "AXIsProcessTrusted", lambda: False)
    assert skydive.end_session("minimize_verified") == "no_accessibility"
    assert skydive.end_session("minimize") == "no_accessibility"
    assert f.keys == []


@pytest.mark.parametrize("panel", list(PANELS) + ["hidden"])
def test_forbidden_buttons_are_never_pressed(monkeypatch, fast_clock, panel):
    f = FakeSkydive(monkeypatch, panel)
    calls = [skydive.state, skydive.busy, skydive.mic_active, skydive.ensure_typing,
             skydive.open, lambda: skydive.end_session("minimize_verified"), skydive.open, skydive.ensure_typing]
    for call in calls:
        call()
    pressed = {k for k in f.keys if isinstance(k, str)}
    assert not pressed & (FORBIDDEN | VOICE_ONLY)
    skydive.ensure_voice()
    assert not {k for k in f.keys if isinstance(k, str)} & FORBIDDEN


def test_on_press_hook(monkeypatch, fast_clock):
    FakeSkydive(monkeypatch, "pill")
    seen = []
    monkeypatch.setattr(skydive, "on_press", seen.append)
    skydive.ensure_typing()
    assert seen == ["expand voice input", "mute microphone"]


# --- AX walk over a fake element tree: dicts stand in for AXUIElements.
def ax(role, children=(), actions=(), **attrs):
    return {"AXRole": role, "AXChildren": list(children), "actions": list(actions),
            **{"AX" + k: v for k, v in attrs.items()}}


@pytest.fixture
def fake_ax(monkeypatch):
    monkeypatch.setattr(skydive, "_ax_attr", lambda el, name: el.get(name))
    monkeypatch.setattr(skydive, "_windows", lambda: [])  # _state reads agent windows too: never the real ones
    monkeypatch.setattr(skydive, "_ax_actions", lambda el: el["actions"])


PANEL = ax("AXWindow", [
    ax("AXStaticText", Value="Talk or type"),
    ax("AXGroup", [
        ax("AXButton", actions=["AXPress"], Description="Mute microphone", Value="Listening", Enabled=True),
        ax("AXButton", actions=["AXPress"], Description="Stop Skydive", Enabled=True),
    ]),
    ax("AXTextArea", Value="x" * 200, Description="Instructions"),
], Title="Skydive Launcher")


def test_ax_walk_order_depth_and_limits(fake_ax):
    rows = skydive._ax_walk([PANEL])
    assert [(d, n["Role"]) for d, n, _ in rows] == [
        (0, "AXWindow"), (1, "AXStaticText"), (1, "AXGroup"), (2, "AXButton"), (2, "AXButton"), (1, "AXTextArea")]
    assert len(rows[-1][1]["Value"]) == 80  # long values are truncated
    assert len(skydive._ax_walk([PANEL], max_depth=1)) == 4
    assert len(skydive._ax_walk([PANEL], limit=2)) == 2
    assert skydive._state(rows) == "listening"
    assert skydive._ax_named(rows, "mute microphone")[1]["Value"] == "Listening"


def _probe():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parent.parent / "scripts/skydive_probe.py"
    spec = importlib.util.spec_from_file_location("skydive_probe", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # import only: main() runs under __main__
    return mod


def test_probe_task_done_and_idle():
    probe = _probe()
    assert not probe.task_done(t=8, last_change=0)  # under 10 s
    assert not probe.task_done(t=20, last_change=10)  # changed 10 s ago
    assert probe.task_done(t=15, last_change=0) and probe.task_done(t=30, last_change=14)
    assert probe.task_done(t=60, last_change=59)  # hard cap
    assert not probe.idle(t=6, last_change=0, busy=True)
    assert not probe.idle(t=6, last_change=2, busy=False)
    assert probe.idle(t=6, last_change=1, busy=False)


def test_probe_pill_detection():
    probe = _probe()
    rows = lambda panel: [(1, n, None) for n in PANELS[panel]]  # noqa: E731
    assert probe.is_pill(rows("pill"))
    assert not probe.is_pill(rows("listening")) and not probe.is_pill(rows("typing"))


def test_probe_ax_line(fake_ax):
    _, node_, _ = skydive._ax_walk([PANEL])[3]
    assert _probe().ax_line(2, node_) == (
        "    AXButton description='Mute microphone' value='Listening' enabled=True actions=AXPress")


# --- probe run(): flags, --auto, --steps, exit codes, probe-latest.txt. All on fakes and tmp_path.
@pytest.fixture
def probe(monkeypatch, tmp_path):
    mod = _probe()
    monkeypatch.setattr(mod, "OUT_DIR", tmp_path)  # never the user's real ~/.parachute
    return mod


def _done(tmp_path):
    log = (tmp_path / "probe-latest.txt").read_text().strip()
    lines = Path(log).read_text().splitlines()
    return lines, lines[-1]


def test_probe_rejects_bad_steps(probe):
    with pytest.raises(SystemExit):
        probe.run(["--steps", "az"])


def test_probe_without_accessibility_exits_2_and_touches_nothing(probe, monkeypatch, tmp_path):
    class NoTrust:  # any other attribute access raises AttributeError -> exit 1, failing the test
        @staticmethod
        def _check_accessibility():
            raise PermissionError("grant Accessibility")
    monkeypatch.setattr(probe, "skydive", NoTrust)
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("input() called"))
    assert probe.run(["--auto"]) == 2
    lines, last = _done(tmp_path)
    assert "grant Accessibility" in lines and last == "PROBE DONE exit=2"


def test_probe_auto_never_prompts_and_skips_voice_step(probe, monkeypatch, fast_clock, tmp_path):
    f = FakeSkydive(monkeypatch, "typing")
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("input() called"))
    assert probe.run(["--auto"]) == 0
    assert probe.summary["f"] == "skipped (needs voice)"
    assert {"a_state", "c_stopped", "c_replayd_after_mute_4s", "d_busy_seen", "g_waited_s", "h_voice_on"} <= set(probe.summary)
    assert not any(k.startswith("f_") for k in probe.summary)
    lines, last = _done(tmp_path)
    assert last == "PROBE DONE exit=0" and "Hands off mouse and keyboard until PROBE DONE" in lines
    assert not {k for k in f.keys if isinstance(k, str)} & {"Stop Skydive", "Dismiss usage notice"}


def test_probe_steps_filter_and_cost(probe, monkeypatch, fast_clock, tmp_path):
    FakeSkydive(monkeypatch, "typing")
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("input() called"))
    assert probe.run(["--auto", "--steps", "ah"]) == 0
    assert {k[0] for k in probe.summary if k != "cleanup"} == {"a", "h"}
    lines, _ = _done(tmp_path)
    assert any("running total ~11s of ~11s; worst ~11s" in line for line in lines)  # a 3 + h 8


def test_probe_interactive_prompts_and_skips(probe, monkeypatch, fast_clock, tmp_path):
    f = FakeSkydive(monkeypatch, "typing")
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt="": asked.append(prompt) or "s")
    assert probe.run([]) == 0
    assert len(asked) == len(probe.COST) - len(probe.EXTRA) and f.keys == [MIN]  # every default step (not p, s)


def test_probe_finishes_log_on_ctrl_c(probe, monkeypatch, tmp_path):
    def interrupt():
        raise KeyboardInterrupt
    monkeypatch.setattr(probe.skydive, "_check_accessibility", interrupt)
    assert probe.run(["--auto"]) == 130
    assert _done(tmp_path)[1] == "PROBE DONE exit=130"


def test_probe_submit_does_not_wait_and_logs_the_field(probe, monkeypatch, fast_clock):
    FakeSkydive(monkeypatch, "typing")
    busy_calls = []
    monkeypatch.setattr(skydive, "busy", lambda: busy_calls.append(1) and False)  # send_command checks it once
    real_cleanup = probe.cleanup

    def cleanup():  # cleanup's hide may check busy() before it presses
        assert len(busy_calls) == 1, "submit waited on busy()"
        monkeypatch.setattr(skydive, "busy", lambda: False)
        real_cleanup()
    monkeypatch.setattr(probe, "cleanup", cleanup)
    monkeypatch.setattr(probe, "calc_running", lambda: False)
    assert probe.run(["--auto", "--steps", "d"]) == 0
    sm = probe.summary
    assert sm["d_field_after_return"] == sm["d_field_after_1s"] == "What is 2 plus 2?"
    assert sm["d_busy_seen"] is False and sm["d_first_change_s"] is None
    assert 10 <= sm["e_seconds"] <= 20 and sm["e_state_after"] == "idle_typing"


def test_probe_deg_waits_idle_and_skips_press_without_busy(probe, monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing")
    calc = iter([False] + [True] * 1000)  # not running before submit, starts after (read-only fake)
    monkeypatch.setattr(probe, "calc_running", lambda: next(calc))
    assert probe.run(["--auto", "--steps", "deg"]) == 0
    sm = probe.summary
    assert {k[0] for k in sm if k != "cleanup"} == {"d", "e", "g"}
    assert sm["g_waited_s"] >= 5 and sm["g_calc_before"] is False and sm["g_calc_started"] is True
    assert sm["g_busy_seen"] is False and sm["g_busy_signal_missing"] is True and "g_press_err" not in sm
    assert "Stop and hide composer" not in f.keys


def test_probe_g_presses_stop_and_hide_only_when_busy(probe, monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing")
    f.moves[("working", "Stop and hide composer")] = "typing"

    f.on_return = lambda: setattr(f, "panel", "working")
    monkeypatch.setattr(probe, "calc_running", lambda: False)
    assert probe.run(["--auto", "--steps", "g"]) == 0
    sm = probe.summary
    assert sm["g_busy_seen"] and sm["g_first_change_s"] <= 0.5 and sm["g_press_err"] == 0
    assert sm["g_busy_cleared"] and f.keys.count("Stop and hide composer") == 1
    assert not {"Stop Skydive", "Dismiss usage notice"} & {k for k in f.keys if isinstance(k, str)}


def test_send_command_expands_the_voice_pill_then_types(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "pill")  # Expand brings the listening composer
    skydive.send_command("open Safari")
    assert f.keys[:2] == ["Expand voice input", "Mute microphone"] and f.keys[-1] == ("key", "return")
    assert f.value == "open Safari" and not skydive.mic_active()


def test_send_command_on_a_pill_that_stays_gives_up_once(monkeypatch, fast_clock, capsys):
    f = FakeSkydive(monkeypatch, "pill")
    f.moves = {}  # Expand does nothing
    with pytest.raises(skydive.NoComposer, match="voice pill"):
        skydive.send_command("secret plan")
    assert set(f.keys) == {"Expand voice input"}  # ensure_typing's cleanup tried too; no keys, no clipboard
    assert not FORBIDDEN & set(f.keys) and f.value == ""
    err = capsys.readouterr().err
    assert "skydive: no_composer labels=[" in err and "Stop Skydive" in err and "secret" not in err


def test_send_command_with_a_composer_presses_nothing_extra(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing")
    skydive.send_command("open Safari")
    assert f.keys == REGRAB + REST


def test_ensure_composer_never_on_a_busy_skydive(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "pill", layers=[105])  # busy: send_command refuses before ensure_composer
    with pytest.raises(RuntimeError, match="busy"):
        skydive.send_command("open Safari")
    assert f.keys == []


def test_probe_step_p_refuses_while_parachute_app_runs(probe, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(probe, "app_running", lambda: True)
    monkeypatch.setattr(probe.skydive, "_check_accessibility", lambda: pytest.fail("touched Skydive"))
    assert probe.run(["--steps", "p"]) == 2
    out = capsys.readouterr().out
    assert "Quit Parachute.app first (menu → Quit Parachute)." in out and "still running" in out
    assert not list(tmp_path.iterdir())  # no log, nothing run


@pytest.mark.parametrize("expand_works", [True, False])
def test_probe_step_p_stops_at_the_first_action_that_shows_the_composer(probe, monkeypatch, fast_clock, tmp_path,
                                                                        expand_works):
    f = FakeSkydive(monkeypatch, "pill")
    if not expand_works:
        f.moves = {}
    monkeypatch.setattr(probe, "app_running", lambda: False)
    monkeypatch.setattr("builtins.input", lambda *a: "")
    assert probe.run(["--steps", "p"]) == 0
    sm = probe.summary
    assert sm["p_pill"] is True and sm["p_mic_active"] is True
    if expand_works:
        assert sm["p_works"] == "R1" and "p_R2" not in sm and sm["p_left_listening"] is False
    else:
        assert sm["p_works"] is None and {"p_R1", "p_R2", "p_R3", "p_R4", "p_R5"} <= set(sm)
        assert sm["p_R2"] == "AXPress Expand #2 err=0" and sm["p_R4"].endswith("reopened_as=pill")
    assert not FORBIDDEN & {k for k in f.keys if isinstance(k, str)}
    assert {k[0] for k in sm if k != "cleanup"} == {"p"}


def test_probe_step_p_skipped_in_auto(probe, monkeypatch, fast_clock):
    FakeSkydive(monkeypatch, "typing")
    monkeypatch.setattr(probe, "app_running", lambda: False)
    assert probe.run(["--auto", "--steps", "p"]) == 0 and not any(k.startswith("p_") for k in probe.summary)


# --- P1a addendum: micwatch in the bundle, fail-safe after an error, open() diagnostic


def test_micwatch_prefers_the_bundled_binary(monkeypatch, tmp_path):
    import parachute
    assert skydive._MICWATCH_PATHS[0] == Path(parachute.__file__).resolve().parent / "bin" / "micwatch"
    bundled, source = tmp_path / "pkg/bin/micwatch", tmp_path / "helpers/bin/micwatch"
    monkeypatch.setattr(skydive, "_MICWATCH_PATHS", (bundled, source))
    assert skydive._micwatch() is None
    source.parent.mkdir(parents=True)
    source.touch()
    assert skydive._micwatch() == source  # source checkout
    bundled.parent.mkdir(parents=True)
    bundled.touch()
    assert skydive._micwatch() == bundled  # Parachute.app


def test_replayd_never_compiles_inside_the_app(monkeypatch, tmp_path, capsys):
    pkg = tmp_path / "Parachute.app/Contents/Resources/app/parachute"
    monkeypatch.setattr(skydive, "_PKG", pkg)
    monkeypatch.setattr(skydive, "_MICWATCH_PATHS", (pkg / "bin/micwatch", tmp_path / "helpers/bin/micwatch"))
    monkeypatch.setattr(skydive, "_micwatch_missing_logged", False)
    monkeypatch.setattr(skydive.subprocess, "run", lambda *a, **k: pytest.fail("ran a subprocess"))
    assert skydive._replayd_input() is False and skydive._replayd_input() is False
    assert capsys.readouterr().err.count("micwatch missing") == 1  # one line, not one per poll


def failsafe_env(monkeypatch, panel, replayd, micwatch=True):
    f = FakeSkydive(monkeypatch, panel)
    f.replayd = replayd
    monkeypatch.setattr(skydive, "_micwatch", lambda: Path("/x/micwatch") if micwatch else None)
    return f


def test_failsafe_quits_when_hidden_skydive_still_captures(monkeypatch, fast_clock, capsys):
    f = failsafe_env(monkeypatch, "hidden", replayd=True)
    f.sticky = True  # Control+Space brings up nothing AX can see (the R5 bug): open() raises
    assert skydive.failsafe() == "quit" and f.keys == [MIN, "quit"]
    err = capsys.readouterr().err
    assert "failsafe step=check listening=True replayd" in err and "failsafe step=quit" in err


def test_failsafe_does_nothing_when_nothing_captures(monkeypatch, fast_clock, capsys):
    f = failsafe_env(monkeypatch, "hidden", replayd=False)
    assert skydive.failsafe() == "check" and f.keys == []
    assert "failsafe step=check listening=False replayd" in capsys.readouterr().err


def test_failsafe_mutes_a_visible_pill_without_quitting(monkeypatch, fast_clock):
    f = failsafe_env(monkeypatch, "pill", replayd=False)
    assert skydive.failsafe() == "ensure_typing" and "quit" not in f.keys


def test_failsafe_escalates_when_listening_cant_be_verified(monkeypatch, fast_clock, capsys):
    f = failsafe_env(monkeypatch, "hidden", replayd=False, micwatch=False)  # no micwatch, AX sees no window
    assert skydive.failsafe() == "quit" and f.keys[-1] == "quit"
    assert "listening=None no_ax_window_no_micwatch" in capsys.readouterr().err


def test_failsafe_never_touches_a_busy_skydive(monkeypatch, fast_clock, capsys):
    f = failsafe_env(monkeypatch, "hidden", replayd=True)
    f.layers = [105]
    assert skydive.failsafe() == "skip_busy" and f.keys == []
    assert "failsafe step=skip_busy" in capsys.readouterr().err


def test_open_failure_logs_one_diagnostic_line(monkeypatch, fast_clock, capsys):
    f = FakeSkydive(monkeypatch, "hidden")
    monkeypatch.setattr(skydive, "is_visible", lambda: False)
    monkeypatch.setattr(skydive, "_STARTED", skydive.time.monotonic() - 60)
    win = SimpleNamespace(role="AXWindow", title="Voice")
    monkeypatch.setattr(skydive, "AXUIElementCopyAttributeValue", lambda el, name, _: (0, [win]))
    monkeypatch.setattr(skydive, "_ax_attr", lambda el, name: getattr(el, name[2:].lower()))
    monkeypatch.setattr(skydive, "_app_hidden", lambda: False)
    monkeypatch.setattr(skydive, "_ax_roots", lambda: [win])
    with pytest.raises(RuntimeError, match="did not appear"):
        skydive.open()
    lines = [x for x in capsys.readouterr().err.splitlines() if "open_failed" in x]
    lines = [re.sub(r"uptime_s=6[0-9] ", "uptime_s=60 ", x) for x in lines]  # open() waited ~2 s on the fake clock
    assert lines == ["skydive: open_failed trusted=True uptime_s=60 roots=1 com.openai.sky.dive pid=4242 windows_err=0 "
                     "n_windows=1 titles=[AXWindow 'Voice']; com.openai.sky.dive.agent pid=4242 windows_err=0 "
                     "n_windows=1 titles=[AXWindow 'Voice']"]
    assert f.keys == [MIN]


@pytest.mark.parametrize("err", [-25211, -25204])  # kAXErrorAPIDisabled (blind: trust not live), CannotComplete
def test_ax_diagnostic_shows_the_raw_windows_error(monkeypatch, err):
    FakeSkydive(monkeypatch, "typing")
    monkeypatch.setattr(skydive, "_STARTED", skydive.time.monotonic() - 5)
    monkeypatch.setattr(skydive, "AXUIElementCopyAttributeValue", lambda el, name, _: (err, None))
    monkeypatch.setattr(skydive, "_ax_roots", lambda: [])
    assert skydive._ax_diagnostic() == (
        f"trusted=True uptime_s=5 roots=0 com.openai.sky.dive pid=4242 windows_err={err} n_windows=0 titles=[]; "
        f"com.openai.sky.dive.agent pid=4242 windows_err={err} n_windows=0 titles=[]")


def test_clear_draft_empties_the_field_and_returns_only_its_length(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing")
    f.value = "What is 7 plus 5?"
    assert skydive.clear_draft() == 17 and f.value == "" and f.keys == [CLEAR]  # the same AX clear send_command uses
    assert skydive.clear_draft() == 0
    FakeSkydive(monkeypatch, "typing", set_value_err=-25200).value = "x"
    with pytest.raises(RuntimeError, match="couldn't clear"):
        skydive.clear_draft()
    FakeSkydive(monkeypatch, "pill")
    with pytest.raises(RuntimeError, match="not found"):
        skydive.clear_draft()


@pytest.mark.parametrize("value,help,expected", [
    ("Weekly usage · 10%", "Resets Tue 9:03 AM", {"window": "weekly", "used_pct": 10, "resets": "Tue 9:03 AM"}),
    ("Daily usage · 85%", None, {"window": "daily", "used_pct": 85, "resets": None}),
    ("Weekly usage·10 %", "", {"window": "weekly", "used_pct": 10, "resets": None}),
    ("5-hour usage - 40%", "resets in 2 hours", {"window": "5-hour", "used_pct": 40, "resets": "in 2 hours"}),
    ("Monthly usage · 140%", "Resets Jan 1", {"window": "monthly", "used_pct": 100, "resets": "Jan 1"}),  # clamped
    ("Usage", "Resets Tue", None), ("Weekly usage", None, None), ("ten percent", None, None), (None, None, None),
])
def test_parse_usage(value, help, expected):
    assert skydive.parse_usage(value, help) == expected


def test_parse_usage_logs_an_unknown_shape_once_and_only_under_debug(capsys, debug_on):
    skydive.parse_usage("Weekly quota left: 3 hours")
    skydive.parse_usage("Weekly quota left: 3 hours")
    assert capsys.readouterr().out == "debug: skydive: usage text in an unknown shape: 'Weekly quota left: 3 hours'\n"
    debug_on.log.debug = False
    skydive.parse_usage("Another shape")
    assert capsys.readouterr().out == ""


def test_usage_reads_the_notice_with_attribute_reads_only(monkeypatch):
    tree = {"panel": {"AXTitle": "Skydive Launcher", "AXRole": "AXWindow", "AXChildren": ["usage", "dismiss"]},
            "usage": {"AXRole": "AXStaticText", "AXDescription": "Usage", "AXValue": "Weekly usage · 10%",
                      "AXHelp": "Resets Tue 9:03 AM"},
            "dismiss": {"AXRole": "AXButton", "AXDescription": "Dismiss usage notice"}}
    monkeypatch.setattr(skydive, "_ax_roots", lambda: ["panel"])
    monkeypatch.setattr(skydive, "_ax_attr", lambda el, name: tree[el].get(name))
    monkeypatch.setattr(skydive, "_ax_actions", lambda el: ["AXPress"] if el == "dismiss" else [])  # a read
    for name in ("_ax_press", "_ax_set_value", "_press", "AXUIElementPerformAction", "AXUIElementSetAttributeValue",
                 "open", "ensure_voice", "ensure_typing"):
        monkeypatch.setattr(skydive, name, lambda *a, name=name: pytest.fail(f"usage() called {name}"))
    assert skydive.usage() == {"window": "weekly", "used_pct": 10, "resets": "Tue 9:03 AM"}
    del tree["panel"]["AXChildren"][0]  # no notice on the panel (or hidden): nothing
    assert skydive.usage() is None



def _tree(monkeypatch, tree, root="panel"):
    monkeypatch.setattr(skydive, "_ax_roots", lambda: [root])
    monkeypatch.setattr(skydive, "_ax_attr", lambda el, name: tree[el].get(name))
    monkeypatch.setattr(skydive, "_ax_actions", lambda el: [])
    for name in ("_ax_press", "_ax_set_value", "_press", "AXUIElementPerformAction", "AXUIElementSetAttributeValue"):
        monkeypatch.setattr(skydive, name, lambda *a, name=name: pytest.fail(f"usage() called {name}"))


def test_usage_finds_a_value_only_notice_after_a_decoy_usage_label(monkeypatch):
    _tree(monkeypatch, {
        "panel": {"AXRole": "AXWindow", "AXTitle": "Skydive Launcher", "AXChildren": ["decoy", "field", "group"]},
        "decoy": {"AXRole": "AXButton", "AXDescription": "Usage"},  # labelled Usage, no numbers
        "field": {"AXRole": "AXTextArea", "AXDescription": "Instructions", "AXValue": "my usage 50% of"},  # user text
        "group": {"AXRole": "AXGroup", "AXChildren": ["notice", "when"]},
        "notice": {"AXRole": "AXStaticText", "AXValue": "Weekly usage · 10%"},
        "when": {"AXRole": "AXStaticText", "AXValue": "Resets Tue 9:03 AM"}})  # the reset time as a sibling
    assert skydive.usage() == {"window": "weekly", "used_pct": 10, "resets": "Tue 9:03 AM"}


def test_usage_resets_come_from_the_same_node_first(monkeypatch):
    _tree(monkeypatch, {
        "panel": {"AXRole": "AXWindow", "AXChildren": ["notice", "other"]},
        "notice": {"AXRole": "AXStaticText", "AXDescription": "Daily usage · 85%", "AXHelp": "Resets 6 PM"},
        "other": {"AXRole": "AXStaticText", "AXValue": "Resets never"}})
    assert skydive.usage() == {"window": "daily", "used_pct": 85, "resets": "6 PM"}


def test_usage_ignores_text_fields_and_a_cousin_resets(monkeypatch):
    _tree(monkeypatch, {
        "panel": {"AXRole": "AXWindow", "AXChildren": ["a", "b"]},
        "a": {"AXRole": "AXGroup", "AXChildren": ["notice"]},
        "notice": {"AXRole": "AXStaticText", "AXValue": "Weekly usage 3%"},
        "b": {"AXRole": "AXGroup", "AXChildren": ["when"]},
        "when": {"AXRole": "AXStaticText", "AXValue": "Resets Fri"}})  # not a sibling: another group
    assert skydive.usage() == {"window": "weekly", "used_pct": 3, "resets": None}


def test_frame_spans_the_launcher_and_the_composer_backdrop_below_it(monkeypatch):
    """T1b-3, the measured windows (1710x1107 screen, 34 pt menu bar): the box (131x39) goes GAP below the lower
    bottom edge, centred on the launcher: top-left (790, 178); launcher only: y 122 + GAP = 130. Fakes only."""
    from types import SimpleNamespace as NS

    from parachute import overlay
    wins = {"Skydive Launcher": (601, 6, 509, 116), "Skydive composer backdrop": (657, 0, 397, 170)}

    def attr(w, name):
        x, y, ww, h = wins[w]
        return {"AXTitle": w, "AXPosition": NS(x=x, y=y), "AXSize": NS(width=ww, height=h)}[name]
    monkeypatch.setattr(skydive, "_ax_attr", attr)
    monkeypatch.setattr(skydive, "AXValueGetValue", lambda v, kind, _: (True, v))
    screen = ((0.0, 0.0, 1710.0, 1107.0), (0.0, 0.0, 1710.0, 1073.0))

    def box_top_left(anchor):
        x, y = overlay.place((131, 39), anchor, [screen], screen, 1107)
        return x, 1107 - y - 39
    for roots in (list(wins), list(wins)[::-1]):  # either order in AX
        monkeypatch.setattr(skydive, "_ax_roots", lambda: roots)
        assert skydive.frame() == (601.0, 6.0, 509.0, 164.0) and box_top_left(skydive.frame()) == (790.0, 178.0)
    monkeypatch.setattr(skydive, "_ax_roots", lambda: ["Skydive Launcher"])
    assert skydive.frame() == (601.0, 6.0, 509.0, 116.0) and box_top_left(skydive.frame()) == (790.0, 130.0)
    monkeypatch.setattr(skydive, "_ax_roots", lambda: ["Skydive composer backdrop"])  # no launcher: not up
    assert skydive.frame() is None


# --- S1: start while talking: the words Skydive missed, typed while it listens


@pytest.mark.parametrize("window, at, bad", [("Skydive Launcher", 0, float("inf")),
                                             ("Skydive Launcher", 3, float("nan")),
                                             ("Skydive Launcher", 1, float("-inf")),
                                             ("Skydive composer backdrop", 3, float("inf"))])
def test_frame_is_none_when_ax_reports_a_non_finite_value(monkeypatch, window, at, bad):
    """An infinite or NaN AX coordinate (the answer probe's first run saw one): None, the "not known" path, so the
    box keeps its last spot. Fakes only."""
    from types import SimpleNamespace as NS
    wins = {"Skydive Launcher": [601, 6, 509, 116], "Skydive composer backdrop": [657, 0, 397, 170]}
    wins[window][at] = bad

    def attr(w, name):
        x, y, ww, h = wins[w]
        return {"AXTitle": w, "AXPosition": NS(x=x, y=y), "AXSize": NS(width=ww, height=h)}[name]
    monkeypatch.setattr(skydive, "_ax_attr", attr)
    monkeypatch.setattr(skydive, "AXValueGetValue", lambda v, kind, _: (True, v))
    monkeypatch.setattr(skydive, "_ax_roots", lambda: list(wins))
    assert skydive.frame() is None


def test_send_prefix_types_then_presses_return_while_skydive_listens(monkeypatch, fast_clock):
    """TYPE (the first char alone, to prove focus), TYPE the rest, KEY return. The mic stays on: no Mute, no
    Control+Space, no clipboard."""
    f = FakeSkydive(monkeypatch, "listening")
    assert skydive.send_prefix(" open Safari’s and ") is True
    assert f.keys == REGRAB + [("type", "o"), ("type", "pen Safari's and"), ("key", "return")]
    assert f.panel == "listening" and f.value == "open Safari's and"


def test_send_prefix_leaves_what_it_couldnt_send_for_the_callers_clear(monkeypatch, fast_clock):
    """A1 (5ad5962) #4: one layer clears, the controller's (_early_clear): never this one, after a failure."""
    f = FakeSkydive(monkeypatch, "listening", focus=False, regrab_works=False)  # keystrokes go to another app
    with pytest.raises(RuntimeError, match="focus"):
        skydive.send_prefix("open Safari")
    assert ("key", "return") not in f.keys and MIN not in f.keys and f.panel == "listening"
    assert f.keys[-1] == ("key", "backspace")  # the first char missed the field: taken back, as ever
    f = FakeSkydive(monkeypatch, "listening")
    key = f.key

    def no_return(name):
        if name == "return":
            raise RuntimeError("keyboard helper didn't reply within 2.0 s")
        key(name)
    monkeypatch.setattr(skydive.keyboard, "key", no_return)
    assert skydive.send_prefix("open Safari") is False  # typed, not sent: the caller clears it
    assert f.keys[-1] != CLEAR and f.value == "open Safari" and f.panel == "listening"


def test_type_draft_appends_to_its_own_draft_and_retypes_a_revised_one(monkeypatch, fast_clock):
    """S1d, Skydive muted: no Return. A field holding the start of the new text (read back via AXValue) gets only the
    rest, when Skydive has the keyboard; a revised word: AX-clear and retype. Each ends on an exact read-back."""
    f = FakeSkydive(monkeypatch, "muted")
    skydive.type_draft("open")
    assert f.keys == REGRAB + [("type", "o"), ("type", "pen")] and f.value == "open"
    f.keys.clear()
    skydive.type_draft("open Safari")
    assert f.keys == [("type", " Safari")] and f.value == "open Safari"  # appended: no clear, no focus
    f.keys.clear()
    skydive.type_draft("open Safari")
    assert f.keys == []  # the field already reads that
    skydive.type_draft("often Safari")  # a longer decode revised "open"
    assert f.keys == REGRAB + [CLEAR, ("type", "o"), ("type", "ften Safari")] and f.value == "often Safari"
    assert ("key", "return") not in f.keys and f.panel == "muted"
    f.keys.clear()
    f.front = "TextEdit"  # T2: the user typing elsewhere never gets the rest typed into their app
    skydive.type_draft("often Safari and")
    assert f.keys[:3] == REGRAB + [CLEAR] and f.value == "often Safari and"


def test_type_draft_leaves_a_field_that_doesnt_read_back_for_the_callers_clear(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "muted")
    f.value = "open"
    monkeypatch.setattr(skydive, "_owned", "open")  # S1f: Parachute's verified draft
    monkeypatch.setattr(skydive.keyboard, "type_text", lambda t: f.keys.append(("type", t)))  # lands nowhere
    with pytest.raises(RuntimeError, match="didn't match"):
        skydive.type_draft("open Safari")
    assert f.keys == [("type", " Safari")] and f.value == "open"  # a start of the draft: _early_clear clears it
    assert skydive.clear_draft(owned=True) == 4 and f.value == "" and skydive._owned is None


@pytest.mark.parametrize("via", ["submit_draft", "send_prefix"])
@pytest.mark.parametrize("lost", ["other", "unknown", "busy", "hidden"])
def test_s1_return_never_lands_without_skydive_holding_the_keyboard(monkeypatch, fast_clock, via, lost):
    """#2: the draft is typed and reads back exactly, but by the Return another app has the keyboard (T2's owner
    read), AX can't tell who does, Skydive turned busy, or it's hidden: no Return, an error, the field left for the
    caller's one clear."""
    f = FakeSkydive(monkeypatch, "muted")
    skydive.type_draft("sample")
    f.keys.clear()
    if lost == "other":
        f.front = "TextEdit"
    elif lost == "unknown":  # S1f: AX can't tell, and the frontmost app changed since the first char
        monkeypatch.setattr(skydive, "_keyboard_pid", lambda: None)
        f.frontmost = 99
    elif lost == "busy":
        f.panel = "working"
    else:
        monkeypatch.setattr(skydive, "is_visible", lambda: False)
    with pytest.raises(RuntimeError):
        getattr(skydive, via)("sample")
    assert ("key", "return") not in f.keys and f.value == "sample"


def test_submit_draft_presses_return_only_on_an_exact_read_back(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "muted")
    f.value = "open Safari"
    with pytest.raises(RuntimeError, match="changed"):
        skydive.submit_draft("open Safari and")  # never sends what the user didn't see typed
    assert ("key", "return") not in f.keys and f.value == "open Safari"  # left: the caller's one clear
    f.value, f.keys = "open Safari", []
    assert skydive.submit_draft("open Safari") is True and f.keys == [("key", "return")]


@pytest.mark.parametrize("change", ["busy", "edited"])
def test_submit_draft_reads_busy_and_the_field_after_the_slow_visibility_walk(monkeypatch, fast_clock, change):
    """A1 (5ad5962): Skydive turned busy, or the user edited the field, during is_visible's window walk. The old order
    read both before that walk and pressed Return. Now the walk comes first, then a fresh busy read, the full field
    value (exact), T2's owner and ready(): no Return, an error, the field left as it is (the caller clears)."""
    f = FakeSkydive(monkeypatch, "muted")
    f.value, visible = "open Safari", skydive.is_visible

    def walk():
        if change == "busy":
            f.panel = "working"
        else:
            f.value = "open Safari please"
        return visible()
    monkeypatch.setattr(skydive, "is_visible", walk)
    with pytest.raises(RuntimeError):
        skydive.submit_draft("open Safari", lambda: pytest.fail("ready() asked after a changed read"))
    assert ("key", "return") not in f.keys and CLEAR not in f.keys
    assert f.value == ("open Safari please" if change == "edited" else "open Safari")


def test_type_draft_stopped_by_busy_never_clears_what_the_field_held(monkeypatch, fast_clock):
    """A1 (5ad5962): busy stopped the first write and the old branch cleared the field: text Parachute never typed."""
    f = FakeSkydive(monkeypatch, "working")
    f.value = "the user's own note"
    with pytest.raises(RuntimeError, match="busy"):
        skydive.type_draft("open Safari")
    assert f.keys == [] and f.value == "the user's own note"


def test_clear_draft_owned_clears_only_parachutes_own_value(monkeypatch, fast_clock):
    """S1's one clear (_early_clear), S1f item 10: owned=True clears only the value Parachute verified or a start of
    its write in flight; anyone else's text or an unreadable field (unknown, never ""): RuntimeError, left as it is,
    ownership kept. No owned: any draft, as before."""
    f = FakeSkydive(monkeypatch, "muted")
    monkeypatch.setattr(skydive, "_writing", "open Safari's")
    f.value = "open Saf"
    assert skydive.clear_draft(owned=True) == 8 and f.value == "" and skydive._writing is None
    monkeypatch.setattr(skydive, "_owned", "open Safari")
    for f.value in ("open Safari, and my note", None):
        with pytest.raises(RuntimeError, match="didn't type"):
            skydive.clear_draft(owned=True)
    assert f.keys == [CLEAR] and skydive._owned == "open Safari"
    f.value = "open Safari, and my note"
    assert skydive.clear_draft() == 24 and f.value == ""


@pytest.mark.parametrize("reads, frontmost, sent, why", [
    (["skydive"], 4242, True, None),
    (["unknown"], 4242, True, None),  # AX can't tell; the frontmost app is the one at the first char's proof
    (["unknown"], 99, False, ("unknown", True)),  # ...but the frontmost app changed since: no Return
    (["other"], 4242, False, ("other", False)),  # another app has the keyboard: no Return, as before
    (["unknown", "unknown", "skydive"], 99, True, None)])  # a transient unknown: re-read, Skydive has it
def test_s1f_an_unknown_keyboard_owner_returns_only_with_the_same_frontmost_app(monkeypatch, fast_clock, reads,
                                                                                frontmost, sent, why):
    """S1f (0.4e live: keyboard_owner() read "unknown" in 12 of 22 session ends, and a typed command was refused).
    "skydive": Return. "other": none. "unknown": re-read up to 5 times over ~0.25 s; still unknown: Return only if
    the frontmost app's pid is the one recorded right after this draft's first-char focus proof. A refusal says why
    in fixed words (NoKeyboard.flags, and its message)."""
    f = FakeSkydive(monkeypatch, "muted")
    skydive.type_draft("open Safari")  # the first char's proof: the frontmost pid is recorded (4242)
    f.keys.clear()
    owners, asked = iter(reads), []
    monkeypatch.setattr(skydive, "keyboard_owner", lambda: asked.append(1) or next(owners, reads[-1]))
    f.frontmost = frontmost
    if sent:
        assert skydive.submit_draft("open Safari") is True and f.keys == [("key", "return")]
    else:
        with pytest.raises(skydive.NoKeyboard, match=f"owner {why[0]}, frontmost_changed {str(why[1]).lower()}") as e:
            skydive.submit_draft("open Safari")
        assert e.value.flags == {"owner": why[0], "frontmost_changed": why[1]} and f.keys == []
    assert len(asked) == (6 if reads == ["unknown"] else len(reads))  # 1 read + up to 5 re-reads


def test_s1f_type_draft_appends_on_an_unknown_owner_with_the_same_frontmost_app(monkeypatch, fast_clock):
    """The append's T2 check is the same: unknown with the same frontmost app appends; a changed one retypes from
    scratch (clear, its first char alone as the new focus proof)."""
    f = FakeSkydive(monkeypatch, "muted")
    skydive.type_draft("open")
    f.keys.clear()
    monkeypatch.setattr(skydive, "_keyboard_pid", lambda: None)  # AX can't tell
    skydive.type_draft("open Safari")
    assert f.keys == [("type", " Safari")]  # appended: no clear, no refocus
    f.keys.clear()
    f.frontmost = 99  # the user switched apps since the first char
    skydive.type_draft("open Safari and")
    assert f.keys[:3] == REGRAB + [CLEAR] and f.value == "open Safari and"


def test_s1f_mute_presses_again_when_skydive_ignores_the_first_press(monkeypatch):
    """0.4e live: mute_fail "no_confirm". Each press now waits up to 2 s for "Unmute microphone"; with "Mute
    microphone" still shown it is pressed again: here the second press works."""
    f = FakeSkydive(monkeypatch, "listening")
    f.moves[("listening", "Mute microphone")] = "listening"  # the first press is ignored
    t = sim_clock(monkeypatch)
    press = skydive._ax_press

    def ax_press(el, action="AXPress"):
        out = press(el, action)
        f.moves[("listening", "Mute microphone")] = "muted"  # the next one works
        return out
    monkeypatch.setattr(skydive, "_ax_press", ax_press)
    assert skydive.mute() == (None, 0.0, 2) and f.keys == ["Mute microphone"] * 2 and f.panel == "muted"
    assert t[0] == pytest.approx(2.0, abs=0.11)  # the first press's 2 s wait for Unmute


def test_s1f_a_cancel_between_mute_presses_stops_them(monkeypatch):
    """A stop phrase, false trigger, error or quit during a press's wait for Unmute: no more presses."""
    f = FakeSkydive(monkeypatch, "listening")
    f.moves[("listening", "Mute microphone")] = "listening"
    t = sim_clock(monkeypatch)
    assert skydive.mute(cancelled=lambda: t[0] >= 1.0) == ("cancelled", 0.0, 1)
    assert f.keys == ["Mute microphone"] and t[0] == pytest.approx(1.0, abs=0.11)


def test_send_prefix_never_expands_the_pill(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "pill")
    with pytest.raises(skydive.NoComposer):
        skydive.send_prefix("open Safari")
    assert f.keys == [] and f.panel == "pill"  # Expand would mute it


# --- P5: the panel left on screen


def test_launcher_on_screen_asks_the_window_server_not_ax(monkeypatch):
    """By name when the window list gives names (Screen Recording), else Skydive's panel layer; alpha 0 is gone."""
    q = skydive.Quartz
    wins = []
    monkeypatch.setattr(skydive, "_windows", lambda: wins)

    def win(layer, name=None, alpha=1.0):
        return {q.kCGWindowLayer: layer, q.kCGWindowAlpha: alpha, **({q.kCGWindowName: name} if name is not None
                                                                     else {})}
    for shown, expected in [([win(104, "Skydive Launcher")], True), ([win(104, "Skydive composer backdrop")], False),
                            ([win(104)], True), ([win(102), win(105)], False),
                            ([win(104, "Skydive Launcher", alpha=0.0)], False), ([], False)]:
        wins[:] = shown
        assert REAL_ON_SCREEN() is expected, shown


def test_end_session_counts_an_app_hidden_panel_still_on_screen_as_up_and_never_quits(monkeypatch, fast_clock):
    """The issue's case: AXHidden (so is_visible() is False) but the window stays: not "minimize" any more."""
    f = FakeSkydive(monkeypatch, "typing", front="TextEdit", window_stays=True)
    assert skydive.end_session("minimize_verified") == "visible_idle"
    assert skydive.last_hide == {"keyboard": "other", "hide_steps": ["app_hide"], "on_screen_after": True,
                                 "ax_hidden_after": True}
    assert not skydive.is_visible() and f.keys == ["hide app"]  # no Control+Space: TextEdit keeps the keyboard
    assert skydive.end_session("minimize") == "visible_idle" and "quit" not in f.keys


def test_an_app_hide_that_works_is_minimize_with_no_icon_press(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing", front="TextEdit")
    assert skydive.end_session("minimize_verified") == "minimize"
    assert skydive.last_hide == {"keyboard": "other", "hide_steps": ["app_hide"], "on_screen_after": False,
                                 "ax_hidden_after": True}
    assert "icon" not in f.keys


def test_skydive_with_the_keyboard_still_gets_control_space_at_most_twice(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing")
    assert skydive.end_session("minimize_verified") == "minimize" and f.keys == [MIN]
    assert skydive.last_hide["keyboard"] == "skydive" and skydive.last_hide["hide_steps"] == ["ctrl_space"]
    f = FakeSkydive(monkeypatch, "typing", ignore=2)  # still finishing: both presses ignored
    assert skydive.end_session("minimize_verified") == "visible_idle" and f.keys == [MIN, MIN]
    assert skydive.last_hide["hide_steps"] == ["ctrl_space", "ctrl_space"]
    assert skydive.hide_again() == {"busy": False, "on_screen": False, "ax_hidden": False}  # a retry: the same path
    assert f.keys == [MIN, MIN, MIN] and "icon" not in f.keys


def test_hide_again_retries_the_app_hide_then_the_icon_is_the_last_resort(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing", front="TextEdit", ignore=1)
    assert skydive.end_session("minimize_verified") == "visible_idle"
    assert skydive.hide_again() == {"busy": False, "on_screen": False, "ax_hidden": True}
    assert f.keys == ["hide app", "hide app"]
    f = FakeSkydive(monkeypatch, "typing", front="TextEdit", window_stays=True)
    skydive.end_session("minimize_verified")
    assert skydive.hide_again()["on_screen"] is True  # hiding a hidden app again does nothing
    assert skydive.hide_again(status_item=True) == {"busy": False, "on_screen": False, "ax_hidden": True}
    assert f.keys == ["hide app", "hide app", "icon"] and MIN not in f.keys


def test_when_the_hides_and_the_icon_all_fail_the_panel_is_left_up_never_quit(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing", front="TextEdit", window_stays=True, status_works=False)
    assert skydive.end_session("minimize_verified") == "visible_idle"
    assert skydive.hide_again()["on_screen"] and skydive.hide_again(status_item=True)["on_screen"]
    f.icon = False  # AX shows no icon at all
    assert skydive.hide_again(status_item=True)["on_screen"]
    assert "quit" not in f.keys and MIN not in f.keys and f.running


def test_hide_again_presses_nothing_while_busy_or_once_cancelled(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "working", front="TextEdit")
    assert skydive.hide_again(status_item=True)["busy"] is True and f.keys == []
    f = FakeSkydive(monkeypatch, "typing", front="TextEdit")
    cancel = skydive.HideCancel()
    cancel.set()
    for last in (False, True):
        assert skydive.hide_again(cancel, last) == {"cancelled": True}  # nothing pressed, nothing read
    assert f.keys == []


def cancel_when(monkeypatch, name, cond):
    """A wake word at that point of a try: skydive.<name>, called by the try, sets the cancel once cond() holds."""
    cancel, real = skydive.HideCancel(), getattr(skydive, name)

    def at(*a):
        if cond():
            cancel.set()
        return real(*a)
    monkeypatch.setattr(skydive, name, at)
    return cancel


def test_a_wake_during_a_retrys_check_stops_the_second_press(monkeypatch, fast_clock):
    """Control+Space ignored (Skydive still finishing); the wake word comes during the 1.5 s check after it."""
    f = FakeSkydive(monkeypatch, "typing", ignore=2)
    cancel = cancel_when(monkeypatch, "launcher_on_screen", lambda: f.keys.count(MIN) == 1)
    assert skydive.hide_again(cancel) == {"cancelled": True}
    assert f.keys == [MIN]  # zero presses after the cancel


def test_a_wake_just_before_an_app_hide_or_the_icon_press_stops_it(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "typing", front="TextEdit")
    cancel = cancel_when(monkeypatch, "keyboard_owner", lambda: True)  # the last read before the app hide
    assert skydive.hide_again(cancel) == {"cancelled": True} and f.keys == []
    f = FakeSkydive(monkeypatch, "typing", front="TextEdit", window_stays=True)
    cancel = cancel_when(monkeypatch, "_status_item", lambda: True)  # the icon's lookup, just before its press
    assert skydive.hide_again(cancel, True) == {"cancelled": True} and f.keys == []


def test_cancel_waits_for_the_action_in_flight_and_nothing_starts_after(monkeypatch, fast_clock):
    import threading
    f = FakeSkydive(monkeypatch, "typing", ignore=2)
    in_flight, release, done = threading.Event(), threading.Event(), []
    press = f.press

    def slow_press(key, flags=0):
        in_flight.set()
        release.wait(5)
        press(key, flags)
        done.append(len(f.keys))
    monkeypatch.setattr(skydive, "_press", slow_press)
    cancel = skydive.HideCancel()
    worker = threading.Thread(target=skydive.hide_again, args=(cancel,))
    worker.start()
    assert in_flight.wait(5)
    threading.Timer(0.1, release.set).start()
    cancel.set()  # returns once the press in flight has
    assert done == [1] and f.keys == [MIN]
    worker.join(5)
    assert f.keys == [MIN]  # the second press never started


def test_the_icon_is_the_first_menu_bar_item_and_its_label_is_logged_once(monkeypatch, fast_clock, capsys):
    attrs = {("app", "AXExtrasMenuBar"): "bar", ("bar", "AXChildren"): ["group", "item"],
             ("group", "AXRole"): "AXGroup", ("item", "AXRole"): "AXMenuBarItem"}
    monkeypatch.setattr(skydive, "_apps", lambda *a: [SimpleNamespace(processIdentifier=lambda: 4242)])
    monkeypatch.setattr(skydive, "AXUIElementCreateApplication", lambda pid: "app")
    monkeypatch.setattr(skydive, "AXUIElementSetMessagingTimeout", lambda el, s: 0)
    monkeypatch.setattr(skydive, "_ax_attr", lambda el, name: attrs.get((el, name)))
    assert REAL_STATUS_ITEM() == "item"
    f = FakeSkydive(monkeypatch, "typing")
    monkeypatch.setattr(skydive, "_status_label_logged", False)
    assert skydive._press_status_item() and skydive._press_status_item()
    assert f.keys == ["icon", "icon"] and capsys.readouterr().err == "skydive: status_item label='Skydive'\n"


def test_probe_panel_verdict():
    probe = _probe()
    assert probe.panel_verdict(False, probe.TEXTEDIT) == "PASS"
    assert probe.panel_verdict(True, skydive.APP_BUNDLE_ID) == (
        f"FAIL: panel still on screen; keyboard at {skydive.APP_BUNDLE_ID}")
    assert probe.panel_verdict(False, None) == "FAIL: keyboard at None"  # AX lost track
    assert "s" in probe.EXTRA and "s" not in probe.STEPS  # only when asked for, like p


# --- S1f item 9: open() checks cancelled between steps and inside waits ---

def test_open_stops_between_steps_when_cancelled(monkeypatch):
    f = FakeSkydive(monkeypatch, "hidden")
    f.running = False
    steps, cancel = [], {"flag": False}
    monkeypatch.setattr(skydive, "NSWorkspace", SimpleNamespace(sharedWorkspace=lambda: SimpleNamespace(
        URLForApplicationWithBundleIdentifier_=lambda bid: "url",
        openApplicationAtURL_configuration_completionHandler_=lambda *a: steps.append("launch"))))
    monkeypatch.setattr(skydive, "NSWorkspaceOpenConfiguration", SimpleNamespace(configuration=lambda: "cfg"))

    def fake_wait(pred, timeout_s, step_s=0.1):
        steps.append(("wait", timeout_s))
        cancel["flag"] = True  # cancel arrives during the very first wait
        return pred()
    monkeypatch.setattr(skydive, "_wait", fake_wait)
    skydive.open(cancelled=lambda: cancel["flag"])
    assert steps == ["launch", ("wait", 10)] and f.keys == []  # never reached unhide, Control+Space, or lazy wait


# --- A1 0.4f recheck (#1, #5, #6) ---

def test_a1_1_focus_switch_during_first_char_proof_stops_before_typing_rest(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, "muted")
    real_attr = skydive._ax_attr

    def switch_on_readback(el, name):
        if (el, name) == ("Instructions", "AXValue") and f.value == "o":
            f.frontmost = 99  # user switched apps during first-char readback
        return real_attr(el, name)
    monkeypatch.setattr(skydive, "_ax_attr", switch_on_readback)
    with pytest.raises(RuntimeError, match="focus"):
        skydive.type_draft("open Safari")
    assert skydive._draft_front is None and f.value == "o"  # never typed "pen Safari" or trusted pid 99
    f2 = FakeSkydive(monkeypatch, "muted")
    f2.frontmost = None
    with pytest.raises(RuntimeError, match="focus"):
        skydive.type_draft("open Safari")
    assert skydive._draft_front is None and f2.value == "o"


def test_a1_5_open_rechecks_cancel_after_visibility_walk_and_ensure_voice_carries_cancel(monkeypatch):
    f = FakeSkydive(monkeypatch, "hidden")
    cancel = {"flag": False}

    def visible_then_cancel():
        cancel["flag"] = True  # cancelled during the visibility walk itself
        return False
    monkeypatch.setattr(skydive, "is_visible", visible_then_cancel)
    skydive.open(cancelled=lambda: cancel["flag"])
    assert f.keys == []  # never pressed Control+Space or unhid after visibility walk saw cancel

    f2 = FakeSkydive(monkeypatch, "hidden")
    cancel2 = {"flag": False}

    def cancel_in_open(cancelled=None):
        cancel2["flag"] = True
        assert cancelled is not None
    monkeypatch.setattr(skydive, "open", cancel_in_open)
    assert skydive.ensure_voice(cancelled=lambda: cancel2["flag"]) is False
    assert f2.keys == []  # never pressed Speak after cancelled open


def test_a1_6_retype_never_erases_foreign_edit_and_writing_expires(monkeypatch, fast_clock):
    # 6a: foreign edit + app switch during owner retries before retype branch
    f = FakeSkydive(monkeypatch, "muted")
    skydive.type_draft("open")
    f.keys.clear()
    owners = iter(["unknown"] * 6)

    def change_during_retry():
        f.value = "user edit"
        f.frontmost = 99
        return next(owners, "other")
    monkeypatch.setattr(skydive, "keyboard_owner", change_during_retry)
    with pytest.raises(RuntimeError, match="didn't type"):
        skydive.type_draft("open Safari")
    assert f.value == "user edit" and not any(k[0] in ("type", "key", "set") for k in f.keys)

    # 6b: partial-write recovery expires when drop_writing() runs (and exact=True rejects prefix)
    monkeypatch.setattr(skydive, "_owned", "open")
    monkeypatch.setattr(skydive, "_writing", "open Safari")
    f.value = "op"
    with pytest.raises(RuntimeError, match="didn't type"):
        skydive.clear_draft(owned=True, exact=True)
    skydive.drop_writing()
    with pytest.raises(RuntimeError, match="didn't type"):
        skydive.clear_draft(owned=True)
    assert f.value == "op"


# --- S1g (0.4f live 01:02): muted without Unmute; non-listening read = muted; mute_buttons ---

def test_s1g_mute_confirms_on_microphone_muted_value_without_unmute(monkeypatch):
    monkeypatch.setitem(PANELS, "muted_no_label", [
        text("Control computer"), FIELD, btn("Toggle mic", "Microphone muted…"), STOP])
    f = FakeSkydive(monkeypatch, "listening")
    f.moves[("listening", "Mute microphone")] = "muted_no_label"
    sim_clock(monkeypatch)
    assert skydive.mute() == (None, 0.0, 1)
    assert skydive.voice_state() == "muted"


def test_s1g_mute_treats_non_listening_non_connecting_read_as_muted(monkeypatch):
    monkeypatch.setitem(PANELS, "quiet_unknown", [
        text("Ready"), FIELD, btn("Audio button", "Paused"), STOP])
    f = FakeSkydive(monkeypatch, "listening")
    f.moves[("listening", "Mute microphone")] = "quiet_unknown"
    sim_clock(monkeypatch)
    assert skydive.mute() == (None, 0.0, 1)
    assert f.keys == ["Mute microphone"]


def test_s1g_mute_read_exception_stays_no_confirm_and_voice_state_unknown(monkeypatch):
    monkeypatch.setitem(PANELS, "quiet_unknown", [
        text("Ready"), FIELD, btn("Audio button", "Paused"), STOP])
    f = FakeSkydive(monkeypatch, "listening")
    f.moves[("listening", "Mute microphone")] = "quiet_unknown"
    sim_clock(monkeypatch)
    real_rows, real_wait, after = f.rows, skydive._wait, {"flag": False}

    def mark_wait(*a, **k):
        res = real_wait(*a, **k)
        after["flag"] = True
        return res

    def failing_rows():
        if after["flag"]:
            raise RuntimeError("AX read failed")
        return real_rows()

    monkeypatch.setattr(skydive, "_wait", mark_wait)
    monkeypatch.setattr(skydive, "_ax_rows", failing_rows)
    assert skydive.mute() == ("no_confirm", 0.0, 1)
    assert skydive.voice_state() == "unknown"


def test_s1g_mute_buttons_collects_only_voice_group_descriptions_capped(monkeypatch, fake_ax):
    sim_clock(monkeypatch)
    extra = [ax("AXButton", actions=["AXPress"], Description=f"Btn {i}", Value=f"val-{i}") for i in range(25)]
    group = ax("AXGroup", [
        ax("AXScrollArea", [ax("AXTextArea", Description="Instructions", Value="user draft")]),
        ax("AXButton", actions=["AXPress"], Description="Mute microphone", Value="Listening"),
        ax("AXButton", actions=["AXPress"], Description="Stop Skydive", Value="Stop"),
    ])
    window = ax("AXWindow", [
        ax("AXButton", Description="Private chat title", Value="secret"),
        group,
    ], Title="Skydive Launcher")
    after_children = [
        ax("AXScrollArea", [ax("AXTextArea", Description="Instructions", Value="user draft")]),
        ax("AXButton", actions=["AXPress"], Description="D" * 80, Value="Microphone muted…"),
        ax("AXButton", actions=["AXPress"], Description="   ", Value="hidden"),
        ax("AXStaticText", Value="Talk or type secret"),
        *extra,
    ]
    monkeypatch.setattr(skydive, "_ax_rows", lambda: skydive._ax_walk([window]))
    monkeypatch.setattr(skydive, "_ax_press",
                        lambda el, action="AXPress": group.__setitem__("AXChildren", after_children) or 0)
    assert skydive.mute() == (None, 0.0, 1)
    got = skydive.last_mute_buttons
    assert len(got) == 20 and got[0] == "D" * 60 and got[1] == "Btn 0"
    assert "Private chat title" not in got
    assert not any("val-" in x or "secret" in x or "muted" in x.lower() for x in got)


def test_s1g_mute_buttons_without_mute_button_finds_composer_group(monkeypatch, fake_ax):
    sim_clock(monkeypatch)
    old_group = ax("AXGroup", [ax("AXButton", actions=["AXPress"], Description="Mute microphone", Value="Listening")])
    window = ax("AXWindow", [ax("AXButton", Description="Private chat title"), old_group], Title="Skydive Launcher")
    new_group = ax("AXGroup", [
        ax("AXStaticText", Value="Talk or type"),
        ax("AXScrollArea", [ax("AXTextArea", Description="Instructions", Value="user draft")]),
        ax("AXButton", actions=["AXPress"], Description="Stop Skydive", Value="Stop"),
        ax("AXGroup", [ax("AXButton", actions=["AXPress"], Description="New label", Value="Microphone muted")]),
    ])

    def press(el, action="AXPress"):
        old_group["AXChildren"] = []  # Mute button detached after press (no second press)
        window["AXChildren"] = [ax("AXButton", Description="Private chat title"), new_group]
        return 0

    monkeypatch.setattr(skydive, "_ax_rows", lambda: skydive._ax_walk([window]))
    monkeypatch.setattr(skydive, "_ax_press", press)
    assert skydive.mute() == (None, 0.0, 1)
    assert skydive.last_mute_buttons == ["Stop Skydive", "New label"]


@pytest.mark.parametrize("bad", ["no_instructions", "no_scroll_area", "window_parent", "wrong_role"])
def test_s1g_mute_buttons_empty_without_instructions_or_expected_roles(monkeypatch, fake_ax, bad):
    sim_clock(monkeypatch)
    old_group = ax("AXGroup", [ax("AXButton", actions=["AXPress"], Description="Mute microphone", Value="Listening")])
    window = ax("AXWindow", [old_group], Title="Skydive Launcher")
    if bad == "no_instructions":
        after = [ax("AXGroup", [ax("AXButton", Description="Stop Skydive")])]
    elif bad == "no_scroll_area":
        after = [ax("AXGroup", [ax("AXTextArea", Description="Instructions"),
                                ax("AXButton", Description="Stop Skydive")])]
    elif bad == "window_parent":
        after = [ax("AXScrollArea", [ax("AXTextArea", Description="Instructions")]),
                 ax("AXButton", Description="Private chat title")]
    else:
        after = [ax("AXGroup", [ax("AXScrollArea", [ax("AXButton", Description="Instructions")]),
                                ax("AXButton", Description="Stop Skydive")])]

    def press(el, action="AXPress"):
        old_group["AXChildren"] = []
        window["AXChildren"] = after
        return 0

    monkeypatch.setattr(skydive, "_ax_rows", lambda: skydive._ax_walk([window]))
    monkeypatch.setattr(skydive, "_ax_press", press)
    assert skydive.mute() == (None, 0.0, 1)
    assert skydive.last_mute_buttons == []


def test_s1g_mute_buttons_excludes_static_text_values_and_window_siblings(monkeypatch, fake_ax):
    sim_clock(monkeypatch)
    old_group = ax("AXGroup", [ax("AXButton", actions=["AXPress"], Description="Mute microphone", Value="Listening")])
    window = ax("AXWindow", [ax("AXButton", Description="Private chat title"), old_group], Title="Skydive Launcher")
    composer = ax("AXGroup", [
        ax("AXStaticText", Value="Talk or type secret"),
        ax("AXScrollArea", [ax("AXTextArea", Description="Instructions", Value="user draft")]),
        ax("AXButton", Description="Mic state", Value="secret value"),
        ax("AXButton", Description="   ", Value="blank desc"),
    ])

    def press(el, action="AXPress"):
        old_group["AXChildren"] = []
        window["AXChildren"] = [ax("AXButton", Description="Private chat title"), composer]
        return 0

    monkeypatch.setattr(skydive, "_ax_rows", lambda: skydive._ax_walk([window]))
    monkeypatch.setattr(skydive, "_ax_press", press)
    assert skydive.mute() == (None, 0.0, 1)
    assert skydive.last_mute_buttons == ["Mic state"]
