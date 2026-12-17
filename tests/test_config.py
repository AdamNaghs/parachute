from parachute import config


def test_example_config_matches_defaults():
    assert config.load("parachute/config.example.toml") == config.Config()


def test_missing_file_gives_defaults(tmp_path):
    assert config.load(tmp_path / "nope.toml") == config.Config()
