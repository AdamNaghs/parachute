"""Pure-logic tests for parachute.skydive. Nothing here sends keys or touches Skydive."""
import pytest

from parachute import skydive

MICWATCH = "349\t0\tcom.apple.mediaremoted\n402\t0\t\n9001\t0\tcom.openai.sky.dive\n9002\t{cua}\tcom.openai.sky.CUAService\n"


def test_parse_micwatch():
    assert not skydive._parse_micwatch(MICWATCH.format(cua=0))
    assert skydive._parse_micwatch(MICWATCH.format(cua=1))
    assert not skydive._parse_micwatch("1\t1\tcom.apple.Safari\n")  # other apps recording don't count
    assert not skydive._parse_micwatch("")


class FakeSkydive:
    """Models the panel and mic. minimize_stops_mic / typing_works say how the real app behaves."""

    def __init__(self, monkeypatch, mic, visible=True, minimize_stops_mic=True, typing_works=True):
        self.mic, self.visible, self.running = mic, visible, True
        self.minimize_stops_mic, self.typing_works = minimize_stops_mic, typing_works
        self.keys = []
        monkeypatch.setattr(skydive, "mic_active", lambda: self.mic)
        monkeypatch.setattr(skydive, "is_visible", lambda: self.visible)
        monkeypatch.setattr(skydive, "is_running", lambda: self.running)
        monkeypatch.setattr(skydive, "_press", self.press)
        monkeypatch.setattr(skydive, "quit", self.quit)
        monkeypatch.setattr(skydive.time, "sleep", lambda s: None)

    def press(self, key, flags=0):
        self.keys.append((key, flags))
        if (key, flags) == (skydive._SPACE, skydive._CTRL):
            self.visible = not self.visible
            if not self.visible and self.minimize_stops_mic:
                self.mic = False
        elif (key, flags) == (skydive._D, skydive._CMD) and self.typing_works:
            self.mic = not self.mic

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
CMD_D = (skydive._D, skydive._CMD)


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
    # minimize, reopen for Command+D, Command+D, minimize again
    assert f.keys == [MIN, MIN, CMD_D, MIN]
    assert not f.mic and not f.visible


def test_verified_falls_back_to_quit(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, mic=True, minimize_stops_mic=False, typing_works=False)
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


def test_ensure_typing_only_presses_when_needed(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, mic=False)
    assert skydive.ensure_typing()
    assert f.keys == []
    f.mic = True
    assert skydive.ensure_typing()
    assert f.keys == [CMD_D]
    assert skydive.ensure_voice() and f.mic


def test_ensure_typing_reports_failure(monkeypatch, fast_clock):
    FakeSkydive(monkeypatch, mic=True, typing_works=False)
    assert not skydive.ensure_typing()


def test_open_skips_control_space_when_visible(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, mic=False, visible=True)
    skydive.open()
    assert f.keys == []
    f.visible = False
    skydive.open()
    assert f.keys == [MIN] and f.visible


def test_stop_task_only_when_visible(monkeypatch, fast_clock):
    f = FakeSkydive(monkeypatch, mic=False, visible=False)
    skydive.stop_task()
    assert f.keys == []
    f.visible = True
    skydive.stop_task()
    assert f.keys == [(skydive._ESC, 0), (skydive._ESC, 0)]


def test_send_command_refuses_when_hidden(monkeypatch, fast_clock):
    FakeSkydive(monkeypatch, mic=False, visible=False)
    with pytest.raises(RuntimeError):
        skydive.send_command("hi")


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
    assert not settled(4, 0, False, "stop_enabled=False")  # nothing happened yet
    assert not settled(20, 17, True, "stop_enabled=False")  # changed 3 s ago
    assert not settled(30, 10, True, "stop_enabled=True")  # Stop still enabled: still working
    assert settled(30, 10, True, "stop_enabled=False")
    assert settled(60, 59, True, "stop_enabled=True")  # hard cap


def test_probe_ax_line(fake_ax):
    _, node, _ = skydive._ax_walk([PANEL])[3]
    assert _probe().ax_line(2, node) == (
        "    AXButton description='Stop Skydive and Hide Composer' enabled=True actions=AXPress")
