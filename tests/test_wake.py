"""parse_command unit tests + KWS recall check on `say` clips.

Sweep boost/threshold and print numbers: uv run python tests/test_wake.py [word ...]
"""
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from parachute.config import Wake, models_dir
from parachute.wake import KWS_MODEL, parse_command

ROOT = Path(__file__).resolve().parent.parent
MODELS = models_dir()
CLIPS = ROOT / "testdata/clips/wake"
VOICES = ["Daniel (English (UK))", "Flo (English (UK))", "Samantha (English (US))", "Eddy (English (US))",
          "Reed (English (US))", "Karen", "Moira", "Tessa", "Aman", "Rishi"]
COMMANDS = ["{w}, open Safari", "{w}, what's the weather tomorrow?", "{w} stop"]
NEGATIVES = [
    "Open Safari and go to apple dot com", "What's the weather like tomorrow?",
    "Can you compute the total for this column?", "I commute to the office by train.",
    "Let's grab lunch at noon.", "The meeting moved to Thursday afternoon.",
    "Please send the report to Sarah.", "Turn the volume down a little.",
    "Hey, how are you doing today?", "I think the cat is hungry again.",
    "Copy that and paste it in the document.", "Stop, cancel, never mind.",
]
NEG_VOICES = ["Daniel (English (UK))", "Samantha (English (US))", "Aman"]
# Recommended KWS defaults from the sweep (__main__); config.py still has boost=2.0, threshold=0.25.
TUNED = dict(boost=1.0, threshold=0.2)
needs_models = pytest.mark.skipif(not (MODELS / KWS_MODEL / "tokens.txt").exists(),
                                  reason="run scripts/fetch_models.sh")


@pytest.mark.parametrize("text,expected", [
    ("Computer, open Safari.", ("command", "open Safari.")),
    ("Computah stop", ("stop", "")),
    ("Computah, never mind!", ("stop", "")),
    ("Computah.", ("wake", "")),
    ("Hey there", None),
    ("My computer is slow", None),
    ("The computer is slow", None),
    ("Your computer is slow", None),
    ("", None),
    ("compute ah, Open Brave", ("command", "Open Brave")),
    ("Komputa, reply to Sam: I'll be late.", ("command", "reply to Sam: I'll be late.")),
    ("Computah, stop the music", ("command", "stop the music")),
    ("Hey computer, open Safari", ("command", "open Safari")),
    ("On the computer, open Safari", ("command", "open Safari")),
    ("Um, so, okay, computer, open Safari", None),  # 3 fillers
    ("I left it on the computer", None),
    ("Okay compute, open Mail", ("command", "open Mail")),
    ("Hey Computah stop", ("stop", "")),
])
def test_parse_command(text, expected):
    assert parse_command(text, Wake()) == expected


def test_parse_command_custom_word():
    cfg = Wake(word="jarvis", aliases=[])
    assert parse_command("Jarvis, open Mail", cfg) == ("command", "open Mail")
    assert parse_command("Computah, open Mail", cfg) is None


def _clip(voice: str, text: str) -> Path:
    path = CLIPS / (voice.split()[0] + "_" + "".join(c if c.isalnum() else "_" for c in text)[:60] + ".wav")
    if not path.exists():
        subprocess.run([ROOT / "scripts/make_clips.sh", CLIPS, voice, text, path.stem],
                       check=True, capture_output=True)
    return path


def _fires(cfg: Wake, path: Path) -> int:
    from parachute.audio import Mic
    from parachute.wake import WakeSpotter
    spotter, mic = WakeSpotter(cfg, str(MODELS)), Mic.from_wav(str(path))
    return sum(spotter.feed(b) for b in mic.blocks())


def evaluate(cfg: Wake, say_word: str = "Computah") -> tuple[float, list[str], list[str]]:
    """(hit rate on wake clips, texts of negative clips the KWS fired on, misses)."""
    pos = [_clip(v, c.format(w=say_word)) for v in VOICES for c in COMMANDS]
    misses = [p.stem for p in pos if not _fires(cfg, p)]
    false = [t for v in NEG_VOICES for t in NEGATIVES if _fires(cfg, _clip(v, t))]
    return 1 - len(misses) / len(pos), false, misses


def _check(name: str, cfg: Wake, say_word: str) -> None:
    rate, false, misses = evaluate(cfg, say_word)
    print(f"{name}: hit rate {rate:.0%}, KWS false-trigger clips {len(false)}, misses {misses}")
    assert rate >= 0.9
    # A KWS false trigger is free (local Whisper re-check); it only matters if the transcript passes.
    # Whisper turbo transcribes these `say` clips verbatim, so the spoken text stands in for it.
    assert all(parse_command(t, cfg) is None for t in false), false


@needs_models
def test_recall_default_word():
    _check("computah", replace(Wake(), **TUNED), "Computah")


@needs_models
def test_recall_custom_word():
    _check("jarvis", Wake(word="jarvis", aliases=[], **TUNED), "Jarvis")


if __name__ == "__main__":
    for word in sys.argv[1:] or ["computah"]:
        base = Wake() if word == "computah" else Wake(word=word, aliases=[])
        for boost in (1.0, 1.5, 2.0, 3.0):
            for th in (0.1, 0.15, 0.2, 0.25, 0.3, 0.4):
                rate, false, misses = evaluate(replace(base, boost=boost, threshold=th), word.title())
                print(f"{word} boost={boost} threshold={th}: hits {rate:.0%} false {len(false)} misses {misses}")


def test_keyword_lines_logs_each_skipped_alias(tmp_path, monkeypatch, capsys):
    import parachute.wake as wake

    d = tmp_path / KWS_MODEL
    d.mkdir()
    (d / "tokens.txt").write_text("▁COMPUTAH 1\n▁JARVIS 2\n")
    sp = type("Sp", (), {"encode": lambda self, text, out_type: ["▁" + text.replace(" ", "")]})
    monkeypatch.setattr(wake.spm, "SentencePieceProcessor", lambda model_file: sp())
    lines = wake.keyword_lines(Wake(word="computah", aliases=["jarvis", "zzx"]), str(tmp_path))
    assert [x.rsplit("@", 1)[1] for x in lines.splitlines()] == ["computah", "jarvis"]
    assert capsys.readouterr().out == "wake: 'zzx' doesn't tokenize for the KWS model, skipped\n"


def test_parse_command_debug_lines_say_why(capsys, debug_on):
    assert parse_command("My computer is slow", Wake()) is None
    assert parse_command("Computah.", Wake()) == ("wake", "")
    assert parse_command("Computah, never mind!", Wake()) == ("stop", "")
    assert parse_command("Compute ah, open Brave", Wake()) == ("command", "open Brave")
    assert capsys.readouterr().out.splitlines() == [
        "debug: wake check: first words 'my computer is', best alias 'compute' similarity 0.22 (needs 0.80): rejected",
        "debug: wake check: first words 'computah', best alias 'computah' similarity 1.00 (needs 0.80): accepted",
        "debug: wake check: nothing after the wake word: bare wake",
        "debug: wake check: first words 'computah', best alias 'computah' similarity 1.00 (needs 0.80): accepted",
        "debug: stop phrases: 'never mind' matched",
        "debug: wake check: first words 'compute ah', best alias 'computeah' similarity 1.00 (needs 0.80): accepted",
        "debug: stop phrases: 'open brave' matched none: a command",
    ]


def test_parse_command_logs_nothing_with_debug_off(capsys):
    parse_command("My computer is slow", Wake())
    parse_command("Computah, open Safari", Wake())
    assert capsys.readouterr().out == ""


def test_spotter_debug_line_names_the_keyword(capsys, debug_on):
    import parachute.wake as wake

    class Kws:
        ready = [True, False]

        def is_ready(self, s):
            return self.ready.pop(0)

        def decode_stream(self, s): pass

        def reset_stream(self, s): pass

        def get_result(self, s):
            return "computah"
    sp = object.__new__(wake.WakeSpotter)
    stream = type("S", (), {"accept_waveform": lambda *a: None})()
    sp._kws, sp._stream, sp._tuning = Kws(), stream, "boost 2.0, threshold 0.25"
    assert sp.feed(np.zeros(1600, np.float32))
    assert capsys.readouterr().out == "debug: spotter: fired 'computah' (boost 2.0, threshold 0.25; score not exposed)\n"


@pytest.mark.parametrize("text,expected", [
    ("Compute a", ("wake", "short_command")),  # the exact Parakeet transcript
    ("computah uh", ("wake", "short_command")),
    ("computah go", ("wake", "short_command")),
    ("computah uh um", ("wake", "short_command")),
    ("Computah, the.", ("wake", "short_command")),
    ("Computah, stop", ("stop", "")),  # stop phrases are checked first
    ("Computah, go home", ("command", "go home")),
    ("Computah, open Safari", ("command", "open Safari")),
])
def test_a_too_short_command_is_a_bare_wake(text, expected):
    assert parse_command(text, Wake()) == expected


def test_short_command_debug_line_shows_the_text_only_under_debug(capsys, debug_on):
    parse_command("Compute a", Wake())
    assert "debug: wake check: 'a' is too short for a command: bare wake (short_command)" in capsys.readouterr().out
    debug_on.log.debug = False
    parse_command("Compute a", Wake())
    assert capsys.readouterr().out == ""


# --- L1: a decoder loop is cut from the command; counts for the ledger ---

@pytest.mark.parametrize("text,expected", [
    ("computah " * 32, ("wake", "short_command")),  # the 22:34 transcript's shape: nothing gets typed
    ("Computah, Computah, Computah, Computah.", ("wake", "short_command")),
    ("Computah computer komputah compute ah computa", ("wake", "short_command")),  # any alias, "compute ah" too
    ("computah computah open safari", ("command", "open safari")),
    ("compute ah open safari", ("command", "open safari")),
    ("Computah, compute ah open safari", ("command", "open safari")),
    ("Computah, open safari safari safari safari", ("command", "open safari")),
    ("Computah, open Safari. Safari, SAFARI safari!", ("command", "open Safari.")),  # the first one, as written
    ("Computah, no no no", ("command", "no no no")),  # a run of 3 stays
    ("Computah, open the computer settings", ("command", "open the computer settings")),  # not leading: kept
    ("Computah, computers are slow", ("command", "computers are slow")),  # exact names only
])
def test_a_decoder_loop_is_cut_from_the_command(text, expected):
    assert parse_command(text, Wake()) == expected


def test_loop_counts_count_any_wake_word_as_one_word():
    from parachute.wake import loop_counts
    assert loop_counts("computah " * 32, Wake()) == (32, 32)
    assert loop_counts("Computah computer, compute ah komputah", Wake()) == (5, 4)
    assert loop_counts("Computah, open safari safari safari safari", Wake()) == (6, 4)
    assert loop_counts("Computah, no no no", Wake()) == (4, 3)
    assert loop_counts("", Wake()) == (0, 0)
