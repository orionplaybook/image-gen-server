"""The versions a tool runs on, and the newer ones its updates leave alone. PyPI is a stand-in."""

import datetime as dt
import json

import pytest

from imageserver import versions

NOW = dt.datetime.now(dt.timezone.utc)


def days_ago(n):
    return NOW - dt.timedelta(days=n)


@pytest.fixture(autouse=True)
def here(monkeypatch):
    monkeypatch.setattr(versions.platform, "python_version", lambda: "3.14.9")
    have = {"held-back": "1.4", "free": "2.0", "at-limit": "3.8.2"}
    monkeypatch.setattr(versions, "installed", have.get)


def test_runs_on_is_python_first_and_leaves_out_what_is_unknown():
    assert versions.runs_on(("x", "1"), ("gone", None), ("y", "2")) == [
        {"name": "Python", "version": "3.14.9"}, {"name": "x", "version": "1"}, {"name": "y", "version": "2"}]
    assert len(versions.runs_on(*[("x", "1")] * 9)) == 4


def test_a_newer_minor_python_is_held_once_old_enough():
    found = versions.held_python({"3.14.12": days_ago(30), "3.15.0": days_ago(40), "3.15.2": days_ago(9),
                                  "3.15.3": days_ago(2), "3.9.30": days_ago(9)}, days_ago(7))
    assert found == [{"what": "runtime", "name": "Python", "current": "3.14.9", "available": "3.15.2",
                      "released": f"{days_ago(9):%Y-%m-%d}"}]
    assert versions.held_python({"3.14.12": days_ago(30), "3.15.0": days_ago(1)}, days_ago(7)) == []


def _file(age, **more):
    return [{"upload_time_iso_8601": days_ago(age).isoformat(), "yanked": False, "requires_python": ">=3.10", **more}]


def test_only_releases_beyond_the_projects_own_limit_are_held(tmp_path, monkeypatch):
    project = tmp_path / "pyproject.toml"
    project.write_text('''[project]
dependencies = ["held-back>=1.0,<2", "free>=1", "at-limit>=3.8,<3.9", "missing<1", "direct @ https://x/y.whl",
                "elsewhere<1; sys_platform == 'win32'"]''')
    releases = {
        "held-back": {"1.9": _file(40), "2.0": _file(20), "2.1": _file(9, yanked=True), "2.2": _file(9, requires_python=">=3.15"),
                      "2.3": _file(1), "3.0rc1": _file(20), "9.9": []},
        "free": {"5.0": _file(20)},           # an update installs it
        "at-limit": {"3.8.4": _file(20)},     # within the limit
    }
    asked = []
    monkeypatch.setattr(versions, "_pypi_releases", lambda name: asked.append(name) or releases[name])
    assert versions.held_packages(project, days_ago(7)) == [
        {"what": "package", "name": "held-back", "current": "1.4", "available": "2.0", "released": f"{days_ago(20):%Y-%m-%d}"}]
    assert sorted(asked) == ["at-limit", "free", "held-back"]


def test_what_was_installed_by_hand_since_is_no_longer_held(tmp_path, monkeypatch):
    status = tmp_path / "update-status.json"
    assert versions.last_held(status) == []
    items = [{"what": "runtime", "name": "Python", "current": "3.14.8", "available": "3.15.3"},
             {"what": "package", "name": "held-back", "current": "1.3", "available": "2.0"}]
    status.write_text(json.dumps({"held": items}))
    assert versions.last_held(status) == [{**items[0], "current": "3.14.9"}, {**items[1], "current": "1.4"}]
    monkeypatch.setattr(versions.platform, "python_version", lambda: "3.15.1")
    monkeypatch.setattr(versions, "installed", {"held-back": "2.1"}.get)
    assert versions.last_held(status) == []
    for damaged in ("no json", "[]", '{"held": [1]}', "{}"):
        status.write_text(damaged)
        assert versions.last_held(status) == []
