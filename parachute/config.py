"""Typed config loaded from config.toml. Unknown keys raise TypeError so typos fail loudly."""
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Wake:
    word: str = "computah"
    aliases: list[str] = field(default_factory=lambda: ["computer", "compute", "compute ah", "komputah", "computa"])
    stop_phrases: list[str] = field(default_factory=lambda: ["stop", "cancel", "never mind", "that's all", "done"])
    boost: float = 1.0
    threshold: float = 0.2


@dataclass
class Stt:
    model: str = "mlx-community/whisper-large-v3-turbo"
    language: str = "en"  # auto-detect costs a second encoder pass (~0.85 s)
    initial_prompt: str = "Computah. Skydive, Safari, Brave, Finder, Slack, Gmail."
    app_vocab: bool = False  # append installed app names to initial_prompt; off: T8 measured WER 1.5% -> 4.1% with it on


@dataclass
class Capture:
    lookback_s: float = 2.0
    end_silence_s: float = 0.8
    followup_wait_s: float = 5.0  # after a bare wake word's chime, wait this long for you to start speaking
    max_command_s: float = 15.0


@dataclass
class Skydive:
    delivery: str = "text"
    end_action: str = "minimize_verified"
    idle_timeout_s: float = 8.0  # end if Skydive never looks busy this long after the command (trivial answers never do)
    done_grace_s: float = 3.0  # end this long after Skydive stops looking busy ('Working' or its on-screen agent cursor)
    reply_linger_s: float = 10.0  # if Skydive drew an answer or question on screen, keep it up this long so you can read it
    mic_while_busy: str = "off"  # "on" = Skydive's mic stays on while it works, so you just talk to add to the task; "off" = say the wake word first (then busy_wake applies)
    busy_wake: str = "listen"  # wake word while Skydive works: "listen" = turn on Skydive's mic so you talk to it; "queue" = send your command when it's done
    prewarm: bool = False  # off until T6 focus guard + calibration: it opens Skydive before Whisper confirms the wake word


@dataclass
class Guard:
    enabled: bool = True
    silent_listen_s: float = 15.0


@dataclass
class Log:
    ledger: str = "~/.parachute/ledger.jsonl"


@dataclass
class Config:
    wake: Wake = field(default_factory=Wake)
    stt: Stt = field(default_factory=Stt)
    capture: Capture = field(default_factory=Capture)
    skydive: Skydive = field(default_factory=Skydive)
    guard: Guard = field(default_factory=Guard)
    log: Log = field(default_factory=Log)


def load(path: str | Path = "config.toml") -> Config:
    path = Path(path)
    data = tomllib.loads(path.read_text()) if path.exists() else {}
    sections = {name: f.default_factory for name, f in Config.__dataclass_fields__.items()}
    unknown = data.keys() - sections.keys()
    if unknown:
        raise TypeError(f"unknown config sections: {sorted(unknown)}")
    return Config(**{name: cls(**data.get(name, {})) for name, cls in sections.items()})
