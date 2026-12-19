import importlib
import subprocess
import sys
import types
import wave
from pathlib import Path

import numpy as np
import pytest
from huggingface_hub import try_to_load_from_cache

from parachute.config import STT_MODELS, Stt

WHISPER = STT_MODELS[0]

ROOT = Path(__file__).resolve().parents[1]
CLIPS = ROOT / "testdata/clips/stt"


REAL_MODEL_TESTS = {"test_transcribes_command", "test_parakeet_no_longer_loops_on_the_wake_word",
                    "test_parakeet_live_stream_on_a_clip",
                    "test_parakeet_invents_no_app_names_from_babble_before_the_wake_word",
                    "test_parakeet_timed_words_on_a_clip"}


@pytest.fixture(autouse=True)
def verified(monkeypatch, request, tmp_path):
    """No network, no real model check: the loaders get a stand-in for the checked folder (test_models covers it).
    The marker is a tmp file: no test reads the real one, so none deletes from the real cache."""
    import parachute.models as models
    monkeypatch.setattr(models, "MARKER", str(tmp_path / "model-mismatch.json"))
    if request.node.name not in REAL_MODEL_TESTS:  # those check the real cached model, read-only
        import parachute.stt as stt
        monkeypatch.setattr(stt, "model_dir", lambda model: f"/verified/{model}")


@pytest.mark.skipif(not isinstance(try_to_load_from_cache(WHISPER, "config.json"), str),
                    reason="Whisper model not downloaded (run Transcriber.warm() once)")
def test_transcribes_command():
    from parachute.stt import Transcriber

    path = CLIPS / "daniel_safari.wav"
    if not path.exists():
        subprocess.run([ROOT / "scripts/make_clips.sh", CLIPS, "Daniel (English (UK))",
                        "Computah, open Safari and go to apple.com", "daniel_safari"], check=True)
    with wave.open(str(path)) as f:
        audio = np.frombuffer(f.readframes(f.getnframes()), np.int16).astype(np.float32) / 32768
    text = Transcriber(Stt(model=WHISPER)).transcribe(audio).lower()
    assert text == text.strip()
    for word in ("open", "safari", "apple.com"):
        assert word in text


def test_prompt_appends_app_names(tmp_path, monkeypatch):
    import parachute.stt as stt

    a, b = tmp_path / "a", tmp_path / "b"
    for d, apps in ((a, ["Safari", "Brave Browser"]), (b, ["Brave Browser", "Zed"])):
        for app in apps:
            (d / f"{app}.app").mkdir(parents=True)
    (a / "notes.txt").touch()
    (a / ".Hidden.app").mkdir()
    (a / "Sub").mkdir()
    (a / "Sub" / "Nested.app").mkdir()  # only apps directly in the folder count
    monkeypatch.setattr(stt, "APP_DIRS", (str(a), str(b)))
    cfg = Stt(initial_prompt="Computah.", app_vocab=True)
    assert stt.build_prompt(cfg) == "Computah. Brave Browser, Safari, Zed"
    assert stt.build_prompt(Stt(initial_prompt="Computah.", app_vocab=False)) == "Computah."
    monkeypatch.setattr(stt, "PROMPT_CAP_TOKENS", stt._tokens("Computah. Brave Browser, Safari"))
    assert stt.build_prompt(cfg) == "Computah. Brave Browser, Safari"


def test_prompt_starts_with_the_wake_word():
    import parachute.stt as stt

    cfg = Stt(initial_prompt="Computah. Skydive, Safari.", app_vocab=False)
    assert stt.build_prompt(cfg, "jarvis") == "Jarvis. Computah. Skydive, Safari."  # a new word, spelled right
    assert stt.build_prompt(cfg, "computah") == cfg.initial_prompt  # already there (any case): unchanged
    assert stt.build_prompt(cfg) == cfg.initial_prompt
    assert stt.build_prompt(Stt(initial_prompt="", app_vocab=False), "hey jarvis") == "Hey jarvis."


def test_transcribe_reads_language_and_prompt_live(monkeypatch):
    import parachute.stt as stt

    calls = []
    monkeypatch.setattr(stt.mlx_whisper, "transcribe", lambda audio, **kw: calls.append(kw) or {"text": " hi "})
    cfg = Stt(model=WHISPER, language="en", initial_prompt="Skydive.", app_vocab=False)
    t = stt.Transcriber(cfg, "jarvis")
    assert t.transcribe(np.zeros(160, np.float32)) == "hi"
    cfg.language, cfg.initial_prompt = "", "Slack."  # menu bar: auto-detect, new prompt, no restart
    t.transcribe(np.zeros(160, np.float32))
    assert [(c["language"], c["initial_prompt"]) for c in calls] == [("en", "Jarvis. Skydive."), (None, "Jarvis. Slack.")]


def cache_pinned(hub, model, names=None):
    """A fake HF cache holding model's pinned revision (the listed files, empty: load_message only looks)."""
    from parachute.models import PINS
    snap = hub / f"models--{model.replace('/', '--')}" / "snapshots" / PINS[model]["revision"]
    snap.mkdir(parents=True, exist_ok=True)
    for name in PINS[model]["files"] if names is None else names:
        (snap / name).write_text("")


def test_load_message_says_downloading_unless_every_pinned_file_is_cached(tmp_path, monkeypatch):
    import parachute.models as models
    from parachute.stt import load_message
    assert load_message(WHISPER, cache_dir=str(tmp_path)) == "Downloading speech model (about 1.6 GB)…"
    cache_pinned(tmp_path, WHISPER, ["config.json"])
    assert load_message(WHISPER, cache_dir=str(tmp_path)) == "Downloading speech model (about 1.6 GB)…"
    cache_pinned(tmp_path, WHISPER)
    assert load_message(WHISPER, cache_dir=str(tmp_path)) == "Loading speech model…"
    models._mark(WHISPER, ["weights.safetensors"])  # the last start's check failed: it downloads again
    assert load_message(WHISPER, cache_dir=str(tmp_path)) == "Downloading speech model (about 1.6 GB)…"


def test_transcribe_debug_line_has_text_language_and_time(monkeypatch, capsys, debug_on):
    import parachute.stt as stt

    monkeypatch.setattr(stt.mlx_whisper, "transcribe", lambda audio, **kw: {"text": " Commuter, open Safari. ",
                                                                            "language": "en"})
    t = stt.Transcriber(Stt(model=WHISPER, app_vocab=False), "computah")
    assert t.transcribe(np.zeros(32000, np.float32)) == "Commuter, open Safari."
    out = capsys.readouterr().out
    assert out.startswith("debug: stt[whisper]: 'Commuter, open Safari.' (language en, ") and out.endswith(
        " s, 2.00 s of audio)\n")
    debug_on.log.debug = False
    t.transcribe(np.zeros(160, np.float32))
    assert capsys.readouterr().out == ""


PARAKEET = "mlx-community/parakeet-tdt-0.6b-v3"


def test_backend_follows_the_model():
    import parachute.stt as stt
    assert [stt.backend(m) for m in ("mlx-community/whisper-large-v3-turbo", PARAKEET, "/x/Parakeet-local")] == [
        "whisper", "parakeet", "parakeet"]
    assert stt.Transcriber(Stt(model=WHISPER, app_vocab=False)).supports_language is True
    assert stt.Transcriber(Stt(model=PARAKEET, app_vocab=False)).supports_language is False


def test_boost_words_are_the_prompt_words_plus_the_aliases():
    import parachute.stt as stt
    t = stt.Transcriber(Stt(app_vocab=False), "computah", ["computer", "compute ah", "Computah"])
    assert stt.boost_words(t.prompt, t.aliases) == ["computah", "skydive", "safari", "brave", "finder", "slack",
                                                    "gmail", "computer", "compute ah"]


def test_once_words_pays_each_word_once_per_hypothesis():
    """L1: boost.words pays a word every time it completes, which rewarded "brave brave brave…"; once_words pays
    it once. Same bonus as boost.words for the first time."""
    from parakeet_mlx import boost

    import parachute.stt as stt

    def total(machine, text):
        state, score = machine.start, machine.potential(machine.start)
        for char in text:
            state, delta = boost.advance(machine, state, char)
            score += delta
        return round(score + boost.settle(machine, state), 6)
    weights = {"brave": 4.0, "safari": 4.0}
    once, every = stt.once_words(weights), boost.words(weights)
    assert total(once, "open brave") == total(every, "open brave") == 4.0
    assert total(every, "brave brave brave brave") == 16.0  # the runaway
    assert total(once, "brave brave brave brave") == 4.0
    assert total(once, "brave and safari, brave.") == 8.0
    assert total(once, "braver") == total(every, "braver") == 0.0  # whole words only, as before
    wake = stt.once_words({"computah": 2.0, "computer": 2.0, "compute ah": 2.0, "brave": 4.0},
                          {"computah", "computer", "compute ah"})
    assert total(wake, "computah computer, compute ah") == 2.0  # the wake word and aliases share one bonus
    assert total(wake, "compute ah brave") == 6.0


def test_the_model_is_read_once_a_new_one_needs_a_restart(monkeypatch):
    import parachute.stt as stt
    calls = []
    monkeypatch.setattr(stt.mlx_whisper, "transcribe", lambda audio, **kw: calls.append(kw) or {"text": "hi"})
    cfg = Stt(model=WHISPER, app_vocab=False)
    t = stt.Transcriber(cfg, "computah")
    cfg.model = PARAKEET  # the menu saved it: applies at the restart that builds a new Transcriber
    t.transcribe(np.zeros(160, np.float32))
    assert calls[0]["path_or_hf_repo"] == f"/verified/{WHISPER}" and t.backend == "whisper"


class FakeParakeet:
    def __init__(self):
        self.preprocessor_config = type("P", (), {"sample_rate": 16000})()
        self.vocabulary, self.mels = ["▁comp", "utah", "▁open"], []

    def generate(self, mel, decoding_config):
        self.mels.append((mel, decoding_config))
        return [type("R", (), {"text": " Computah, <unk> open Safari. "})()]


def test_parakeet_transcribes_in_memory_with_boosted_words(monkeypatch, capsys, debug_on):
    import parakeet_mlx
    import parakeet_mlx.audio

    import parachute.stt as stt
    model, loads, boosted = FakeParakeet(), [], []
    monkeypatch.setattr(parakeet_mlx, "from_pretrained", lambda repo: loads.append(repo) or model)
    monkeypatch.setattr(parakeet_mlx.audio, "get_logmel", lambda x, cfg: ("mel", x.shape, str(x.dtype)))
    words = stt.once_words
    monkeypatch.setattr(stt, "once_words", lambda w, shared: boosted.append((w, shared)) or words(w, shared))
    monkeypatch.setattr(stt.mlx_whisper, "transcribe", lambda *a, **kw: pytest.fail("Whisper ran for Parakeet"))
    cfg = Stt(model=PARAKEET, language="en", app_vocab=False)
    t = stt.Transcriber(cfg, "computah", ["computer"])
    assert t.transcribe(np.zeros(32000, np.float32)) == "Computah, open Safari."
    t.transcribe(np.zeros(16000, np.float32))
    assert loads == [f"/verified/{PARAKEET}"] and len(boosted) == 1  # the checked folder, loaded once; one booster
    assert boosted[0] == ({"computah": stt.WAKE_BOOST, **dict.fromkeys(["skydive", "safari", "brave", "finder", "slack",
                                                                     "gmail"], stt.BOOST), "computer": stt.WAKE_BOOST},
                          {"computah", "computer"})
    assert model.mels[0][0] == ("mel", (32000,), "mlx.core.float32")
    assert type(model.mels[0][1].decoding).__name__ == "Beam"
    cfg.initial_prompt = "Computah. Xcode."  # the menu: the booster follows
    t.transcribe(np.zeros(16000, np.float32))
    assert list(boosted[-1][0]) == ["computah", "xcode", "computer"]
    assert capsys.readouterr().out.startswith("debug: stt[parakeet]: 'Computah, open Safari.' (language n/a, ")


def test_parakeet_refuses_a_model_that_isnt_16_khz(monkeypatch):
    import parakeet_mlx

    import parachute.stt as stt
    model = FakeParakeet()
    model.preprocessor_config.sample_rate = 22050
    monkeypatch.setattr(parakeet_mlx, "from_pretrained", lambda repo: model)
    with pytest.raises(RuntimeError, match="22050 Hz"):
        stt.Transcriber(Stt(model=PARAKEET, app_vocab=False)).transcribe(np.zeros(160, np.float32))


def test_load_message_names_the_parakeet_download(tmp_path):
    from parachute.stt import load_message
    assert load_message(PARAKEET, cache_dir=str(tmp_path)) == "Downloading speech model (about 2.5 GB)…"


def test_parakeet_is_the_default_and_the_example_config_says_so():
    from pathlib import Path

    import parachute.stt as stt
    assert Stt().model == PARAKEET and stt.backend(Stt().model) == "parakeet"
    example = (Path(stt.__file__).parent / "config.example.toml").read_text()
    assert f'model = "{PARAKEET}"' in example and WHISPER in example  # the comment names Whisper's id to copy


def test_upgrader_downloads_parakeet_and_never_falls_back_to_whisper(tmp_path, monkeypatch):
    import parakeet_mlx

    import parachute.models as models
    import parachute.stt as stt
    hub = tmp_path / "hub"  # an HF cache holding only Whisper, as 0.1.0 left it
    monkeypatch.setattr(models.constants, "HF_HUB_CACHE", str(hub))
    cache_pinned(hub, WHISPER)
    before = sorted(p.relative_to(hub) for p in hub.rglob("*"))
    assert stt.load_message(Stt().model, cache_dir=str(hub)) == "Downloading speech model (about 2.5 GB)…"
    assert stt.load_message(WHISPER, cache_dir=str(hub)) == "Loading speech model…"

    def offline(*a, **kw):
        raise OSError("offline: /Users/someone/.cache/huggingface token=hf_secret")
    monkeypatch.setattr(models, "hf_hub_download", offline)
    monkeypatch.setattr(stt, "model_dir", models.model_dir)  # the real one: its download fails
    monkeypatch.setattr(parakeet_mlx, "from_pretrained", lambda *a: pytest.fail("loaded without a download"))
    monkeypatch.setattr(stt.mlx_whisper, "transcribe", lambda *a, **kw: pytest.fail("fell back to Whisper"))
    with pytest.raises(OSError):
        stt.Transcriber(Stt()).warm()
    assert sorted(p.relative_to(hub) for p in hub.rglob("*")) == before  # Whisper's weights untouched


def test_download_error_names_the_model_and_fits_the_menu():
    import parachute.stt as stt
    assert stt.download_error(PARAKEET) == "Couldn't download Parakeet v3: pick Whisper in Speech Model"
    assert stt.download_error(WHISPER) == "Couldn't download Whisper: pick Parakeet v3 in Speech Model"
    assert all(len(stt.download_error(m)) <= 60 for m in STT_MODELS)  # the Stopped line cuts at 60


@pytest.mark.parametrize("language,warned", [("en", False), ("", False), ("uk", False), ("ja", True),
                                             ("x" * 40, True)])
def test_parakeet_warns_once_about_a_language_it_lacks(language, warned, capsys):
    import parachute.stt as stt
    stt.Transcriber(Stt(language=language, app_vocab=False))
    stt.Transcriber(Stt(model=WHISPER, language=language, app_vocab=False))  # Whisper: never
    out = capsys.readouterr().out
    assert out == (f"stt: Parakeet doesn't support language {language[:10]!r}; choose Whisper in Speech Model "
                   "for it\n" if warned else "")


def test_without_numba_and_scipy_mlx_whisper_imports_with_a_no_op_jit(monkeypatch):
    """The app ships neither (B1): the stub stands in, so mlx_whisper.transcribe still imports."""
    import parachute.stt as stt

    for name in [n for n in sys.modules if n.split(".")[0] in ("numba", "llvmlite", "scipy", "mlx_whisper")]:
        monkeypatch.delitem(sys.modules, name)
    for name in ("numba", "scipy", "scipy.signal"):
        monkeypatch.setitem(sys.modules, name, None)  # None: importing it raises ImportError, as in the app
    stt._stub_timestamp_deps()
    transcribe = importlib.import_module("mlx_whisper.transcribe")

    def f():
        return 1
    jit = sys.modules["numba"].jit
    assert jit(f) is f and jit(nopython=True, parallel=True)(f) is f  # both @jit and @jit(...)
    assert type(sys.modules["mlx_whisper.timing"].dtw_cpu) is types.FunctionType and callable(transcribe.transcribe)


def _parakeet_cached() -> bool:
    from parachute.models import PINS
    pin = PINS[PARAKEET]
    return all(isinstance(try_to_load_from_cache(PARAKEET, n, revision=pin["revision"]), str) for n in pin["files"])


@pytest.mark.skipif(not _parakeet_cached(), reason="Parakeet model not downloaded")
def test_parakeet_no_longer_loops_on_the_wake_word(tmp_path):
    """L1, offline on the real model: "Computah" then 4 s of noise. The old booster (boost.words: every completed
    word paid again) decoded a run of wake words; the app's (once_words) pays each word once: no run, and the
    transcript is a bare wake: nothing to type."""
    import re

    from parakeet_mlx import Beam, DecodingConfig, boost

    import parachute.stt as stt
    from parachute.config import Wake
    from parachute.wake import loop_counts, parse_command
    subprocess.run([ROOT / "scripts/make_clips.sh", tmp_path, "Samantha (English (US))", "Computah", "wake"],
                   check=True, stdout=subprocess.DEVNULL)
    with wave.open(str(tmp_path / "wake.wav")) as f:
        wake = np.frombuffer(f.readframes(f.getnframes()), np.int16).astype(np.float32) / 32768
    noise = (np.random.default_rng(0).standard_normal(4 * 16000) * 0.02).astype(np.float32)
    audio = np.concatenate([wake, noise])
    t = stt.Transcriber(Stt(), Wake().word, Wake().aliases)
    t.warm()
    wake_words = re.compile(r"\b(computah|computer|compute ah|compute|komputah|computa)\b", re.I)
    t._prompt()
    t._decoding = DecodingConfig(decoding=Beam(booster=boost.lift(boost.prebind(str.lower, boost.words(
        dict.fromkeys(stt.boost_words(t.prompt, t.aliases), 4.0))), t._parakeet.vocabulary)))  # L1's BOOST
    assert len(wake_words.findall(t.transcribe(audio))) >= 4  # the loop, reproduced
    t._decoding = None  # the app's own
    text = t.transcribe(audio)
    assert loop_counts(text, Wake())[1] < 3 and parse_command(text, Wake()) in (("wake", ""), ("wake", "short_command"))


# --- T1b: the live transcript worker (audio.Live) on a Transcriber ---

class StreamingFake(FakeParakeet):
    """FakeParakeet with parakeet-mlx's streaming API; events: what ran, in order, from any thread."""
    def __init__(self, events):
        super().__init__()
        self.events, self.configs = events, []

    def generate(self, mel, decoding_config):
        self.events.append("batch")
        self.configs.append(decoding_config)
        return super().generate(mel, decoding_config)

    def transcribe_stream(self, keep_original_attention=False, decoding_config=None, **kw):
        events, outer = self.events, self

        class S:
            finalized_tokens, draft_tokens = [], []

            def __enter__(self):
                events.append(("enter", keep_original_attention, type(decoding_config.decoding).__name__))
                outer.configs.append(decoding_config)
                return self

            def __exit__(self, *a):
                events.append("exit")

            def add_audio(self, audio):
                events.append(("add", audio.shape[0]))
                self.finalized_tokens = [type("T", (), {"text": " Computah,"})()]
                self.draft_tokens = [type("T", (), {"text": " open<unk>"})()]
        return S()


def wait_until(pred, timeout=5.0):
    import time
    end = time.monotonic() + timeout
    while not pred() and time.monotonic() < end:
        time.sleep(0.01)
    return pred()


def test_live_stream_is_closed_before_the_batch_transcription_runs(monkeypatch):
    """The stream holds stt.lock from open to close: a batch transcription asked for meanwhile waits for it."""
    import threading

    import parakeet_mlx

    import parachute.stt as stt
    from parachute.audio import Live
    events, texts = [], []
    monkeypatch.setattr(parakeet_mlx, "from_pretrained", lambda repo: StreamingFake(events))
    monkeypatch.setattr(parakeet_mlx.audio, "get_logmel", lambda x, cfg: "mel")
    t = stt.Transcriber(Stt(model=PARAKEET, app_vocab=False), "computah")
    live = Live(t, lambda final, draft: texts.append((final, draft)))
    for _ in range(12):  # 1.2 s in 0.1 s blocks: two 0.5 s chunks
        live.feed(np.zeros(1600, np.float32), True)
    assert wait_until(lambda: len(texts) == 2)
    booster = t._decoding.decoding.booster
    batch = threading.Thread(target=t.transcribe, args=(np.zeros(1600, np.float32),))
    batch.start()
    batch.join(0.2)
    assert batch.is_alive() and "batch" not in events  # waiting for the lock the stream holds
    live.close()
    batch.join(5)
    assert events == [("enter", True, "Beam"), ("add", 8000), ("add", 8000), "exit", "batch"]
    stream_cfg, batch_cfg = t._parakeet.configs
    assert stream_cfg is batch_cfg is t._decoding  # one shared config (the L1 booster), never replaced or copied
    assert batch_cfg.decoding.booster is booster  # the stream didn't change it
    assert texts[0] == (" Computah,", " open")  # <unk> dropped; the draft keeps its space


def test_live_stream_starts_no_chunk_in_trailing_silence(monkeypatch):
    import parakeet_mlx

    import parachute.stt as stt
    from parachute.audio import Live
    events = []
    monkeypatch.setattr(parakeet_mlx, "from_pretrained", lambda repo: StreamingFake(events))
    t = stt.Transcriber(Stt(model=PARAKEET, app_vocab=False), "computah")
    live = Live(t, lambda final, draft: None)
    for _ in range(5):
        live.feed(np.zeros(1600, np.float32), True)  # 0.5 s of speech: one chunk
    assert wait_until(lambda: ("add", 8000) in events)
    for _ in range(15):
        live.feed(np.zeros(1600, np.float32), False)  # then the VAD hears silence: 1.5 s more, no chunk starts
    import time
    time.sleep(0.2)
    live.close()
    assert events.count(("add", 8000)) == 1 and events[-1] == "exit"


@pytest.mark.skipif(not _parakeet_cached(), reason="Parakeet model not downloaded")
def test_parakeet_live_stream_on_a_clip():
    """Offline, the real model: the live text of a clip reads like it, and the batch transcription after the stream
    is exactly what it was before (the shared model is never changed)."""
    import parachute.stt as stt
    from parachute.audio import Live
    from parachute.config import Wake
    path = CLIPS / "daniel_safari.wav"  # made if missing, as test_transcribes_command does: testdata/ isn't tracked
    if not path.exists():
        subprocess.run([ROOT / "scripts/make_clips.sh", CLIPS, "Daniel (English (UK))",
                        "Computah, open Safari and go to apple.com", "daniel_safari"], check=True)
    with wave.open(str(path)) as f:
        audio = np.frombuffer(f.readframes(f.getnframes()), np.int16).astype(np.float32) / 32768
    t = stt.Transcriber(Stt(), Wake().word, Wake().aliases)
    before = t.transcribe(audio)
    texts = []
    live = Live(t, lambda final, draft: texts.append(final + draft))
    for i in range(0, len(audio) - len(audio) % 1600, 1600):
        live.feed(audio[i:i + 1600], True)
    assert wait_until(lambda: len(texts) >= len(audio) // 8000, timeout=30)
    live.close()
    assert "safari" in texts[-1].lower() and t.transcribe(audio) == before


@pytest.mark.skipif(not _parakeet_cached(), reason="Parakeet model not downloaded")
def test_parakeet_invents_no_app_names_from_babble_before_the_wake_word(tmp_path):
    """L1b, offline on the real model: 1-1.5 s of speech-like babble (3 reversed sentences, overlapped), then
    "Computah". The VAD calls babble speech, so the 2 s lookback keeps it; at BOOST 4.0 Parakeet bought app names from
    it ("Slack brave computer.", rejected: no wake word first); at the app's BOOST it decodes none."""
    import re

    import parachute.stt as stt
    from parachute.config import Wake
    from parachute.wake import parse_command

    def say(voice, text, stem):
        subprocess.run([ROOT / "scripts/make_clips.sh", tmp_path, voice, text, stem], check=True,
                       stdout=subprocess.DEVNULL)
        with wave.open(str(tmp_path / f"{stem}.wav")) as f:
            return np.frombuffer(f.readframes(f.getnframes()), np.int16).astype(np.float32) / 32768
    sam, dan = "Samantha (English (US))", "Daniel (English (UK))"
    wake = say(sam, "Computah", "wake")
    srcs = [say(sam, "We should meet again next week to talk about the budget", "a"),
            say(sam, "Can you send me the report before lunch tomorrow", "b"),
            say(dan, "The train was late because of the snow this morning", "c")]
    clips = []
    for level in (0.01, 0.02, 0.05):
        for dur in (1.0, 1.5):
            babble = np.zeros(int(dur * 16000), np.float32)
            for s in srcs:
                r = s[::-1][:len(babble)]
                babble[:len(r)] += r
            clips.append(np.concatenate([babble / (babble.std() + 1e-9) * level, wake, np.zeros(16000, np.float32)]))
    apps = re.compile(r"\b(skydive|safari|brave|finder|slack|gmail)\b", re.I)

    def invented(text):
        m = re.search(r"comput", text, re.I)
        return bool(apps.search(text[:m.start()] if m else text))
    t = stt.Transcriber(Stt(), Wake().word, Wake().aliases)
    t.warm()
    boost = stt.BOOST
    try:
        stt.BOOST, t._decoding = 4.0, None
        assert sum(invented(t.transcribe(c)) for c in clips) >= 4  # the bug, reproduced
    finally:
        stt.BOOST, t._decoding = boost, None
    texts = [t.transcribe(c) for c in clips]
    assert not any(invented(x) for x in texts)
    assert sum(parse_command(x, Wake()) in (("wake", ""), ("wake", "short_command")) for x in texts) >= 4


# --- S1: start while talking


def test_live_stream_ends_when_on_text_says_so(monkeypatch):
    """The wake word confirmed: the stream ends and frees the model while the capture goes on."""
    import parakeet_mlx

    import parachute.stt as stt
    from parachute.audio import Live
    events = []
    monkeypatch.setattr(parakeet_mlx, "from_pretrained", lambda repo: StreamingFake(events))
    t = stt.Transcriber(Stt(model=PARAKEET, app_vocab=False), "computah")
    live = Live(t, lambda final, draft: True)
    for _ in range(15):
        live.feed(np.zeros(1600, np.float32), True)
    assert wait_until(lambda: "exit" in events) and events.count(("add", 8000)) == 1
    assert t.lock.acquire(timeout=1)  # freed for the prefix decode
    t.lock.release()
    live.close()
    assert len(live.audio()) == 15 * 1600  # the capture's audio is all there


def test_timed_words_joins_tokens_into_words_with_their_times(monkeypatch):
    """A leading space starts a word; word pieces and punctuation continue it; <unk> breaks it, as in the text."""
    import parachute.stt as stt

    def tok(text, start, end):
        return types.SimpleNamespace(text=text, start=start, end=end)
    tokens = [tok(" Com", 0.16, 0.24), tok("p", 0.24, 0.4), tok("uter", 0.4, 0.56), tok(",", 0.56, 0.72),
              tok(" op", 0.72, 0.88), tok("en", 0.88, 1.0), tok("<unk>", 1.0, 1.04), tok(" S", 1.04, 1.28),
              tok("afari", 1.28, 1.76)]
    t = stt.Transcriber(Stt(model=PARAKEET, app_vocab=False), "computah")
    monkeypatch.setattr(t, "_parakeet_result", lambda audio: types.SimpleNamespace(
        sentences=[types.SimpleNamespace(tokens=tokens[:5]), types.SimpleNamespace(tokens=tokens[5:])]))
    assert t.timed_words(np.zeros(16000, np.float32)) == [("Computer,", 0.16, 0.72), ("open", 0.72, 1.0),
                                                          ("Safari", 1.04, 1.76)]


@pytest.mark.skipif(not _parakeet_cached(), reason="Parakeet model not downloaded")
def test_parakeet_timed_words_on_a_clip():
    """Offline, the real model: word times are seconds into the clip, in order, and the words read like it."""
    import parachute.stt as stt
    from parachute.config import Wake
    path = CLIPS / "daniel_safari.wav"  # made if missing, as test_transcribes_command does: testdata/ isn't tracked
    if not path.exists():
        subprocess.run([ROOT / "scripts/make_clips.sh", CLIPS, "Daniel (English (UK))",
                        "Computah, open Safari and go to apple.com", "daniel_safari"], check=True)
    with wave.open(str(path)) as f:
        audio = np.frombuffer(f.readframes(f.getnframes()), np.int16).astype(np.float32) / 32768
    words = stt.Transcriber(Stt(), Wake().word, Wake().aliases).timed_words(audio)
    assert [w.lower().strip(",.") for w, _, _ in words][1:4] == ["open", "safari", "and"]
    assert all(start < end <= nxt + 1e-6 for (_, start, end), (_, nxt, _) in zip(words, words[1:]))
    assert words[-1][2] <= len(audio) / 16000


# --- K1: last_used timestamp inside stt.lock for every decode path and both backends ---

def test_last_used_updates_inside_lock_for_every_whisper_and_parakeet_path(monkeypatch):
    import parakeet_mlx

    import parachute.stt as stt
    ticks = iter([float(i) for i in range(1, 50)])
    monkeypatch.setattr(stt.time, "monotonic", lambda: next(ticks))

    # Whisper: transcribe, warm, and failing transcribe
    w_locked = []
    wt = stt.Transcriber(Stt(model=WHISPER, app_vocab=False), "computah")
    monkeypatch.setattr(stt.mlx_whisper, "transcribe",
                        lambda audio, **kw: (w_locked.append(wt.lock.locked()), {"text": "hi"})[1])
    t0 = wt.last_used
    wt.transcribe(np.zeros(160, np.float32))
    t1 = wt.last_used
    wt.warm()
    t2 = wt.last_used
    monkeypatch.setattr(stt.mlx_whisper, "transcribe",
                        lambda audio, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        wt.transcribe(np.zeros(160, np.float32))
    t3 = wt.last_used
    assert w_locked == [True, True] and t0 < t1 < t2 < t3

    # Parakeet: transcribe, warm, timed_words, and stream (enter, add, exit)
    events = []
    monkeypatch.setattr(parakeet_mlx, "from_pretrained", lambda repo: StreamingFake(events))
    monkeypatch.setattr(parakeet_mlx.audio, "get_logmel", lambda x, cfg: "mel")
    pt = stt.Transcriber(Stt(model=PARAKEET, app_vocab=False), "computah")
    gen = pt._load_parakeet().generate
    p_locked = []
    monkeypatch.setattr(pt._parakeet, "generate",
                        lambda mel, decoding_config: (p_locked.append(pt.lock.locked()), gen(mel, decoding_config))[1])
    monkeypatch.setattr(pt, "_parakeet_result",
                        lambda audio: (p_locked.append(pt.lock.locked()), types.SimpleNamespace(text="ok", sentences=[]))[1])
    p0 = pt.last_used
    pt.transcribe(np.zeros(160, np.float32))
    p1 = pt.last_used
    pt.warm()
    p2 = pt.last_used
    pt.timed_words(np.zeros(160, np.float32))
    p3 = pt.last_used
    with pt.lock, pt.stream() as s:
        p4 = pt.last_used
        s.add(np.zeros(1600, np.float32))
        p5 = pt.last_used
    p6 = pt.last_used
    assert p_locked == [True, True, True] and p0 < p1 < p2 < p3 < p4 < p5 < p6
