"""What the tool runs on (`runs_on` in `status --json`), and the newer versions its updates leave
alone (`held` in `update --check --json` and `autoupdate status --json`): the next minor version of
Python, and releases of its own packages beyond the limits in pyproject.toml. Moving to one of
those is a change to pyproject.toml, made and tested by hand."""

from __future__ import annotations

import datetime as dt
import importlib.metadata
import json
import platform
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def installed(package: str) -> str | None:
    try:
        return importlib.metadata.version(package)
    except importlib.metadata.PackageNotFoundError:
        return None


def runs_on(*parts: tuple[str, str | None]) -> list[dict]:
    """Python, then each (name, version) that is known; four at most (tool contract)."""
    found = [("Python", platform.python_version()), *parts]
    return [{"name": n, "version": v} for n, v in found if v][:4]


def held_python(releases: dict[str, dt.datetime], cutoff: dt.datetime) -> list[dict]:
    """The newest Python of a later minor version than the one in use, once it is old enough."""
    current = platform.python_version()
    later = [v for v, when in releases.items() if _numbers(v)[:2] > _numbers(current)[:2] and when <= cutoff]
    if not later:
        return []
    new = max(later, key=_numbers)
    return [{"what": "runtime", "name": "Python", "current": current, "available": new,
             "released": f"{releases[new]:%Y-%m-%d}"}]


def held_packages(pyproject: Path, cutoff: dt.datetime) -> list[dict]:
    """The packages pyproject.toml names whose newest release (old enough, and for this Python) is
    beyond the limit set there. Raises when PyPI does not answer for one of them."""
    import tomllib

    from packaging.requirements import Requirement
    wanted = [Requirement(r) for r in tomllib.loads(pyproject.read_text()).get("project", {}).get("dependencies", [])]
    wanted = [r for r in wanted if r.specifier and not r.url and (r.marker is None or r.marker.evaluate())]
    with ThreadPoolExecutor(8) as pool:
        return [h for h in pool.map(lambda r: _held(r, cutoff), wanted) if h]


def _held(requirement, cutoff: dt.datetime) -> dict | None:
    from packaging.specifiers import SpecifierSet
    from packaging.version import InvalidVersion, Version
    current = installed(requirement.name)
    if current is None:
        return None
    newest = None
    for text, files in _pypi_releases(requirement.name).items():
        try:
            version = Version(text)
        except InvalidVersion:
            continue
        files = [f for f in files if not f.get("yanked")
                 and SpecifierSet(f.get("requires_python") or "").contains(platform.python_version())]
        if version.is_prerelease or not files:
            continue
        released = min(dt.datetime.fromisoformat(f["upload_time_iso_8601"].replace("Z", "+00:00")) for f in files)
        if released <= cutoff and (newest is None or version > newest[0]):
            newest = (version, released)
    if newest is None or newest[0] <= Version(current) or requirement.specifier.contains(newest[0]):
        return None
    return {"what": "package", "name": requirement.name, "current": current, "available": str(newest[0]),
            "released": f"{newest[1]:%Y-%m-%d}"}


def _pypi_releases(name: str) -> dict[str, list[dict]]:
    import urllib.request
    with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/json", timeout=20) as r:
        return json.load(r)["releases"]


def last_held(status_file: Path) -> list[dict]:
    """What the last update found, compared with what is installed now: what has been moved to
    since is left out."""
    try:
        items = json.loads(status_file.read_text()).get("held") or []
        now = [{**h, "current": platform.python_version() if h["what"] == "runtime" else installed(h["name"])} for h in items]
        return [h for h in now if h["current"] and _beyond(h)]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []


def _beyond(h: dict) -> bool:
    available, current = _numbers(h["available"]), _numbers(h["current"])
    return available[:2] > current[:2] if h["what"] == "runtime" else available > current


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", version))
