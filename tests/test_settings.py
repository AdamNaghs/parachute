import json

import pytest

from parachute import settings
from parachute.config import Config


@pytest.fixture(autouse=True)
def tmp_settings(tmp_path, monkeypatch):
    """Tests never read or write the real ~/.parachute/settings.json."""
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")


def test_tests_never_use_the_real_settings_file(tmp_path):
    assert tmp_path in settings.PATH.parents


def test_save_load_and_apply(tmp_path):
    for key, value in [("skydive.busy_wake", "queue"), ("skydive.prewarm", True), ("skydive.reply_linger_s", 20),
                       ("wake.word", "hey jarvis"), ("paused", True)]:
        settings.save(key, value)
    (tmp_path / "keep.txt").write_text("")
    cfg = Config()
    assert settings.apply_overrides(cfg) == settings.load() == {
        "skydive.busy_wake": "queue", "skydive.prewarm": True, "skydive.reply_linger_s": 20,
        "wake.word": "hey jarvis", "paused": True}
    assert (cfg.skydive.busy_wake, cfg.skydive.prewarm, cfg.wake.word) == ("queue", True, "hey jarvis")
    assert cfg.skydive.reply_linger_s == 20.0 and isinstance(cfg.skydive.reply_linger_s, float)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["keep.txt", "settings.json"]  # no temp file left


@pytest.mark.parametrize("key, value", [
    ("stt.model", "x"), ("log.ledger", "/tmp/x"), ("skydive.busy_wake", "loud"), ("skydive.prewarm", 1),
    ("skydive.mic_while_busy", "yes"), ("skydive.mic_while_busy", True), ("skydive.mic_while_busy", "ON"),
    ("skydive.reply_linger_s", 7), ("skydive.reply_linger_s", False), ("skydive.reply_linger_s", "10"),
    ("wake.word", ""), ("wake.word", "   "), ("wake.word", "a" * 21), ("wake.word", "hey-computer"),
    ("wake.word", 5), ("paused", "yes")])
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
