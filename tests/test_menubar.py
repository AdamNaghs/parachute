"""Pure parts of the menu bar only: never create NSApplication, NSStatusItem or NSAlert here."""
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from parachute import config, ledger, menubar, settings, setup, wake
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
    ("mic error", NOW - 1, "Stopped: mic error. Choose Restart Parachute."),
    ("mic error", NOW - menubar.ERROR_S - 3600, "Stopped: mic error. Choose Restart Parachute."),  # no expiry
    (None, None, "Stopped: listener stopped. Choose Restart Parachute."),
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
    assert v["outside"] == "Skydive listening outside Parachute today: 0.4 min"
    assert v["wake"] == 'Wake word: "computah"…'
    checked = {k for k, x in v.items() if x is True}
    assert checked == {"dimmed", "paused", "app_vocab", "skydive.busy_wake=queue", "stt.language=",
                       "capture.end_silence_s=1.2", "capture.followup_wait_s=12", "skydive.done_grace_s=1",
                       "skydive.reply_linger_s=5", "skydive.delivery=voice"}
    assert {"mic_busy", "prewarm", "guard", "debug", "skydive.busy_wake=listen", "stt.language=en",
            "skydive.delivery=text",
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


def test_debug_logging_item_toggles_the_setting_live_and_logs_one_fixed_line(capsys, tmp_path):
    ctl = FakeController()
    rep = ledger.report(str(tmp_path / "none.jsonl"), NOW)
    assert menubar.view(ctl.status(), ctl.cfg, rep, NOW)["debug"] is False
    menubar.toggle_debug(ctl)
    assert (ctl.calls, ctl.cfg.log.debug) == ([("apply", {"log.debug": True})], True)  # saved, applied, no restart
    assert menubar.view(ctl.status(), ctl.cfg, rep, NOW)["debug"] is True
    assert capsys.readouterr().out.splitlines()[-1] == "parachute: debug logging on (the log now records what you say)"
    menubar.toggle_debug(ctl)
    assert (ctl.calls[-1], ctl.cfg.log.debug, settings.load()) == (("apply", {"log.debug": False}), False,
                                                                    {"log.debug": False})
    assert menubar.view(ctl.status(), ctl.cfg, rep, NOW)["debug"] is False
    assert capsys.readouterr().out == "parachute: debug logging off\n"
    assert menubar.DEBUG_LABEL == "Debug logging (records what you say)"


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


class FakeSetup:
    """Stands in for parachute.setup.Setup (its own tests cover it): what's missing, a finished job, `open`."""

    restart_hint = False

    def __init__(self, needs=(), done=None):
        self._needs, self.done, self.opened = list(needs), done, []
        self.sys = SimpleNamespace(open=lambda *args: self.opened.append(args))

    def needs(self):
        return self._needs

    def view(self):
        return {"ax": "Allow Accessibility…" if "Accessibility" in self._needs else None, "login": None}


@pytest.mark.parametrize("status, line", [
    ({"state": "stopped", "last_error": "mic error"}, "Stopped: mic error. Choose Restart Parachute."),
    ({"state": "loading", "loading": "Loading speech model…"}, "Setup needed: Accessibility, keyboard helper"),
    ({"state": "paused"}, "Setup needed: Accessibility, keyboard helper"),
    ({"last_error": "focus lost", "last_error_ts": NOW - 1}, "Setup needed: Accessibility, keyboard helper"),
])
def test_setup_needed_ranks_below_stopped_and_above_everything_else(status, line, tmp_path):
    ctl = FakeController(**status)
    v = menubar.view(ctl.status(), ctl.cfg, ledger.report(str(tmp_path / "none.jsonl"), NOW), NOW,
                     FakeSetup(["Accessibility", "keyboard helper"]))
    assert v["status"] == line and v["ax"] == "Allow Accessibility…" and v["login"] is None


def test_nothing_missing_leaves_the_status_line_alone(tmp_path):
    ctl = FakeController()
    v = menubar.view(ctl.status(), ctl.cfg, ledger.report(str(tmp_path / "none.jsonl"), NOW), NOW, FakeSetup())
    assert v["status"] == 'Listening for "computah"' and v["ax"] is None


@pytest.mark.parametrize("done, alert, press, opened", [
    (None, None, True, []),
    (("install", 0, ""), None, True, []),
    (("install", setup.CANCELLED, "User canceled."), None, True, []),
    (("uninstall", setup.CANCELLED, "User canceled."), None, True, []),
    (("install", 2, "Approve …"), (setup.APPROVE[0], ("Open System Settings", "OK")), True, [(setup.DRIVER_PANE,)]),
    (("install", 2, "Approve …"), (setup.APPROVE[0], ("Open System Settings", "OK")), False, []),
    (("install", 1, "no network"), ("Keyboard helper not installed", ("Show log", "OK")), True,
     [("-t", str(config.LOG))]),
    (("uninstall", 1, "declined"), ("Keyboard helper not uninstalled", ("Show log", "OK")), False, []),
])
def test_a_finished_job_alerts_once_on_the_main_thread(done, alert, press, opened, monkeypatch):
    alerts = []
    monkeypatch.setattr(menubar, "_alert", lambda title, text, view=None, buttons=(): alerts.append(
        (title, buttons)) or press)
    s = FakeSetup(done=done)
    menubar._finished(s)
    menubar._finished(s)  # the next tick: nothing left to show
    assert alerts == ([alert] if alert else []) and s.opened == opened and s.done is None


@pytest.mark.parametrize("press", [True, False])
def test_install_and_uninstall_run_only_after_the_confirm(press, monkeypatch):
    alerts, ran = [], []
    monkeypatch.setattr(menubar, "_alert", lambda title, text, view=None, buttons=(): alerts.append(
        (title, text, buttons)) or press)
    menubar._confirm("install", lambda: ran.append("install"))
    menubar._confirm("uninstall", lambda: ran.append("uninstall"))
    assert ran == (["install", "uninstall"] if press else [])
    install_text = alerts[0][1]
    for words in ("Karabiner", "signed by its developer", "GitHub", "checksum", "runs as root",
                  "types only for Parachute", "two background items", "administrator password once"):
        assert words in install_text
    assert [a[2] for a in alerts] == [("Install", "Cancel"), ("Uninstall", "Cancel")]


def test_waiting_for_driver_approval_says_what_to_do():
    assert menubar.status_line(FakeController().status(), NOW, [setup.APPROVE_NEEDED]) == (
        "Setup needed: approve the keyboard driver in System Settings; Parachute then finishes the install")


@pytest.mark.parametrize("press", [True, False])
def test_the_guides_exit_2_opens_the_pane_first_then_explains_with_just_ok(press, monkeypatch):
    alerts = []
    monkeypatch.setattr(menubar, "_alert", lambda title, text, view=None, buttons=(): alerts.append(
        (title, text, buttons, list(s.opened))) or press)
    s = FakeSetup(done=("install", 2, "Approve …", True))
    menubar._finished(s)
    assert alerts == [(*setup.GUIDE_APPROVE, (), [(setup.DRIVER_PANE,)])] and s.opened == [(setup.DRIVER_PANE,)]


class FakeGuide:
    """The guide's side of parachute.setup.Setup (its own tests cover the decisions): what the menubar calls."""

    def __init__(self, actions, items=("Accessibility",), ask=True):
        self.actions, self.items, self.ask, self.calls = list(actions), list(items), ask, []

    def step(self):
        return self.actions[0] if self.actions else None

    def do(self, action):
        self.calls.append(("do", action))
        self.actions.pop(0)

    def login_question(self):
        return self.ask

    def welcome_items(self):
        return self.items

    def answer_welcome(self, set_up, login):
        self.calls.append(("welcome", set_up, login))

    def answer_login(self, yes):
        self.calls.append(("login", yes))


@pytest.mark.parametrize("ask, press, checked, answer", [
    (True, True, 1, ("welcome", True, True)),
    (True, False, 0, ("welcome", False, False)),  # Later, box unchecked
    (False, True, None, ("welcome", True, None)),  # asked before: no box
])
def test_the_welcome_alert(ask, press, checked, answer, monkeypatch):
    alerts = []
    box = SimpleNamespace(state=lambda: checked)
    monkeypatch.setattr(menubar, "_checkbox", lambda title: alerts.append(title) or box)
    monkeypatch.setattr(menubar, "_alert", lambda title, text, view=None, buttons=(): alerts.append(
        (title, text, view, buttons)) or press)
    g = FakeGuide(["welcome"], ["Accessibility", "keyboard helper"], ask)
    menubar._guide(g, "computah")
    menubar._guide(g, "computah")  # the next tick: nothing left
    text = setup.welcome_text(["Accessibility", "keyboard helper"])
    assert alerts == ([setup.LOGIN_BOX] if ask else []) + [
        (setup.WELCOME_TITLE, text, box if ask else None, ("Set Up", "Later"))]
    assert g.calls == [("do", "welcome"), answer]
    assert "lets Parachute open Skydive and press its buttons" in text and "Microphone" not in text


@pytest.mark.parametrize("press", [True, False])
def test_the_login_question_alone(press, monkeypatch):
    alerts = []
    monkeypatch.setattr(menubar, "_alert", lambda title, text, view=None, buttons=(): alerts.append(
        (title, buttons)) or press)
    g = FakeGuide(["ask_login"])
    menubar._guide(g, "computah")
    assert alerts == [("Open Parachute when you log in?", ("Open at Login", "Not Now"))]
    assert g.calls == [("do", "ask_login"), ("login", press)]


@pytest.mark.parametrize("word, example", [("computah", '"Computah, open Safari"'), ("hey mac", '"Hey mac, open Safari"')])
def test_ready_uses_the_wake_word(word, example, monkeypatch):
    alerts = []
    monkeypatch.setattr(menubar, "_alert", lambda title, text, view=None, buttons=(): alerts.append(
        (title, text, buttons)))
    g = FakeGuide(["ready"])
    menubar._guide(g, word)
    assert alerts == [("Parachute is ready", f'Say "{word}" and your command, e.g. {example}.', ())]


def test_guide_steps_run_without_an_alert(monkeypatch):
    monkeypatch.setattr(menubar, "_alert", lambda *a, **k: pytest.fail("no alert for a step"))
    g = FakeGuide(["mic", "ax", "helper"])
    for _ in range(4):
        menubar._guide(g, "computah")
    assert g.calls == [("do", "mic"), ("do", "ax"), ("do", "helper")]



def test_couldnt_relaunch_asks_for_a_restart_below_stopped_only(tmp_path):
    s = FakeSetup(["keyboard helper"])
    s.restart_hint = True
    rep = ledger.report(str(tmp_path / "none.jsonl"), NOW)
    assert menubar.view(FakeController().status(), FakeController().cfg, rep, NOW, s)["status"] == (
        "Restart Parachute to finish setup")
    stopped = FakeController(state="stopped", last_error="mic error")
    assert menubar.view(stopped.status(), stopped.cfg, rep, NOW, s)["status"].startswith("Stopped:")


@pytest.mark.parametrize("can, spawned, calls", [
    (True, True, ["relaunch", "quit"]),  # the app: a new process, then a normal quit
    (True, False, ["relaunch", "execv"]),  # no .app bundle after all: exec as before
    (False, None, ["execv"]),  # source run or dry run: never open -n
])
def test_restart_relaunches_only_the_app_and_otherwise_execs(can, spawned, calls):
    got = []
    s = SimpleNamespace(can_relaunch=can, sys=SimpleNamespace(relaunch=lambda: got.append("relaunch") or spawned))
    menubar._restart(SimpleNamespace(restart=lambda: got.append("execv")), s, lambda: got.append("quit"))
    assert got == calls


class FakeRelaunch(FakeGuide):
    def __init__(self, spawned=True):
        super().__init__(["relaunch"])
        self.spawned = spawned

    def relaunch_now(self):
        self.calls.append("relaunch_now")
        return self.spawned


@pytest.mark.parametrize("spawned", [True, False])
def test_relaunch_quits_only_once_started_and_never_under_an_alert(spawned, monkeypatch):
    quits = []
    g = FakeRelaunch(spawned)
    monkeypatch.setattr(menubar, "_modal", 1)  # one of our alerts is up: wait
    menubar._guide(g, "computah", lambda: quits.append(1))
    assert g.calls == [] and quits == []
    monkeypatch.setattr(menubar, "_modal", 0)
    menubar._guide(g, "computah", lambda: quits.append(1))
    assert g.calls == [("do", "relaunch"), "relaunch_now"] and quits == ([1] if spawned else [])


def test_the_alert_counter_drops_back_when_the_alert_closes(monkeypatch):
    seen = []

    class Alert:
        def __getattr__(self, name):
            return lambda *a: None

        def runModal(self):
            seen.append(menubar._modal)
            raise RuntimeError("closed oddly")

    monkeypatch.setattr(menubar, "NSAlert", SimpleNamespace(alloc=lambda: SimpleNamespace(init=lambda: Alert())))
    monkeypatch.setattr(menubar, "NSApplication", SimpleNamespace(sharedApplication=lambda: Alert()))
    with pytest.raises(RuntimeError):
        menubar._alert("t", "i")
    assert seen == [1] and menubar._modal == 0


# N2b: the Delivery submenu


def test_the_delivery_check_mark_follows_the_setting(tmp_path):
    ctl = FakeController()
    rep = ledger.report(str(tmp_path / "none.jsonl"), NOW)
    for value in ("voice", "text"):
        ctl.cfg.skydive.delivery = value
        v = menubar.view(ctl.status(), ctl.cfg, rep, NOW)
        assert (v["skydive.delivery=voice"], v["skydive.delivery=text"]) == (value == "voice", value == "text")


def test_typed_needs_a_signed_build():
    assert menubar.typed_item(SimpleNamespace(team="ABCDE12345")) == (
        "Typed: Parachute types it (needs the keyboard helper)", True)
    assert menubar.typed_item(SimpleNamespace(team=None)) == ("Typed: Parachute types it (needs a signed build)", False)
    assert menubar.DELIVERY["voice"] == "Voice: Skydive hears your command (no install)"


def typed_setup(helper, check_helper=True, job=None):
    calls = []
    s = SimpleNamespace(helper=helper, check_helper=check_helper, job=job, switch_typed=False, calls=calls,
                        install_for_typed=lambda: calls.append("install_for_typed"))
    return s


@pytest.mark.parametrize("helper, check_helper", [(True, True), (None, False)])  # answering; a dry run never types
def test_typed_with_the_helper_switches_at_once(helper, check_helper, monkeypatch):
    monkeypatch.setattr(menubar, "_alert", lambda *a, **k: pytest.fail("no confirm"))
    ctl, s = FakeController(), typed_setup(helper, check_helper)
    menubar.choose_typed(ctl, s)
    assert ctl.cfg.skydive.delivery == "text" and settings.load()["skydive.delivery"] == "text" and s.calls == []


@pytest.mark.parametrize("press", [True, False])
def test_typed_without_the_helper_confirms_then_installs_and_stays_voice_meanwhile(press, monkeypatch):
    alerts = []
    monkeypatch.setattr(menubar, "_alert", lambda title, text, view=None, buttons=(): alerts.append(title) or press)
    ctl, s = FakeController(), typed_setup(False)
    menubar.choose_typed(ctl, s)
    assert alerts == ["Install the keyboard helper?"] and s.calls == (["install_for_typed"] if press else [])
    assert ctl.cfg.skydive.delivery == "voice"


def test_typed_while_a_job_runs_does_nothing(monkeypatch):
    monkeypatch.setattr(menubar, "_alert", lambda *a, **k: pytest.fail("no confirm"))
    ctl, s = FakeController(), typed_setup(False, job="uninstall")
    menubar.choose_typed(ctl, s)
    assert s.calls == [] and ctl.cfg.skydive.delivery == "voice"


def test_a_successful_typed_install_switches_once_on_the_main_thread():
    ctl, s = FakeController(), typed_setup(True)
    s.switch_typed = True
    menubar._switch_when_installed(ctl, s)
    assert ctl.cfg.skydive.delivery == "text" and not s.switch_typed
    ctl.cfg.skydive.delivery = "voice"  # the user went back to Voice: no second switch
    menubar._switch_when_installed(ctl, s)
    assert ctl.cfg.skydive.delivery == "voice"
