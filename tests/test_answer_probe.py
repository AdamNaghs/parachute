"""B6 answer probe (scripts/answer_probe.py, never run here): frames and roles only, never text. Fakes only."""
from pathlib import Path

import pytest

from parachute import skydive


def ax(role, children=(), **attrs):
    return {"AXRole": role, "AXChildren": list(children), **{"AX" + k: v for k, v in attrs.items()}}


def _answer_probe(monkeypatch, tmp_path):
    import importlib.util
    path = Path(__file__).resolve().parent.parent / "scripts/answer_probe.py"
    spec = importlib.util.spec_from_file_location("answer_probe", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # import only: run() is under __main__
    monkeypatch.setattr(mod.probe, "OUT_DIR", tmp_path)  # never the user's real ~/.parachute
    return mod


def _answer_tree():
    from types import SimpleNamespace as NS
    at = lambda x, y, w, h: {"Position": NS(x=x, y=y), "Size": NS(width=w, height=h)}  # noqa: E731
    card = ax("AXGroup", [ax("AXStaticText", Value="2+2=4", **at(700, 200, 300, 40))], Description="secret",
              **at(680, 180, 340, 120))
    launcher = ax("AXWindow", [ax("AXTextArea", Value="what the user typed", **at(610, 60, 480, 30))],
                  Title="Skydive Launcher", **at(601, 6, 509, 116))
    overlay = ax("AXWindow", [card], Subrole="AXUnknown", Title="answer title", **at(0, 0, 1710, 1107))
    menu = ax("AXMenuBar", [ax("AXMenuBarItem", Title="File")])
    return launcher, overlay, card, menu


@pytest.fixture
def answer_ax(monkeypatch):
    """_ax_attr over the fake tree, recording every attribute name read."""
    read = []

    def attr(el, name):
        read.append(name)
        return el.get(name)
    monkeypatch.setattr(skydive, "_ax_attr", attr)
    monkeypatch.setattr(skydive, "AXValueGetValue", lambda v, kind, _: (True, v))
    return read


FRAME_READS = {"AXRole", "AXSubrole", "AXPosition", "AXSize", "AXChildren", "AXWindows"}


def test_answer_probe_records_roles_and_frames_never_text(monkeypatch, tmp_path, answer_ax):
    mod = _answer_probe(monkeypatch, tmp_path)
    launcher, overlay, card, menu = _answer_tree()
    app = {"AXWindows": [launcher], "AXChildren": [launcher, overlay, menu]}  # the overlay isn't an AXWindow here
    roots = mod.roots([app])
    assert roots == [launcher, overlay]  # the menu bar is left out, the launcher not repeated
    lines = mod.frames(roots)
    assert lines == ["AXWindow (601, 6, 509, 116)", "  AXTextArea (610, 60, 480, 30)",
                     "AXWindow/AXUnknown (0, 0, 1710, 1107)", "  AXGroup (680, 180, 340, 120)",
                     "    AXStaticText (700, 200, 300, 40)"]
    assert set(answer_ax) <= FRAME_READS
    assert mod.new_lines(mod.frames([launcher]), lines) == [
        "AXWindow/AXUnknown (0, 0, 1710, 1107)", "AXGroup (680, 180, 340, 120)", "AXStaticText (700, 200, 300, 40)"]


def test_answer_probe_hit_tests_below_the_anchor(monkeypatch, tmp_path, answer_ax):
    mod = _answer_probe(monkeypatch, tmp_path)
    _, _, card, _ = _answer_tree()
    points = []

    def at_position(app, x, y, _):
        points.append((x, y))
        return (0, card) if 180 <= y < 300 else (-25204, None)
    monkeypatch.setattr(mod, "AXUIElementCopyElementAtPosition", at_position)
    out = mod.hits([{}], (601.0, 6.0, 509.0, 116.0))
    assert points[0] == (855.5, 132.0) and len(out) == len(mod.HIT_STEPS)  # centre line, 10 pt below the bottom
    assert out[0] == "+10: err=-25204" and out[2] == "+60: AXGroup (680, 180, 340, 120)"
    assert set(answer_ax) <= FRAME_READS and mod.hits([{}], None) == ["no anchor: the launcher isn't up"]


@pytest.mark.parametrize("why", ["no_accessibility", "parachute_running"])
def test_answer_probe_stops_before_touching_skydive(monkeypatch, tmp_path, why):
    mod = _answer_probe(monkeypatch, tmp_path)

    def check():
        if why == "no_accessibility":
            raise PermissionError("grant Accessibility")
    monkeypatch.setattr(skydive, "_check_accessibility", check)
    monkeypatch.setattr(mod.probe, "app_running", lambda: True)
    monkeypatch.setattr(mod.probe, "cleanup", lambda: pytest.fail("cleaned up a Skydive it never touched"))
    for name in ("open", "ensure_typing", "send_command", "frame"):
        monkeypatch.setattr(skydive, name, lambda *a, name=name: pytest.fail(f"answer probe called {name}"))
    assert mod.run() == 2
    lines = next(tmp_path.glob("answer-probe-*.txt")).read_text().splitlines()
    assert lines[-1] == "ANSWER PROBE DONE exit=2"


@pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan")])
@pytest.mark.parametrize("at", range(4))
def test_answer_probe_frame_of_is_none_unless_every_value_is_finite(monkeypatch, tmp_path, answer_ax, bad, at):
    """The first live run crashed here: round() of an infinite AX coordinate (OverflowError)."""
    from types import SimpleNamespace as NS
    mod = _answer_probe(monkeypatch, tmp_path)
    values = [600.4, 200.6, 300.0, 40.0]
    el = {"AXPosition": NS(x=values[0], y=values[1]), "AXSize": NS(width=values[2], height=values[3])}
    assert mod.frame_of(el) == (600, 201, 300, 40)  # all finite: as before
    values[at] = bad
    el = {"AXPosition": NS(x=values[0], y=values[1]), "AXSize": NS(width=values[2], height=values[3])}
    assert mod.frame_of(el) is None


@pytest.fixture
def manual_run(monkeypatch, tmp_path, answer_ax):
    """A step-2 run on fakes: Skydive's AX tree and windows, input(), and a fake clock (sleep moves it; no real
    sleep). reply_on_screen() is true from t+6 s to t+20 s. env.calls: open, ensure_typing, probe.cleanup;
    env.records: (label, reply_on_screen) per record."""
    from types import SimpleNamespace

    from parachute import keyboard
    mod = _answer_probe(monkeypatch, tmp_path)
    env = SimpleNamespace(mod=mod, clock=[100.0], calls=[], prompts=[], records=[], tmp_path=tmp_path)
    launcher, overlay, card, menu = _answer_tree()
    monkeypatch.setattr(skydive, "_check_accessibility", lambda: None)
    monkeypatch.setattr(mod.probe, "app_running", lambda: False)
    monkeypatch.setattr(mod.probe, "cleanup", lambda: env.calls.append("probe.cleanup"))
    for name in ("open", "ensure_typing"):
        monkeypatch.setattr(skydive, name, lambda name=name: env.calls.append(name))
    monkeypatch.setattr(skydive, "send_command", lambda *a: pytest.fail("the probe typed the question"))
    for name in ("type_text", "key", "ping"):
        monkeypatch.setattr(keyboard, name, lambda *a, name=name: pytest.fail(f"the probe used keyboard.{name}"))
    monkeypatch.setattr(mod.time, "monotonic", lambda: env.clock[0])
    monkeypatch.setattr(mod.time, "sleep", lambda s: env.clock.__setitem__(0, env.clock[0] + s))
    monkeypatch.setattr(mod, "apps", lambda: [{"AXWindows": [launcher], "AXChildren": [launcher, overlay, menu]}])
    monkeypatch.setattr(mod, "AXUIElementCopyElementAtPosition", lambda app, x, y, _: (0, card))
    for name, value in (("frame", (601.0, 6.0, 509.0, 116.0)), ("_windows", []), ("busy", False)):
        monkeypatch.setattr(skydive, name, lambda value=value: value)
    env.enter = None  # clock() when input() returned: step 2's t+0
    monkeypatch.setattr("builtins.input", lambda prompt="": env.prompts.append(prompt) or setattr(
        env, "enter", env.clock[0]) or "")
    monkeypatch.setattr(skydive, "reply_on_screen", lambda: env.enter is not None and
                        6 <= env.clock[0] - env.enter <= 20)
    real = mod.record
    monkeypatch.setattr(mod, "record", lambda label: env.records.append(label) or real(label))
    env.log = lambda: next(tmp_path.glob("answer-probe-*.txt")).read_text()
    return env


def test_answer_probe_step_2_records_every_2_s_for_40_s_with_reply_on_screen(manual_run, answer_ax):
    """Step 1 unchanged (open, ensure_typing, a record); step 2: the planner's ask, one Enter, then 21 records
    (t+0 s to t+40 s), each with reply_on_screen(); never send_command or the helper; then the original cleanup."""
    env = manual_run
    assert env.mod.run() == 0
    assert env.calls == ["open", "ensure_typing", "probe.cleanup"] and len(env.prompts) == 1
    times = [f"t+{t}.0s" for t in range(0, 41, 2)]
    assert env.records == ["r_before"] + times  # 21 step-2 records: t+0 s included
    summary = env.mod.probe.summary
    assert [summary[f"{t}_reply_on_screen"] for t in times] == [6 <= t <= 20 for t in range(0, 41, 2)]
    assert set(answer_ax) <= FRAME_READS
    log = env.log()
    assert ("Press Enter, then within 10 s ask Skydive something it answers on screen (e.g. type What is 2 plus 2? "
            "and press Return). Don't come back here; the probe records for 40 s.") in log
    assert "--- t+8.0s: reply_on_screen=True" in log and "--- t+22.0s: reply_on_screen=False" in log
    assert log.index("--- t+40.0s:") < log.index("ANSWER PROBE DONE")
    assert "2+2=4" not in log and "secret" not in log and "what the user typed" not in log  # frames, never text
    assert log.splitlines()[-1] == "ANSWER PROBE DONE exit=0"


def test_answer_probe_ctrl_c_in_step_2_still_runs_the_original_cleanup(manual_run, monkeypatch):
    env = manual_run
    real = env.mod.record

    def interrupted(label):
        if label == "t+10.0s":
            raise KeyboardInterrupt
        return real(label)
    monkeypatch.setattr(env.mod, "record", interrupted)
    assert env.mod.run() == 130
    assert env.calls == ["open", "ensure_typing", "probe.cleanup"]
    assert env.log().splitlines()[-1] == "ANSWER PROBE DONE exit=130"
