"""The Settings window's pure parts only: TABS, values() and helpers. Never build an NSWindow or any view here."""
import json
from types import SimpleNamespace

import pytest

from parachute import ledger, menubar, settings
from parachute import settings_window as sw
from parachute.config import Config
from parachute.setup import LOGIN_ENABLED


@pytest.fixture(autouse=True)
def tmp_settings(tmp_path, monkeypatch):
    """Tests never read or write the real ~/.parachute/settings.json."""
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")


def test_tests_never_use_the_real_settings_file(tmp_path):
    assert tmp_path in settings.PATH.parents


NOW = 1_000_000.0
PARAKEET, WHISPER = "mlx-community/parakeet-tdt-0.6b-v3", "mlx-community/whisper-large-v3-turbo"


def fake_setup(**kw):
    s = SimpleNamespace(**{"login": LOGIN_ENABLED, "team": "ABCDE12345", "job": None, "waiting": False,
                           "approved": False, "helper": False, **kw})
    s.view = lambda: {"install": "Install keyboard helper…" if s.helper is False and not s.job else None,
                      "uninstall": "Uninstall keyboard helper…" if s.helper and not s.job else None}
    return s


def report(tmp_path, events=()):
    path = tmp_path / "l.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    return ledger.report(str(path), NOW)


def test_five_tabs_in_the_mockups_order():
    assert [t[0] for t in sw.TABS] == ["General", "Wake Word", "Speech", "Skydive", "Advanced"]


def test_every_setting_control_writes_a_whitelisted_key_with_the_values_it_offers():
    for kind, key, _, _ in sw.rows():
        if kind in ("switch", "popup", "segment", "models", "text", "tokens") and "." in key:
            assert key in settings.VALID, key
        if kind in ("popup", "segment"):
            assert all(settings.VALID[key](value) for value, _ in sw.OPTIONS[key]), key
    for key, values in settings.TIMINGS.items():  # timing popups offer exactly settings.TIMINGS
        assert [v for v, _ in sw.OPTIONS[key]] == list(values)
    assert [label for _, label in sw.OPTIONS["capture.end_silence_s"]] == ["0.5 s", "0.8 s", "1.2 s", "1.6 s"]
    assert ("switch", "log.debug", "Debug logging (records what you say)", None) in sw.rows()


def test_values_for_the_defaults(tmp_path):
    v = sw.values(Config(), {"state": "idle"}, fake_setup(), report(tmp_path))
    assert v["disabled"] == {"uninstall"}
    assert {k: v[k] for k in ("login", "paused", "skydive.delivery", "stt.model", "stt.language", "stt.app_vocab",
                              "skydive.mic_while_busy", "skydive.busy_wake", "skydive.prewarm", "guard.enabled",
                              "log.debug", "capture.end_silence_s", "capture.followup_wait_s",
                              "skydive.done_grace_s", "skydive.reply_linger_s", "wake.word")} == {
        "login": True, "paused": False, "skydive.delivery": 0, "stt.language": 0,
        "stt.model": list(menubar.MODELS).index(Config().stt.model),  # the effective default, whichever it is
        "stt.app_vocab": False, "skydive.mic_while_busy": False, "skydive.busy_wake": 0, "skydive.prewarm": False,
        "guard.enabled": True, "log.debug": False, "capture.end_silence_s": 1, "capture.followup_wait_s": 1,
        "skydive.done_grace_s": 1, "skydive.reply_linger_s": 2, "wake.word": "computah"}
    assert v["wake.aliases"] == Config().wake.aliases and v["wake.stop_phrases"] == Config().wake.stop_phrases
    assert v["stt.initial_prompt"] == ["Computah", "Skydive", "Safari", "Brave", "Finder", "Slack", "Gmail"]
    assert v["delivery_note"].startswith("Say “Computah”, wait for the chime, then speak.")
    assert (v["language_note"], v["helper"]) == ("", "Not installed")


def test_values_follow_the_settings_and_grey_out_what_doesnt_apply(tmp_path):
    cfg = Config()
    cfg.skydive.mic_while_busy, cfg.skydive.delivery, cfg.stt.model = "on", "text", PARAKEET
    cfg.capture.end_silence_s, cfg.wake.word = 1.0, "hey mac"  # 1.0: a config.toml value the popup doesn't offer
    v = sw.values(cfg, {"state": "paused"}, fake_setup(login=None, team=None, helper=True), report(tmp_path),
                  supports_language=False)
    assert (v["skydive.mic_while_busy"], v["skydive.delivery"], v["stt.model"], v["paused"]) == (True, 1, 0, True)
    assert v["capture.end_silence_s"] == -1 and v["login"] is False
    assert v["stt.language"] == 1
    assert v["language_note"] == "Parakeet picks the language by itself (English and 24 European languages)"
    assert v["disabled"] == {"login", "stt.language", "skydive.busy_wake", "skydive.delivery=text", "install"}
    assert v["delivery_note"].startswith("Say “Hey mac”") and v["helper"] == "Installed"


@pytest.mark.parametrize("state, text", [
    ({"job": "install"}, "Installing…"), ({"job": "uninstall"}, "Uninstalling…"),
    ({"waiting": True}, "Waiting for you to approve the driver"),
    ({"waiting": True, "approved": True}, "Driver approved: Install… finishes it"),
    ({"helper": True}, "Installed"), ({"helper": None}, "Not checked"), ({}, "Not installed"),
    ({"team": None}, "Not installed (needs a signed build)"),
])
def test_keyboard_helper_status(state, text):
    assert sw.helper_status(fake_setup(**{"helper": False, **state})) == text


def test_install_and_uninstall_buttons_follow_the_helper(tmp_path):
    rep = report(tmp_path)
    assert {"install", "uninstall"} & sw.values(Config(), {"state": "idle"}, fake_setup(helper=False), rep)[
        "disabled"] == {"uninstall"}
    assert {"install", "uninstall"} & sw.values(Config(), {"state": "idle"}, fake_setup(helper=True), rep)[
        "disabled"] == {"install"}
    assert {"install", "uninstall"} <= sw.values(Config(), {"state": "idle"}, fake_setup(job="install"), rep)[
        "disabled"]


def test_this_week_bars_come_from_the_ledger_on_one_scale(tmp_path):
    rep = report(tmp_path, [{"ts": NOW - 1, "event": "command"}] * 23 + [
        {"ts": NOW - 2 * 86400, "event": "session_end", "open_s": 2820, "skydive_mic_s": 0, "billed_s": 360}])
    assert sw.week_bars(rep) == [("Saved", 1.0, "41 min", "green"), ("Billed", 6 / 41, "6 min", "orange"),
                                 ("Commands", 23 / 41, "23", "blue")]
    assert [f for _, f, _, _ in sw.week_bars(report(tmp_path))] == [0, 0, 0]  # an empty week: no division by zero


def test_words_to_recognize_round_trip():
    words = sw.prompt_words("Computah. Skydive, Safari; Brave.")
    assert words == ["Computah", "Skydive", "Safari", "Brave"]
    assert sw.words_prompt(words) == "Computah, Skydive, Safari, Brave"
    assert sw.prompt_words(sw.words_prompt(words)) == words and sw.prompt_words("") == []


def test_mic_while_busy_switch_writes_on_or_off_and_others_write_booleans():
    assert (sw.switch_value("skydive.mic_while_busy", True), sw.switch_value("skydive.mic_while_busy", False)) == (
        "on", "off")
    assert sw.switch_value("guard.enabled", False) is False
    for kind, key, _, _ in sw.rows():
        if kind == "switch" and "." in key:
            assert settings.VALID[key](sw.switch_value(key, True)) and settings.VALID[key](sw.switch_value(key, False))


def test_the_selected_model_card_follows_the_effective_config(tmp_path):
    assert list(menubar.MODELS) == [PARAKEET, WHISPER]  # cards in this order, Parakeet's with the Default badge
    for i, model in enumerate(menubar.MODELS):
        cfg = Config()
        cfg.stt.model = model
        assert sw.values(cfg, {"state": "idle"}, fake_setup(), report(tmp_path))["stt.model"] == i
