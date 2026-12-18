import json

import pytest

from parachute import config, settings
from parachute.config import STT_MODELS, Config


@pytest.fixture(autouse=True)
def tmp_settings(tmp_path, monkeypatch):
    """Tests never read or write the real ~/.parachute/settings.json."""
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")


def test_tests_never_use_the_real_settings_file(tmp_path):
    assert tmp_path in settings.PATH.parents


EVERY = {
    "wake.word": "hey jarvis", "wake.aliases": ["jarvis", "jarvi"], "wake.stop_phrases": ["that's it"],
    "skydive.busy_wake": "queue", "skydive.mic_while_busy": "on", "skydive.prewarm": True,
    "skydive.start_while_talking": True,
    "skydive.reply_linger_s": 20, "skydive.done_grace_s": 1, "capture.end_silence_s": 1.6,
    "capture.followup_wait_s": 12, "stt.language": "", "stt.initial_prompt": "Jarvis. Figma, Linear.",
    "stt.app_vocab": True, "stt.live_transcript": False, "guard.enabled": False, "log.debug": True, "paused": True,
}


def test_save_load_and_apply_every_section(tmp_path):
    for key, value in EVERY.items():
        settings.save(key, value)
    (tmp_path / "keep.txt").write_text("")
    cfg = Config()
    assert settings.apply_overrides(cfg) == settings.load() == EVERY
    for key, value in EVERY.items():
        if key != "paused":
            section, name = key.split(".")
            assert getattr(getattr(cfg, section), name) == value
    assert type(cfg.wake.aliases) is list and type(cfg.wake.stop_phrases) is list
    assert all(type(getattr(getattr(cfg, k.split(".")[0]), k.split(".")[1])) is float for k in settings.TIMINGS)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["keep.txt", "settings.json"]  # no temp file left


@pytest.mark.parametrize("key, value", [
    ("wake.aliases", []), ("wake.aliases", ["that's all", "  a b  "]), ("wake.stop_phrases", ["stop"]),
    ("wake.stop_phrases", [f"stop {c}" for c in "abcdefghij"]), ("capture.end_silence_s", 0.5),
    ("capture.followup_wait_s", 3.0), ("skydive.done_grace_s", 10), ("stt.language", "en"),
    ("stt.initial_prompt", ""), ("stt.initial_prompt", "x" * 300), ("stt.app_vocab", False),
    ("guard.enabled", True), ("stt.live_transcript", True), ("stt.live_transcript", False),
    ("skydive.start_while_talking", True), ("skydive.start_while_talking", False)])
def test_new_keys_accept_good_values(key, value):
    settings.save(key, value)
    assert settings.load() == {key: value}


@pytest.mark.parametrize("key, value", [
    ("wake.aliases", "computer"), ("wake.aliases", ["ok", "OK"]), ("wake.aliases", ["hey-you"]),
    ("wake.aliases", ["a" * 31]), ("wake.aliases", ["  "]), ("wake.aliases", [f"x {c}" for c in "abcdefghijk"]),
    ("wake.aliases", [1]), ("wake.stop_phrases", []), ("wake.stop_phrases", None),
    ("capture.end_silence_s", 1.0), ("capture.end_silence_s", True), ("capture.followup_wait_s", "5"),
    ("capture.followup_wait_s", 4), ("skydive.done_grace_s", True), ("skydive.done_grace_s", 2),
    ("stt.language", "fr"), ("stt.language", None), ("stt.initial_prompt", "two\nlines"),
    ("stt.initial_prompt", "x" * 301), ("stt.initial_prompt", 5), ("stt.app_vocab", 1), ("guard.enabled", "on"),
    ("stt.live_transcript", 1), ("stt.live_transcript", "on"), ("stt.live_transcript", None),
    ("skydive.start_while_talking", 1), ("skydive.start_while_talking", "on"),
    ("stt.model", "x"), ("stt.model", "/tmp/evil"), ("stt.model", "mlx-community/whisper-large-v3-turbo-q4"),
    ("stt.model", "MLX-community/parakeet-tdt-0.6b-v3"), ("stt.model", "mlx-community/parakeet-tdt-0.6b-v3 "),
    ("stt.model", ["mlx-community/parakeet-tdt-0.6b-v3"]), ("stt.model", None), ("log.ledger", "/tmp/x"), ("skydive.busy_wake", "loud"), ("skydive.prewarm", 1),
    ("skydive.mic_while_busy", "yes"), ("skydive.mic_while_busy", True), ("skydive.mic_while_busy", "ON"),
    ("skydive.reply_linger_s", 7), ("skydive.reply_linger_s", False), ("skydive.reply_linger_s", "10"),
    ("wake.word", ""), ("wake.word", "   "), ("wake.word", "a" * 21), ("wake.word", "hey-computer"),
    ("wake.word", 5), ("paused", "yes"), ("skydive.delivery", "typed"), ("skydive.delivery", "Voice"),
    ("skydive.delivery", True)])
def test_save_rejects_bad_keys_and_values(key, value):
    with pytest.raises(ValueError):
        settings.save(key, value)
    assert not settings.PATH.exists()


@pytest.mark.parametrize("value", ["on", "off"])
def test_mic_while_busy_accepts_on_and_off(value):
    settings.save("skydive.mic_while_busy", value)
    cfg = Config()
    cfg.skydive.mic_while_busy = "unset"
    assert settings.apply_overrides(cfg) == {"skydive.mic_while_busy": value}
    assert cfg.skydive.mic_while_busy == value


def test_bad_new_values_in_the_file_are_dropped(capsys):
    settings.PATH.write_text(json.dumps({"wake.aliases": ["ok", "ok"], "capture.end_silence_s": True,
                                         "stt.initial_prompt": "a\tb", "guard.enabled": True}))
    assert settings.load() == {"guard.enabled": True}
    out = capsys.readouterr().out
    assert out.count("settings: ignoring") == 3 and "a\tb" not in out and "'ok'" not in out  # keys only


@pytest.mark.parametrize("value", [True, False])
def test_log_debug_accepts_real_booleans(value):
    settings.save("log.debug", value)
    cfg = Config()
    assert settings.apply_overrides(cfg) == {"log.debug": value} and cfg.log.debug is value


@pytest.mark.parametrize("value", ["yes", 1, None])
def test_log_debug_rejects_and_drops_anything_but_a_boolean(value, capsys):
    with pytest.raises(ValueError):
        settings.save("log.debug", value)
    settings.PATH.write_text(json.dumps({"log.debug": value}))
    cfg = Config()
    assert settings.apply_overrides(cfg) == {} and cfg.log.debug is False
    assert capsys.readouterr().out == "settings: ignoring bad or unknown setting 'log.debug'\n"


def test_save_many_writes_nothing_if_any_value_is_bad():
    with pytest.raises(ValueError):
        settings.save_many({"wake.word": "jarvis", "wake.aliases": ["bad-alias"]})
    assert not settings.PATH.exists()


def test_save_keeps_other_keys_in_the_file():
    settings.PATH.write_text(json.dumps({"future.key": 1, "paused": True}))
    settings.save("skydive.prewarm", False)
    assert json.loads(settings.PATH.read_text()) == {"future.key": 1, "paused": True, "skydive.prewarm": False}


@pytest.mark.parametrize("text", ["not json", "[1, 2]", "null", '"x"', "\udcff"])
def test_bad_file_is_ignored_with_a_log_line(text, capsys):
    settings.PATH.write_text(text, errors="surrogateescape")
    cfg = Config()
    assert settings.apply_overrides(cfg) == {} and cfg == Config()
    assert "settings: ignoring" in capsys.readouterr().out


def test_bad_values_are_dropped_and_other_config_is_untouched(capsys):
    settings.PATH.write_text(json.dumps({"skydive.busy_wake": "loud", "skydive.prewarm": True, "stt.model": "x",
                                         "wake.word": "a" * 30, "skydive.mic_while_busy": "yes"}))
    cfg = Config()
    assert settings.apply_overrides(cfg) == {"skydive.prewarm": True}
    assert cfg.skydive.busy_wake == "listen" and cfg.skydive.mic_while_busy == "off"
    assert cfg.stt == Config().stt and cfg.wake == Config().wake
    assert capsys.readouterr().out.count("settings: ignoring") == 4


def test_missing_file_means_no_overrides(capsys):
    assert settings.load() == {}
    assert "settings: no " in capsys.readouterr().out


def test_delivery_accepts_voice_and_text_and_drops_anything_else(capsys):
    for value in ("voice", "text"):
        settings.save("skydive.delivery", value)
        assert settings.load() == {"skydive.delivery": value}
    settings.PATH.write_text(json.dumps({"skydive.delivery": "keyboard"}))
    assert settings.load() == {} and "ignoring bad or unknown setting 'skydive.delivery'" in capsys.readouterr().out


@pytest.mark.parametrize("model", STT_MODELS)
def test_stt_model_takes_exactly_the_two_offered_models(model):
    settings.save("stt.model", model)
    cfg = Config()
    assert settings.apply_overrides(cfg) == {"stt.model": model} and cfg.stt.model == model


def test_reset_removes_only_settings_json_and_puts_config_toml_values_back(tmp_path, monkeypatch):
    home = tmp_path / ".parachute"  # a tmp HOME: the real ~/.parachute is never touched
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(settings, "PATH", home / "settings.json")
    home.mkdir()
    (home / "config.toml").write_text("[skydive]\nprewarm = true\n")
    (home / "ledger.jsonl").write_text("{}\n")
    settings.save_many({"skydive.prewarm": False, "guard.enabled": False, "paused": True})
    cfg = config.load(home / "config.toml")
    settings.apply_overrides(cfg)
    assert settings.reset(cfg, config.load(home / "config.toml")) is False  # all of them apply live
    assert sorted(p.name for p in home.iterdir()) == ["config.toml", "ledger.jsonl"]
    assert (cfg.skydive.prewarm, cfg.guard.enabled) == (True, True)
    assert settings.reset(cfg, Config()) is False  # no settings.json: nothing to do


@pytest.mark.parametrize("key, value", [("wake.word", "jarvis"), ("wake.aliases", ["jarvis"])])
def test_reset_of_a_startup_only_setting_asks_for_a_restart(key, value):
    settings.save(key, value)
    cfg = Config()
    settings.apply_overrides(cfg)
    assert settings.reset(cfg, Config()) is True and cfg.wake == Config().wake
