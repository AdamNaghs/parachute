"""Local speech-to-text with Whisper large-v3-turbo via mlx-whisper. OWNER: task T2."""
import mlx_whisper
import numpy as np

from parachute.config import Stt


class Transcriber:
    def __init__(self, cfg: Stt):
        self.cfg = cfg

    def warm(self) -> None:
        """Load (and on first run download) the model so the first command isn't slow."""
        self.transcribe(np.zeros(16000, np.float32))

    def transcribe(self, audio: np.ndarray) -> str:
        """16 kHz mono float32 audio -> stripped text."""
        # mlx-whisper caches the loaded model per repo, so repeated calls don't reload weights.
        return mlx_whisper.transcribe(
            audio.astype(np.float32, copy=False),
            path_or_hf_repo=self.cfg.model,
            initial_prompt=self.cfg.initial_prompt or None,
            language=self.cfg.language or None,
        )["text"].strip()
