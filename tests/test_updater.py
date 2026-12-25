"""Update rules, with PyPI and Hugging Face mocked: cooling-off, no downgrades, model pins."""

import pytest
import datetime as dt
from pathlib import Path
from types import SimpleNamespace

from imageserver import modellock, updater

NOW = dt.datetime.now(dt.timezone.utc)


def days_ago(n):
    return NOW - dt.timedelta(days=n)


def test_diff_lists_changes_only():
    d = updater._diff({"a": "1", "b": "1", "c": "1"}, {"a": "1", "b": "2", "d": "1"})
    assert d == [{"name": "b", "old": "1", "new": "2"}, {"name": "c", "old": "1", "new": None},
                 {"name": "d", "old": None, "new": "1"}]


def _lock(**versions):
    return "".join(f'[[package]]\nname = "{n}"\nversion = "{v}"\n' for n, v in versions.items())


@pytest.fixture
def planner(monkeypatch, tmp_path):
    """An updater whose `uv lock` answers with `allowed` (with a cutoff) or `latest`."""
    from pathlib import Path
    (tmp_path / "pyproject.toml").write_text("")
    u = updater.Updater.__new__(updater.Updater)
    u.cooldown_days, u.lines, u._log = 7, [], lambda m: None
    monkeypatch.setattr(u, "uv", lambda: "uv")
    u.calls = []

    def go(now, allowed, latest, ages):
        (tmp_path / "uv.lock").write_text(_lock(**now))

        def fake_run(*cmd, cwd=None, **kw):
            u.calls.append(cmd)
            Path(cwd, "uv.lock").write_text(_lock(**(allowed if "--exclude-newer" in cmd else latest)))
            return ""
        monkeypatch.setattr(u, "run", fake_run)
        monkeypatch.setattr(updater, "_pypi_release_date", lambda n, v: days_ago(ages[(n, v)]) if (n, v) in ages else None)
        return u.plan_packages(tmp_path)
    go.u, go.folder = u, tmp_path
    return go


def test_a_package_moves_to_its_newest_release_past_the_wait(planner):
    """Not only when its very newest one is old enough: one released every few days would never move."""
    settled, young = planner(dict(often="1.0", idle="1.0", fresh="1.0"), dict(often="1.4", idle="1.0", fresh="1.0"),
                             dict(often="1.9", idle="1.0", fresh="2.0"), {("often", "1.4"): 8, ("often", "1.9"): 1, ("fresh", "2.0"): 2})
    assert [(c["name"], c["old"], c["new"]) for c in settled] == [("often", "1.0", "1.4")]
    assert sorted((c["name"], c["old"], c["new"]) for c in young) == [("fresh", "1.0", "2.0"), ("often", "1.4", "1.9")]


def test_an_update_never_moves_back_nor_trusts_an_unknown_date(planner):
    settled, young = planner(dict(ahead="1.10", new="1.0"), dict(ahead="1.9", new="2.0"), dict(ahead="1.10", new="2.0"), {})
    assert settled == [] and [(c["name"], c["released"]) for c in young] == [("new", "unknown")]


def test_a_version_younger_than_the_wait_stays_when_others_move(planner):
    planner(dict(ahead="1.10", old="1.0"), dict(ahead="1.9", old="2.0"), dict(ahead="1.10", old="2.0"), {("old", "2.0"): 30})
    u = planner.u
    u.calls.clear()
    u.lock_settled(planner.folder, [{"name": "old", "old": "1.0", "new": "2.0"}])
    assert "ahead" in updater._packages_in(planner.folder / "uv.lock") and "old==2.0" in u.calls[0]
    assert updater._packages_in(planner.folder / "uv.lock") == {"ahead": "1.10", "old": "2.0"}


def test_without_the_cutoff_only_what_was_planned_may_move(planner):
    """A new dependency whose release date is not known must not come in at its newest version."""
    planner(dict(ahead="1.10", old="1.0"), dict(ahead="1.9", old="2.0"), dict(ahead="1.10", old="2.0", extra="9.9"), {})
    plan = [{"name": "old", "old": "1.0", "new": "2.0", "released": "2026-01-01"}]
    assert planner.u.settle(planner.folder, plan) == ([], plan)
    assert updater._packages_in(planner.folder / "uv.lock") == {"ahead": "1.10", "old": "1.0"}


def test_versions_are_ordered():
    key = updater._version_key
    order = ["0.9", "1.0rc1", "1.0", "1.0.post1", "1.0.1", "1.9", "1.10", "2026.9.29", "2026.12.10"]
    assert sorted(order, key=key) == order and key("1.0") == key("1.0.0")



def test_model_pin_takes_newest_settled_commit(monkeypatch):
    commits = [SimpleNamespace(commit_id="new", created_at=days_ago(1)),
               SimpleNamespace(commit_id="settled", created_at=days_ago(10)),
               SimpleNamespace(commit_id="old", created_at=days_ago(100))]
    import huggingface_hub
    monkeypatch.setattr(huggingface_hub, "HfApi", lambda: SimpleNamespace(list_repo_commits=lambda repo: commits))
    assert modellock._newest_settled_commit("x/y", 7)[0] == "settled"
    assert modellock._newest_settled_commit("x/y", 0.5)[0] == "new"
    assert modellock._newest_settled_commit("x/y", 1000)[0] == "old"  # repo younger than cooling-off


def test_required_repos_include_helpers(cfg):
    cfg.models["klein"].extra_repos = ["fake/tokenizer"]
    repos = modellock.required_repos(cfg)
    assert "fake/tokenizer" in repos and "fake/zed" in repos and len(repos) == len(set(repos))


def test_schedule_plist(monkeypatch, tmp_path):
    monkeypatch.setattr(updater, "UPDATE_PLIST", tmp_path / "update.plist")
    monkeypatch.setattr(updater.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    assert updater.enable_schedule("sunday", "02:30", 7, tmp_path) == "weekly on Sun at 02:30"
    assert updater.schedule_description() == "weekly on Sun at 02:30, cooling-off 7 days"
    assert updater.disable_schedule() and updater.schedule_description() is None


def _fake_hub(monkeypatch, commits):
    import huggingface_hub
    monkeypatch.setattr(huggingface_hub, "HfApi", lambda: SimpleNamespace(list_repo_commits=lambda repo: commits))
    monkeypatch.setattr(huggingface_hub, "snapshot_download",
                        lambda repo, revision=None, local_files_only=False, allow_patterns=None: str(Path("/nonexistent") / (revision or "cached")))
    monkeypatch.setattr(modellock, "_point_main_at", lambda repo, sha: None)
    monkeypatch.setattr(modellock, "record_download", lambda repo: None)


def test_no_model_lock_pins_settled_commits_even_if_cached(monkeypatch, cfg, tmp_path):
    """A machine with no models.lock.json resolves pins from scratch with the cooling-off,
    instead of pinning whatever happens to be in the Hugging Face cache."""
    _fake_hub(monkeypatch, [SimpleNamespace(commit_id="new", created_at=days_ago(1)),
                            SimpleNamespace(commit_id="settled", created_at=days_ago(10))])
    monkeypatch.setattr(modellock, "_cached_revision", lambda repo: "cached")
    monkeypatch.setattr(modellock, "LOCK_PATH", tmp_path / "models.lock.json")
    modellock.sync(cfg, cooldown_days=7, quiet=True)
    pins = modellock.load(tmp_path / "models.lock.json")
    assert set(pins) == set(modellock.required_repos(cfg))
    assert {e["revision"] for e in pins.values()} == {"settled"}


def test_an_install_says_which_model_and_how_far(monkeypatch, cfg, tmp_path, capsys):
    """Whole lines only: the app shows a line once it is complete."""
    import contextlib
    _fake_hub(monkeypatch, [SimpleNamespace(commit_id="settled", created_at=days_ago(10))])
    monkeypatch.setattr(modellock, "LOCK_PATH", tmp_path / "models.lock.json")

    @contextlib.contextmanager
    def progress(repo):
        print("  50% of 2.0 GB")
        yield
    modellock.sync(cfg, cooldown_days=7, progress=progress)
    repos = modellock.required_repos(cfg)
    expected = [line for n, repo in enumerate(repos, 1)
                for line in (f"Model {n} of {len(repos)}: {repo}", "  50% of 2.0 GB", "  ok (0.0 GB)")]
    assert capsys.readouterr().out.splitlines() == expected


def test_existing_model_lock_is_kept(monkeypatch, cfg, tmp_path):
    _fake_hub(monkeypatch, [SimpleNamespace(commit_id="settled", created_at=days_ago(10))])
    monkeypatch.setattr(modellock, "LOCK_PATH", tmp_path / "models.lock.json")
    pinned = {r: {"revision": "mine", "date": "2026-01-01"} for r in modellock.required_repos(cfg)}
    modellock.save(pinned, tmp_path / "models.lock.json")
    assert modellock.sync(cfg, cooldown_days=7, quiet=True) == []
    assert modellock.load(tmp_path / "models.lock.json") == pinned


def test_status_has_no_git_check(monkeypatch, cfg, tmp_path):
    u = updater.Updater.__new__(updater.Updater)
    u.log_dir, u.lines = tmp_path, []
    status = u._finish({"result": "up-to-date"}, started=0)
    assert "git_uncommitted" not in status
    assert "git_uncommitted" not in (tmp_path / "update-status.json").read_text()


def _bare_updater(tmp_path, monkeypatch):
    u = updater.Updater.__new__(updater.Updater)
    u.cooldown_days, u.lines, u._log, u.log_dir, u.config = 7, [], lambda m: None, tmp_path, None
    monkeypatch.setattr(updater, "PROJECT_DIR", tmp_path / "proj")
    (tmp_path / "proj").mkdir()
    return u


def test_update_restores_missing_locks_first(monkeypatch, tmp_path):
    """An old clone whose `git pull` deleted the lock files: the updater restores or creates them
    (ensure_locks in common.sh) before reading uv.lock, rounding the cooling-off up to whole days."""
    u = _bare_updater(tmp_path, monkeypatch)
    u.cooldown_days = 3.5
    ran = []
    monkeypatch.setattr(u, "run", lambda *cmd, **kw: ran.append(cmd[-1]) or "Restored uv.lock from git\n")
    u.ensure_locks()
    assert ran and ran[0].endswith("&& ensure_locks 4") and "Restored uv.lock from git" in u.lines[-1]
    ran.clear()
    for f in ("uv.lock", "models.lock.json"):
        (tmp_path / "proj" / f).write_text("x")
    u.ensure_locks()
    assert ran == []  # both present: nothing to do


def test_update_fails_cleanly_when_locks_cannot_be_made(monkeypatch, tmp_path):
    u = _bare_updater(tmp_path, monkeypatch)
    monkeypatch.setattr(u, "uv", lambda: "uv")

    def boom(*cmd, **kw):
        raise updater.StepFailed("uv lock failed:\nno network")
    monkeypatch.setattr(u, "run", boom)
    status = u.apply(restart=False)
    assert status["result"] == "failed" and "no network" in status["error"]
    assert (tmp_path / "update-status.json").exists()


# --- Python and uv ---

def _python_list(*versions):
    return [{"version": v, "variant": variant, "implementation": "cpython",
             "url": f"https://x/releases/download/{days_ago(age):%Y%m%d}/cpython-{v}.tar.gz"}
            for v, age, variant in versions]


def _runtime_updater(tmp_path, monkeypatch, uvs, pythons):
    u = _bare_updater(tmp_path, monkeypatch)
    (tmp_path / "proj" / "pyproject.toml").write_text('requires-python = "==3.14.*"  # why\n')
    monkeypatch.setattr(u, "uv", lambda: "uv")
    asked = []

    def run(*cmd, **kw):
        asked.append(cmd)
        return "uv 0.9.9 (abc 2026-01-01)\n" if cmd[1] == "--version" else updater.json.dumps(pythons)
    monkeypatch.setattr(u, "run", run)
    monkeypatch.setattr(updater, "_uv_releases", lambda: uvs)
    monkeypatch.setattr(updater.platform, "python_version", lambda: "3.14.9")
    return u, asked


def test_runtime_takes_newest_settled_patch_release(monkeypatch, tmp_path):
    u, asked = _runtime_updater(
        tmp_path, monkeypatch, {"0.9.8": days_ago(90), "0.9.10": days_ago(20), "0.10.0": days_ago(2)},
        _python_list(("3.14.12", 1, "default"), ("3.14.11", 9, "freethreaded"), ("3.14.10", 30, "default"),
                     ("3.14.8", 90, "default"), ("3.14.13rc1", 30, "default"), ("3.15.1", 30, "default")))
    settled, young = u.plan_runtime()
    assert [(c["name"], c["old"], c["new"]) for c in settled] == [("uv", "0.9.9", "0.9.10"), ("python", "3.14.9", "3.14.10")]
    assert [(c["name"], c["new"]) for c in young] == [("uv", "0.10.0"), ("python", "3.14.12")]
    # the Pythons are those the new uv knows; 3.15 is another minor version than pyproject.toml's
    assert "uv==0.9.10" in asked[-1]
    u.log_dir = tmp_path
    assert [(h["name"], h["current"], h["available"]) for h in u.held()] == [("Python", "3.14.9", "3.15.1")]


def test_runtime_never_moves_backwards_and_failure_does_not_stop_the_rest(monkeypatch, tmp_path):
    u, _ = _runtime_updater(tmp_path, monkeypatch, {"0.9.8": days_ago(90)}, _python_list(("3.14.8", 90, "default")))
    assert u.check_runtime() == ([], [])

    def offline():
        raise OSError("no network")
    monkeypatch.setattr(updater, "_uv_releases", offline)
    assert u.check_runtime() == ([], []) and "no network" in u.lines[-1]


def test_failed_update_restores_the_previous_runtime(monkeypatch, tmp_path):
    for first_time in (True, False):
        base = tmp_path / str(first_time)
        base.mkdir()
        u, _ = _runtime_updater(base, monkeypatch, {}, [])
        proj = base / "proj"
        (proj / ".tools" / "bin").mkdir(parents=True)
        (proj / ".tools" / "bin" / "uv").write_text("old uv")
        for f in ("uv.lock", "models.lock.json"):
            (proj / f).write_text("")
        if not first_time:
            (proj / "runtime.lock").write_text("python=3.14.9\n")
        u.cfg = None
        monkeypatch.setattr(u, "check_runtime", lambda: ([{"name": "python", "old": "3.14.9", "new": "3.14.10"}], []))
        monkeypatch.setattr(u, "plan_packages", lambda d: ([], []))
        monkeypatch.setattr(modellock, "sync", lambda *a, **k: [])
        monkeypatch.setattr(modellock, "pin_main_refs", lambda: None)
        synced = []

        def script(call):
            lock = proj / "runtime.lock"
            synced.append(lock.read_text() if lock.exists() else None)
            (proj / ".tools" / "bin" / "uv").write_text("new uv" if len(synced) == 1 else "old uv")
            if len(synced) == 1:
                raise updater.StepFailed("does not install")
            return ""
        monkeypatch.setattr(u, "script", script)
        assert u.apply(restart=False)["result"] == "rolled-back"
        assert synced == ["python=3.14.10\n", "python=3.14.9\n"]
        assert (proj / ".tools" / "bin" / "uv").read_text() == "old uv"


# --- stopping (Ctrl-C, or SIGTERM from launchd or the Toolkit app) ---

def _stoppable_updater(tmp_path, monkeypatch, at):
    """An update with one new Python; `at(step)` is called as each step starts."""
    u, _ = _runtime_updater(tmp_path, monkeypatch, {}, [])
    proj = tmp_path / "proj"
    for f in ("uv.lock", "models.lock.json"):
        (proj / f).write_text("before " + f)
    u.cfg = None
    monkeypatch.setattr(u, "check_runtime", lambda: ([{"name": "python", "old": "3.14.9", "new": "3.14.10"}], []))
    monkeypatch.setattr(u, "plan_packages", lambda d: ([], []))
    monkeypatch.setattr(modellock, "pin_main_refs", lambda: None)

    def sync_models():
        (proj / "models.lock.json").write_text("after")
        at("models")
        return []
    monkeypatch.setattr(u, "sync_models", sync_models)
    monkeypatch.setattr(u, "script", lambda call: at("install") or "")
    return u, proj


def _signal_self(*signals):
    import os
    for s in signals:
        os.kill(os.getpid(), s)


def test_stopped_before_installing_puts_the_locks_back(monkeypatch, tmp_path):
    import signal
    for s in (signal.SIGTERM, signal.SIGINT):
        base = tmp_path / s.name
        base.mkdir()
        steps = []
        u, proj = _stoppable_updater(base, monkeypatch, lambda step: steps.append(step) or _signal_self(s))
        before = signal.getsignal(s)
        status = u.apply(restart=False)
        assert status["result"] == "interrupted" and steps == ["models"]  # nothing installed, nothing reinstalled
        assert (proj / "models.lock.json").read_text() == "before models.lock.json" and not (proj / "runtime.lock").exists()
        assert '"interrupted"' in (base / "update-status.json").read_text()
        assert signal.getsignal(s) == before


def test_stopped_while_installing_rolls_back_and_a_second_stop_changes_nothing(monkeypatch, tmp_path):
    import signal
    steps = []

    def at(step):
        steps.append(step)
        if step == "install":
            _signal_self(signal.SIGTERM, signal.SIGINT)  # the second and later ones arrive during the rollback
    u, proj = _stoppable_updater(tmp_path, monkeypatch, at)
    u._log = lambda m: (_ for _ in ()).throw(BrokenPipeError())  # and nobody reads the output any more
    status = u.apply(restart=False)
    assert status["result"] == "rolled-back" and "stopped" in status["error"]
    assert steps == ["models", "install", "install"]
    assert (proj / "models.lock.json").read_text() == "before models.lock.json"


def test_one_update_at_a_time(monkeypatch, tmp_path):
    from imageserver import stopping
    u, proj = _stoppable_updater(tmp_path, monkeypatch, lambda step: None)
    with stopping.exclusive(proj) as mine:
        assert mine and u.apply(restart=False)["result"] == "busy"
    assert not (tmp_path / "update-status.json").exists()  # the one that runs writes it
    assert u.apply(restart=False)["result"] == "updated"


def test_a_step_ends_with_everything_it_started(monkeypatch, tmp_path):
    """Stopping an install must not leave its child installing behind the rollback."""
    import signal
    import threading
    import time
    u = updater.Updater.__new__(updater.Updater)
    pid = tmp_path / "pid"
    from imageserver import stopping
    threading.Timer(1, _signal_self, [signal.SIGTERM]).start()
    try:
        with stopping.stoppable():
            u.run("/bin/bash", "-c", f"sleep 30 & echo $! > {pid}; wait", cwd=tmp_path)
        raise AssertionError("not stopped")
    except stopping.Interrupted:
        pass
    time.sleep(0.3)
    try:
        updater.os.kill(int(pid.read_text()), 0)
        raise AssertionError("still running")
    except ProcessLookupError:
        pass


def test_the_weekly_job_leaves_time_to_roll_back(monkeypatch, tmp_path):
    import plistlib
    monkeypatch.setattr(updater, "UPDATE_PLIST", tmp_path / "update.plist")
    monkeypatch.setattr(updater.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    updater.enable_schedule("mon", "02:30", 7, tmp_path)
    assert plistlib.loads((tmp_path / "update.plist").read_bytes())["ExitTimeOut"] == 1200


def test_what_programs_read_about_updates(monkeypatch, tmp_path):
    import json
    from imageserver import updater
    c = updater.changes_json({"packages": [{"name": "a", "old": None, "new": "2", "released": "2026-12-01"}], "waiting": [],
                              "models": [{"repo": "x/y", "old": "1", "new": "2", "date": "2026-11-01"}]})
    assert [x["what"] for x in c["changes"]] == ["package", "model"] and c["changes"][1]["name"] == "x/y"
    assert c["changes"][0]["old"] is None and c["problems"] == [] and c["note"] is None
    plist = tmp_path / "weekly.plist"
    monkeypatch.setattr(updater, "UPDATE_PLIST", plist)
    monkeypatch.setattr(updater, "PROJECT_DIR", tmp_path)  # not this installation, which may have a version before
    assert updater.schedule_json(tmp_path) == {"enabled": False, "weekday": None, "time": None, "last": None, "previous": None, "held": []}
    monkeypatch.setattr(updater.subprocess, "run", lambda *a, **k: None)
    updater.enable_schedule("wed", "04:05", 7, tmp_path)
    (tmp_path / "update-status.json").write_text(json.dumps({"finished": "2026-12-20T03:01:00+01:00", "result": "rolled-back",
                                                             "packages": [{}], "error": "tests failed\nmore"}))
    s = updater.schedule_json(tmp_path)
    assert (s["enabled"], s["weekday"], s["time"]) == (True, "wed", "04:05")
    assert s["last"] == {"finished": "2026-12-20T03:01:00+01:00", "result": "rolled-back", "ok": False, "changed": 1,
                         "error": "tests failed"}


# --- this version and the one before, nothing older (spec 0027) ---

def test_an_update_keeps_the_version_before_and_a_failed_one_returns_to_it(monkeypatch, tmp_path):
    fail = []

    def at(step):
        if step == "install":
            (tmp_path / "proj" / ".venv" / "package").write_text("after")
            if fail:
                raise updater.StepFailed("tests failed")
    u, proj = _stoppable_updater(tmp_path, monkeypatch, at)
    cleaned = []
    monkeypatch.setattr(u, "run", lambda *cmd, **k: cleaned.append(cmd[1:3]) or "")
    (proj / ".venv").mkdir()
    (proj / ".venv" / "package").write_text("before")
    fail.append(1)
    assert u.apply(restart=False)["result"] == "rolled-back"
    assert (proj / ".venv" / "package").read_text() == "before" and not (proj / ".previous").exists()
    assert ("cache", "clean") not in cleaned
    fail.clear()
    assert u.apply(restart=False)["result"] == "updated"
    assert (proj / ".venv" / "package").read_text() == "after"
    assert (proj / ".previous" / "venv" / "package").read_text() == "before"
    assert (proj / ".previous" / "uv.lock").read_text() == "before uv.lock"
    assert ("cache", "clean") in cleaned and not (tmp_path / "update-backup").exists()


def test_a_run_that_finds_nothing_keeps_the_saved_version(monkeypatch, tmp_path):
    u, proj = _stoppable_updater(tmp_path, monkeypatch, lambda step: None)
    monkeypatch.setattr(u, "check_runtime", lambda: ([], []))
    (proj / ".previous" / "venv").mkdir(parents=True)
    (proj / ".previous" / "about.json").write_text("mine")
    assert u.apply(restart=False)["result"] == "up-to-date"
    assert (proj / ".previous" / "about.json").read_text() == "mine"


def test_a_failure_before_installing_installs_nothing(monkeypatch, tmp_path):
    """No network, say: there is nothing to put back but the lock files, and no reason to restart."""
    steps = []
    u, proj = _stoppable_updater(tmp_path, monkeypatch, steps.append)

    def offline(d):
        (proj / "uv.lock").write_text("half")
        raise updater.StepFailed("no network")
    monkeypatch.setattr(u, "plan_packages", offline)
    status = u.apply(restart=True)
    assert status["result"] == "failed" and "no network" in status["error"] and steps == []
    assert (proj / "uv.lock").read_text() == "before uv.lock"


def test_a_package_tied_to_one_that_waits_is_not_offered(monkeypatch, tmp_path):
    """Seen with torch: the NVIDIA packages it pins were old enough, torch was not, so they were
    announced at every check and never installed."""
    u = _bare_updater(tmp_path, monkeypatch)

    def lock(**versions):
        return "".join(f'[[package]]\nname = "{n}"\nversion = "{v}"\n' for n, v in versions.items())
    work = tmp_path / "work"
    work.mkdir()
    (work / "uv.lock").write_text(lock(free="1", tied="1", torch="1"))
    monkeypatch.setattr(u, "uv", lambda: "uv")
    monkeypatch.setattr(u, "run", lambda *cmd, cwd, **k: (cwd / "uv.lock").write_text(lock(free="2", tied="1", torch="1")) and "")
    changed, tied = u.settle(work, [{"name": n, "old": "1", "new": "2", "released": "2026-01-01"} for n in ("free", "tied")])
    assert [(c["name"], c["released"]) for c in changed] == [("free", "2026-01-01")]
    assert [c["name"] for c in tied] == ["tied"]


def test_older_model_versions_go_and_shared_files_stay(monkeypatch, tmp_path):
    from huggingface_hub import constants
    hub = tmp_path / "hub"
    monkeypatch.setattr(constants, "HF_HUB_CACHE", str(hub))
    monkeypatch.setattr(modellock, "downloaded", lambda: {"org/ours"})
    import huggingface_hub
    scan = huggingface_hub.scan_cache_dir
    monkeypatch.setattr(huggingface_hub, "scan_cache_dir", lambda: scan(hub))
    old, new = "a" * 40, "b" * 40

    def model(repo, **versions):
        d = hub / ("models--" + repo.replace("/", "--"))
        (d / "refs").mkdir(parents=True)
        (d / "blobs").mkdir()
        for name in {f for fs in versions.values() for f in fs}:
            (d / "blobs" / name).write_text(name * 100)
        for rev, names in versions.items():
            (d / "snapshots" / rev).mkdir(parents=True)
            for n in names:
                (d / "snapshots" / rev / n).symlink_to(f"../../blobs/{n}")
        (d / "refs" / "main").write_text(list(versions)[-1])
        return d
    ours = model("org/ours", **{old: ["weights1", "tokens"], new: ["weights2", "tokens"]})
    theirs = model("org/theirs", **{old: ["w1"], new: ["w2"]})
    only = model("org/only", **{old: ["w1"]})
    assert list(modellock.delete_versions({"org/ours": old, "org/theirs": old, "org/only": old})) == ["org/ours"]
    assert sorted(p.name for p in (ours / "blobs").iterdir()) == ["tokens", "weights2"]
    assert (ours / "snapshots" / new / "tokens").exists() and not (ours / "snapshots" / old).exists()
    assert (theirs / "snapshots" / old).exists() and (only / "snapshots" / old).exists()  # not downloaded by us
    monkeypatch.setattr(modellock, "downloaded", lambda: {"org/only"})
    assert modellock.delete_versions({"org/only": old}) == {} and (only / "snapshots" / old).exists()  # never the last one


def test_a_failed_step_says_why_in_one_line():
    failed = updater.StepFailed
    assert failed("uv lock --quiet failed:\nerror: No solution found\n  cause: Because mlx has no wheels\n\nhint: x").reason() \
        == "No solution found Because mlx has no wheels"
    assert failed("uv lock failed:\nno network").reason() == "no network"
    assert failed("python -m pytest failed:\nE  boom\nFAILED tests/test_a.py::test_b - Asserti...\n1 failed, 3 passed").reason() \
        == "the test tests/test_a.py::test_b failed"
    assert failed("python -m x selftest failed:\nok   health: ok\nFAIL speech en: HTTP 400\nself-test FAILED").reason() \
        == "self-test: speech en: HTTP 400"
    assert failed("uv lock failed:\n").reason() == "uv lock failed:"
    assert failed("does not install").reason() == "does not install"
    assert failed("").reason() == "StepFailed"
