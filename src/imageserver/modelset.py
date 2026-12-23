"""Adding and removing models: the edits to config.local.toml, and the download.

A model added with `imagectl models add` is a block between two marker comments. A model that came
with the tool (config.toml) is not taken out but turned off, with `enabled = false` in
config.local.toml, and can be turned on again. Nothing else in the file is touched."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
from pathlib import Path

from . import modellock, stopping

MARK_START, MARK_END = "# >>> imagectl models add {name}", "# <<< imagectl models add {name}"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
REPO = re.compile(r"[A-Za-z0-9][\w.-]*/[A-Za-z0-9][\w.-]*")
SPARE_GB = 5  # what a download must leave free on the disk


class Refused(Exception):
    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


# --- config.local.toml ------------------------------------------------------------------------

def read(path: Path) -> str:
    return path.read_text() if path.exists() else ""


def write(path: Path, text: str) -> None:
    """Replace the file in one step, so that it is never half written. A link stays a link."""
    path = path.resolve()
    if not text.strip():
        path.unlink(missing_ok=True)
        return
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".config.local.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        shutil.copymode(path, tmp) if path.exists() else os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _span(text: str, name: str) -> tuple[int, int] | None:
    lines, start, at = text.splitlines(keepends=True), None, 0
    for line in lines:
        bare = line.rstrip("\n")
        if start is None and (bare == MARK_START.format(name=name) or bare.startswith(MARK_START.format(name=name) + " ")):
            start = at
        at += len(line)
        if start is not None and bare == MARK_END.format(name=name):
            return start, at
    return None


def has_block(text: str, name: str) -> bool:
    return _span(text, name) is not None


def with_block(text: str, name: str, about: str, lines: list[str]) -> str:
    block = [MARK_START.format(name=name) + f" ({about})", *lines, MARK_END.format(name=name)]
    return text.rstrip("\n") + ("\n\n" if text.strip() else "") + "\n".join(block) + "\n"


def without_block(text: str, name: str) -> str:
    start, end = _span(text, name)
    return (text[:start].rstrip("\n") + "\n" + text[end:].lstrip("\n")).strip("\n") + "\n"


def renamed_block(text: str, name: str, new: str) -> str:
    """The block of a model under another name: its two markers and its tables."""
    start, end = _span(text, name)
    block = text[start:end].replace(MARK_START.format(name=name), MARK_START.format(name=new), 1)
    block = block.replace(MARK_END.format(name=name), MARK_END.format(name=new))
    block = re.sub(rf"(?m)^(\[(?:\w+\.)?models\.){re.escape(name)}(?=[.\]])", rf"\g<1>{new}", block)
    return text[:start] + block + text[end:]


def with_enabled(text: str, table: str, value: bool) -> str:
    return with_setting(text, table, "enabled", value)


def with_setting(text: str, table: str, key: str, value: str | bool) -> str:
    """`key = value` in [table], which is added when the file has no such table."""
    setting = f"{key if NAME.fullmatch(key) else json.dumps(key)} = {json.dumps(value)}"
    lines = text.splitlines()
    header = re.compile(r"\s*\[\s*" + r"\s*\.\s*".join(f"[\"']?{re.escape(p)}[\"']?" for p in table.split(".")) + r"\s*\]\s*(#.*)?")
    at = next((i for i, line in enumerate(lines) if header.fullmatch(line)), None)
    if at is None:
        return text.rstrip("\n") + ("\n\n" if text.strip() else "") + f"[{table}]\n{setting}\n"
    for i in range(at + 1, len(lines)):
        if lines[i].lstrip().startswith("["):
            break
        if re.match(rf"\s*[\"']?{re.escape(key)}[\"']?\s*=", lines[i]):
            lines[i] = setting
            return "\n".join(lines) + "\n"
    lines.insert(at + 1, setting)
    return "\n".join(lines) + "\n"


# --- Hugging Face -----------------------------------------------------------------------------

def explain(repo: str, e: Exception) -> Refused:
    """A failed request to Hugging Face, as one sentence."""
    kind = type(e).__name__
    if kind == "GatedRepoError":
        return Refused(f"{repo} can only be downloaded after accepting its terms on Hugging Face: "
                       f"https://huggingface.co/{repo}", "gated")
    if kind in ("RepositoryNotFoundError", "HFValidationError"):
        return Refused(f"Hugging Face has no model {repo}", "not_found")
    return Refused(f"cannot get {repo} from Hugging Face ({str(e).strip().splitlines()[0][:200] if str(e).strip() else kind})",
                   "download_failed")


def size_of(repo: str) -> int | None:
    """Bytes to download, or None when Hugging Face does not say."""
    from huggingface_hub import HfApi
    only = getattr(modellock, "files", lambda repo: None)(repo)
    try:
        found = HfApi().model_info(repo, files_metadata=True).siblings or []
        return sum(f.size or 0 for f in found if only is None or f.rfilename in only) or None
    except Exception:  # noqa: BLE001 - only informative
        return None


def sizes_of(repos: list[str]) -> dict[str, int | None]:
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(8) as pool:
        return dict(zip(repos, pool.map(size_of, repos)))


def _on_disk(repo: str) -> int:
    """Bytes of the repo in the cache, unfinished files included."""
    from huggingface_hub import constants
    blobs = Path(constants.HF_HUB_CACHE) / f"models--{repo.replace('/', '--')}" / "blobs"
    total = 0
    with contextlib.suppress(OSError):
        for f in blobs.iterdir():
            with contextlib.suppress(OSError):
                total += f.stat().st_blocks * 512
    return total


def _free() -> int:
    from huggingface_hub import constants
    folder = Path(constants.HF_HUB_CACHE)
    while not folder.exists():
        folder = folder.parent
    return shutil.disk_usage(folder).free


@contextlib.contextmanager
def _progress(repo: str, total: int | None, every: float = 5):
    """Whole lines while the download goes on: huggingface_hub's own bars are off."""
    done, last = threading.Event(), [-1]

    def watch() -> None:
        while not done.wait(every):
            percent = min(99, _on_disk(repo) * 100 // total)
            if percent > last[0]:
                last[0] = percent
                print(f"  {percent}% of {total / 1e9:.1f} GB", flush=True)
    if total and total - _on_disk(repo) > 50e6:
        threading.Thread(target=watch, daemon=True).start()
    try:
        yield
    finally:
        done.set()


def progress(repo: str):
    """Lines saying how far the download of `repo` is, for the install."""
    return _progress(repo, size_of(repo))


def download(cfg, repo: str, stopped) -> None:
    """Fetch and pin what `cfg` needs. The settings are written after this, by the caller: until
    then nothing uses the model, so a stop at any point leaves the tool as it was. What was already
    fetched stays in the cache, and the next try goes on from there."""
    total = size_of(repo)
    missing = max(0, (total or 0) - _on_disk(repo))
    if missing and _free() < missing + SPARE_GB * 1e9:
        raise Refused(f"{repo} needs {missing / 1e9:.1f} GB, and {SPARE_GB} GB should stay free, but the disk has only "
                      f"{_free() / 1e9:.1f} GB left", "disk_full")
    with stopping.exclusive(modellock.LOCK_PATH.parent) as mine:
        if not mine:
            raise Refused("an update or another download is running; try again when it has finished", "busy")
        with stopping.exit_on_stop(stopped), _progress(repo, total):
            try:
                modellock.sync(cfg)
            except Exception as e:  # noqa: BLE001
                raise explain(repo, e) from None


def warn_licence(repo: str, licence: str | None) -> bool:
    """True, with a warning, for a licence that may not allow every use."""
    odd = licence in (None, "?", "other", "unknown") or "nc" in re.split(r"[-_. ]", (licence or "").lower()) \
        or "non-commercial" in (licence or "").lower() or "noncommercial" in (licence or "").lower()
    if odd:
        print(f"warning: licence of {repo} is {licence or '?'!r}: check it allows your use before relying on it", file=sys.stderr)
    return odd
