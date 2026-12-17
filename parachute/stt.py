"""Local speech-to-text with Whisper large-v3-turbo via mlx-whisper. OWNER: task T2."""
import time
from pathlib import Path

import mlx_whisper
import numpy as np
from huggingface_hub import snapshot_download
from huggingface_hub.errors import HFValidationError, LocalEntryNotFoundError
from mlx_whisper.tokenizer import get_tokenizer

from parachute.config import Stt, debug

APP_DIRS = ("/Applications", "~/Applications")
# Whisper keeps only the LAST 223 prompt tokens (n_text_ctx // 2 - 1), so a longer prompt would
# silently drop the configured words at its start (about 740 chars on the dev Mac).
# shortcut: names are cut alphabetically past the cap; rank by launch count if late-alphabet apps matter.
PROMPT_CAP_TOKENS = 223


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
    """The menu's status while Transcriber.warm() runs. mlx-whisper downloads a repo id that isn't a local folder
    and isn't in the Hugging Face cache yet."""
    if not Path(model).expanduser().exists():
        try:
            snapshot_download(model, local_files_only=True, cache_dir=cache_dir)
        except (LocalEntryNotFoundError, HFValidationError):
            return "Downloading speech model (about 1.6 GB)…"
    return "Loading speech model…"


class Transcriber:
    def __init__(self, cfg: Stt, wake_word: str = ""):
        self.cfg, self.wake_word = cfg, wake_word  # cfg is live (menu bar settings); the wake word is the running one
        self._prompt_key = None
        self.prompt = self._prompt()

    def _prompt(self) -> str:
        """build_prompt, rebuilt only when the menu changes initial_prompt or app_vocab."""
        key = (self.cfg.initial_prompt, self.cfg.app_vocab)
        if key != self._prompt_key:
            self._prompt_key, self.prompt = key, build_prompt(self.cfg, self.wake_word)
        return self.prompt

    def warm(self) -> None:
        """Load (and on first run download) the model so the first command isn't slow."""
        self.transcribe(np.zeros(16000, np.float32))

    def transcribe(self, audio: np.ndarray) -> str:
        """16 kHz mono float32 audio -> stripped text."""
        # mlx-whisper caches the loaded model per repo, so repeated calls don't reload weights.
        t0 = time.monotonic()
        result = mlx_whisper.transcribe(
            audio.astype(np.float32, copy=False),
            path_or_hf_repo=self.cfg.model,
            initial_prompt=self._prompt() or None,
            language=self.cfg.language or None,  # "" = auto-detect
            condition_on_previous_text=False,  # one-shot clips: no window may be primed by an earlier guess
        )
        text = result["text"].strip()
        debug(lambda: f"whisper: {text!r} (language {result.get('language')}, {time.monotonic() - t0:.2f} s, "
                      f"{len(audio) / 16000:.2f} s of audio)")
        return text
