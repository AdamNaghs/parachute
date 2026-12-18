"""Menu bar overrides in ~/.parachute/settings.json, merged over config.toml at load. OWNER: task T16.

config.toml stays the user's hand-edited file with comments: the GUI only ever writes this JSON file."""
import json
import os
import re
import tempfile
from pathlib import Path

from parachute.config import STT_MODELS

PATH = Path("~/.parachute/settings.json").expanduser()
PHRASE = r"[A-Za-z' ]{1,30}"  # one alias or stop phrase, after strip
TIMINGS = {  # the only values the menu offers
    "capture.end_silence_s": (0.5, 0.8, 1.2, 1.6),
    "capture.followup_wait_s": (3, 5, 8, 12),
    "skydive.done_grace_s": (1, 3, 5, 10),
    "skydive.reply_linger_s": (0, 5, 10, 20),
}


def _one_of(allowed):
    return lambda v: type(v) in (int, float) and v in allowed  # type(): bools are not numbers here


def _phrases(least: int):
    return lambda v: (type(v) is list and least <= len(v) <= 10
                      and all(isinstance(s, str) and re.fullmatch(PHRASE, s.strip()) for s in v)
                      and len({s.strip().casefold() for s in v}) == len(v))


def _bool(v) -> bool:
    return isinstance(v, bool)


VALID = {
    "wake.word": lambda v: isinstance(v, str) and bool(re.fullmatch(r"[A-Za-z ]{1,20}", v) and v.strip()),
    "wake.aliases": _phrases(0),
    "wake.stop_phrases": _phrases(1),  # at least one, so "<word>, stop" keeps working
    "skydive.busy_wake": lambda v: v in ("listen", "queue"),
    "skydive.delivery": lambda v: v in ("voice", "text"),
    "skydive.mic_while_busy": lambda v: v in ("off", "on"),
    "skydive.prewarm": _bool,
    "skydive.start_while_talking": _bool,  # S1
    "stt.language": lambda v: v in ("en", ""),  # "" = detect automatically
    "stt.model": lambda v: type(v) is str and v in STT_MODELS,  # exact repo ids only: never a path or another repo
    "stt.initial_prompt": lambda v: isinstance(v, str) and len(v) <= 300 and v.isprintable(),  # no newlines
    "stt.app_vocab": _bool,
    "stt.live_transcript": _bool,  # T1: the live transcript box below Skydive
    "guard.enabled": _bool,
    "log.debug": _bool,  # debug: lines include transcripts; real booleans only
    "paused": _bool,
    **{key: _one_of(values) for key, values in TIMINGS.items()},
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
    save_many({key: value})


def save_many(changes: dict) -> None:
    """Validate every value, then write them all atomically (temp file + os.replace); nothing if any is bad.
    Other keys in the file are kept as they are."""
    for key, value in changes.items():
        if key not in VALID or not VALID[key](value):
            raise ValueError(f"bad value for setting {key}")  # the key only: values can be personal text
    PATH.parent.mkdir(parents=True, exist_ok=True)
    data = {**_read(), **changes}
    with tempfile.NamedTemporaryFile("w", dir=PATH.parent, suffix=".tmp", delete=False) as f:
        json.dump(data, f, indent=2)
    os.replace(f.name, PATH)


RESTART_KEYS = ("wake.word", "wake.aliases", "stt.model")  # read once at startup


def reset(cfg, defaults) -> bool:
    """Reset all settings: delete settings.json (nothing else) and put each value it overrode back to `defaults`
    (config.toml's, from config.load). True if one of them only takes effect after a restart."""
    gone = load()
    PATH.unlink(missing_ok=True)
    for key in gone:
        if "." in key:
            section, name = key.split(".")
            setattr(getattr(cfg, section), name, getattr(getattr(defaults, section), name))
    return any(key in RESTART_KEYS for key in gone)


def apply_overrides(cfg) -> dict:
    """Set cfg's <section>.<name> values from settings.json. Returns the overrides; 'paused' is the caller's."""
    overrides = load()
    for key, value in overrides.items():
        if "." in key:
            section, name = key.split(".")
            setattr(getattr(cfg, section), name, float(value) if type(value) is int else value)
    return overrides
