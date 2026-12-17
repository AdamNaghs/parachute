"""Pure parts of the menu bar only: never create NSApplication, NSStatusItem or NSAlert here."""
import json

import pytest

from parachute import ledger, menubar, settings
from parachute.config import Config


@pytest.fixture(autouse=True)
def tmp_settings(tmp_path, monkeypatch):
    """Tests never read or write the real ~/.parachute/settings.json."""
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")


class FakeController:
    def __init__(self, **status):
        self.cfg, self.applied = Config(), 0
        self._status = {"state": "idle", "last_error": None, "last_error_ts": None, "wake_word": "computah", **status}

    def status(self):
        return self._status

    def apply_settings(self):
        self.applied += 1
        settings.apply_overrides(self.cfg)


NOW = 1_000_000.0


def test_icon_asset_ships_with_the_package():
    assert menubar.ICON.read_text().startswith("<svg")


@pytest.mark.parametrize("status, line, dimmed", [
    ({}, 'Listening for "computah"', False),
    ({"state": "session"}, "Skydive session open", False),
    ({"state": "busy"}, "Skydive working…", False),
    ({"state": "paused"}, "Paused", True),
    ({"last_error": "focus lost", "last_error_ts": NOW - 59}, "Error: focus lost", False),
    ({"state": "busy", "last_error": "focus lost", "last_error_ts": NOW - 61}, "Skydive working…", False),
])
def test_status_line_and_dimmed_icon(status, line, dimmed, tmp_path):
    ctl = FakeController(**status)
    v = menubar.view(ctl.status(), ctl.cfg, ledger.report(str(tmp_path / "none.jsonl"), NOW), NOW)
    assert (v["status"], v["dimmed"]) == (line, dimmed)


def test_view_stats_and_check_marks(tmp_path):
    path = tmp_path / "l.jsonl"
    events = [{"ts": NOW - 1, "event": "command"}] * 3 + [
        {"ts": NOW - 1, "event": "session_end", "open_s": 318, "skydive_mic_s": 0, "billed_s": 66},
        {"ts": NOW - 1, "event": "mic", "s": 24}]
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    ctl = FakeController(state="paused")
    ctl.cfg.skydive.busy_wake, ctl.cfg.skydive.reply_linger_s = "queue", 5.0
    v = menubar.view(ctl.status(), ctl.cfg, ledger.report(str(path), NOW), NOW)
    assert v["today"] == "Today:  3 commands · saved 4.2 min · billed 1.5 min"
    assert v["week"].startswith("7 days:  3 commands")
    assert v["outside"] == "Skydive listening outside parachute today: 0.4 min"
    assert v["wake"] == 'Wake word: "computah"…'
    assert {k: x for k, x in v.items() if isinstance(x, bool)} == {
        "dimmed": True, "paused": True, "listen": False, "queue": True, "mic_busy": False, "prewarm": False,
        "linger0": False, "linger5": True, "linger10": False, "linger20": False}


def test_change_writes_settings_then_tells_the_controller():
    ctl = FakeController()
    menubar.change(ctl, "skydive.reply_linger_s", 20)
    menubar.change(ctl, "paused", True)
    assert json.loads(settings.PATH.read_text()) == {"skydive.reply_linger_s": 20, "paused": True}
    assert ctl.applied == 2 and ctl.cfg.skydive.reply_linger_s == 20.0
    with pytest.raises(ValueError):
        menubar.change(ctl, "wake.word", "")
    assert ctl.applied == 2


@pytest.mark.parametrize("value, checked", [("on", True), ("off", False)])
def test_mic_while_busy_check_mark(value, checked, tmp_path):
    ctl = FakeController()
    ctl.cfg.skydive.mic_while_busy = value
    assert menubar.view(ctl.status(), ctl.cfg, ledger.report(str(tmp_path / "none.jsonl"), NOW), NOW)["mic_busy"] \
        is checked


def test_mic_while_busy_toggle_saves_then_applies():
    ctl = FakeController()  # its apply_settings re-reads settings.json, so cfg only changes if save came first
    menubar.toggle_mic_while_busy(ctl)
    assert (ctl.applied, ctl.cfg.skydive.mic_while_busy, settings.load()) == (1, "on", {"skydive.mic_while_busy": "on"})
    menubar.toggle_mic_while_busy(ctl)
    assert (ctl.applied, ctl.cfg.skydive.mic_while_busy, settings.load()) == (2, "off", {"skydive.mic_while_busy": "off"})


def test_stats_rereads_the_ledger_at_most_every_5_s(monkeypatch):
    calls = []
    monkeypatch.setattr(ledger, "report", lambda path, now: calls.append(now) or {"at": now})
    stats = menubar.Stats("/nonexistent/ledger.jsonl")
    assert [stats.get(t)["at"] for t in (0, 1, 4.9, 5, 6, 10.5)] == [0, 0, 0, 5, 5, 10.5]
    assert calls == [0, 5, 10.5]


def test_menu_actions_and_timer_errors_are_logged_not_raised(capsys):
    class Sender:
        def tag(self):
            return 1

    hits = []
    target = menubar._Target.alloc().init()
    target.actions = [lambda: hits.append(0), lambda: hits.append(1)]
    target.refresh = lambda: 1 / 0
    target.act_(Sender())
    target.tick_(None)
    target.tick_(None)
    assert hits == [1]
    assert capsys.readouterr().out.count("menubar: ZeroDivisionError") == 1  # logged once, not every tick
