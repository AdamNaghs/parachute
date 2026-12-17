import subprocess
import wave
from pathlib import Path

import numpy as np
import pytest
from huggingface_hub import try_to_load_from_cache

from parachute.config import Stt

ROOT = Path(__file__).resolve().parents[1]
CLIPS = ROOT / "testdata/clips/stt"


@pytest.mark.skipif(not isinstance(try_to_load_from_cache(Stt().model, "config.json"), str),
                    reason="Whisper model not downloaded (run Transcriber.warm() once)")
def test_transcribes_command():
    from parachute.stt import Transcriber

    path = CLIPS / "daniel_safari.wav"
    if not path.exists():
        subprocess.run([ROOT / "scripts/make_clips.sh", CLIPS, "Daniel (English (UK))",
                        "Computah, open Safari and go to apple.com", "daniel_safari"], check=True)
    with wave.open(str(path)) as f:
        audio = np.frombuffer(f.readframes(f.getnframes()), np.int16).astype(np.float32) / 32768
    text = Transcriber(Stt()).transcribe(audio).lower()
    assert text == text.strip()
    for word in ("open", "safari", "apple.com"):
        assert word in text
