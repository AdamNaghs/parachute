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


@pytest.fixture(autouse=True)
def verified(monkeypatch, request, tmp_path):
    """No network, no real model check: the loaders get a stand-in for the checked folder (test_models covers it).
    The marker is a tmp file: no test reads the real one, so none deletes from the real cache."""
    import parachute.models as models
    monkeypatch.setattr(models, "MARKER", str(tmp_path / "model-mismatch.json"))
    if request.node.name != "test_transcribes_command":  # that one checks the real cached Whisper, read-only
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
    words = parakeet_mlx.boost.words
    monkeypatch.setattr(parakeet_mlx.boost, "words", lambda w, **kw: boosted.append(w) or words(w, **kw))
    monkeypatch.setattr(stt.mlx_whisper, "transcribe", lambda *a, **kw: pytest.fail("Whisper ran for Parakeet"))
    cfg = Stt(model=PARAKEET, language="en", app_vocab=False)
    t = stt.Transcriber(cfg, "computah", ["computer"])
    assert t.transcribe(np.zeros(32000, np.float32)) == "Computah, open Safari."
    t.transcribe(np.zeros(16000, np.float32))
    assert loads == [f"/verified/{PARAKEET}"] and len(boosted) == 1  # the checked folder, not the repo id  # loaded once; the booster is built once too
    assert boosted[0] == dict.fromkeys(["computah", "skydive", "safari", "brave", "finder", "slack", "gmail",
                                        "computer"], stt.BOOST)
    assert model.mels[0][0] == ("mel", (32000,), "mlx.core.float32")
    assert type(model.mels[0][1].decoding).__name__ == "Beam"
    cfg.initial_prompt = "Computah. Xcode."  # the menu: the booster follows
    t.transcribe(np.zeros(16000, np.float32))
    assert list(boosted[-1]) == ["computah", "xcode", "computer"]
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
