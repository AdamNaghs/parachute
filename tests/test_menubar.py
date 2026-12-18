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
    ({}, "Listening for “computah”", False),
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
    assert (v["status"][0], v["dimmed"]) == (line, dimmed)


@pytest.mark.parametrize("error, ts, line", [
    ("mic error", NOW - 1, "Stopped: mic error. Choose Restart Parachute."),
    ("mic error", NOW - menubar.ERROR_S - 3600, "Stopped: mic error. Choose Restart Parachute."),  # no expiry
    (None, None, "Stopped: listener stopped. Choose Restart Parachute."),
])
def test_stopped_line_persists_and_dims_the_icon(error, ts, line, tmp_path):
    ctl = FakeController(state="stopped", last_error=error, last_error_ts=ts)
    v = menubar.view(ctl.status(), ctl.cfg, ledger.report(str(tmp_path / "none.jsonl"), NOW), NOW)
    assert (v["status"][0], v["status"][2], v["dimmed"], v["paused"]) == (line, "red", True, False)


def test_menu_model_status_usage_and_check_marks(tmp_path):
    path = tmp_path / "l.jsonl"
    events = [{"ts": NOW - 1, "event": "command"}] * 3 + [
        {"ts": NOW - 1, "event": "session_end", "open_s": 318, "skydive_mic_s": 0, "billed_s": 66},
        {"ts": NOW - 1, "event": "mic", "s": 24},
        {"ts": NOW - 3 * 86400, "event": "session_end", "open_s": 2460, "skydive_mic_s": 0, "billed_s": 60}]
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    ctl = FakeController(state="paused")
    ctl.cfg.stt.model = "mlx-community/parakeet-tdt-0.6b-v3"
    v = menubar.view(ctl.status(), ctl.cfg, ledger.report(str(path), NOW), NOW, FakeSetup())
    assert v["status"] == ("Paused", "Voice delivery · Parakeet v3", "grey")
    assert (v["head"], v["today"], v["week"]) == ("\tCommands\tSaved\tBilled", "Today\t3\t4 min\t2 min",
                                                  "7 days\t3\t44 min\t2 min")
    assert v["setup"] is None and v["delivery"] == ("Delivery", "Voice") and v["model"] == ("Speech Model", "Parakeet v3")
    assert {k for k, x in v.items() if x is True} == {
        "dimmed", "paused", "skydive.delivery=voice", "stt.model=mlx-community/parakeet-tdt-0.6b-v3"}
    assert v["stt.model=mlx-community/whisper-large-v3-turbo"] is False


def test_the_two_speech_models_and_their_labels():
    assert menubar.MODELS == {
        "mlx-community/parakeet-tdt-0.6b-v3": {
            "menu": "Parakeet v3 (fastest)", "card": "Parakeet v3", "badge": "Default",
            "line": "NVIDIA · about 3× faster, less accurate with strong accents",
            "chips": ("2.5 GB download", "1 GB memory"),
            "language": "Parakeet picks the language by itself (English and 24 European languages)"},
        "mlx-community/whisper-large-v3-turbo": {
            "menu": "Whisper (most accurate)", "card": "Whisper large-v3-turbo", "badge": None,
            "line": "OpenAI · most accurate, 99 languages", "chips": ("1.6 GB download", "1.8 GB memory"),
            "language": None}}  # dict order is the order shown: Parakeet first
    assert menubar.MODEL_RESTARTS == "Changing the model restarts Parachute"
    assert "smaller" not in str(menubar.MODELS)  # the mockup's Parakeet line was wrong
    assert [menubar.model_name(m) for m in menubar.MODELS] == ["Parakeet v3", "Whisper"]
    assert menubar.model_name("/Users/me/models/my-whisper") == "my-whisper"  # a config.toml path: just its name
    assert set(menubar.MODELS) == set(config.STT_MODELS)  # S1a's whitelist, nothing else


@pytest.mark.parametrize("current", list(menubar.MODELS))
def test_the_other_speech_model_saves_then_runs_restart_parachute_and_the_same_one_does_nothing(current):
    ctl, restarts = FakeController(), []
    ctl.cfg.stt.model = current  # whatever the effective config says (S1d may change the default)
    menubar.set_model(ctl, current, lambda: restarts.append(1))
    assert ctl.calls == restarts == [] and not settings.PATH.exists()
    other = next(m for m in menubar.MODELS if m != current)
    menubar.set_model(ctl, other, lambda: restarts.append(ctl.calls[-1]))  # the Restart Parachute action, after the save
    assert restarts == [("apply", {"stt.model": other})] and ctl.cfg.stt.model == other


@pytest.mark.parametrize("left, needs, row", [
    (1, ["Accessibility"], ("Setup needed", "Parachute can't open Skydive yet", "orange")),
    (2, ["Microphone", "keyboard helper"], ("Setup needed", "Parachute can't hear you yet", "orange")),
    (1, ["keyboard helper"], ("Setup needed", "Typed delivery needs the keyboard helper", "orange")),
])
def test_setup_needed_shows_finish_setup_hides_usage_and_dims_pause(left, needs, row, tmp_path):
    ctl = FakeController()
    v = menubar.view(ctl.status(), ctl.cfg, ledger.report(str(tmp_path / "none.jsonl"), NOW), NOW,
                     FakeSetup(needs, left=left))
    assert v["status"] == row and v["dimmed"] is True
    assert v["setup"] == ("Finish Setup…", f"{left} step{'s' if left > 1 else ''} left")
    assert v["head"] is v["today"] is v["week"] is None


def test_change_writes_settings_then_tells_the_controller():
    ctl = FakeController()
    menubar.change(ctl, "skydive.reply_linger_s", 20)
    menubar.change(ctl, "paused", True)
    assert json.loads(settings.PATH.read_text()) == {"skydive.reply_linger_s": 20, "paused": True}
    assert ctl.applied == 2 and ctl.cfg.skydive.reply_linger_s == 20.0
    with pytest.raises(ValueError):
        menubar.change(ctl, "wake.word", "")
    assert ctl.applied == 2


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


def test_debug_logging_sets_the_setting_live_and_logs_one_fixed_line(capsys):
    ctl = FakeController()
    menubar.set_debug(ctl, True)
    assert (ctl.calls, ctl.cfg.log.debug) == ([("apply", {"log.debug": True})], True)  # saved, applied, no restart
    assert capsys.readouterr().out.splitlines()[-1] == "parachute: debug logging on (the log now records what you say)"
    menubar.set_debug(ctl, False)
    assert (ctl.calls[-1], ctl.cfg.log.debug, settings.load()) == (("apply", {"log.debug": False}), False,
                                                                    {"log.debug": False})
    assert capsys.readouterr().out == "parachute: debug logging off\n"
    assert menubar.DEBUG_LABEL == "Debug logging (records what you say)"


LIVE_ITEMS = {  # the menu action each live item runs -> what it saves
    "stop phrases": (lambda ctl: menubar.set_stop_phrases(ctl, "stop, hold on"),
                     {"wake.stop_phrases": ["stop", "hold on"]}),
    "English": (lambda ctl: menubar.change(ctl, "stt.language", "en"), {"stt.language": "en"}),
    "Detect automatically": (lambda ctl: menubar.change(ctl, "stt.language", ""), {"stt.language": ""}),
    "words": (lambda ctl: menubar.set_words(ctl, "  Jarvis. Figma, Linear. "), {"stt.initial_prompt": "Jarvis. Figma, Linear."}),
    "app names": (lambda ctl: menubar.change(ctl, "stt.app_vocab", True), {"stt.app_vocab": True}),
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
    login, team, job, waiting, approved = None, "ABCDE12345", None, False, False

    def __init__(self, needs=(), done=None, left=0, helper=None):
        self._needs, self.done, self.opened, self._left, self.helper = list(needs), done, [], left, helper
        self.sys = SimpleNamespace(open=lambda *args: self.opened.append(args))

    def needs(self):
        return self._needs

    def steps_left(self):
        return self._left

    def view(self):
        return {"install": "Install keyboard helper…" if self.helper is False else None,
                "uninstall": "Uninstall keyboard helper…" if self.helper else None, "login": None}


@pytest.mark.parametrize("status, title", [
    ({"state": "stopped", "last_error": "mic error"}, "Stopped: mic error. Choose Restart Parachute."),
    ({"state": "loading", "loading": "Loading speech model…"}, "Setup needed"),
    ({"state": "paused"}, "Setup needed"),
    ({"last_error": "focus lost", "last_error_ts": NOW - 1}, "Setup needed"),
])
def test_setup_needed_ranks_below_stopped_and_above_everything_else(status, title, tmp_path):
    ctl = FakeController(**status)
    v = menubar.view(ctl.status(), ctl.cfg, ledger.report(str(tmp_path / "none.jsonl"), NOW), NOW,
                     FakeSetup(["Accessibility", "keyboard helper"], left=2))
    assert v["status"][0] == title and (v["setup"] is None) == (status.get("state") == "stopped")


def test_nothing_missing_leaves_the_status_line_alone(tmp_path):
    ctl = FakeController()
    v = menubar.view(ctl.status(), ctl.cfg, ledger.report(str(tmp_path / "none.jsonl"), NOW), NOW, FakeSetup())
    assert v["status"] == ("Listening for “computah”", "Voice delivery · Parakeet v3", "green")
    assert v["setup"] is None and v["today"].startswith("Today\t0\t")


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

    def __init__(self, actions):
        self.actions, self.calls = list(actions), []

    def step(self):
        return self.actions[0] if self.actions else None

    def do(self, action):
        self.calls.append(("do", action))
        self.actions.pop(0)


def test_every_tick_calls_setup_step_and_do(monkeypatch):
    g = FakeGuide(["window"])
    g.done, g.switch_typed, g.steps = None, False, 0
    step = g.step
    g.step = lambda: setattr(g, "steps", g.steps + 1) or step()
    menubar.setup_tick(FakeController(), g, lambda: None)
    menubar.setup_tick(FakeController(), g, lambda: None)
    assert g.steps == 2 and g.calls == [("do", "window")]  # step() each tick; do() once for its action


def test_the_first_run_window_opens_once_through_setup_without_an_alert(monkeypatch):
    monkeypatch.setattr(menubar, "_alert", lambda *a, **k: pytest.fail("no alert: the setup window replaces them"))
    g = FakeGuide(["window"])
    for _ in range(3):
        menubar._guide(g)
    assert g.calls == [("do", "window")]


def test_couldnt_relaunch_asks_for_a_restart_below_stopped_only(tmp_path):
    s = FakeSetup(["keyboard helper"])
    s.restart_hint = True
    rep = ledger.report(str(tmp_path / "none.jsonl"), NOW)
    assert menubar.view(FakeController().status(), FakeController().cfg, rep, NOW, s)["status"][:3:2] == (
        "Restart Parachute to finish setup", "orange")
    stopped = FakeController(state="stopped", last_error="mic error")
    assert menubar.view(stopped.status(), stopped.cfg, rep, NOW, s)["status"][0].startswith("Stopped:")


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
    menubar._guide(g, lambda: quits.append(1))
    assert g.calls == [] and quits == []
    monkeypatch.setattr(menubar, "_modal", 0)
    menubar._guide(g, lambda: quits.append(1))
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
        ("Typed", "Parachute transcribes and types every command. Needs the keyboard helper."), True)
    assert menubar.typed_item(SimpleNamespace(team=None)) == (("Typed", "Parachute types it. Needs a signed build."),
                                                             False)
    assert menubar.DELIVERY["voice"] == (
        "Voice", "Skydive hears you after the chime. No install needed. Can be instant with the keyboard helper.")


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


def test_reset_all_settings_applies_config_toml_live(tmp_path):
    (tmp_path / "config.toml").write_text("[guard]\nenabled = false\n")
    ctl = FakeController()
    menubar.change(ctl, "paused", True)
    menubar.change(ctl, "skydive.prewarm", True)
    assert menubar.reset_settings(ctl, tmp_path / "config.toml") is False
    assert not settings.PATH.exists() and ctl.calls[-1] == ("apply", {})  # applied: "paused" is off again
    assert ctl.cfg.skydive.prewarm is False


USAGE = {"window": "weekly", "used_pct": 10, "resets": "Tue 9:03 AM", "seen_at": NOW - 60}


def test_skydive_usage_line_says_whats_left_as_skydive_showed_it():
    assert menubar.usage_line(None, NOW) is None  # never seen: the row hides
    assert menubar.usage_line(USAGE, NOW) == "Skydive: 90% of weekly limit left · resets Tue 9:03 AM"
    daily = {"window": "daily", "used_pct": 85, "resets": None, "seen_at": NOW}
    assert menubar.usage_line(daily, NOW) == "Skydive: 15% of daily limit left"  # no reset time seen
    assert menubar.usage_line({**USAGE, "seen_at": NOW - 3 * 3600}, NOW).endswith("resets Tue 9:03 AM (as of 3 h ago)")
    assert menubar.usage_line({**USAGE, "seen_at": NOW - 3600}, NOW).endswith("AM")  # an hour old is still fresh
    assert menubar.usage_line({**USAGE, "seen_at": NOW - 2 * 86400 - 5}, NOW).endswith("(as of 2 d ago)")
    assert (menubar._ago(45 * 60), menubar._ago(3 * 3600 + 59), menubar._ago(2 * 86400)) == ("45 min", "3 h", "2 d")
    assert menubar.usage_line({**USAGE, "used_pct": 0}, NOW).startswith("Skydive: 100% of weekly limit left")
    assert menubar.usage_line({**USAGE, "used_pct": 100}, NOW).startswith("Skydive: 0% of weekly limit left")


def test_the_menu_shows_skydives_usage_under_the_table_once_seen(tmp_path):
    ctl, rep = FakeController(), ledger.report(str(tmp_path / "none.jsonl"), NOW)
    assert menubar.view(ctl.status(), ctl.cfg, rep, NOW)["usage"] is None
    status = {**ctl.status(), "usage": USAGE}
    assert menubar.view(status, ctl.cfg, rep, NOW)["usage"] == "Skydive: 90% of weekly limit left · resets Tue 9:03 AM"
