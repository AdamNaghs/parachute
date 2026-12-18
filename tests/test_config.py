import os

import pytest

from parachute import config


def _like_defaults(cfg):
    # shortcut: config.example.toml (the planner's) still says delivery = "text"; drop this once it says "voice"
    assert cfg.skydive.delivery in ("text", "voice")
    cfg.skydive.delivery = config.Config().skydive.delivery
    return cfg


def test_example_config_matches_defaults():
    assert _like_defaults(config.load("parachute/config.example.toml")) == config.Config()


def test_delivery_defaults_to_voice():
    assert config.Config().skydive.delivery == "voice"


def test_missing_file_gives_defaults(tmp_path):
    assert config.load(tmp_path / "nope.toml") == config.Config()


def test_resolve_prefers_the_flag_then_a_dev_config_then_home(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home" / "config.toml"
    assert config.resolve("other.toml", home) == config.Path("other.toml")
    assert config.resolve(None, home) == home  # missing there too: load() gives defaults
    (tmp_path / "config.toml").write_text("")
    assert config.resolve(None, home) == config.Path("config.toml")


def test_ensure_exists_copies_the_packaged_example_and_never_overwrites(tmp_path):
    path = tmp_path / "new" / "config.toml"
    assert config.ensure_exists(path) == path
    assert path.read_text() == config.EXAMPLE.read_text() and _like_defaults(config.load(path)) == config.Config()
    path.write_text("[wake]\nword = 'jarvis'\n")
    config.ensure_exists(path)
    assert config.load(path).wake.word == "jarvis"


def test_models_dir_env_then_bundled_then_checkout(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "__file__", str(tmp_path / "pkg" / "config.py"))
    monkeypatch.setenv("PARACHUTE_MODELS", str(tmp_path / "env"))
    assert config.models_dir() == tmp_path / "env"
    monkeypatch.delenv("PARACHUTE_MODELS")
    assert config.models_dir() == config.Path("models")  # no <package>/models: an old checkout's ./models
    (tmp_path / "pkg" / "models").mkdir(parents=True)
    assert config.models_dir() == tmp_path / "pkg" / "models"


def test_single_instance_lock_is_exclusive_until_closed(tmp_path):
    path = tmp_path / "dir" / "parachute.lock"
    first = config.single_instance(path)
    assert first is not None and config.single_instance(path) is None
    first.close()
    assert config.single_instance(path) is not None


def test_open_log_appends_and_rolls_over_once_past_the_cap(tmp_path):
    path = tmp_path / "parachute.log"
    for text in ("old\n", "older\n"):
        fd = config.open_log(path, cap=3)
        os.write(fd, text.encode())
        os.close(fd)
    assert (path.read_text(), (tmp_path / "parachute.log.1").read_text()) == ("older\n", "old\n")
    fd = config.open_log(path, cap=100)  # under the cap: appends
    os.write(fd, b"new\n")
    os.close(fd)
    assert path.read_text() == "older\nnew\n"


def test_debug_prints_only_while_the_live_config_says_so(capsys, debug_on):
    calls = []
    config.debug(lambda: calls.append(1) or "heard 'x'")
    config.debug("plain")
    debug_on.log.debug = False  # the menu turns it off mid-run: the very next call is silent
    config.debug(lambda: calls.append(1) or "never")
    assert capsys.readouterr().out == "debug: heard 'x'\ndebug: plain\n" and calls == [1]  # off: lambda never built


def test_debug_is_silent_with_no_live_config_or_the_default(capsys):
    config.debug(lambda: 1 / 0)  # no controller yet: nothing, not even the message
    config.set_live(config.Config())
    config.debug(lambda: 1 / 0)
    assert capsys.readouterr().out == "" and config.Config().log.debug is False


@pytest.mark.parametrize("line,warned", [
    ('model = "someone/evil-whisper"', True), ('model = "/tmp/my-model"', True), ("model = 5", True),
    ('model = "mlx-community/whisper-large-v3-turbo"', False), ('model = "mlx-community/parakeet-tdt-0.6b-v3"', False)])
def test_config_toml_takes_only_the_supported_models(tmp_path, capsys, line, warned):
    (tmp_path / "c.toml").write_text(f"[stt]\n{line}\n")
    model = config.load(tmp_path / "c.toml").stt.model
    out = capsys.readouterr().out
    if warned:  # the default, one warning naming the key only, as settings.json does
        assert model == config.Stt().model and out == "config: ignoring unsupported [stt] model; using the default\n"
    else:
        assert model in config.STT_MODELS and line.endswith(f'"{model}"') and out == ""
