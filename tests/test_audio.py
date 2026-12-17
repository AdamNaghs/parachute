import subprocess
import wave
from pathlib import Path

import numpy as np
import pytest

from parachute.audio import BLOCK, SAMPLE_RATE, WAV_PAD_S, Mic, Vad, record_utterance

ROOT = Path(__file__).resolve().parent.parent
needs_vad = pytest.mark.skipif(not (ROOT / "models/silero_vad.onnx").exists(), reason="run scripts/fetch_models.sh")


def _write_wav(path: Path, samples: np.ndarray, rate: int = SAMPLE_RATE) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
        w.writeframes((samples * 32767).astype(np.int16).tobytes())


def test_from_wav_blocks_and_lookback(tmp_path):
    _write_wav(tmp_path / "a.wav", np.full(int(1.25 * SAMPLE_RATE), 0.5, np.float32))
    mic = Mic.from_wav(str(tmp_path / "a.wav"), lookback_s=0.5)
    with mic:
        blocks = list(mic.blocks())
    assert all(b.shape == (BLOCK,) and b.dtype == np.float32 for b in blocks)
    audio = np.concatenate(blocks)
    pad = int(WAV_PAD_S * SAMPLE_RATE)
    assert np.allclose(audio[pad:pad + int(1.25 * SAMPLE_RATE)], 0.5, atol=1e-3)
    assert len(mic.lookback()) == int(0.5 * SAMPLE_RATE)


def test_from_wav_resamples(tmp_path):
    _write_wav(tmp_path / "b.wav", np.zeros(48_000, np.float32), rate=48_000)
    audio = np.concatenate(list(Mic.from_wav(str(tmp_path / "b.wav")).blocks()))
    assert abs(len(audio) - (1 + 2 * WAV_PAD_S) * SAMPLE_RATE) < BLOCK


@needs_vad
def test_vad_and_record_utterance(tmp_path):
    subprocess.run([ROOT / "scripts/make_clips.sh", tmp_path, "Samantha (English (US))",
                    "Computah, open Safari and go to apple dot com", "u"], check=True, capture_output=True)
    _write_wav(tmp_path / "s.wav", np.zeros(SAMPLE_RATE, np.float32))
    vad = Vad(str(ROOT / "models"))
    assert not any(vad.is_speech(b) for b in Mic.from_wav(str(tmp_path / "s.wav")).blocks())

    mic = Mic.from_wav(str(tmp_path / "u.wav"), lookback_s=1.0)
    gen = mic.blocks()
    for block in gen:  # wait until speech starts, as if the wake word just fired
        if vad.is_speech(block):
            break
    utt = record_utterance(mic, vad, end_silence_s=0.8, max_s=15)
    assert len(utt) / SAMPLE_RATE > 2.0  # the whole ~3 s command
    assert len(list(gen)) > 0, "should stop on silence before the WAV's padded end"

    capped = record_utterance(Mic.from_wav(str(tmp_path / "u.wav")), vad, end_silence_s=10, max_s=1.0)
    assert len(capped) == SAMPLE_RATE
