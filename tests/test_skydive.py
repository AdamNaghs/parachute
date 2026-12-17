"""Pure-logic tests for parachute.skydive. Nothing here sends keys or touches Skydive."""
import pytest

from parachute import skydive

MICWATCH = "349\t0\tcom.apple.mediaremoted\n402\t0\t\n9001\t0\tcom.openai.sky.dive\n9002\t{cua}\tcom.openai.sky.CUAService\n"


def test_parse_micwatch():
    assert not skydive._parse_micwatch(MICWATCH.format(cua=0))
    assert skydive._parse_micwatch(MICWATCH.format(cua=1))
    assert not skydive._parse_micwatch("1\t1\tcom.apple.Safari\n")  # other apps recording don't count
    assert not skydive._parse_micwatch("")


def row(label, actions=("AXPress",), role="AXButton", **extra):
    """A fake AX row; the element is the label string itself."""
    node = {"Role": role, "Subrole": None, "Title": None, "Description": label, "Help": None, "Value": None,
            "Enabled": True, "Focused": False, "Actions": list(actions), **extra}
    return (0, node, label)


class FakeSkydive:
    """Panel, mic and AX controls as probe run 1 saw them. stop_label is the (unknown) stop-listening control."""

    def __init__(self, monkeypatch, mic, visible=True, minimize_stops_mic=True, ax_mic_works=True,
                 stop_label="Stop listening", field_actions=("AXShowMenu", "AXPress"), send_button=False,
                 set_value_err=0):
        self.mic, self.visible, self.running = mic, visible, True
        self.minimize_stops_mic, self.ax_mic_works, self.stop_label = minimize_stops_mic, ax_mic_works, stop_label
        self.field_actions, self.send_button, self.set_value_err = field_actions, send_button, set_value_err
        self.keys, self.value = [], None
        monkeypatch.setattr(skydive, "mic_active", lambda: self.mic)
        monkeypatch.setattr(skydive, "is_visible", lambda: self.visible)
        monkeypatch.setattr(skydive, "is_running", lambda: self.running)
        monkeypatch.setattr(skydive, "_check_accessibility", lambda: None)
        monkeypatch.setattr(skydive, "_press", self.press)
        monkeypatch.setattr(skydive, "_ax_rows", self.rows)
        monkeypatch.setattr(skydive, "_ax_press", self.ax_press)
        monkeypatch.setattr(skydive, "_ax_set_value", self.set_value)
        monkeypatch.setattr(skydive, "_return_to_skydive", lambda: self.keys.append("return_to_pid"))
        monkeypatch.setattr(skydive, "quit", self.quit)
        monkeypatch.setattr(skydive.time, "sleep", lambda s: None)

    def rows(self):
        if not self.visible:
            return []
        rows = [row("Control computer", (), "AXStaticText"), row("Instructions", self.field_actions, "AXTextArea"),
                row("Stop Skydive"), row("Speak to Skydive")]
        if self.mic and self.stop_label:
            rows.append(row(self.stop_label))
        if self.send_button:
            rows.append(row("Send"))
        return rows

    def press(self, key, flags=0):
        assert (key, flags) == MIN
        self.keys.append(MIN)
        self.visible = not self.visible
        if not self.visible and self.minimize_stops_mic:
            self.mic = False

    def ax_press(self, el, action="AXPress"):
        self.keys.append((el, action))
        if self.ax_mic_works and el == "Speak to Skydive":
            self.mic = True
        elif self.ax_mic_works and el == self.stop_label:
            self.mic = False
        return 0

    def set_value(self, el, text):
        self.keys.append((el, "set", text))
        return self.set_value_err

    def quit(self):
        self.keys.append("quit")
        self.running = self.visible = self.mic = False


@pytest.fixture
def fast_clock(monkeypatch):
    t = [0.0]

    def tick():
        t[0] += 0.5
        return t[0]
    monkeypatch.setattr(skydive.time, "monotonic", tick)


MIN = (skydive._SPACE, skydive._CTRL)
SPEAK = ("Speak to Skydive", "AXPress")
STOP_LISTENING = ("Stop listening", "AXPress")


def test_press_refuses_everything_but_control_space(monkeypatch):
    posted = []
    monkeypatch.setattr(skydive, "_check_accessibility", lambda: None)
    monkeypatch.setattr(skydive, "_post", lambda key, down, flags=0: posted.append((key, down, flags)))
    monkeypatch.setattr(skydive.time, "sleep", lambda s: None)
    cmd = int(skydive.Quartz.kCGEventFlagMaskCommand)
    for key, flags in [(skydive._RETURN, 0), (skydive._SPACE, 0), (2, cmd), (53, 0), (0, 0), (skydive._SPACE, cmd)]:
        with pytest.raises(RuntimeError, match="Control\\+Space"):
            skydive._press(key, flags)
    assert posted == []
    skydive._press(skydive._SPACE, skydive._CTRL)
    assert posted == [(skydive._SPACE, True, skydive._CTRL), (skydive._SPACE, False, skydive._CTRL)]


def test_minimize_presses_control_space_only_when_visible(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, mic=False)
    assert skydive.end_session("minimize") == "minimize"
    assert f.keys == [MIN]
    f.keys.clear()
    assert skydive.end_session("minimize") == "minimize"
    assert f.keys == []  # already hidden: pressing would reopen it


def test_verified_stops_at_minimize_when_that_kills_mic(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, mic=True)
    assert skydive.end_session("minimize_verified") == "minimize"
    assert f.keys == [MIN]


def test_verified_falls_back_to_typing(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, mic=True, minimize_stops_mic=False)
    assert skydive.end_session("minimize_verified") == "typing"
    # minimize, reopen to reach the control, AX stop-listening, minimize again
    assert f.keys == [MIN, MIN, STOP_LISTENING, MIN]
    assert not f.mic and not f.visible


def test_verified_falls_back_to_quit(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, mic=True, minimize_stops_mic=False, ax_mic_works=False)
    assert skydive.end_session("minimize_verified") == "quit"
    assert f.keys[-1] == "quit"


def test_quit_action(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, mic=True)
    assert skydive.end_session("quit") == "quit"
    assert f.keys == ["quit"]


def test_unknown_action(monkeypatch, fast_clock):
    FakeSkydive(monkeypatch, mic=False)
    with pytest.raises(ValueError):
        skydive.end_session("nap")


def test_ensure_typing_and_voice_press_by_label_only_when_needed(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, mic=False)
    assert skydive.ensure_typing()
    assert f.keys == []
    assert skydive.ensure_voice() and f.mic
    assert f.keys == [SPEAK]
    assert skydive.ensure_voice() and f.keys == [SPEAK]  # already on: nothing pressed
    assert skydive.ensure_typing() and not f.mic
    assert f.keys == [SPEAK, STOP_LISTENING]


def test_ensure_typing_never_presses_speak_or_stop_skydive(monkeypatch, fast_clock):
    # Mic on but no stop-listening control in the tree: only "Speak to Skydive" and "Stop Skydive" match words.
    f = FakeSkydive(monkeypatch, mic=True, stop_label=None)
    assert not skydive.ensure_typing()
    assert f.keys == []


def test_ensure_typing_reports_failure(monkeypatch, fast_clock):
    FakeSkydive(monkeypatch, mic=True, ax_mic_works=False)
    assert not skydive.ensure_typing()


def test_open_skips_control_space_when_visible(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, mic=False, visible=True)
    skydive.open()
    assert f.keys == []
    f.visible = False
    skydive.open()
    assert f.keys == [MIN] and f.visible


def test_stop_task_is_a_no_op_until_probe_v2(monkeypatch, fast_clock):
    # Was: two Esc presses. System-wide Esc would hit the user's app, so it does nothing for now.
    f = FakeSkydive(monkeypatch, mic=False, visible=True)
    skydive.stop_task()
    assert f.keys == []


def test_send_command_refuses_when_hidden(monkeypatch, fast_clock):
    FakeSkydive(monkeypatch, mic=False, visible=False)
    with pytest.raises(RuntimeError):
        skydive.send_command("hi")


@pytest.mark.parametrize("kwargs, submitted", [
    ({"field_actions": ("AXPress", "AXConfirm")}, ("Instructions", "AXConfirm")),
    ({"send_button": True}, ("Send", "AXPress")),
    ({}, "return_to_pid"),
])
def test_send_command_sets_value_then_first_submit_method(monkeypatch, fast_clock, kwargs, submitted):
    f = FakeSkydive(monkeypatch, mic=False, **kwargs)
    skydive.send_command("open Safari")
    assert f.keys == [("Instructions", "set", "open Safari"), submitted]


def test_send_command_submit_order_is_configurable(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, mic=False, field_actions=("AXConfirm",), send_button=True)
    monkeypatch.setattr(skydive, "SUBMIT_ORDER", ("return", "confirm"))
    skydive.send_command("x")
    assert f.keys == [("Instructions", "set", "x"), "return_to_pid"]


def test_find_ignores_command_text_in_the_field():
    rows = [row("Instructions", ("AXPress",), "AXTextArea", Value="send a mail and mute the volume"),
            row("Speak to Skydive")]
    assert skydive._ax_find(rows, skydive.SEND_WORDS) is None
    assert skydive._ax_find(rows, skydive.STOP_LISTENING_WORDS, skydive.STOP_LISTENING_EXCLUDE) is None


def test_send_command_set_value_error_submits_nothing(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, mic=False, set_value_err=-25205)
    with pytest.raises(RuntimeError, match="-25205"):
        skydive.send_command("x")
    assert f.keys == [("Instructions", "set", "x")]


def test_state(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, mic=False, visible=False)
    assert skydive.state() == "hidden"
    f.visible = True
    assert skydive.state() == "idle_typing"
    f.mic = True
    assert skydive.state() == "listening"
    extra = [row("Working", (), "AXStaticText"), row("review my email", (), "AXTextArea")]
    monkeypatch.setattr(skydive, "_ax_rows", lambda: f.rows() + extra)
    assert skydive.state() == "working"  # the command text "review ..." in the field is ignored


# --- AX helpers, with a fake tree: dicts stand in for AXUIElements.
def ax(role, children=(), actions=(), **attrs):
    return {"AXRole": role, "AXChildren": list(children), "actions": list(actions),
            **{"AX" + k: v for k, v in attrs.items()}}


@pytest.fixture
def fake_ax(monkeypatch):
    monkeypatch.setattr(skydive, "_ax_attr", lambda el, name: el.get(name))
    monkeypatch.setattr(skydive, "_ax_actions", lambda el: el["actions"])


PANEL = ax("AXWindow", [
    ax("AXStaticText", Value="Listening"),
    ax("AXGroup", [
        ax("AXButton", actions=["AXPress"], Description="Stop Skydive and Hide Composer", Enabled=True),
        ax("AXButton", actions=["AXPress"], Description="Mute microphone", Enabled=True),
        ax("AXButton", actions=["AXPress"], Title="Stop", Enabled=True),
    ]),
    ax("AXTextArea", Value="x" * 200, Focused=True),
])


def test_ax_walk_order_depth_and_limits(fake_ax):
    rows = skydive._ax_walk([PANEL])
    assert [(d, n["Role"]) for d, n, _ in rows] == [
        (0, "AXWindow"), (1, "AXStaticText"), (1, "AXGroup"), (2, "AXButton"), (2, "AXButton"), (2, "AXButton"),
        (1, "AXTextArea")]
    assert len(rows[-1][1]["Value"]) == 80  # long values are truncated
    assert len(skydive._ax_walk([PANEL], max_depth=1)) == 4
    assert len(skydive._ax_walk([PANEL], limit=2)) == 2


def test_ax_find_and_summary(fake_ax):
    rows = skydive._ax_walk([PANEL])
    assert skydive._ax_find(rows, ("mute", "microphone"))[1]["Description"] == "Mute microphone"
    assert skydive._ax_find(rows, ("stop",), ("hide",))[1]["Title"] == "Stop"
    assert skydive._ax_find(rows, ("listening",)) is None  # static text isn't pressable
    s = skydive._ax_summary(rows)
    assert "'Listening'" in s and "'Mute microphone'" in s and s.endswith("stop_enabled=True")
    rows[5][1]["Enabled"] = False
    assert skydive._ax_summary(rows).endswith("stop_enabled=False")


def _probe():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parent.parent / "scripts/skydive_probe.py"
    spec = importlib.util.spec_from_file_location("skydive_probe", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # import only: main() runs under __main__
    return mod


def test_probe_timeline_settles():
    settled = _probe().settled
    assert not settled(4, 0, False)  # nothing happened yet
    assert not settled(20, 17, True)  # changed 3 s ago
    assert settled(30, 10, True)
    assert settled(45, 44, True)  # hard cap


def test_probe_ax_line(fake_ax):
    _, node, _ = skydive._ax_walk([PANEL])[3]
    assert _probe().ax_line(2, node) == (
        "    AXButton description='Stop Skydive and Hide Composer' enabled=True actions=AXPress")
