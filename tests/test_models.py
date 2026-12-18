"""SEC2: pinned speech models. Fake caches only: no network, no real model; nothing touches the real HF cache."""
import hashlib
import json
from pathlib import Path

import pytest

import parachute.models as models
from parachute.models import PINS, WHISPER

GOOD, BAD = b"good weights", b"evil weights"
REV = PINS[WHISPER]["revision"]


@pytest.fixture
def cache(tmp_path, monkeypatch):
    """A fake HF cache with WHISPER's pinned revision, laid out as huggingface_hub does (snapshot links to blobs),
    pinned to test values; HOME is tmp, so the marker is too. hf_hub_download only returns the snapshot path."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setitem(PINS, WHISPER, {"revision": REV, "files": {
        "config.json": (3, hashlib.sha256(b"{}\n").hexdigest()),
        "weights.safetensors": (len(GOOD), hashlib.sha256(GOOD).hexdigest())}})
    hub = tmp_path / "hub"
    repo = hub / "models--mlx-community--whisper-large-v3-turbo"
    (repo / "blobs").mkdir(parents=True)
    (repo / "snapshots" / REV).mkdir(parents=True)
    for name, data in (("config.json", b"{}\n"), ("weights.safetensors", GOOD)):
        blob = repo / "blobs" / hashlib.sha1(data).hexdigest()
        blob.write_bytes(data)
        (repo / "snapshots" / REV / name).symlink_to(Path("../..") / "blobs" / blob.name)
    downloads = []

    def download(model, name, revision, cache_dir, force_download):
        downloads.append((model, name, revision, force_download))
        return str(Path(cache_dir) / f"models--{model.replace('/', '--')}" / "snapshots" / revision / name)
    monkeypatch.setattr(models, "hf_hub_download", download)
    return hub, repo / "snapshots" / REV, downloads


def write(entry: Path, data: bytes) -> None:
    entry.resolve().write_bytes(data)  # through the link, as a tampering process would


def test_good_files_pass_and_the_loader_gets_the_snapshot_folder(cache):
    hub, snap, downloads = cache
    assert models.model_dir(WHISPER, str(hub)) == snap
    assert downloads == [(WHISPER, n, REV, False) for n in PINS[WHISPER]["files"]]  # the pinned revision and files
    assert not Path("~/.parachute/model-mismatch.json").expanduser().exists()


@pytest.mark.parametrize("tamper", ["size", "hash", "missing"])
def test_a_wrong_size_hash_or_missing_file_is_never_loaded(cache, capsys, tamper):
    hub, snap, _ = cache
    entry = snap / "weights.safetensors"
    if tamper == "size":
        write(entry, GOOD + b"!")
    elif tamper == "hash":
        write(entry, BAD)  # same size
    else:
        entry.resolve().unlink()
    assert models.check(snap, PINS[WHISPER]["files"]) == ["weights.safetensors"]
    with pytest.raises(models.ModelMismatch) as e:
        models.model_dir(WHISPER, str(hub))
    assert e.value.menu == "Speech model files don't match; choose Restart Parachute to download them again"
    assert capsys.readouterr().out == "stt: model check failed (weights.safetensors)\n"  # the name only, no path
    assert models.marked(WHISPER) == ["weights.safetensors"]


def test_next_start_deletes_only_the_mismatching_blob_then_downloads_again(cache):
    hub, snap, downloads = cache
    write(snap / "weights.safetensors", BAD)
    with pytest.raises(models.ModelMismatch):
        models.model_dir(WHISPER, str(hub))
    bad_blob = (snap / "weights.safetensors").resolve()
    keep = sorted(p for p in hub.rglob("*") if p not in (bad_blob, snap / "weights.safetensors"))
    from parachute.stt import load_message
    assert load_message(WHISPER, str(hub)).startswith("Downloading")  # the next start's status

    def redownload(model, name, revision, cache_dir, force_download):  # the real one writes a new blob and link
        downloads.append((name, force_download))
        if not (snap / name).exists():
            (snap / name).write_bytes(GOOD)
        return str(snap / name)
    models.hf_hub_download = redownload  # restored by the fixture's monkeypatch
    assert models.model_dir(WHISPER, str(hub)) == snap
    assert downloads[-2:] == [("config.json", False), ("weights.safetensors", True)]  # only the bad one, forced
    assert not bad_blob.exists() and sorted(p for p in hub.rglob("*") if p != snap / "weights.safetensors") == keep
    assert models.marked(WHISPER) == []  # passed: nothing to download again


def test_a_second_mismatch_shows_the_error_again_and_does_not_loop(cache):
    hub, snap, downloads = cache
    write(snap / "weights.safetensors", BAD)
    for _ in range(2):
        with pytest.raises(models.ModelMismatch):
            models.model_dir(WHISPER, str(hub))
        (snap / "weights.safetensors").write_bytes(BAD)  # the "download" brings the bad file back
    assert len(downloads) == 4  # one download per start, no retry within one


def test_a_snapshot_link_out_of_the_cache_never_deletes_its_target(cache, tmp_path):
    hub, snap, _ = cache
    user_file = tmp_path / "Documents" / "thesis.docx"
    user_file.parent.mkdir()
    user_file.write_bytes(b"years of work")
    (snap / "weights.safetensors").unlink()
    (snap / "weights.safetensors").symlink_to(user_file)
    with pytest.raises(models.ModelMismatch):
        models.model_dir(WHISPER, str(hub))
    models.drop(hub, WHISPER, "weights.safetensors")
    assert user_file.read_bytes() == b"years of work"  # only the link went
    assert not (snap / "weights.safetensors").is_symlink()


def test_a_link_into_another_repos_blobs_or_a_symlinked_snapshot_deletes_nothing_outside(cache, tmp_path):
    hub, snap, _ = cache
    other = hub / "models--org--other" / "blobs"
    other.mkdir(parents=True)
    (other / "x").write_bytes(b"other model")
    (snap / "config.json").unlink()
    (snap / "config.json").symlink_to(other / "x")
    models.drop(hub, WHISPER, "config.json")
    assert (other / "x").exists() and not (snap / "config.json").is_symlink()
    folder = tmp_path / "Documents"
    folder.mkdir()
    (folder / "weights.safetensors").write_bytes(b"a user file with the same name")
    real = snap.with_name("real")
    snap.rename(real)
    snap.symlink_to(folder)  # the snapshot dir itself points out of the cache
    models.drop(hub, WHISPER, "weights.safetensors")
    assert (folder / "weights.safetensors").exists() and snap.is_symlink()


def test_a_blob_in_the_shared_store_is_left_to_the_forced_download(cache):
    """huggingface_hub 2.x: the repo's blob is a link into <cache>/blobs/<xx>/<hash>, outside the repo's own blobs/
    dir. drop() unlinks only the snapshot entry; the store and the repo's link stay (the forced download replaces
    the link and republishes the store entry itself)."""
    hub, snap, _ = cache
    entry = snap / "weights.safetensors"
    repo_link = entry.resolve()
    store = hub / "blobs" / "78" / ("7" * 64)
    store.parent.mkdir(parents=True)
    store.write_bytes(BAD)
    repo_link.unlink()
    repo_link.symlink_to(Path("../..") / "blobs" / "78" / store.name)
    assert entry.resolve() == store.resolve()
    models.drop(hub, WHISPER, "weights.safetensors")
    assert store.read_bytes() == BAD and repo_link.is_symlink() and not entry.is_symlink()


def test_a_forged_marker_names_only_pinned_files(cache):
    hub, snap, _ = cache
    marker = Path("~/.parachute/model-mismatch.json").expanduser()
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({WHISPER: {"revision": REV, "files": ["../../../../etc", "weights.safetensors"]}}))
    assert models.marked(WHISPER) == ["weights.safetensors"]
    marker.write_text(json.dumps({WHISPER: {"revision": "0" * 40, "files": ["weights.safetensors"]}}))
    assert models.marked(WHISPER) == []  # another revision's marker: nothing to delete
    marker.write_text("not json")
    assert models.marked(WHISPER) == []


def test_the_pins_cover_every_file_the_loaders_open(tmp_path, monkeypatch):
    """Both loaders run on a folder of the pinned names; every file they open (config via open, weights via
    mx.load / load_weights) must be pinned. The real pins: two STT_MODELS, a 40-hex revision each."""
    import mlx.core as mx
    import mlx_whisper.load_models as wl
    import parakeet_mlx.utils as pu

    from parachute.config import STT_MODELS
    assert set(PINS) == set(STT_MODELS)
    opened, real_open = [], open

    class Stop(Exception):
        pass

    def spy(path, *a, **kw):
        opened.append(Path(path).name)
        return real_open(path, *a, **kw)

    def stop(path, *a, **kw):
        opened.append(Path(path).name)
        raise Stop
    monkeypatch.setattr(wl, "open", spy, raising=False)
    monkeypatch.setattr(pu, "open", spy, raising=False)
    monkeypatch.setattr(mx, "load", stop)
    monkeypatch.setattr(wl, "snapshot_download", lambda **kw: pytest.fail("resolved the repo id"))
    monkeypatch.setattr(pu, "hf_hub_download", lambda *a, **kw: pytest.fail("resolved the repo id"))
    monkeypatch.setattr(pu, "from_config", lambda config: type("M", (), {"load_weights": staticmethod(stop)})())
    dims = dict.fromkeys(["n_mels", "n_audio_ctx", "n_audio_state", "n_audio_head", "n_audio_layer", "n_vocab",
                          "n_text_ctx", "n_text_state", "n_text_head", "n_text_layer"], 1)
    for model, load in zip(STT_MODELS, (wl.load_model, pu.from_pretrained)):
        assert len(PINS[model]["revision"]) == 40 and int(PINS[model]["revision"], 16) >= 0
        folder = tmp_path / model.replace("/", "--")
        folder.mkdir()
        for name in PINS[model]["files"]:
            (folder / name).write_text(json.dumps(dims))
        opened.clear()
        with pytest.raises(Stop):
            load(str(folder))
        assert opened and set(opened) <= set(PINS[model]["files"]), (model, opened)
        assert set(opened) == set(PINS[model]["files"])  # and nothing pinned goes unused
