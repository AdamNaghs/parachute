"""Menu bar overrides in ~/.parachute/settings.json, merged over config.toml at load. OWNER: task T16.

config.toml stays the user's hand-edited file with comments: the GUI only ever writes this JSON file."""
import json
import os
import re
import tempfile
from pathlib import Path

PATH = Path("~/.parachute/settings.json").expanduser()

VALID = {
    "skydive.busy_wake": lambda v: v in ("listen", "queue"),
    "skydive.mic_while_busy": lambda v: v in ("off", "on"),
    "skydive.prewarm": lambda v: isinstance(v, bool),
    "skydive.reply_linger_s": lambda v: type(v) in (int, float) and v in (0, 5, 10, 20),  # type(): no bools
    "wake.word": lambda v: isinstance(v, str) and bool(re.fullmatch(r"[A-Za-z ]{1,20}", v) and v.strip()),
    "paused": lambda v: isinstance(v, bool),
}


def _read() -> dict:
    """The raw JSON object; {} plus a log line if the file is missing or bad."""
    try:
        data = json.loads(PATH.read_text())
    except FileNotFoundError:
        print(f"settings: no {PATH}, using config.toml as is", flush=True)
        return {}
    except (OSError, ValueError) as e:
        print(f"settings: ignoring unreadable {PATH}: {e}", flush=True)
        return {}
    if not isinstance(data, dict):
        print(f"settings: ignoring {PATH}: not a JSON object", flush=True)
        return {}
    return data


def load() -> dict:
    """The valid overrides only. Bad or unknown keys are dropped with a log line."""
    out = {}
    for key, value in _read().items():
        if key in VALID and VALID[key](value):
            out[key] = value
        else:
            print(f"settings: ignoring bad or unknown setting {key!r}", flush=True)
    return out


def save(key: str, value) -> None:
    """Validate, then write atomically (temp file + os.replace). Other keys in the file are kept as they are."""
    if key not in VALID or not VALID[key](value):
        raise ValueError(f"bad setting {key} = {value!r}")
    PATH.parent.mkdir(parents=True, exist_ok=True)
    data = {**_read(), key: value}
    with tempfile.NamedTemporaryFile("w", dir=PATH.parent, suffix=".tmp", delete=False) as f:
        json.dump(data, f, indent=2)
    os.replace(f.name, PATH)


def apply_overrides(cfg) -> dict:
    """Set cfg's skydive.* and wake.word values from settings.json. Returns the overrides; 'paused' is the caller's."""
    overrides = load()
    for key, value in overrides.items():
        if "." in key:
            section, name = key.split(".")
            setattr(getattr(cfg, section), name, float(value) if name == "reply_linger_s" else value)
    return overrides
