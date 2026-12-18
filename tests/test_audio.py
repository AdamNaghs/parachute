import subprocess
import wave
from pathlib import Path

import numpy as np
import pytest

from parachute.audio import (BLOCK, SAMPLE_RATE, TRAIL_KEEP_S, WAV_PAD_S, Mic, Vad, record_utterance,
                             wait_for_speech)
from parachute.config import models_dir

ROOT = Path(__file__).resolve().parent.parent
needs_vad = pytest.mark.skipif(not (models_dir() / "silero_vad.onnx").exists(), reason="run scripts/fetch_models.sh")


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
    vad = Vad()
    assert not any(vad.is_speech(b) for b in Mic.from_wav(str(tmp_path / "s.wav")).blocks())

    mic = Mic.from_wav(str(tmp_path / "u.wav"), lookback_s=1.0)
    gen = mic.blocks()
    for block in gen:  # wait until speech starts, as if the wake word just fired
        if vad.is_speech(block):
            break
    utt = record_utterance(mic, vad, end_silence_s=0.8, max_s=15)
    assert len(utt) / SAMPLE_RATE > 2.0  # the whole ~3 s command
    assert len(list(gen)) > 0, "should stop on silence before the WAV's padded end"

    talking = type("Vad", (), {"is_speech": lambda self, b: True})()  # cut off mid-speech: nothing trimmed
    capped = record_utterance(Mic.from_wav(str(tmp_path / "u.wav")), talking, end_silence_s=10, max_s=1.0)
    assert len(capped) == SAMPLE_RATE


class FakeMic:
    def __init__(self, lookback, blocks):
        self._lookback, self._blocks = lookback, blocks

    def lookback(self):
        return self._lookback

    def blocks(self):
        yield from self._blocks


class LoudVad:
    def is_speech(self, block):
        return bool(block.any())


def test_record_utterance_trims_trailing_silence_only():
    speech, silence = np.ones(BLOCK, np.float32), np.zeros(BLOCK, np.float32)
    lead = np.zeros(SAMPLE_RATE // 2, np.float32)  # lookback before the wake word: always kept
    blocks = [silence, speech, speech, silence, speech] + [silence] * 20  # a pause mid-command stays
    utt = record_utterance(FakeMic(lead, blocks), LoudVad(), end_silence_s=20 * BLOCK / SAMPLE_RATE, max_s=15)
    keep = len(lead) + 5 * BLOCK
    assert len(utt) == keep + int(TRAIL_KEEP_S * SAMPLE_RATE)
    assert np.array_equal(utt[:keep], np.concatenate([lead] + blocks[:5])) and not utt[keep:].any()
    no_speech = record_utterance(FakeMic(lead, [silence] * 20), LoudVad(), 20 * BLOCK / SAMPLE_RATE, 15)
    assert len(no_speech) == len(lead) + int(TRAIL_KEEP_S * SAMPLE_RATE)


def test_drain_forgets_lookback_and_queued_live_blocks():
    mic = Mic(lookback_s=1.0)  # never entered: no audio device is opened
    old, new = np.full(BLOCK, 0.5, np.float32), np.full(BLOCK, 0.9, np.float32)
    for _ in range(3):
        mic._callback(old[:, None], BLOCK, None, None)  # as if captured while the chime played
    next(mic.blocks())
    assert len(mic.lookback()) == BLOCK
    mic.drain()
    assert len(mic.lookback()) == 0
    mic._callback(new[:, None], BLOCK, None, None)
    mic._q.put(None)  # stream closed
    assert [b[0] for b in mic.blocks()] == [np.float32(0.9)]
    mic._q.put(None)
    mic.drain()  # keeps the end marker: blocks() still ends instead of waiting forever
    assert list(mic.blocks()) == []


def test_wait_for_speech_counts_audio_not_wall_time():
    speech, silence = np.ones(BLOCK, np.float32), np.zeros(BLOCK, np.float32)
    assert wait_for_speech(FakeMic(np.zeros(0, np.float32), [silence] * 3 + [speech]), LoudVad(), wait_s=1.0)
    stream = iter([silence] * 100)
    assert not wait_for_speech(FakeMic(np.zeros(0, np.float32), stream), LoudVad(), wait_s=0.5)
    assert len(list(stream)) == 100 - int(0.5 * SAMPLE_RATE / BLOCK)  # stopped after exactly 0.5 s of audio


def test_capture_and_followup_debug_lines(capsys, debug_on):
    speech, silence = np.ones(BLOCK, np.float32), np.zeros(BLOCK, np.float32)
    lead = np.zeros(SAMPLE_RATE // 2, np.float32)
    record_utterance(FakeMic(lead, [silence, speech, speech] + [silence] * 20), LoudVad(), 1.0, 15)
    record_utterance(FakeMic(lead, [speech] * 200), LoudVad(), 1.0, 2.0)
    wait_for_speech(FakeMic(np.zeros(0, np.float32), [silence] * 3 + [speech]), LoudVad(), wait_s=1.0)
    wait_for_speech(FakeMic(np.zeros(0, np.float32), iter([silence] * 100)), LoudVad(), wait_s=0.5)
    assert capsys.readouterr().out.splitlines() == [
        "debug: capture: 1.80 s with 0.5 s lookback; speech 0.6-0.8 s; ended by silence",
        "debug: capture: 2.00 s with 0.5 s lookback; speech 0.5-2.0 s; ended by max length",
        "debug: followup: speech after 0.3 s (limit 1.0 s; VAD gives no probability)",
        "debug: followup: no speech in 0.5 s",
    ]


def test_capture_logs_nothing_with_debug_off(capsys):
    speech = np.ones(BLOCK, np.float32)
    record_utterance(FakeMic(np.zeros(0, np.float32), [speech] * 200), LoudVad(), 1.0, 2.0)
    wait_for_speech(FakeMic(np.zeros(0, np.float32), [speech]), LoudVad(), wait_s=1.0)
    assert capsys.readouterr().out == ""


def test_record_utterance_hands_each_block_to_on_block_with_the_vad_verdict():
    """T1b: the live worker sees the lookback (as speech) and every block as it arrives, with the VAD's verdict."""
    from parachute.audio import record_utterance

    class Mic:
        def lookback(self):
            return np.ones(3, np.float32)

        def blocks(self):
            yield from (np.full(1600, v, np.float32) for v in (1, 1, 0, 0, 0))

    class Vad:
        def is_speech(self, block):
            return bool(block[0])
    seen = []
    audio = record_utterance(Mic(), Vad(), 0.3, 15.0, lambda block, speech: seen.append((len(block), speech)))
    assert seen == [(3, True), (1600, True), (1600, True), (1600, False), (1600, False), (1600, False)]
    assert len(audio) == 3 + 2 * 1600 + int(0.25 * 16000)  # the capture itself is unchanged
