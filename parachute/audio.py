"""Mic capture and voice-activity detection. OWNER: task T1. See docs/PLAN.md for the contract."""
import queue
import wave
from collections import deque
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import sherpa_onnx
import sounddevice as sd

from parachute.config import debug, models_dir

SAMPLE_RATE = 16_000
BLOCK = 1_600  # 0.1 s of float32 mono samples per block
WAV_PAD_S = 1.0  # silence around WAVs, like a live mic: the streaming KWS misses words at stream start/end


class Mic:
    """Context manager around a sounddevice InputStream (16 kHz, mono, float32).

    Keeps a ring buffer of the last `lookback_s` seconds so callers can recover audio from
    before a wake-word trigger. Also has `from_wav(path)` for tests and --wav runs.
    """

    def __init__(self, lookback_s: float = 2.0):
        self._ring: deque[np.ndarray] = deque(maxlen=max(1, round(lookback_s * SAMPLE_RATE / BLOCK)))
        self._q: queue.Queue = queue.Queue()
        self._stream = None
        self._src: Iterator[np.ndarray] = self._live_blocks()  # shared, so nested blocks() calls continue
        self._live = True

    @classmethod
    def from_wav(cls, path: str, lookback_s: float = 2.0) -> "Mic":
        """Replay a 16-bit WAV; prepends 1 s of silence, like a live mic (and appends 1 s)."""
        mic = cls(lookback_s)
        with wave.open(str(path)) as w:
            if w.getsampwidth() != 2:
                raise ValueError(f"{path}: need 16-bit PCM WAV")
            rate, ch = w.getframerate(), w.getnchannels()
            pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        audio = pcm.reshape(-1, ch).mean(axis=1).astype(np.float32) / 32768
        if rate != SAMPLE_RATE:
            # shortcut: linear-interp resampling, fine for speech tests; use a real resampler for music/hi-fi input
            n = round(len(audio) * SAMPLE_RATE / rate)
            audio = np.interp(np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio).astype(np.float32)
        pad = np.zeros(int(WAV_PAD_S * SAMPLE_RATE), np.float32)
        audio = np.concatenate([pad, audio, pad])
        audio = np.pad(audio, (0, -len(audio) % BLOCK))
        mic._src, mic._live = iter(audio.reshape(-1, BLOCK)), False
        return mic

    def __enter__(self) -> "Mic":
        if self._live:
            self._stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32",
                                          blocksize=BLOCK, callback=self._callback)
            self._stream.start()
        return self

    def __exit__(self, *exc) -> None:
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None
            self._q.put(None)

    def _live_blocks(self) -> Iterator[np.ndarray]:
        while (block := self._q.get()) is not None:
            yield block

    def _callback(self, indata, frames, time, status) -> None:
        self._q.put(indata[:, 0].copy())

    def blocks(self) -> Iterator[np.ndarray]:
        """Yield BLOCK-sized float32 arrays forever (live) or until the WAV ends."""
        for block in self._src:
            self._ring.append(block)
            yield block

    def drain(self) -> None:
        """Forget everything captured so far (lookback and queued live blocks): the next block is newer than now."""
        self._ring.clear()
        while self._live:
            try:
                block = self._q.get_nowait()
            except queue.Empty:
                break
            if block is None:  # stream closed: keep the end marker for blocks()
                self._q.put(None)
                break

    def lookback(self) -> np.ndarray:
        """The last `lookback_s` seconds of audio, oldest first."""
        return np.concatenate(self._ring) if self._ring else np.zeros(0, np.float32)


class Vad:
    """sherpa-onnx silero VAD. `is_speech(block)` is True while the user is talking."""

    def __init__(self, model_dir: str | Path | None = None):
        cfg = sherpa_onnx.VadModelConfig()
        cfg.silero_vad.model = str(Path(model_dir or models_dir()) / "silero_vad.onnx")
        cfg.silero_vad.min_silence_duration = 0.2  # record_utterance does its own end-silence timing
        cfg.sample_rate = SAMPLE_RATE
        self._window = cfg.silero_vad.window_size
        self._vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=30)
        self._buf = np.zeros(0, np.float32)

    def is_speech(self, block: np.ndarray) -> bool:
        self._buf = np.concatenate([self._buf, block])
        while len(self._buf) >= self._window:
            self._vad.accept_waveform(self._buf[:self._window])
            self._buf = self._buf[self._window:]
        while not self._vad.empty():  # we only need the live flag; drop finished segments
            self._vad.pop()
        return self._vad.is_speech_detected()


def wait_for_speech(mic: Mic, vad: Vad, wait_s: float) -> bool:
    """Read blocks until the VAD hears speech (True; that block is then in mic.lookback()) or `wait_s` seconds of
    audio pass without it (False). Counts audio, not wall-clock time."""
    heard = 0
    for block in mic.blocks():
        if vad.is_speech(block):
            debug(lambda: f"followup: speech after {heard / SAMPLE_RATE:.1f} s (limit {wait_s} s; VAD gives no "
                          "probability)")
            return True
        heard += len(block)
        if heard >= wait_s * SAMPLE_RATE:
            debug(lambda: f"followup: no speech in {heard / SAMPLE_RATE:.1f} s")
            return False
    debug(lambda: f"followup: audio ended after {heard / SAMPLE_RATE:.1f} s without speech")
    return False


TRAIL_KEEP_S = 0.25  # non-speech kept after the last speech block (the VAD already lags speech end ~0.2 s)


def record_utterance(mic: Mic, vad: Vad, end_silence_s: float, max_s: float) -> np.ndarray:
    """mic.lookback() + following blocks until `end_silence_s` of non-speech or `max_s` total, minus trailing
    non-speech beyond TRAIL_KEEP_S: Whisper invents words from it (live: "Since 12." was never said)."""
    out = [mic.lookback()]
    total, silent, first, last, why = len(out[0]), 0, None, None, "audio ended"
    for block in mic.blocks():
        out.append(block)
        total += len(block)
        if vad.is_speech(block):
            silent, first, last = 0, total - len(block) if first is None else first, total
        else:
            silent += len(block)
        if silent >= end_silence_s * SAMPLE_RATE or total >= max_s * SAMPLE_RATE:
            why = "silence" if silent >= end_silence_s * SAMPLE_RATE else "max length"
            break
    audio = np.concatenate(out)
    debug(lambda: f"capture: {total / SAMPLE_RATE:.2f} s with {len(out[0]) / SAMPLE_RATE:.1f} s lookback; speech "
                  + (f"{first / SAMPLE_RATE:.1f}-{last / SAMPLE_RATE:.1f} s" if first is not None else "none after the "
                     "lookback") + f"; ended by {why}")
    return audio[:len(audio) - max(0, silent - int(TRAIL_KEEP_S * SAMPLE_RATE))]
