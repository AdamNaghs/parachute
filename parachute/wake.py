"""Open-vocabulary wake-word spotting + transcript matching. OWNER: task T1."""
import difflib
import re
from pathlib import Path

import numpy as np
import sentencepiece as spm
import sherpa_onnx

from parachute.config import Wake, debug, models_dir

KWS_MODEL = "sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"
_STEM = "epoch-12-avg-2-chunk-16-left-64"


def keyword_lines(cfg: Wake, model_dir: str | Path | None = None) -> str:
    """`<bpe tokens> :<boost> #<threshold> @<word>` for cfg.word and every alias that tokenizes."""
    d = Path(model_dir or models_dir()) / KWS_MODEL
    vocab = {line.split()[0] for line in (d / "tokens.txt").read_text().splitlines() if line.strip()}
    sp = spm.SentencePieceProcessor(model_file=str(d / "bpe.model"))
    lines = []
    for word in [cfg.word, *cfg.aliases]:
        # Same as sherpa_onnx.text2token(tokens_type="bpe"), which needs pypinyin just to import.
        toks = sp.encode(word.upper(), out_type=str)  # the gigaspeech BPE vocab is upper case
        if toks and all(t in vocab for t in toks):
            lines.append(f"{' '.join(toks)} :{cfg.boost} #{cfg.threshold} @{word.replace(' ', '_')}")
        else:  # the user's own config word, never a transcript
            print(f"wake: '{word}' doesn't tokenize for the KWS model, skipped", flush=True)
    if not lines:
        raise ValueError(f"wake word {cfg.word!r} and its aliases don't tokenize for the KWS model")
    return "\n".join(lines)


class WakeSpotter:
    """sherpa-onnx KeywordSpotter with the English gigaspeech KWS model in config.models_dir().

    The keyword comes from config text (cfg.word) and is tokenized at startup with
    the model BPE (same as sherpa_onnx.text2token), so changing the word needs only a restart.
    """

    def __init__(self, cfg: Wake, model_dir: str | Path | None = None):
        d = Path(model_dir or models_dir()) / KWS_MODEL
        self._kws = sherpa_onnx.KeywordSpotter(
            tokens=str(d / "tokens.txt"),
            encoder=str(d / f"encoder-{_STEM}.onnx"),
            decoder=str(d / f"decoder-{_STEM}.onnx"),
            joiner=str(d / f"joiner-{_STEM}.onnx"),
            keywords_file="/dev/null",  # required by the C++ side; our keywords come inline per stream
            num_threads=1,
            keywords_score=cfg.boost,
            keywords_threshold=cfg.threshold,
        )
        self._stream = self._kws.create_stream(keyword_lines(cfg, model_dir))
        self._tuning = f"boost {cfg.boost}, threshold {cfg.threshold}"  # sherpa's Python API gives no score

    def feed(self, block: np.ndarray) -> bool:
        """Feed one audio block. True when the wake word just fired (then the stream is reset)."""
        self._stream.accept_waveform(16_000, block)
        hit = False
        while self._kws.is_ready(self._stream):
            self._kws.decode_stream(self._stream)
            if keyword := self._kws.get_result(self._stream):
                self._kws.reset_stream(self._stream)
                debug(lambda k=keyword: f"spotter: fired {k!r} ({self._tuning}; score not exposed)")
                hit = True
        return hit


# Planner rule: at most 2 of these may precede the wake word; anything else means no wake word.
FILLERS = {"hey", "hi", "ok", "okay", "oh", "uh", "um", "so", "on"}
SHORT_FILLERS = {"a", "ah", "uh", "um", "er", "eh", "hmm", "the"}  # after the wake word: no command yet
AFTER_ON = {"the", "your"}  # fillers only right after "on": "The computer is slow" has no wake word


def _norm(s: str) -> str:
    return re.sub(r"[^\w' ]", "", s.lower()).strip()


def parse_command(text: str, cfg: Wake) -> tuple[str, str] | None:
    """Check a Whisper transcript of "<wake word>, <command>".

    Returns None if it doesn't start with cfg.word or an alias (fuzzy, case/punctuation-insensitive),
    ("stop", "") if the remainder is one of cfg.stop_phrases,
    ("wake", "") if nothing follows the wake word,
    ("wake", "short_command") if only fillers or one token of at most 2 letters follow ("Compute a"),
    ("command", "<remainder with original casing>") otherwise.
    """
    words = [m for m in re.finditer(r"\S+", text) if _norm(m.group())]
    names = [_norm(n).replace(" ", "") for n in [cfg.word, *cfg.aliases]]
    def ratio(a: str, b: str) -> float:
        return difflib.SequenceMatcher(None, a, b).ratio()

    lead = 0  # leading filler words Whisper keeps ("Hey computer", "On the computer")
    while lead < min(2, len(words)):
        w = _norm(words[lead].group())
        if not (w in FILLERS or (lead and w in AFTER_ON and _norm(words[lead - 1].group()) == "on")):
            break
        lead += 1
    best = (0.0, 0, "")  # (ratio, index after the matched words, name); ties go to the longer match
    for k in range(lead + 1):
        for n in (1, 2):
            if len(words) < k + n:
                continue
            first = _norm(words[k].group())
            head = "".join(_norm(m.group()) for m in words[k:k + n]).replace(" ", "")
            for name in names:
                # Two words only for split names ("compute ah"), so "my computer ..." doesn't match.
                if n == 1 or ratio(first, name[:len(first)]) >= 0.8:
                    best = max(best, (ratio(head, name), k + n, name))
    debug(lambda: f"wake check: first words {' '.join(_norm(m.group()) for m in words[:best[1] if best[0] >= 0.8 else 3])!r}, best alias "
                  f"{best[2]!r} similarity {best[0]:.2f} (needs 0.80): {'accepted' if best[0] >= 0.8 else 'rejected'}")
    if best[0] < 0.8:
        return None
    rest = text[words[best[1] - 1].end():].lstrip(" \t\n,.!?;:-")
    norm_rest = " ".join(_norm(rest).split())
    if not norm_rest:
        debug("wake check: nothing after the wake word: bare wake")
        return ("wake", "")
    if norm_rest in {" ".join(_norm(p).split()) for p in cfg.stop_phrases}:
        debug(lambda: f"stop phrases: {norm_rest!r} matched")
        return ("stop", "")
    tokens = norm_rest.split()
    if all(t in SHORT_FILLERS for t in tokens) or (len(tokens) == 1 and len(tokens[0]) <= 2):
        debug(lambda: f"wake check: {norm_rest!r} is too short for a command: bare wake (short_command)")
        return ("wake", "short_command")
    debug(lambda: f"stop phrases: {norm_rest!r} matched none: a command")
    return ("command", rest)
