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


@pytest.mark.parametrize("status, title, line", [
    ({}, "🪂", 'Listening for "computah"'),
    ({"state": "session"}, "🪂●", "Skydive session open"),
    ({"state": "busy"}, "🪂⚙", "Skydive working…"),
    ({"state": "paused"}, "🪂⏸", "Paused"),
    ({"last_error": "focus lost", "last_error_ts": NOW - 59}, "🪂⚠", "Error: focus lost"),
    ({"state": "busy", "last_error": "focus lost", "last_error_ts": NOW - 61}, "🪂⚙", "Skydive working…"),
])
def test_title_and_status_line(status, title, line):
    s = FakeController(**status).status()
    assert (menubar.title(s, NOW), menubar.status_line(s, NOW)) == (title, line)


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
        "paused": True, "listen": False, "queue": True, "prewarm": False,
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
