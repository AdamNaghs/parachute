"""Local speech-to-text with Whisper large-v3-turbo via mlx-whisper. OWNER: task T2."""
from pathlib import Path

import mlx_whisper
import numpy as np
from mlx_whisper.tokenizer import get_tokenizer

from parachute.config import Stt

APP_DIRS = ("/Applications", "~/Applications")
# Whisper keeps only the LAST 223 prompt tokens (n_text_ctx // 2 - 1), so a longer prompt would
# silently drop the configured words at its start (about 740 chars on the dev Mac).
# shortcut: names are cut alphabetically past the cap; rank by launch count if late-alphabet apps matter.
PROMPT_CAP_TOKENS = 223


def _tokens(text: str) -> int:
    return len(get_tokenizer(True).encode(" " + text))  # mlx-whisper encodes the prompt the same way


def build_prompt(cfg: Stt) -> str:
    """cfg.initial_prompt, then (if cfg.app_vocab) installed app names, sorted, within Whisper's prompt window."""
    if not cfg.app_vocab:
        return cfg.initial_prompt
    names = sorted({p.stem for d in APP_DIRS for p in Path(d).expanduser().glob("[!.]*.app")})
    kept: list[str] = []
    for name in names:
        if _tokens(f"{cfg.initial_prompt} {', '.join([*kept, name])}") > PROMPT_CAP_TOKENS:
            break
        kept.append(name)
    return f"{cfg.initial_prompt} {', '.join(kept)}".strip()


class Transcriber:
    def __init__(self, cfg: Stt):
        self.cfg = cfg
        self.prompt = build_prompt(cfg)

    def warm(self) -> None:
        """Load (and on first run download) the model so the first command isn't slow."""
        self.transcribe(np.zeros(16000, np.float32))

    def transcribe(self, audio: np.ndarray) -> str:
        """16 kHz mono float32 audio -> stripped text."""
        # mlx-whisper caches the loaded model per repo, so repeated calls don't reload weights.
        return mlx_whisper.transcribe(
            audio.astype(np.float32, copy=False),
            path_or_hf_repo=self.cfg.model,
            initial_prompt=self.prompt or None,
            language=self.cfg.language or None,
            condition_on_previous_text=False,  # one-shot clips: no window may be primed by an earlier guess
        )["text"].strip()
