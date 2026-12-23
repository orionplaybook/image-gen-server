"""The version before the current one, kept complete so that going back needs no download.

`.previous/` in the project folder holds the environment (venv/), the lock files, uv and about.json.
The environment is a copy-on-write copy (APFS), so it takes space only for what differs from .venv.
`.previous.new/` is the same thing while an update runs; it replaces `.previous/` once that worked.
Only folders of this project are touched here."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

FOLDER, NEW = ".previous", ".previous.new"
LOCKS = ("uv.lock", "models.lock.json", "runtime.lock")  # not pyproject.toml: that one belongs to git


def python_of(env: Path) -> str | None:
    """The exact Python an environment runs on, from the folder its link ends in: "3.14.11"."""
    m = re.search(r"/cpython-(\d+\.\d+\.\d+)-", os.path.realpath(env / "bin" / "python"))
    return m[1] if m else None


def begin(project: Path) -> None:
    """Copy the environment before an update changes it. Raises OSError when that fails."""
    new = project / NEW
    shutil.rmtree(new, ignore_errors=True)
    env = project / ".venv"
    if not env.is_dir():
        return
    new.mkdir()
    try:
        # -c: clones where the disk can, a plain copy elsewhere.
        subprocess.run(["/bin/cp", "-cRp", str(env), str(new / "venv")], check=True, capture_output=True, text=True)
        # The link may go through "the newest 3.14": name the Python this environment has now.
        link, real = new / "venv" / "bin" / "python", os.path.realpath(env / "bin" / "python")
        if link.is_symlink() and python_of(env):
            link.unlink()
            link.symlink_to(real)
    except (OSError, subprocess.SubprocessError) as e:
        shutil.rmtree(new, ignore_errors=True)
        raise OSError(f"could not copy the environment: {str(getattr(e, 'stderr', '') or e).strip()[-300:]}") from e


def restore_env(project: Path) -> bool:
    """Put the copy made by begin() back in place; False if there is none."""
    new, env = project / NEW, project / ".venv"
    if not (new / "venv").is_dir():
        return False
    if env.exists():
        env.rename(new / "failed")
    (new / "venv").rename(env)
    shutil.rmtree(new, ignore_errors=True)
    return True


def _save(project: Path, files: Path, python: str | None, newer: bool) -> None:
    """Lock files and uv from `files` into .previous.new, which then replaces .previous."""
    new = project / NEW
    for f in (*LOCKS, "uv"):
        if (files / f).exists():
            shutil.copy2(files / f, new / f)
    pins = (new / "runtime.lock").read_text() if (new / "runtime.lock").exists() else ""
    if python and not re.search(r"^python=", pins, re.M):
        (new / "runtime.lock").write_text(pins + f"python={python}\n")
    (new / "about.json").write_text(json.dumps(
        {"saved": dt.datetime.now().astimezone().isoformat(timespec="seconds"), "newer": newer}) + "\n")
    shutil.rmtree(project / FOLDER, ignore_errors=True)
    new.rename(project / FOLDER)


def commit(project: Path, files: Path) -> bool:
    """The update worked: what begin() copied, with the lock files and uv in `files`, is now the
    previous version. False if there was no environment to keep."""
    if not (project / NEW / "venv").is_dir():
        shutil.rmtree(project / NEW, ignore_errors=True)
        return False
    _save(project, files, python_of(project / NEW / "venv"), newer=False)
    return True


def discard(project: Path) -> None:
    shutil.rmtree(project / NEW, ignore_errors=True)


def models_after(current: dict, saved: dict, have) -> dict:
    """Model pins after going back: the models of today, each at its saved version if there is one
    and its files are still here (`have(repo, revision)`)."""
    return {repo: saved[repo] if repo in saved and have(repo, saved[repo]["revision"]) else entry
            for repo, entry in current.items()}


def swap(project: Path, have=lambda repo, revision: True) -> None:
    """Exchange the current version and the previous one. Doing it twice changes nothing."""
    old, new, env = project / FOLDER, project / NEW, project / ".venv"
    about = json.loads((old / "about.json").read_text())
    shutil.rmtree(new, ignore_errors=True)
    new.mkdir()
    hold = new / "files"
    hold.mkdir()
    own_uv = project / ".tools" / "bin" / "uv"
    for f in LOCKS:
        if (project / f).exists():
            shutil.copy2(project / f, hold / f)
    if own_uv.exists():
        shutil.copy2(own_uv, hold / "uv")
    models = None
    if (old / "models.lock.json").exists() and (project / "models.lock.json").exists():
        models = json.loads((project / "models.lock.json").read_text())
        models["repos"] = models_after(models.get("repos", {}),
                                       json.loads((old / "models.lock.json").read_text()).get("repos", {}), have)
    python = python_of(env)
    env.rename(new / "venv")
    (old / "venv").rename(env)
    for f in LOCKS:
        if f == "models.lock.json":
            if models is not None:
                (project / f).write_text(json.dumps(models, indent=1) + "\n")
        elif (old / f).exists():
            shutil.copy2(old / f, project / f)
    if (old / "uv").exists():
        own_uv.unlink(missing_ok=True)
        shutil.copy2(old / "uv", own_uv)
    _save(project, hold, python, newer=not about.get("newer", False))
    shutil.rmtree(project / FOLDER / "files", ignore_errors=True)


def about(project: Path) -> dict | None:
    """What `autoupdate status --json` says of the saved version, or None when there is none."""
    old = project / FOLDER
    try:
        out = json.loads((old / "about.json").read_text())
        if not (old / "venv").is_dir():
            return None
        return {"saved": out["saved"], "newer": bool(out.get("newer")), "changed": len(_differs(project, old))}
    except (OSError, ValueError, KeyError):
        return None


def _differs(project: Path, old: Path) -> set[str]:
    here, there = _versions(project), _versions(old)
    here["python"], there["python"] = python_of(project / ".venv"), python_of(old / "venv")
    # A package that exists on one side only came or went with another one; a model of today stays.
    return {n for n in set(here) | set(there) if here.get(n) != there.get(n) and not (n[0] == "model" and None in (here.get(n), there.get(n)))}


def _versions(folder: Path) -> dict:
    import tomllib
    out: dict = {}
    if (folder / "uv.lock").exists():
        for p in tomllib.loads((folder / "uv.lock").read_text()).get("package", []):
            if "registry" in (p.get("source") or {}):  # not this project itself
                out.setdefault(("package", p["name"]), []).append(p.get("version"))
    if (folder / "models.lock.json").exists():
        for repo, entry in json.loads((folder / "models.lock.json").read_text()).get("repos", {}).items():
            out[("model", repo)] = entry.get("revision")
    return out
