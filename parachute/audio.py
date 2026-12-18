"""Mic capture and voice-activity detection. OWNER: task T1."""
import queue
import threading
import time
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


def record_utterance(mic: Mic, vad: Vad, end_silence_s: float, max_s: float, on_block=None) -> np.ndarray:
    """mic.lookback() + following blocks until `end_silence_s` of non-speech or `max_s` total, minus trailing
    non-speech beyond TRAIL_KEEP_S: Whisper invents words from it (live: "Since 12." was never said).
    on_block(block, speech): each block as it arrives (the lookback first, as speech), e.g. Live.feed."""
    out = [mic.lookback()]
    total, silent, first, last, why = len(out[0]), 0, None, None, "audio ended"
    if on_block:
        on_block(out[0], True)
    for block in mic.blocks():
        out.append(block)
        total += len(block)
        speech = vad.is_speech(block)
        if speech:
            silent, first, last = 0, total - len(block) if first is None else first, total
        else:
            silent += len(block)
        if on_block:
            on_block(block, speech)
        if silent >= end_silence_s * SAMPLE_RATE or total >= max_s * SAMPLE_RATE:
            why = "silence" if silent >= end_silence_s * SAMPLE_RATE else "max length"
            break
    audio = np.concatenate(out)
    debug(lambda: f"capture: {total / SAMPLE_RATE:.2f} s with {len(out[0]) / SAMPLE_RATE:.1f} s lookback; speech "
                  + (f"{first / SAMPLE_RATE:.1f}-{last / SAMPLE_RATE:.1f} s" if first is not None else "none after the "
                     "lookback") + f"; ended by {why}")
    return audio[:len(audio) - max(0, silent - int(TRAIL_KEEP_S * SAMPLE_RATE))]


STREAM_CHUNK_S = 0.5  # T1b: Parakeet's streaming decoder gets this much audio at a time
PREVIEW_EVERY_S = 1.0  # T1b: Whisper can't stream: the growing buffer is transcribed again this often


def next_tick(tick: float, now: float, every: float) -> float:
    """The first tick after now: ticks that passed while a preview ran are skipped, never queued."""
    while tick <= now:
        tick += every
    return tick


class Live:
    """T1b: what the user is saying, while a command is captured, for the live transcript box. feed() takes each
    captured block on the capture's thread and never blocks; a worker thread turns the audio into on_text(final,
    draft): Parakeet through stt.stream(), STREAM_CHUNK_S at a time; Whisper by transcribing the whole buffer every
    PREVIEW_EVERY_S (stt.preview). Neither starts new work once the VAD hears trailing silence, so close() waits for
    at most the one run in flight; every run holds stt.lock, as the batch transcription does.
    The text goes to on_text only: never logged, never stored."""

    def __init__(self, stt, on_text):
        self.stt, self.on_text = stt, on_text
        self._blocks: list[np.ndarray] = []
        self._quiet = False
        self._new, self._done = threading.Event(), threading.Event()
        self._thread = threading.Thread(target=self._run, name="live-transcript", daemon=True)
        self._thread.start()

    def feed(self, block: np.ndarray, speech: bool) -> None:
        self._blocks.append(block)
        self._quiet = not speech
        self._new.set()

    def close(self) -> None:
        """Stop and wait for the run in flight; for Parakeet the stream is closed when this returns."""
        self._done.set()
        self._new.set()
        self._thread.join()

    def _audio(self) -> np.ndarray:
        return np.concatenate(self._blocks) if self._blocks else np.zeros(0, np.float32)

    def _run(self) -> None:
        try:
            (self._stream if self.stt.backend == "parakeet" else self._previews)()
        except Exception as e:  # the box is a nicety: the command still comes from the batch transcription
            debug(lambda: f"live transcript stopped ({type(e).__name__})")  # the type only: never the text

    def _stream(self) -> None:
        chunk, sent = int(STREAM_CHUNK_S * SAMPLE_RATE), 0
        with self.stt.lock, self.stt.stream() as s:
            while not self._done.is_set():
                self._new.wait()
                self._new.clear()
                audio = self._audio()
                while len(audio) - sent >= chunk and not self._quiet and not self._done.is_set():
                    self.on_text(*s.add(audio[sent:sent + chunk]))
                    sent += chunk

    def _previews(self) -> None:
        tick = time.monotonic() + PREVIEW_EVERY_S
        while not self._done.wait(max(0.0, tick - time.monotonic())):
            if not self._quiet and self._blocks:
                audio = self._audio()
                with self.stt.lock:
                    if self._done.is_set():
                        return
                    text = self.stt.preview(audio)
                self.on_text(text, "")
            tick = next_tick(tick, time.monotonic(), PREVIEW_EVERY_S)
