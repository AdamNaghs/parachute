"""Pure parts of the menu bar only: never create NSApplication, NSStatusItem or NSAlert here."""
import json
from dataclasses import replace

import pytest

from parachute import ledger, menubar, settings, wake
from parachute.config import Config


@pytest.fixture(autouse=True)
def tmp_settings(tmp_path, monkeypatch):
    """Tests never read or write the real ~/.parachute/settings.json, nor load the real KWS model."""
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")
    monkeypatch.setattr(wake, "keyword_lines", lambda w: "\n".join(f"@{x}" for x in [w.word, *w.aliases]))


class FakeController:
    def __init__(self, **status):
        self.cfg, self.applied, self.calls = Config(), 0, []
        self._status = {"state": "idle", "last_error": None, "last_error_ts": None, "wake_word": "computah", **status}

    def status(self):
        return self._status

    def apply_settings(self):
        self.applied += 1
        self.calls.append(("apply", settings.load()))
        settings.apply_overrides(self.cfg)

    def restart(self):
        self.calls.append(("restart",))


NOW = 1_000_000.0


def test_icon_asset_ships_with_the_package():
    assert menubar.ICON.read_text().startswith("<svg")


@pytest.mark.parametrize("status, line, dimmed", [
    ({}, 'Listening for "computah"', False),
    ({"state": "loading", "loading": "Loading speech model…"}, "Loading speech model…", True),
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


@pytest.mark.parametrize("error, ts, line", [
    ("mic error", NOW - 1, "Stopped: mic error. Choose Restart parachute."),
    ("mic error", NOW - menubar.ERROR_S - 3600, "Stopped: mic error. Choose Restart parachute."),  # no expiry
    (None, None, "Stopped: listener stopped. Choose Restart parachute."),
])
def test_stopped_line_persists_and_dims_the_icon(error, ts, line, tmp_path):
    ctl = FakeController(state="stopped", last_error=error, last_error_ts=ts)
    v = menubar.view(ctl.status(), ctl.cfg, ledger.report(str(tmp_path / "none.jsonl"), NOW), NOW)
    assert (v["status"], v["dimmed"], v["paused"]) == (line, True, False)


def test_view_stats_and_check_marks(tmp_path):
    path = tmp_path / "l.jsonl"
    events = [{"ts": NOW - 1, "event": "command"}] * 3 + [
        {"ts": NOW - 1, "event": "session_end", "open_s": 318, "skydive_mic_s": 0, "billed_s": 66},
        {"ts": NOW - 1, "event": "mic", "s": 24}]
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    ctl = FakeController(state="paused")
    ctl.cfg.skydive.busy_wake, ctl.cfg.skydive.reply_linger_s = "queue", 5.0
    ctl.cfg.capture.end_silence_s, ctl.cfg.capture.followup_wait_s, ctl.cfg.skydive.done_grace_s = 1.2, 12.0, 1.0
    ctl.cfg.stt.language, ctl.cfg.stt.app_vocab, ctl.cfg.guard.enabled = "", True, False
    v = menubar.view(ctl.status(), ctl.cfg, ledger.report(str(path), NOW), NOW)
    assert v["today"] == "Today:  3 commands · saved 4.2 min · billed 1.5 min"
    assert v["week"].startswith("7 days:  3 commands")
    assert v["outside"] == "Skydive listening outside parachute today: 0.4 min"
    assert v["wake"] == 'Wake word: "computah"…'
    checked = {k for k, x in v.items() if x is True}
    assert checked == {"dimmed", "paused", "app_vocab", "skydive.busy_wake=queue", "stt.language=",
                       "capture.end_silence_s=1.2", "capture.followup_wait_s=12", "skydive.done_grace_s=1",
                       "skydive.reply_linger_s=5"}
    assert {"mic_busy", "prewarm", "guard", "skydive.busy_wake=listen", "stt.language=en",
            "capture.end_silence_s=0.8", "skydive.reply_linger_s=10"} <= {k for k, x in v.items() if x is False}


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


def test_parse_list_strips_drops_empties_and_repeats():
    assert menubar.parse_list(" hey there , ,Computer, computer,that's all,", "wake.aliases") == [
        "hey there", "Computer", "that's all"]
    assert menubar.parse_list("", "wake.aliases") == []


@pytest.mark.parametrize("text, key, problem", [
    ("ok, hey-you", "wake.aliases", '"hey-you": use only letters'),
    ("a" * 31, "wake.aliases", "up to 30 characters"),
    (",".join("abcdefghijk"), "wake.aliases", "at most 10"),
    (" , ", "wake.stop_phrases", "at least one"),
])
def test_parse_list_names_the_problem(text, key, problem):
    with pytest.raises(ValueError, match=problem):
        menubar.parse_list(text, key)


SHOWN = "computer, compute"


@pytest.mark.parametrize("word, aliases_text, aliases", [
    ("jarvis", SHOWN, []),  # renamed, aliases untouched: the old word's aliases go
    ("jarvis", "jarvis, jarvi", ["jarvis", "jarvi"]),  # renamed and edited: keep the edit
    (" Computah ", SHOWN, ["computer", "compute"]),  # same word (case, spaces): aliases stay
    ("computah", "computer", ["computer"]),
])
def test_wake_changes_drops_old_aliases_only_for_a_new_word(word, aliases_text, aliases):
    w = replace(Config().wake, aliases=["computer", "compute"])
    assert menubar.wake_changes(w, word, aliases_text, SHOWN) == {"wake.word": word.strip(), "wake.aliases": aliases}


def test_wake_word_the_model_cant_tokenize_saves_nothing(monkeypatch):
    seen = []

    def no_tokens(w):
        seen.append(w)
        raise ValueError("wake word and its aliases don't tokenize")

    monkeypatch.setattr(wake, "keyword_lines", no_tokens)
    ctl = FakeController()
    with pytest.raises(ValueError, match="can't listen for that word"):
        menubar.save_and_restart(ctl, menubar.wake_changes(ctl.cfg.wake, "xyzzy", SHOWN, SHOWN))
    assert seen[0].word == "xyzzy"
    assert not settings.PATH.exists() and ctl.calls == []


def test_alias_the_model_skips_saves_nothing(monkeypatch):
    # like the real keyword_lines: an alias that doesn't tokenize is left out, no error
    monkeypatch.setattr(wake, "keyword_lines", lambda w: "\n".join(f"@{x}" for x in [w.word, *w.aliases] if x != "zzx"))
    ctl = FakeController()
    with pytest.raises(ValueError, match="can't listen for that word or one of its aliases"):
        menubar.save_and_restart(ctl, menubar.wake_changes(ctl.cfg.wake, "jarvis", "jarvis bot, zzx", SHOWN))
    assert not settings.PATH.exists() and ctl.calls == []


@pytest.mark.parametrize("text", ["", "   ", "hey-you", "a" * 21])
def test_bad_wake_word_saves_nothing(text):
    with pytest.raises(ValueError, match="1 to 20 letters"):
        menubar.wake_changes(Config().wake, text, SHOWN, SHOWN)


def test_save_and_restart_saves_everything_first_then_restarts():
    ctl = FakeController()
    menubar.save_and_restart(ctl, {"wake.word": "jarvis", "wake.aliases": []})
    assert ctl.calls == [("apply", {"wake.word": "jarvis", "wake.aliases": []}), ("restart",)]
    assert ctl.cfg.wake.aliases == []


def test_save_and_restart_writes_nothing_and_never_restarts_on_a_bad_value():
    ctl = FakeController()
    with pytest.raises(ValueError, match="wake.stop_phrases") as e:
        menubar.save_and_restart(ctl, {"wake.word": "jarvis", "wake.stop_phrases": []})
    assert "jarvis" not in str(e.value)  # errors name the key, never the text
    assert not settings.PATH.exists() and ctl.calls == []


LIVE_ITEMS = {  # the menu action each live item runs -> what it saves
    "stop phrases": (lambda ctl: menubar.set_stop_phrases(ctl, "stop, hold on"),
                     {"wake.stop_phrases": ["stop", "hold on"]}),
    "English": (lambda ctl: menubar.change(ctl, "stt.language", "en"), {"stt.language": "en"}),
    "Detect automatically": (lambda ctl: menubar.change(ctl, "stt.language", ""), {"stt.language": ""}),
    "words": (lambda ctl: menubar.set_words(ctl, "  Jarvis. Figma, Linear. "), {"stt.initial_prompt": "Jarvis. Figma, Linear."}),
    "app names": (menubar.toggle_app_vocab, {"stt.app_vocab": True}),
}


@pytest.mark.parametrize("name", LIVE_ITEMS)
def test_live_items_save_and_apply_without_restarting(name):
    action, saved = LIVE_ITEMS[name]
    ctl = FakeController()
    action(ctl)
    assert ctl.calls == [("apply", saved)]  # applied after the save, and no ("restart",)


@pytest.mark.parametrize("action", [
    lambda ctl: menubar.set_stop_phrases(ctl, " , "),
    lambda ctl: menubar.set_stop_phrases(ctl, "stop, hold-on"),
    lambda ctl: menubar.set_words(ctl, "x" * 301),
    lambda ctl: menubar.set_wake_word(ctl, "jarvis", "ok, not-ok", SHOWN),
])
def test_bad_dialog_input_saves_and_applies_nothing(action):
    ctl = FakeController()
    with pytest.raises(ValueError):
        action(ctl)
    assert not settings.PATH.exists() and ctl.calls == []


def test_wake_word_item_restarts_once_after_saving():
    ctl = FakeController()
    menubar.set_wake_word(ctl, "jarvis", SHOWN, SHOWN)
    assert ctl.calls == [("apply", {"wake.word": "jarvis", "wake.aliases": []}), ("restart",)]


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
