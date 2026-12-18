"""Open-vocabulary wake-word spotting + transcript matching. OWNER: task T1."""
import difflib
import itertools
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


LOOP_RUN = 4  # this many identical words in a row is a decoder loop (L1): "no no no" stays


def _wake_names(cfg: Wake) -> set[str]:
    return {_norm(n).replace(" ", "") for n in [cfg.word, *cfg.aliases]}


def _wake_at(toks: list[str], i: int, names: set[str]) -> int:
    """How many words at toks[i] spell a wake word or alias exactly (2 for "compute ah"), else 0."""
    for n in (2, 1):
        if len(toks) >= i + n and "".join(_norm(t) for t in toks[i:i + n]).replace(" ", "") in names:
            return n
    return 0


def loop_counts(text: str, cfg: Wake) -> tuple[int, int]:
    """(words, longest run of identical words) of a transcript, any wake word or alias counting as the same word:
    counts only, for the stt_loop ledger event."""
    toks = [t for t in re.findall(r"\S+", text) if _norm(t)]
    keys, i, names = [], 0, _wake_names(cfg)
    while i < len(toks):
        n = _wake_at(toks, i, names)
        keys.append("\0wake" if n else _norm(toks[i]))
        i += n or 1
    run = max((len(list(g)) for _, g in itertools.groupby(keys)), default=0)
    return len(toks), run


def _squash(rest: str, cfg: Wake) -> str:
    """Undo a decoder loop in the text after the wake word: drop every further leading wake word or alias
    ("computah computah open safari"), then cut each run of LOOP_RUN+ identical words (case and punctuation aside)
    to its first word, as written. Unchanged if neither applies."""
    toks, i, names = [t for t in re.findall(r"\S+", rest) if _norm(t)], 0, _wake_names(cfg)
    while n := _wake_at(toks, i, names):
        i += n
    runs = [list(g) for _, g in itertools.groupby(toks[i:], key=_norm)]
    if not i and all(len(r) < LOOP_RUN for r in runs):
        return rest
    return " ".join(t for r in runs for t in (r[:1] if len(r) >= LOOP_RUN else r))


def stop_prefix(text: str, cfg: Wake) -> bool:
    """T1b: text is a stop phrase or the start of one ("never" of "never mind"): the live box doesn't show it yet."""
    t = " ".join(_norm(text).split())
    return any(" ".join(_norm(p).split()).startswith(t) for p in cfg.stop_phrases)


def parse_command(text: str, cfg: Wake, quiet: bool = False) -> tuple[str, str] | None:
    """Check a Whisper transcript of "<wake word>, <command>".

    Returns None if it doesn't start with cfg.word or an alias (fuzzy, case/punctuation-insensitive),
    ("stop", "") if the remainder is one of cfg.stop_phrases,
    ("wake", "") if nothing follows the wake word,
    ("wake", "short_command") if only fillers or one token of at most 2 letters follow ("Compute a"), or only more
    wake words (a decoder loop),
    ("command", "<remainder with original casing>") otherwise. The remainder is _squash()ed first.
    quiet (T1b's live text, which is never logged): no debug lines.
    """
    log = (lambda msg: None) if quiet else debug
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
    log(lambda: f"wake check: first words {' '.join(_norm(m.group()) for m in words[:best[1] if best[0] >= 0.8 else 3])!r}, best alias "
                  f"{best[2]!r} similarity {best[0]:.2f} (needs 0.80): {'accepted' if best[0] >= 0.8 else 'rejected'}")
    if best[0] < 0.8:
        return None
    rest = text[words[best[1] - 1].end():].lstrip(" \t\n,.!?;:-")
    squashed = _squash(rest, cfg)
    if squashed != rest and not _norm(squashed):
        log("wake check: only more wake words after the wake word: bare wake (short_command)")
        return ("wake", "short_command")
    rest = squashed
    norm_rest = " ".join(_norm(rest).split())
    if not norm_rest:
        log("wake check: nothing after the wake word: bare wake")
        return ("wake", "")
    if norm_rest in {" ".join(_norm(p).split()) for p in cfg.stop_phrases}:
        log(lambda: f"stop phrases: {norm_rest!r} matched")
        return ("stop", "")
    tokens = norm_rest.split()
    if all(t in SHORT_FILLERS for t in tokens) or (len(tokens) == 1 and len(tokens[0]) <= 2):
        log(lambda: f"wake check: {norm_rest!r} is too short for a command: bare wake (short_command)")
        return ("wake", "short_command")
    log(lambda: f"stop phrases: {norm_rest!r} matched none: a command")
    return ("command", rest)
