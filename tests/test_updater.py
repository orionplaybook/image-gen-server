"""Update rules, with PyPI and Hugging Face mocked: cooling-off, no downgrades, model pins."""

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


def test_plan_holds_back_young_releases(monkeypatch, cfg, tmp_path):
    (tmp_path / "uv.lock").write_text('name = "old-enough"\nversion = "1.0"\nname = "too-new"\nversion = "1.0"\n')
    (tmp_path / "pyproject.toml").write_text("")
    u = updater.Updater.__new__(updater.Updater)
    u.cooldown_days, u.lines, u._log = 7, [], lambda m: None
    monkeypatch.setattr(u, "uv", lambda: "uv")

    def fake_run(*cmd, cwd=None, **kw):  # "uv lock --upgrade" in the scratch copy
        from pathlib import Path
        Path(cwd, "uv.lock").write_text('name = "old-enough"\nversion = "2.0"\nname = "too-new"\nversion = "2.0"\n')
        return ""
    monkeypatch.setattr(u, "run", fake_run)
    released = {("old-enough", "2.0"): days_ago(30), ("too-new", "2.0"): days_ago(2)}
    monkeypatch.setattr(updater, "_pypi_release_date", lambda n, v: released[(n, v)])
    settled, young = u.plan_packages(tmp_path)
    assert [c["name"] for c in settled] == ["old-enough"]
    assert [c["name"] for c in young] == ["too-new"] and young[0]["old"] == "1.0"  # stays, no downgrade
    # PyPI unreachable: an unknown release date is never treated as settled.
    monkeypatch.setattr(updater, "_pypi_release_date", lambda n, v: None)
    settled, young = u.plan_packages(tmp_path)
    assert settled == [] and {c["name"] for c in young} == {"old-enough", "too-new"}
    assert young[0]["released"] == "unknown"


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
                     ("3.14.8", 90, "default"), ("3.14.13rc1", 30, "default")))
    settled, young = u.plan_runtime()
    assert [(c["name"], c["old"], c["new"]) for c in settled] == [("uv", "0.9.9", "0.9.10"), ("python", "3.14.9", "3.14.10")]
    assert [(c["name"], c["new"]) for c in young] == [("uv", "0.10.0"), ("python", "3.14.12")]
    # the Pythons are those the new uv knows, of the minor version in pyproject.toml
    assert "uv==0.9.10" in asked[-1] and "3.14" in asked[-1]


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
