"""The version before the current one: kept complete, given back without a download, nothing older
(spec 0027 of the Orion Playbook Toolkit). Everything happens in a temporary project folder."""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from imageserver import previous


def pythons(project, *versions):
    for v in versions:
        d = project / ".python" / f"cpython-{v}-macos-aarch64-none" / "bin"
        d.mkdir(parents=True, exist_ok=True)
        (d / "python3.14").write_text(v)


def install(project, version, python):
    """A stand-in for `uv sync`: an environment with one package, on that Python."""
    env = project / ".venv"
    (env / "bin").mkdir(parents=True, exist_ok=True)
    (env / "package").write_text(version)
    link = env / "bin" / "python"
    link.unlink(missing_ok=True)
    link.symlink_to(project / ".python" / f"cpython-{python}-macos-aarch64-none" / "bin" / "python3.14")
    (project / "uv.lock").write_text(f'[[package]]\nname = "a"\nversion = "{version}"\nsource = {{ registry = "x" }}\n')
    (project / "runtime.lock").write_text(f"python={python}\n")


def files(project, folder):
    folder.mkdir()
    for f in previous.LOCKS:
        if (project / f).exists():
            (folder / f).write_text((project / f).read_text())
    return folder


@pytest.fixture
def project(tmp_path):
    p = tmp_path / "proj"
    p.mkdir()
    pythons(p, "3.14.10", "3.14.11")
    install(p, "1.0", "3.14.10")
    return p


def update(project, tmp_path, version, python):
    before = files(project, tmp_path / f"backup-{version}")
    previous.begin(project)
    install(project, version, python)
    assert previous.commit(project, before)


def test_an_update_keeps_exactly_one_previous_version(project, tmp_path):
    assert previous.about(project) is None
    update(project, tmp_path, "2.0", "3.14.11")
    about = previous.about(project)
    assert about["changed"] == 2 and about["newer"] is False and about["saved"]
    assert (project / ".previous" / "venv" / "package").read_text() == "1.0"
    update(project, tmp_path, "3.0", "3.14.11")
    assert (project / ".previous" / "venv" / "package").read_text() == "2.0"
    assert sorted(p.name for p in project.iterdir() if "previous" in p.name) == [".previous"]


def test_the_saved_environment_names_its_own_python(project):
    """.venv may follow "the newest 3.14", which an update moves."""
    newest = project / ".python" / "cpython-3.14-macos-aarch64-none"
    newest.symlink_to(project / ".python" / "cpython-3.14.10-macos-aarch64-none")
    link = project / ".venv" / "bin" / "python"
    link.unlink()
    link.symlink_to(newest / "bin" / "python3.14")
    previous.begin(project)
    newest.unlink()
    newest.symlink_to(project / ".python" / "cpython-3.14.11-macos-aarch64-none")
    assert previous.python_of(project / ".venv") == "3.14.11"
    assert previous.python_of(project / ".previous.new" / "venv") == "3.14.10"


def test_a_failed_update_gets_its_environment_back(project):
    previous.begin(project)
    install(project, "2.0", "3.14.11")
    assert previous.restore_env(project)
    assert (project / ".venv" / "package").read_text() == "1.0" and previous.python_of(project / ".venv") == "3.14.10"
    assert not (project / ".previous.new").exists() and not (project / ".previous").exists()
    assert previous.restore_env(project) is False  # nothing saved: the caller installs instead


def test_a_failed_copy_changes_nothing(project, monkeypatch):
    def full(*a, **k):
        raise subprocess.CalledProcessError(1, "cp", stderr="No space left on device")
    monkeypatch.setattr(previous.subprocess, "run", full)
    with pytest.raises(OSError, match="No space left"):
        previous.begin(project)
    assert not (project / ".previous.new").exists() and (project / ".venv" / "package").read_text() == "1.0"


def test_going_back_twice_changes_nothing(project, tmp_path):
    (project / ".tools" / "bin").mkdir(parents=True)
    uv = project / ".tools" / "bin" / "uv"
    uv.write_text("old uv")
    before = files(project, tmp_path / "backup")
    (before / "uv").write_text("old uv")
    previous.begin(project)
    install(project, "2.0", "3.14.11")
    uv.write_text("new uv")
    previous.commit(project, before)
    previous.swap(project)
    assert (project / ".venv" / "package").read_text() == "1.0" and uv.read_text() == "old uv"
    assert '"1.0"' in (project / "uv.lock").read_text() and "3.14.10" in (project / "runtime.lock").read_text()
    assert previous.about(project)["newer"] is True
    assert not (project / ".previous" / "files").exists()
    previous.swap(project)
    assert (project / ".venv" / "package").read_text() == "2.0" and uv.read_text() == "new uv"
    assert '"2.0"' in (project / "uv.lock").read_text() and previous.about(project)["newer"] is False


def test_going_back_keeps_the_models_of_today(project, tmp_path):
    lock = project / "models.lock.json"
    lock.write_text(json.dumps({"note": "n", "repos": {"a": {"revision": "a1"}, "b": {"revision": "b1"}, "gone": {"revision": "g1"}}}))
    before = files(project, tmp_path / "backup")
    previous.begin(project)
    lock.write_text(json.dumps({"note": "n", "repos": {"a": {"revision": "a2"}, "b": {"revision": "b2"}, "added": {"revision": "x1"}}}))
    previous.commit(project, before)
    assert previous.about(project)["changed"] == 2  # a and b; a model that was added or removed stays so
    previous.swap(project, have=lambda repo, revision: revision != "b1")  # b's old files are gone
    assert {r: e["revision"] for r, e in json.loads(lock.read_text())["repos"].items()} == {"a": "a1", "b": "b2", "added": "x1"}


@pytest.fixture
def updater_of(project, tmp_path, monkeypatch):
    from imageserver import updater
    u = updater.Updater.__new__(updater.Updater)
    u.cooldown_days, u.lines, u._log, u.log_dir, u.config = 7, [], lambda m: None, tmp_path / "logs", None
    u.cutoff = updater.dt.datetime.now(updater.dt.timezone.utc)
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(updater, "PROJECT_DIR", project)
    monkeypatch.setattr(updater, "UPDATE_PLIST", tmp_path / "none.plist")
    ran = []
    monkeypatch.setattr(u, "uv", lambda: "uv")
    monkeypatch.setattr(u, "run", lambda *cmd, **k: ran.append(cmd[1:4]) or "")
    off = []
    monkeypatch.setattr(updater, "disable_schedule", lambda: off.append(1) or True)
    before = {s: updater.signal.getsignal(s) for s in (updater.signal.SIGTERM, updater.signal.SIGINT)}
    yield u, ran, off
    for s, handler in before.items():
        updater.signal.signal(s, handler)


def test_cleaning_removes_only_what_neither_version_needs(project, tmp_path, updater_of):
    u, ran, _ = updater_of
    pythons(project, "3.12.16")
    update(project, tmp_path, "2.0", "3.14.11")
    (u.log_dir / "update-backup").mkdir()
    assert u.cleanup()["result"] == "cleaned"
    assert ran == [("cache", "clean", "--quiet"), ("python", "uninstall", "3.12.16")]
    assert not (u.log_dir / "update-backup").exists() and (project / ".previous" / "venv").is_dir()


def test_a_failure_to_clean_is_only_reported(updater_of, monkeypatch):
    u, _, _ = updater_of

    def boom(*a, **k):
        raise OSError("busy")
    monkeypatch.setattr(u, "run", boom)
    u.clean_up()
    assert "could not clean up: busy" in u.lines[-1]


def test_going_back_turns_the_weekly_update_off(project, tmp_path, updater_of, monkeypatch):
    u, _, off = updater_of
    assert u.go_back()["result"] == "no-previous" and not off
    update(project, tmp_path, "2.0", "3.14.11")
    checked = []
    monkeypatch.setattr(u, "restart_and_selftest", lambda: checked.append((project / ".venv" / "package").read_text()))
    assert u.go_back()["result"] == "went-back"
    assert checked == ["1.0"] and off == [1]
    assert json.loads((u.log_dir / "update-status.json").read_text())["result"] == "went-back"


def test_going_back_to_something_broken_returns_to_today(project, tmp_path, updater_of, monkeypatch):
    u, _, off = updater_of
    update(project, tmp_path, "2.0", "3.14.11")

    def check():
        if (project / ".venv" / "package").read_text() == "1.0":
            raise RuntimeError("does not start")
    monkeypatch.setattr(u, "restart_and_selftest", check)
    status = u.go_back()
    assert status["result"] == "rolled-back" and "does not start" in status["error"] and not off
    assert (project / ".venv" / "package").read_text() == "2.0"
    assert (project / ".previous" / "venv" / "package").read_text() == "1.0"
