"""Typed config loaded from config.toml. Unknown keys raise TypeError so typos fail loudly."""
import fcntl
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

HOME = Path("~/.parachute").expanduser()
HOME_CONFIG = HOME / "config.toml"
LOG = HOME / "parachute.log"
LOCK = HOME / "parachute.lock"
EXAMPLE = Path(__file__).parent / "config.example.toml"


@dataclass
class Wake:
    word: str = "computah"
    aliases: list[str] = field(default_factory=lambda: ["computer", "compute", "compute ah", "komputah", "computa"])
    stop_phrases: list[str] = field(default_factory=lambda: ["stop", "cancel", "never mind", "that's all", "done"])
    boost: float = 1.0
    threshold: float = 0.2


# The speech models settings.json (the menu) may choose: these exact strings only, never another repo or a path.
STT_MODELS = ("mlx-community/whisper-large-v3-turbo", "mlx-community/parakeet-tdt-0.6b-v3")


@dataclass
class Stt:
    model: str = "mlx-community/parakeet-tdt-0.6b-v3"  # or "mlx-community/whisper-large-v3-turbo" (STT_MODELS)
    language: str = "en"  # auto-detect costs a second encoder pass (~0.85 s)
    initial_prompt: str = "Skydive, Safari, Brave, Finder, Slack, Gmail."  # the wake word is added by stt.build_prompt
    app_vocab: bool = False  # append installed app names to initial_prompt; off: T8 measured WER 1.5% -> 4.1% with it on
    live_transcript: bool = False  # V1: the box below Skydive in Voice mode; Typed mode always shows it (this value is kept)


@dataclass
class Capture:
    lookback_s: float = 2.0
    end_silence_s: float = 0.8
    followup_wait_s: float = 5.0  # after a bare wake word's chime, wait this long for you to start speaking
    max_command_s: float = 15.0


@dataclass
class Skydive:
    delivery: str = "voice"  # voice: Skydive hears your command (no keyboard helper); text: typed via the helper
    end_action: str = "minimize_verified"
    idle_timeout_s: float = 8.0  # end if Skydive never looks busy this long after the command (trivial answers never do)
    done_grace_s: float = 3.0  # end this long after Skydive stops looking busy ('Working' or its on-screen agent cursor)
    reply_linger_s: float = 10.0  # if Skydive drew an answer or question on screen, keep it up this long so you can read it
    mic_while_busy: str = "off"  # "on" = Skydive's mic stays on while it works, so you just talk to add to the task; "off" = say the wake word first (then busy_wake applies)
    busy_wake: str = "listen"  # wake word while Skydive works: "listen" = turn on Skydive's mic so you talk to it; "queue" = send your command when it's done
    start_while_talking: bool = False  # S1: one-breath commands in Voice mode: Skydive's mic turns on once the wake word is confirmed; Parachute types the words it missed and presses Return
    prewarm: bool = False  # off until T6 focus guard + calibration: it opens Skydive before the speech model confirms the wake word


@dataclass
class Guard:
    enabled: bool = True
    silent_listen_s: float = 15.0


@dataclass
class Log:
    ledger: str = "~/.parachute/ledger.jsonl"
    debug: bool = False  # true: the log also records what the speech model heard and why each wake was accepted or rejected


@dataclass
class Config:
    wake: Wake = field(default_factory=Wake)
    stt: Stt = field(default_factory=Stt)
    capture: Capture = field(default_factory=Capture)
    skydive: Skydive = field(default_factory=Skydive)
    guard: Guard = field(default_factory=Guard)
    log: Log = field(default_factory=Log)


_live: "Config | None" = None  # the running config, mutated live by the menu: debug() reads it at every call


def set_live(cfg: "Config") -> None:
    global _live
    _live = cfg


def debug(msg) -> None:
    """One "debug: ..." log line, only while log.debug is on (the user's opt-in: it may hold what they said).
    msg may be a callable, so a disabled line costs one attribute check and builds no string."""
    if _live is not None and _live.log.debug:
        print("debug: " + (msg() if callable(msg) else msg), flush=True)


def load(path: str | Path = "config.toml") -> Config:
    path = Path(path)
    data = tomllib.loads(path.read_text()) if path.exists() else {}
    sections = {name: f.default_factory for name, f in Config.__dataclass_fields__.items()}
    unknown = data.keys() - sections.keys()
    if unknown:
        raise TypeError(f"unknown config sections: {sorted(unknown)}")
    cfg = Config(**{name: cls(**data.get(name, {})) for name, cls in sections.items()})
    if cfg.stt.model not in STT_MODELS:  # as settings.json: a swapped model picks what gets typed (SEC1 e)
        print("config: ignoring unsupported [stt] model; using the default", flush=True)  # never the value
        cfg.stt.model = Stt().model
    return cfg


def resolve(arg: str | None, home: Path = HOME_CONFIG) -> Path:
    """--config if given; else ./config.toml if it exists (a dev checkout); else ~/.parachute/config.toml (load()
    gives defaults while it's missing)."""
    if arg:
        return Path(arg)
    return Path("config.toml") if Path("config.toml").exists() else home


def ensure_exists(path: Path) -> Path:
    """Create `path` from the packaged config.example.toml unless it exists: never overwrites."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "x") as f:  # "x": fails if the file exists, even if it appeared just now
            f.write(EXAMPLE.read_text())
    except FileExistsError:
        pass
    return path


def models_dir() -> Path:
    """$PARACHUTE_MODELS; else <package>/models (bundled in the app; scripts/fetch_models.sh); else ./models (old
    checkouts)."""
    if env := os.environ.get("PARACHUTE_MODELS"):
        return Path(env)
    bundled = Path(__file__).parent / "models"
    return bundled if bundled.is_dir() else Path("models")


def single_instance(path: Path):
    """An exclusive flock on `path`, held while the returned file stays open (exec and exit release it); None if
    another parachute holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    return f


def open_log(path: Path, cap: int = 5 * 2**20) -> int:
    """An append fd for `path`. Over `cap` bytes, it first becomes path.1 (one rollover, the old .1 is dropped).
    shortcut: the size is checked at startup (and each restart) only; check per write if a run ever logs 5 MB."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > cap:
        os.replace(path, f"{path}.1")
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
