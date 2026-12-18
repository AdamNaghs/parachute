"""Pinned speech models (SEC2): the Hugging Face revision and the sha256 + size of every file Parachute loads.
A cached file that doesn't match is never loaded. OWNER: task SEC2.

To update a pin (a new upstream revision):
  1. read the revision and each file's lfs.sha256 / size from the API:
     huggingface_hub.model_info(repo, revision=<sha>, files_metadata=True).siblings
  2. for non-LFS files (config.json) the API gives only the git blob sha1: download the file, check
     sha1(b"blob <size>\\0" + data) against siblings[...].blob_id, then record its sha256 here;
  3. run the eval (scripts/accent_eval.py) on the new revision before shipping it.
Only the files the loaders open are pinned: mlx_whisper reads config.json + weights.safetensors (its tokenizer and
mel filters ship inside the package); parakeet_mlx reads config.json + model.safetensors (the vocabulary is in
config.json).
"""
import hashlib
import json
import os
from pathlib import Path

from huggingface_hub import constants, hf_hub_download, try_to_load_from_cache

from parachute.config import STT_MODELS

WHISPER, PARAKEET = STT_MODELS

PINS = {
    WHISPER: {
        "revision": "a4aaeec0636e6fef84abdcbe3544cb2bf7e9f6fb",
        "files": {  # name: (size in bytes, sha256)
            "config.json": (268, "b34fc29e4e11e0a25e812775dd67f4dd16fc2c8eb43d28ae25ff7d660ecb6379"),
            "weights.safetensors": (1613977612, "951ed3fc1203e6a62467abb2144a96ce7eafca8fa77e3704fdb8635ff3e7f8a6"),
        },
    },
    PARAKEET: {
        "revision": "ed2b7e8c15f9aaa0b5772e2efb986255eaef7e15",
        "files": {
            "config.json": (244093, "f320f1292511f34ec47f513755fe20fd01dbfc09a925d42730e66059a6e1ef4c"),
            "model.safetensors": (2508288736, "05e01c7f396c298cf7d23f61da7b504adeab698f0aaeafd9c82d198625464592"),
        },
    },
}

CHUNK = 8 << 20  # sha256 reads 8 MB at a time
MISMATCH = "Speech model files don't match; choose Restart Parachute to download them again"
MARKER = "~/.parachute/model-mismatch.json"  # {model: {"revision": sha, "files": [names]}}: re-download on next start


class ModelMismatch(RuntimeError):
    """A pinned file's size or sha256 is wrong: the model isn't loaded. menu is the fixed text the menu shows."""
    menu = MISMATCH


def check(folder: Path, files: dict) -> list[str]:
    """The names in files whose copy in folder is missing, the wrong size or the wrong sha256 (size first: cheap)."""
    bad = []
    for name, (size, sha) in files.items():
        h = hashlib.sha256()
        try:
            if (folder / name).stat().st_size != size:
                bad.append(name)
                continue
            with open(folder / name, "rb") as f:
                while chunk := f.read(CHUNK):
                    h.update(chunk)
        except OSError:
            bad.append(name)
            continue
        if h.hexdigest() != sha:
            bad.append(name)
    return bad


def _marker() -> dict:
    try:
        data = json.loads(Path(MARKER).expanduser().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _mark(model: str, names: list[str] | None) -> None:
    """Record (or with None, clear) the files to download again on next start."""
    data = _marker()
    data.pop(model, None)
    if names:
        data[model] = {"revision": PINS[model]["revision"], "files": names}
    path = Path(MARKER).expanduser()
    if data:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
    elif path.exists():
        path.unlink()


def marked(model: str) -> list[str]:
    """The pinned files of model's pinned revision that the last check failed (only names from the pin table)."""
    entry = _marker().get(model)
    if not isinstance(entry, dict) or entry.get("revision") != PINS[model]["revision"]:
        return []
    files = entry.get("files")
    return [n for n in PINS[model]["files"] if isinstance(files, list) and n in files]


def drop(cache: Path, model: str, name: str) -> bool:
    """Delete one mismatching file of the pinned revision, before its forced download. The snapshot entry's blob
    goes only if the entry resolves into this repo's own blobs/ dir; then the entry itself (a link is unlinked, never
    followed). Links in the repo's blobs/ that point out of the cache are unlinked too (the links, not their
    targets): the cache never makes them. No directory is ever removed.
    False, deleting nothing, if the repo dir, its blobs/ or snapshots/ dirs or the snapshot dir is a symlink or not a
    directory: a download would then write where it leads, so the caller mustn't download."""
    repo = cache / f"models--{model.replace('/', '--')}"
    blobs, snap = repo / "blobs", repo / "snapshots" / PINS[model]["revision"]
    if any(d.is_symlink() or (d.exists() and not d.is_dir()) for d in (repo, blobs, repo / "snapshots", snap)):
        return False
    root = Path(os.path.realpath(cache))
    for link in (p for p in (blobs.iterdir() if blobs.is_dir() else ()) if p.is_symlink()):
        if not Path(os.path.realpath(link)).is_relative_to(root):
            link.unlink()
    entry = snap / name
    if entry.is_symlink():
        target = Path(os.path.realpath(entry))
        if blobs.is_dir() and target.parent == Path(os.path.realpath(blobs)) and target.is_file():
            target.unlink()
        entry.unlink()
    elif entry.is_file():
        entry.unlink()
    return True


def cached(model: str, cache_dir: str | None = None) -> bool:
    """Every pinned file of the pinned revision is in the cache, and none is waiting to be downloaded again."""
    rev = PINS[model]["revision"]
    return not marked(model) and all(isinstance(try_to_load_from_cache(model, n, cache_dir=cache_dir, revision=rev),
                                                str) for n in PINS[model]["files"])


def model_dir(model: str, cache_dir: str | None = None) -> Path:
    """The pinned revision's snapshot folder, every pinned file checked: load from it, not by repo id. Downloads what
    isn't cached (only the pinned files), first deleting what the last start's check failed. On a mismatch: logs the
    file names, records them for the next start and raises ModelMismatch (no retry here: no loop).
    Those files download again with force_download: huggingface_hub 2.x keeps large blobs in a cache-wide store
    (<cache>/blobs/<xx>/<hash>) that drop() never touches, and without force it would link the bad copy back in
    (it checks only the size). force_download replaces the repo's blob entry (os.replace, never through the link)
    and republishes the verified download to that store."""
    pin, cache, again = PINS[model], Path(cache_dir or constants.HF_HUB_CACHE), marked(model)
    if not all([drop(cache, model, name) for name in again]):  # every one, not up to the first unsafe
        print(f"stt: model check failed ({', '.join(again)}): a cache folder is a symlink", flush=True)
        raise ModelMismatch(MISMATCH)  # no forced download into a folder that leads elsewhere; marker kept
    paths = [Path(hf_hub_download(model, n, revision=pin["revision"], cache_dir=cache, force_download=n in again))
             for n in pin["files"]]
    folder = paths[0].parent  # snapshots/<revision>: the pinned names have no folders
    bad = check(folder, pin["files"])
    _mark(model, bad)
    if bad:
        print(f"stt: model check failed ({', '.join(bad)})", flush=True)
        raise ModelMismatch(MISMATCH)
    return folder
