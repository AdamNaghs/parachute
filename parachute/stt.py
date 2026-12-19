"""Local speech-to-text: Whisper large-v3-turbo (mlx-whisper) or Parakeet TDT 0.6B v3 (parakeet-mlx), chosen by
stt.model. OWNER: task T2."""
import contextlib
import re
import sys
import threading
import time
import types
from pathlib import Path


def _stub_timestamp_deps() -> None:
    """The app doesn't ship numba (with llvmlite) or scipy (~210 MB): only mlx_whisper/timing.py uses them, for word
    timestamps Parachute never asks for, but mlx_whisper/transcribe.py imports it at load. So stand-ins, if missing:
    numba.jit as a no-op decorator and an empty scipy.signal.
    shortcut: word timestamps would run in pure Python (or fail on scipy.signal.medfilt) if ever enabled; drop the
    stub if Parachute starts using word_timestamps."""
    try:
        import numba  # noqa: F401
    except ImportError:
        numba = sys.modules["numba"] = types.ModuleType("numba")
        numba.jit = lambda *args, **kwargs: args[0] if args and callable(args[0]) else (lambda fn: fn)
    try:
        import scipy.signal  # noqa: F401
    except ImportError:
        scipy = sys.modules["scipy"] = types.ModuleType("scipy")
        scipy.signal = sys.modules["scipy.signal"] = types.ModuleType("scipy.signal")


_stub_timestamp_deps()

import mlx_whisper  # noqa: E402 (after the stub)
import numpy as np
from mlx_whisper.tokenizer import get_tokenizer

from parachute.config import Stt, debug
from parachute.models import cached, model_dir

APP_DIRS = ("/Applications", "~/Applications")
# Whisper keeps only the LAST 223 prompt tokens (n_text_ctx // 2 - 1), so a longer prompt would
# silently drop the configured words at its start (about 740 chars on the dev Mac).
# shortcut: names are cut alphabetically past the cap; rank by launch count if late-alphabet apps matter.
PROMPT_CAP_TOKENS = 223
# Parakeet: log-prob bonus per boosted word, once per hypothesis. L1b: at 4.0 (parakeet-mlx's example) app names beat
# the wake word's 2.0 and were bought from speech-like noise before it ("Slack brave computer.": 33 of 36 babble
# clips); at 2.0 none were, with WER 1.4% (was 1.6%) on the accent set.
BOOST = 2.0
# The wake word and its aliases: one bonus between them. L1 measured "Computah" + noise: at 4.0 (each alias once) it
# decoded "Compute ah, computer brave.com", a command; at 2.0 nothing but bare wakes.
WAKE_BOOST = 2.0
SIZES = {"parakeet": "about 2.5 GB", "whisper": "about 1.6 GB"}  # what the first run downloads
NAMES = {"parakeet": "Parakeet v3", "whisper": "Whisper"}  # as the Speech Model menu says them
# nvidia/parakeet-tdt-0.6b-v3 model card: English and 24 European languages, detected by the model itself
PARAKEET_LANGUAGES = {"en", "es", "fr", "de", "bg", "hr", "cs", "da", "nl", "et", "fi", "el", "hu", "it", "lv", "lt",
                      "mt", "pl", "pt", "ro", "sk", "sl", "sv", "ru", "uk"}


def backend(model: str) -> str:
    """"parakeet" for a Parakeet repo or folder, else "whisper"."""
    return "parakeet" if "parakeet" in model.lower() else "whisper"


def download_error(model: str) -> str:
    """The menu's error when the first-use download fails: names the model, points at the other one. Fixed text,
    at most 60 chars (the menu's Stopped line cuts there): never the exception's text, which may hold paths."""
    other = "whisper" if backend(model) == "parakeet" else "parakeet"
    return f"Couldn't download {NAMES[backend(model)]}: pick {NAMES[other]} in Speech Model"


def boost_words(prompt: str, aliases=()) -> list[str]:
    """Parakeet has no prompt: it boosts the same words Whisper's prompt holds (the wake word, initial_prompt, app
    names), plus the wake word's aliases. Lowercase phrases, in order, no repeats. (L1 measured dropping the wake word
    and aliases: no loops either, but a bare "Computah" in noise passed the wake check 8/36 times instead of 26/36.)"""
    out = [w.strip().lower() for w in [*re.split(r"[.,;:!?]+", prompt), *aliases]]
    return list(dict.fromkeys(w for w in out if w))


def once_words(weights: dict[str, float], shared=()):
    """parakeet_mlx.boost.words, but each word earns its bonus at most once per hypothesis, and the words in shared
    (the wake word and its aliases) earn one bonus between them. boost.words pays every time a word completes, so
    beam search was rewarded for "computah computah…" or "brave brave…" (L1: 32 wake words were typed). State: (trie
    nodes, after a word char, keys already paid); a word's key is itself, or "wake" for the shared ones."""
    import unicodedata

    from parakeet_mlx.boost import Machine
    key = {w: ("\0wake" if w in shared else w) for w in weights}
    children, ends, pots = {}, {}, {}  # (node, char) -> node; end node -> (key, weight); node -> [(key, potential)]
    for word, weight in weights.items():
        node = 0
        for depth, char in enumerate(word, start=1):
            node = children.setdefault((node, char), len(children) + 1)
            pots.setdefault(node, []).append((key[word], weight * depth / len(word)))
        ends[node] = (key[word], weight)

    def due(nodes, paid) -> dict:  # the keys of words ending at nodes, not paid yet: their best weight
        out = {}
        for n in nodes:
            if n in ends and ends[n][0] not in paid:
                out[ends[n][0]] = max(out.get(ends[n][0], 0.0), ends[n][1])
        return out

    def step(state, char):
        nodes, after_word, paid = state
        is_word = unicodedata.category(char)[0] in "LMN" and unicodedata.east_asian_width(char) not in "WFH"
        weight = 0.0
        if not (after_word and is_word):  # a word boundary: words ending here are paid, once
            done = due(nodes, paid)
            weight, paid, nodes = sum(done.values(), 0.0), paid | frozenset(done), nodes | {0}
        return (frozenset(children[(n, char)] for n in nodes if (n, char) in children), is_word, paid), weight

    def potential(state):  # partial credit only toward words not yet paid
        return max((p for n in state[0] for k, p in pots.get(n, ()) if k not in state[2]), default=0.0)

    def at_end(state):
        return sum(due(state[0], state[2]).values(), 0.0)

    return Machine((frozenset(), False, frozenset()), step, potential, at_end)


def _tokens(text: str) -> int:
    return len(get_tokenizer(True).encode(" " + text))  # mlx-whisper encodes the prompt the same way


def build_prompt(cfg: Stt, wake_word: str = "") -> str:
    """"<Wake word>. " unless cfg.initial_prompt has it (so Whisper spells a new wake word right), cfg.initial_prompt,
    then (if cfg.app_vocab) installed app names, sorted, within Whisper's prompt window."""
    base = cfg.initial_prompt
    if wake_word.strip() and wake_word.strip().casefold() not in base.casefold():
        word = wake_word.strip()
        base = f"{word[0].upper()}{word[1:]}. {base}".strip()
    if not cfg.app_vocab:
        return base
    names = sorted({p.stem for d in APP_DIRS for p in Path(d).expanduser().glob("[!.]*.app")})
    kept: list[str] = []
    for name in names:
        if _tokens(f"{base} {', '.join([*kept, name])}") > PROMPT_CAP_TOKENS:
            break
        kept.append(name)
    return f"{base} {', '.join(kept)}".strip()


def load_message(model: str, cache_dir: str | None = None) -> str:
    """The menu's status while Transcriber.warm() runs: downloading unless every pinned file of the pinned revision
    is cached and none failed the last check."""
    if not cached(model, cache_dir):
        return f"Downloading speech model ({SIZES[backend(model)]})…"
    return "Loading speech model…"


class Transcriber:
    """stt.model is read once, here: a new model needs a restart (as a new wake word does), so a command is never
    transcribed on a half-loaded model and the old one's memory goes with the old process. language, initial_prompt
    and app_vocab stay live."""

    def __init__(self, cfg: Stt, wake_word: str = "", aliases=()):
        self.cfg, self.wake_word = cfg, wake_word  # cfg is live (menu bar settings); the wake word is the running one
        self.aliases = list(aliases)
        self.model, self.backend = cfg.model, backend(cfg.model)
        self.supports_language = self.backend == "whisper"  # Parakeet v3 detects the language itself: no parameter
        self._prompt_key = self._parakeet = self._decoding = self._path = None
        self.lock = threading.Lock()  # T1b: every model use (warm, batch, Parakeet's live stream) holds it
        self.last_used = time.monotonic()  # K1: updated inside self.lock on every model use
        if self.backend == "parakeet" and cfg.language and cfg.language not in PARAKEET_LANGUAGES:  # kept: no switch
            print(f"stt: Parakeet doesn't support language {cfg.language[:10]!r}; choose Whisper in Speech Model "
                  "for it", flush=True)
        self.prompt = self._prompt()

    def _prompt(self) -> str:
        """build_prompt, rebuilt only when the menu changes initial_prompt or app_vocab."""
        key = (self.cfg.initial_prompt, self.cfg.app_vocab)
        if key != self._prompt_key:
            self._prompt_key, self.prompt, self._decoding = key, build_prompt(self.cfg, self.wake_word), None
        return self.prompt

    def _model_path(self) -> str:
        """The pinned model's folder, every file checked (models.model_dir), once, before the first load: the loaders
        get this path, not the repo id, so nothing is resolved again after the check."""
        if self._path is None:
            self._path = str(model_dir(self.model))
        return self._path

    def warm(self) -> None:
        """Load (and on first run download) the model so the first command isn't slow."""
        self.transcribe(np.zeros(16000, np.float32))

    def transcribe(self, audio: np.ndarray) -> str:
        """16 kHz mono float32 audio -> stripped text."""
        t0 = time.monotonic()
        with self.lock:
            try:
                if self.backend == "parakeet":
                    text, language = self._parakeet_text(audio), "n/a"
                else:
                    # mlx-whisper caches the loaded model per repo, so repeated calls don't reload weights.
                    result = mlx_whisper.transcribe(
                        audio.astype(np.float32, copy=False),
                        path_or_hf_repo=self._model_path(),
                        initial_prompt=self._prompt() or None,
                        language=self.cfg.language or None,  # "" = auto-detect
                        condition_on_previous_text=False,  # one-shot clips: no window may be primed by an earlier guess
                    )
                    text, language = result["text"].strip(), result.get("language")
            finally:
                self.last_used = time.monotonic()
        debug(lambda: f"stt[{self.backend}]: {text!r} (language {language}, {time.monotonic() - t0:.2f} s, "
                      f"{len(audio) / 16000:.2f} s of audio)")
        return text

    @contextlib.contextmanager
    def stream(self):
        """T1b, Parakeet: its streaming decoder, for the live transcript; yields add(audio) -> (final, draft) text.
        The caller holds self.lock until it closes. keep_original_attention: parakeet-mlx's default switches the
        shared model's encoder to local attention until the stream closes; kept, the batch transcription (which
        types the command) always runs on the model as loaded. Decoded with the batch's own config (the L1 booster),
        passed by reference and never changed; the typed text still comes from the batch transcription."""
        import mlx.core as mx

        def text(tokens) -> str:
            return "".join(t.text for t in tokens).replace("<unk>", "")
        with self._load_parakeet().transcribe_stream(keep_original_attention=True,
                                                     decoding_config=self._parakeet_decoding()) as s:
            def add(audio: np.ndarray) -> tuple[str, str]:
                try:
                    s.add_audio(mx.array(audio.astype(np.float32, copy=False)))
                    return text(s.finalized_tokens), text(s.draft_tokens)
                finally:
                    self.last_used = time.monotonic()
            self.last_used = time.monotonic()
            try:
                yield types.SimpleNamespace(add=add)
            finally:
                self.last_used = time.monotonic()

    def _load_parakeet(self):
        from parakeet_mlx import from_pretrained
        if self._parakeet is None:
            model = from_pretrained(self._model_path())
            if model.preprocessor_config.sample_rate != 16000:
                raise RuntimeError(f"{self.model} expects {model.preprocessor_config.sample_rate} Hz audio, not 16 kHz")
            self._parakeet = model
        return self._parakeet

    def _parakeet_decoding(self):
        """The one decoding config (Beam + the L1 booster) for batch and stream; rebuilt when the prompt changes."""
        from parakeet_mlx import Beam, DecodingConfig, boost

        self._prompt()  # a menu change to initial_prompt or app_vocab clears _decoding
        if self._decoding is None:
            wake = {w.strip().lower() for w in [self.wake_word, *self.aliases]}
            weights = {w: WAKE_BOOST if w in wake else BOOST for w in boost_words(self.prompt, self.aliases)}
            self._decoding = DecodingConfig(decoding=Beam(booster=boost.lift(
                boost.prebind(str.lower, once_words(weights, wake)), self._load_parakeet().vocabulary)))
        return self._decoding

    def _parakeet_result(self, audio: np.ndarray):
        """In memory: parakeet-mlx's own transcribe() reads files through ffmpeg, which the app doesn't bundle."""
        import mlx.core as mx
        from parakeet_mlx.audio import get_logmel

        decoding = self._parakeet_decoding()
        # float32, as its own load_audio returns (a bfloat16 input breaks its STFT view)
        mel = get_logmel(mx.array(audio.astype(np.float32, copy=False)), self._parakeet.preprocessor_config)
        return self._parakeet.generate(mel, decoding_config=decoding)[0]

    def _parakeet_text(self, audio: np.ndarray) -> str:
        text = self._parakeet_result(audio).text
        return " ".join(text.replace("<unk>", " ").split())  # <unk>: a token it couldn't spell (seen on Aman)

    def timed_words(self, audio: np.ndarray) -> list[tuple[str, float, float]]:
        """S1, Parakeet: the words of audio with their start and end, in seconds from its first sample, from the
        batch decode (its token times; the live stream pauses in silence and decodes 0.5 s chunks only, so it may
        never reach a given point). Takes self.lock. Never logged."""
        with self.lock:
            try:
                tokens = [t for s in self._parakeet_result(audio).sentences for t in s.tokens]
            finally:
                self.last_used = time.monotonic()
        words: list[list] = []
        for t in tokens:
            piece = t.text.replace("<unk>", " ")  # a token it couldn't spell: a word break, as in _parakeet_text
            if piece[:1].isspace() or not words:  # a leading space starts a word; "p", "uter", "," continue it
                words.append([piece.strip(), t.start, t.end])
            else:
                words[-1][0] += piece.strip()
                words[-1][2] = t.end
        return [(w, start, end) for w, start, end in words if w]
