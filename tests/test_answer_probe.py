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
