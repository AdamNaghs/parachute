"""Speech-to-text accuracy/latency across macOS `say` accent voices, for Whisper or Parakeet. OWNER: task T2.

Usage: uv run python scripts/accent_eval.py [--model REPO] [--language en] [--prompt TEXT] [-v]
       --model mlx-community/parakeet-tdt-0.6b-v3 runs Parakeet (one model per process, so peak RSS is its own).
Clips are cached in testdata/clips/accent/. WER ignores case and punctuation; a leading
wake-word alias (e.g. "Computer,") counts as the wake word, since parse_command accepts it.
"wake ok" is how often the transcript passes the app's wake check (parse_command): every clip starts with it.
"""
import argparse
import resource
import statistics
import subprocess
import sys
import time
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from parachute.audio import TRAIL_KEEP_S  # noqa: E402
from parachute.config import Stt, Wake  # noqa: E402
from parachute.stt import Transcriber  # noqa: E402
from parachute.wake import parse_command  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "testdata/clips/accent"
VOICES = ["Samantha (English (US))", "Daniel (English (UK))", "Aman", "Rishi",
          "Karen", "Moira", "Tessa", "Tara"]
COMMANDS = [
    "Computah, open Brave and search for flights to Lisbon",
    "Computah, reply to the last Slack message saying I'll be late",
    "Computah, open Safari and go to apple.com",
    "Computah, find the PDF I downloaded yesterday and move it to my Desktop",
    "Computah, turn on Do Not Disturb",
    "Computah, open Gmail and archive all newsletters from this week",
    "Computah, create a new folder in Finder called Tax Documents",
    "Computah, play my Discover Weekly playlist on Spotify",
    "Computah, take a screenshot of this window and paste it into Notes",
    "Computah, what's the weather in Chicago tomorrow",
    "Computah, close all tabs except this one",
    "Computah, schedule a meeting with Sarah on Friday at three",
    "Computah, increase the volume and mute notifications",
    "Computah, summarize this article in three bullet points",
    "Computah, open System Settings and turn on dark mode",
]


def words(text: str) -> list[str]:
    w = "".join(c if c.isalnum() or c in "' " else " " for c in text.lower()).split()
    for alias in sorted([Wake().word, *Wake().aliases], key=len, reverse=True):
        a = alias.split()
        if w[:len(a)] == a:
            return [Wake().word, *w[len(a):]]
    return w


def edit_distance(a: list[str], b: list[str]) -> int:
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, y in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (x != y))
    return row[-1]


def load_wav(path: Path) -> np.ndarray:
    with wave.open(str(path)) as f:
        assert f.getframerate() == 16000 and f.getnchannels() == 1, path
        return np.frombuffer(f.readframes(f.getnframes()), np.int16).astype(np.float32) / 32768


def clip(voice: str, i: int) -> Path:
    stem = f"{voice.split()[0]}_{i:02d}"
    path = OUT / f"{stem}.wav"
    if not path.exists():
        subprocess.run([ROOT / "scripts/make_clips.sh", OUT, voice, COMMANDS[i], stem],
                       check=True, stdout=subprocess.DEVNULL)
    return path


def rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**20  # peak so far; bytes on macOS


def mlx_peak_mb() -> float:
    import mlx.core as mx
    return mx.get_peak_memory() / 2**20  # Metal buffers: unified memory that RSS may not count


def download_gb(model: str) -> float | None:
    from huggingface_hub import scan_cache_dir
    sizes = [r.size_on_disk for r in scan_cache_dir().repos if r.repo_id == model]
    return sizes[0] / 1e9 if sizes else None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=Stt().model)
    ap.add_argument("--language", default=Stt().language)
    ap.add_argument("--prompt", default=Stt().initial_prompt)
    ap.add_argument("--pad", type=float, default=TRAIL_KEEP_S,
                    help="seconds of silence after each clip; the app keeps TRAIL_KEEP_S after the last speech")
    ap.add_argument("-v", "--verbose", action="store_true", help="print every wrong transcript")
    args = ap.parse_args()
    t = Transcriber(Stt(model=args.model, language=args.language, initial_prompt=args.prompt), Wake().word,
                    Wake().aliases)
    t.warm()
    t.transcribe(load_wav(clip(VOICES[0], 0)))  # warm on real speech too: the first decode compiles kernels
    loaded = rss_mb()
    print(f"model={args.model} ({t.backend}) language={args.language!r} prompt={args.prompt!r} pad={args.pad} s\n")
    print(f"{'voice':<26}{'WER':>7}{'wake ok':>9}{'median s':>10}{'p90 s':>8}")
    wers, lats, durs, oks = [], [], [], 0
    for voice in VOICES:
        errs = total = vok = 0
        vlats = []
        for i, ref in enumerate(COMMANDS):
            audio = np.concatenate([load_wav(clip(voice, i)), np.zeros(int(args.pad * 16000), np.float32)])
            start = time.perf_counter()
            hyp = t.transcribe(audio)
            vlats.append(time.perf_counter() - start)
            durs.append(len(audio) / 16000)
            e = edit_distance(words(ref), words(hyp))
            errs, total = errs + e, total + len(words(ref))
            vok += parse_command(hyp, Wake()) is not None
            if (e or not parse_command(hyp, Wake())) and args.verbose:
                print(f"  {voice}: {hyp!r}")
        wers.append(errs / total)
        lats += vlats
        oks += vok
        print(f"{voice:<26}{wers[-1]:>7.1%}{vok / len(COMMANDS):>9.0%}{statistics.median(vlats):>10.2f}"
              f"{np.percentile(vlats, 90):>8.2f}")
    size = download_gb(args.model)
    print(f"\nmean WER {statistics.mean(wers):.1%}, wake ok {oks / len(lats):.1%}, latency median "
          f"{statistics.median(lats):.2f} s, p90 {np.percentile(lats, 90):.2f} s, clip length median "
          f"{statistics.median(durs):.1f} s")
    print(f"peak RSS {loaded:.0f} MB after load, {rss_mb():.0f} MB after all clips; MLX peak {mlx_peak_mb():.0f} MB; "
          "download "
          + (f"{size:.2f} GB" if size else "not in the HF cache"))


if __name__ == "__main__":
    main()
