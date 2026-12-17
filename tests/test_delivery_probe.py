"""Pure helpers of scripts/delivery_probe.py only: nothing here touches Skydive, posts events, taps or opens the mic."""
import importlib.util
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parent.parent / "scripts/delivery_probe.py"


@pytest.fixture
def probe(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("delivery_probe", PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # import only: run() runs under __main__
    monkeypatch.setattr(mod, "OUT_DIR", tmp_path)
    return mod


def test_import_pulls_in_nothing_live(probe):
    assert not {"Quartz", "AppKit", "skydive", "audio"} & set(vars(probe))


def test_variant_table(probe):
    assert [v["name"] for v in probe.VARIANTS] == ["A1", "A2", "A3", "A4", "A5"]
    a1, a2, a3, a4, a5 = probe.VARIANTS
    assert a5 == {**a2, "name": "A5", "clean_flags": True} and probe.CLEAN_FLAGS == 0x100
    assert (a1["tap"], a1["zero_source"]) == ("hid", False)
    assert a2 == {**a1, "name": "A2", "zero_source": True}
    assert a3 == {**a2, "name": "A3", "tap": "session"}
    assert a4 == {**a2, "name": "A4", "keyboard_type": True}
    assert probe.describe(a3) == "source HIDSystemState, posted at kCGSessionEventTap, source pid + user data = 0"


def test_plan_prints_everything_and_touches_nothing(probe, capsys, tmp_path):
    assert probe.run(["--plan"]) == 0
    out = capsys.readouterr().out
    for name in ("A0", "A1", "A2", "A3", "A4", "A5", "B1", "B2", "B3", "B4", "C1+0s", "C1+1s", "C1+2s", "C2", "C3"):
        assert f"  {name}:" in out
    assert "Total billed Skydive time: ~120 s typical, ~201 s worst" in out
    assert not list(tmp_path.iterdir())  # no log written


def test_tap_fields_are_numbers_only(probe):
    phys = {"keycode": 36, "source_pid": 0, "source_state_id": 1, "keyboard_type": 59, "user_data": 0, "flags": 256}
    syn = {**phys, "source_pid": 4242, "source_state_id": 2, "keyboard_type": 0}
    assert probe.fmt_fields(phys) == "keycode=36 source_pid=0 source_state_id=1 keyboard_type=59 user_data=0 flags=256"
    with pytest.raises((TypeError, ValueError)):
        probe.fmt_fields({"keycode": "x"})  # never a character
    assert probe.diff_fields(syn, phys) == ("source_pid: synthetic=4242 physical=0; source_state_id: synthetic=2 "
                                            "physical=1; keyboard_type: synthetic=0 physical=59")
    assert probe.diff_fields(phys, phys) == "same fields"


@pytest.mark.parametrize("field, working, sent, want", [
    ("", False, "What is 7 plus 5?", "submitted"),
    ("What is 7 plus 5?", True, "What is 7 plus 5?", "submitted"),
    ("What is 7 plus 5?", False, "What is 7 plus 5?", "not submitted"),
    ("What is 7 plus 5?\n", False, "What is 7 plus 5?\r", "not submitted"),  # B3: a newline in the field
    (None, False, "What is 7 plus 5?", "unclear (field gone)"),
    ("What is 7", False, "What is 7 plus 5?", "unclear (field changed)"),
])
def test_verdict(probe, field, working, sent, want):
    assert probe.verdict(field, working, sent) == want


def test_field_state_never_logs_text(probe):
    assert probe.field_state(None) == "absent" and probe.field_state("") == "empty"
    assert probe.field_state("What is 7 plus 5?") == "cmd (17 chars)"
    assert probe.field_state("my secret") == "other (9 chars)"


def test_terminals(probe):
    assert probe.is_terminal("com.apple.Terminal") and probe.is_terminal("com.googlecode.iterm2")
    assert not probe.is_terminal("com.openai.sky.dive") and not probe.is_terminal(None)


def test_refuses_while_parachute_app_runs(probe, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(probe, "app_running", lambda: True)
    monkeypatch.setattr(probe, "Live", lambda *a: pytest.fail("touched Skydive"))
    assert probe.run([]) == 2 and "still running" in capsys.readouterr().out and not list(tmp_path.iterdir())


def test_steps_select_tries(probe):
    assert probe.select("abc") == list(probe.TRIES)
    assert probe.select("A5,C3") == probe.select("c3 a5") == ["A5", "C3"]
    assert probe.select("b") == ["B1", "B2", "B3", "B4"] and probe.select("a, C2") == ["A1", "A2", "A3", "A4", "A5", "C2"]
    for bad in ("z", "A9", ","):
        with pytest.raises(ValueError):
            probe.select(bad)


def test_plan_for_only_the_new_tries(probe, capsys):
    assert probe.run(["--plan", "--steps", "A5,C3"]) == 0
    out = capsys.readouterr().out
    assert "  A5:" in out and "flags = 0x100" in out and "  C3:" in out and "HIDDEN" in out
    assert "A0" not in out and "  A1:" not in out and "  C2:" not in out
    assert "Total billed Skydive time: ~22 s typical, ~49 s worst" in out
    assert probe.estimate(["A5", "C3"]) == (22, 49) and probe.estimate(["B1", "B2"]) == (8, 23)


def test_c3_timing_line(probe):
    t = {"wake": 10.0, "control_space": 10.01, "visible": 10.9, "speak": 11.0, "listening": 11.05}
    assert probe.c3_line(t) == ("C3: wake -> Control+Space +0.01 s -> visible +0.89 s -> Speak +0.10 s "
                                "-> listening +0.05 s; total 1.05 s")
    assert probe.c3_line({"wake": 10.0, "control_space": 10.01}) == (
        "C3: wake -> Control+Space +0.01 s -> visible never -> Speak never -> listening never; total never")
