"""scripts/install.sh with stand-ins for uv and the virtualenv: lock files are created
locally with the cooling-off when missing, and used as is when present."""

import datetime as dt
import os
import platform
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(platform.system() != "Darwin" or platform.machine() != "arm64",
                                reason="install.sh targets Apple Silicon macOS")


def stub(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o755)


@pytest.fixture
def project(tmp_path):
    proj = tmp_path / "proj"
    (proj / "scripts").mkdir(parents=True)
    for f in ("common.sh", "install.sh"):
        shutil.copy2(ROOT / "scripts" / f, proj / "scripts" / f)
    (proj / "pyproject.toml").write_text("[project]\nname = 'x'\nversion = '0'\n")
    calls = tmp_path / "calls.log"
    venv = tmp_path / "venv-template"
    stub(venv / "bin" / "image-server", f'echo "image-server $*" >> "{calls}"\n')
    stub(venv / "bin" / "python", f'echo "{tmp_path}/tokens/tokens.json"\n')
    # uv: record the call; `uv lock` writes a lock and `uv sync` the virtualenv, as the real one would.
    stub(tmp_path / "bin" / "uv", f'echo "uv $*" >> "{calls}"\n'
         '[ "$2" = --check ] && { [ ! -f stale ]; exit; }\n'
         '[ "$1" = lock ] && printf \'version = 1\\n\' > uv.lock\n'
         f'[ "$1" = sync ] && [ ! -d .venv ] && cp -R "{venv}" .venv\nexit 0\n')
    env = {**os.environ, "HOME": str(tmp_path / "home"), "IMAGE_SERVER_LOG_DIR": str(tmp_path / "logs"),
           "IMAGE_SERVER_UV": str(tmp_path / "bin" / "uv"), "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}

    def install(*args):
        p = subprocess.run(["/bin/bash", str(proj / "scripts" / "install.sh"), "--no-start", *args],
                           env=env, capture_output=True, text=True, timeout=60)
        assert p.returncode == 0, p.stderr + p.stdout
        return p.stdout, calls.read_text().splitlines()
    install.venv = venv
    return proj, install


def exclude_newer(lines):
    lock = next(line for line in lines if line.startswith("uv lock") and "--check" not in line)
    return dt.datetime.fromisoformat(lock.split("--exclude-newer ")[1].strip().replace("Z", "+00:00"))


def test_no_locks_creates_them_with_cooling_off(project):
    proj, install = project
    out, calls = install()
    assert (proj / "uv.lock").exists()
    cutoff = exclude_newer(calls)
    expected = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7)
    assert abs((cutoff - expected).total_seconds()) < 120
    # lock first, then the frozen install from it, then models with the same cooling-off
    assert calls[0].startswith("uv lock") and calls[1].startswith("uv sync --frozen")
    assert "image-server --prefetch --cooldown-days 7" in calls
    assert "No models.lock.json on this machine" in out
    assert (proj.parent / "home" / "Library" / "LaunchAgents" / "local.image-server.plist").exists()


def test_cooldown_days_option(project):
    _, install = project
    _, calls = install("--cooldown-days", "14")
    expected = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=14)
    assert abs((exclude_newer(calls) - expected).total_seconds()) < 120
    assert "image-server --prefetch --cooldown-days 14" in calls


def test_existing_locks_are_used_unchanged(project):
    proj, install = project
    (proj / "uv.lock").write_text("pinned here\n")
    (proj / "models.lock.json").write_text('{"repos": {}}\n')
    out, calls = install()
    assert not any(c.startswith("uv lock") and "--check" not in c for c in calls)
    assert any(c.startswith("uv sync --frozen") for c in calls)
    assert (proj / "uv.lock").read_text() == "pinned here\n"
    assert (proj / "models.lock.json").read_text() == '{"repos": {}}\n'
    assert "No models.lock.json" not in out and "No uv.lock" not in out


def test_lock_that_no_longer_matches_pyproject_is_updated_before_installing(project):
    proj, install = project
    (proj / "uv.lock").write_text("before the pull\n")
    (proj / "stale").touch()  # what `uv lock --check` reports after a dependency was added
    out, calls = install()
    assert "uv.lock does not match pyproject.toml" in out
    exclude_newer(calls)
    relock = next(i for i, c in enumerate(calls) if c.startswith("uv lock") and "--check" not in c)
    assert relock < next(i for i, c in enumerate(calls) if c.startswith("uv sync"))


def test_common_sh_keeps_python_out_of_local_bin():
    p = subprocess.run(["/bin/bash", "-c", f"source '{ROOT}/scripts/common.sh' && echo $UV_PYTHON_INSTALL_BIN"],
                       capture_output=True, text=True)
    assert p.stdout.strip() == "0"


def git(proj, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                    *args], cwd=proj, check=True, capture_output=True)


def history_with_deleted_locks(proj):
    """A clone whose history committed the lock files, then stopped tracking them."""
    git(proj, "init", "-q")
    (proj / "uv.lock").write_text("committed pins\n")
    (proj / "models.lock.json").write_text('{"repos": {"a/b": {"revision": "abc"}}}\n')
    git(proj, "add", "-A")
    git(proj, "commit", "-q", "-m", "with locks")
    git(proj, "rm", "-q", "uv.lock", "models.lock.json")  # what `git pull` does on an old clone
    git(proj, "commit", "-q", "-m", "locks are machine-local")


def test_existing_installation_gets_its_committed_locks_back(project):
    proj, install = project
    history_with_deleted_locks(proj)
    shutil.copytree(install.venv, proj / ".venv")  # installed before the pull
    out, calls = install()
    assert (proj / "uv.lock").read_text() == "committed pins\n"
    assert (proj / "models.lock.json").read_text() == '{"repos": {"a/b": {"revision": "abc"}}}\n'
    assert "Restored uv.lock from git" in out and "Restored models.lock.json from git" in out
    assert not any(c.startswith("uv lock") and "--check" not in c for c in calls)
    assert "No models.lock.json" not in out


def test_new_machine_resolves_fresh_even_with_old_locks_in_history(project):
    proj, install = project
    history_with_deleted_locks(proj)  # a clean clone has the history but no .venv
    out, calls = install()
    assert "Restored" not in out
    assert (proj / "uv.lock").read_text() == "version = 1\n"
    assert calls[0].startswith("uv lock --quiet --exclude-newer")
    assert "No models.lock.json on this machine" in out


def test_runtime_lock_sets_python_and_uv(project):
    proj, _ = project

    def pinned(lock, requires="==3.14.*"):
        (proj / "pyproject.toml").write_text(f'[project]\nrequires-python = "{requires}"  # note\n')
        (proj / "runtime.lock").unlink(missing_ok=True)
        if lock:
            (proj / "runtime.lock").write_text(lock)
        env = {k: v for k, v in os.environ.items() if k != "UV_PYTHON"}
        p = subprocess.run(["/bin/bash", "-c", f"set -euo pipefail; source '{proj}/scripts/common.sh'; "
                            'echo "$UV_VERSION ${UV_PYTHON:-none}"'], capture_output=True, text=True, env=env)
        assert p.returncode == 0, p.stderr
        return p.stdout.split()
    built_in, python = pinned(None)
    assert python == "none"
    assert pinned("python=3.14.12\nuv=99.1.10\n") == ["99.1.10", "3.14.12"]
    assert pinned("python=3.14.12\nuv=0.0.1\n")[0] == built_in           # a newer uv in the repository wins
    assert pinned("python=3.14.12\n", requires="==3.15.*")[1] == "none"  # a pin from before a minor upgrade
