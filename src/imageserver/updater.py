"""Update everything the service runs on, safely: Python itself and uv (runtime.lock), Python
packages (uv.lock) and models (models.lock.json), with a cooling-off period, tests, a live
self-test, and automatic rollback.

  imagectl update            check for updates and apply them
  imagectl update --check    only report what would change
  imagectl autoupdate enable [--weekday sun --time 02:30]   run `update` weekly via launchd

Steps of an update:
  1. Back up pyproject.toml and the lock files; before installing, copy the environment too.
  2. Move uv to its newest release, and Python to the newest patch release that this uv offers (a uv
     release only knows the Pythons that existed when it was made), then each package in uv.lock
     to its newest release, but only if that release is at least `cooldown_days` old (younger ones
     wait, nothing moves backwards), and each model pin to its newest commit at least that old.
  3. Nothing changed: stop. Otherwise install the new environment and models.
  4. Run the unit tests, restart the service, run `imagectl selftest` against it.
  5. Any failure, Ctrl-C or SIGTERM: put the lock files and the environment back, restart, self-test.
     Before anything was installed, only the lock files are put back.
  6. It worked: what was there before becomes the previous version (.previous/, see previous.py), and
     everything older goes: uv's cache, other Pythons, older versions of the models (clean_up).
One update at a time: a second one stops at once. `imagectl update --back` returns to the previous version.

Every run writes update-status.json (for monitoring) and appends to update.log, both in the
service's log folder. The lock files are local to this machine (never committed). Not updated here: the minor version of Python
(3.15 to 3.16 is a change to pyproject.toml).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import previous, stopping, versions
from .config import PROJECT_DIR, load_config

LOCKED_FILES = ("pyproject.toml", "uv.lock", "models.lock.json", "runtime.lock")
UPDATE_LABEL = "local.image-server.update"
UPDATE_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{UPDATE_LABEL}.plist"


class StepFailed(Exception):
    def reason(self) -> str:
        """In one line, why: the command alone ("uv lock ... failed:") does not say it."""
        first, *rest = [line.strip() for line in str(self).splitlines() if line.strip()] or [type(self).__name__]
        if not first.endswith("failed:") or not rest:
            return first
        if test := next((line for line in rest if line.startswith(("FAILED ", "ERROR "))), None):  # pytest's summary
            return f"the test {test.split(' ', 1)[1].split(' - ')[0]} failed"[:400]
        if check := next((line for line in rest if line.startswith("FAIL ")), None):  # the self-test's own lines
            return f"self-test: {check.removeprefix('FAIL ').strip()}"[:400]
        why = next((line for line in rest if line.startswith("error:")), rest[-1]).removeprefix("error:").strip()
        cause = next((line for line in rest if line.startswith("cause:")), "").removeprefix("cause:").strip()
        return (f"{why} {cause}" if cause else why)[:400]


class Updater:
    _pythons: dict[str, dt.datetime] | None = None  # what check_runtime found on offer

    def __init__(self, config: str | None = None, cooldown_days: float = 7, log=print):
        self.config = config
        self.cfg = load_config(config)
        self.cooldown_days = cooldown_days
        self.log_dir = self.cfg.server.log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._log = log
        self.lines: list[str] = []

    # --- plumbing ------------------------------------------------------------------------

    def say(self, msg: str) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        self.lines.append(f"{stamp} {msg}")
        try:
            self._log(msg)
        except Exception:  # noqa: BLE001 - nobody reads the output any more: never cut a rollback short
            pass

    def run(self, *cmd: str, env: dict | None = None, timeout: float = 1800, cwd=None) -> str:
        e = {**os.environ, **_uv_env(), **(env or {})}
        e.pop("HF_HUB_OFFLINE", None)  # updates need the network
        # A group of its own, so that stopping a step also stops what the step started.
        p = subprocess.Popen(cmd, cwd=cwd or PROJECT_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             env=e, start_new_session=True)
        try:
            out, err = p.communicate(timeout=timeout)
        except BaseException:
            _end_group(p)
            raise
        if p.returncode != 0:
            raise StepFailed(f"{' '.join(Path(c).name if i == 0 else c for i, c in enumerate(cmd))} failed:\n"
                             + (err or out)[-1500:])
        return out

    def script(self, call: str) -> str:
        """A function of scripts/common.sh, which knows the pinned uv and Python."""
        return self.run("/bin/bash", "-c", f"source '{PROJECT_DIR}/scripts/common.sh' && {call}").strip()

    def uv(self) -> str:
        return self.script("uv_bin")

    # --- the update ----------------------------------------------------------------------

    def ensure_locks(self) -> None:
        """uv.lock / models.lock.json missing (an installation whose `git pull` deleted them when
        they stopped being committed, or a lost file): restore or create them first, as
        scripts/install.sh does (ensure_locks in scripts/common.sh)."""
        if all((PROJECT_DIR / f).exists() for f in ("uv.lock", "models.lock.json")):
            return
        days = max(0, int(-(-self.cooldown_days // 1)))  # whole days, rounded up
        for line in self.script(f"ensure_locks {days}").splitlines():
            self.say(line)

    def plan_runtime(self) -> tuple[list[dict], list[dict]]:
        """uv, and the patch release of Python: (settled changes, too-young ones), never backwards."""
        uv = self.uv()
        settled, young = [], []

        def pick(name: str, current: str, releases: dict[str, dt.datetime]) -> str:
            newer = sorted((v for v in releases if _version(v) > _version(current)), key=_version, reverse=True)
            new = next((v for v in newer if releases[v] <= self.cutoff_dt()), None)
            for version, into in ((new, settled), (newer[0] if newer and newer[0] != new else None, young)):
                if version:
                    into.append({"name": name, "old": current, "new": version,
                                 "released": releases[version].strftime("%Y-%m-%d")})
            return new or current

        uv_version = pick("uv", self.run(uv, "--version").split()[1], _uv_releases())
        minor = re.search(r'^requires-python = "==(\d+\.\d+)\.\*"', (PROJECT_DIR / "pyproject.toml").read_text(), re.M)
        listed = self.run(uv, "tool", "run", "--from", f"uv=={uv_version}", "uv", "python", "list",
                          "--only-downloads", "--all-versions", "--output-format", "json")
        self._pythons = _python_releases(json.loads(listed))
        if minor:
            pick("python", platform.python_version(),
                 {v: when for v, when in self._pythons.items() if v.rpartition(".")[0] == minor[1]})
        return settled, young

    def check_runtime(self) -> tuple[list[dict], list[dict]]:
        """plan_runtime, but a failure to look does not hold up the packages and models."""
        try:
            return self.plan_runtime()
        except Exception as e:  # noqa: BLE001
            self.say(f"could not check for a new Python: {str(e).splitlines()[0] if str(e) else type(e).__name__}")
            return [], []

    def held(self) -> list[dict]:
        """Newer versions an update does not install (versions.py), after plan_runtime. What cannot
        be looked up now stays as the last update found it."""
        last = versions.last_held(self.log_dir / "update-status.json")
        if self._pythons is None:
            out = [h for h in last if h["what"] == "runtime"]
        else:
            out = versions.held_python(self._pythons, self.cutoff_dt())
        try:
            return out + versions.held_packages(PROJECT_DIR / "pyproject.toml", self.cutoff_dt())
        except Exception:  # noqa: BLE001 - informative, never fatal
            self.say("could not look for package releases beyond the limits in pyproject.toml")
            return out + [h for h in last if h["what"] == "package"]

    def pin_runtime(self, changes: list[dict]) -> None:
        if not changes:
            return
        path = PROJECT_DIR / "runtime.lock"
        pins = dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line) if path.exists() else {}
        pins.update({c["name"]: c["new"] for c in changes})
        path.write_text("".join(f"{k}={v}\n" for k, v in sorted(pins.items())))

    # --- what stays on disk: this version and the one before ------------------------------

    def _keep_previous(self, backup: Path) -> None:
        """After a successful update: what was there before is now the previous version."""
        from . import modellock
        outgoing = _model_pins(PROJECT_DIR / previous.FOLDER)
        if not previous.commit(PROJECT_DIR, backup):
            return
        now, before = _model_pins(PROJECT_DIR), _model_pins(PROJECT_DIR / previous.FOLDER)
        # Only a version this server itself pinned, of a model it downloaded and still uses.
        old = {r: rev for r, rev in outgoing.items() if r in now and rev not in (now[r], before.get(r))}
        for repo, freed in modellock.delete_versions(old).items():
            self.say(f"removed an older version of {repo} ({freed / 1e9:.1f} GB)")

    def clean_up(self) -> None:
        """Remove what neither this version nor the previous one needs. Never fails an update."""
        try:
            self.run(self.uv(), "cache", "clean", "--quiet")
            keep = {previous.python_of(PROJECT_DIR / ".venv"), previous.python_of(PROJECT_DIR / previous.FOLDER / "venv")} - {None}
            if keep:
                self.drop_old_pythons(keep)
            shutil.rmtree(self.log_dir / "update-backup", ignore_errors=True)
            previous.discard(PROJECT_DIR)
        except Exception as e:  # noqa: BLE001
            self.say(f"could not clean up: {str(e).splitlines()[0] if str(e) else type(e).__name__}")

    def cleanup(self) -> dict:
        """clean_up on its own (`update --cleanup`)."""
        with stopping.exclusive(PROJECT_DIR) as mine:
            if not mine:
                self.say("another update or model download is running; nothing done")
                return {"result": "busy"}
            before = _size(PROJECT_DIR / ".uv-cache") + _size(PROJECT_DIR / ".python") + _size(self.log_dir / "update-backup")
            self.clean_up()
            after = _size(PROJECT_DIR / ".uv-cache") + _size(PROJECT_DIR / ".python") + _size(self.log_dir / "update-backup")
            self.say(f"removed {max(0, before - after) / 1e9:.1f} GB of old downloads")
            return {"result": "cleaned"}

    def go_back(self, restart: bool = True) -> dict:
        """Return to the previous version; the one left behind becomes the previous version."""
        from . import modellock
        started = time.time()
        with stopping.exclusive(PROJECT_DIR) as mine:
            if not mine:
                self.say("another update or model download is running; nothing done")
                return {"result": "busy", "error": "another update or model download is running"}
            saved = previous.about(PROJECT_DIR)
            if saved is None:
                self.say("there is no previous version to go back to")
                return {"result": "no-previous", "error": "there is no previous version to go back to"}
            status = {"started": _now(), "cooldown_days": self.cooldown_days, "result": "went-back",
                      "runtime": [], "packages": [], "models": [], "error": None}
            stopping.ignore()  # short, and never left half done
            self.say(f"going back to the version saved on {saved['saved'][:10]} ({saved['changed']} differences)")
            try:
                previous.swap(PROJECT_DIR, modellock.has_version)
                modellock.pin_main_refs()
                if restart:
                    self.restart_and_selftest()
                if disable_schedule():
                    self.say("automatic updates are off now: the next one would install the same versions again")
                self.say("went back")
            except Exception as e:  # noqa: BLE001
                status["result"], status["error"] = "rolled-back", str(e)[-2000:] or type(e).__name__
                self.say(f"FAILED: {StepFailed(status['error']).reason()}; returning to the version of before")
                try:
                    previous.swap(PROJECT_DIR, modellock.has_version)
                    modellock.pin_main_refs()
                    if restart:
                        self.restart_and_selftest()
                except Exception as e2:  # noqa: BLE001
                    status["result"] = "failed"
                    self.say(f"FAILED: {e2}; run scripts/install.sh")
            return self._finish(status, started)

    def drop_old_pythons(self, keep: set[str]) -> None:
        for d in (PROJECT_DIR / ".python").glob("cpython-*.*.*-*"):
            version = d.name.split("-")[1]
            if version not in keep and not d.is_symlink():
                try:
                    self.run(self.uv(), "python", "uninstall", version)
                    self.say(f"removed Python {version}, no longer needed")
                except (StepFailed, subprocess.TimeoutExpired) as e:
                    self.say(f"could not remove Python {version}: {str(e).splitlines()[-1]}")

    def _resolved(self, workdir: Path, *args: str) -> dict[str, str]:
        """The newest versions that fit together, worked out in a scratch copy of the project."""
        with tempfile.TemporaryDirectory() as tmp:
            for f in ("pyproject.toml", "uv.lock"):
                shutil.copy2(workdir / f, Path(tmp) / f)
            (Path(tmp) / "README.md").write_text("x")
            self.run(self.uv(), "lock", "--upgrade", *args, "--quiet", cwd=tmp)
            return _packages_in(Path(tmp) / "uv.lock")

    def cutoff_arg(self) -> str:
        return self.cutoff_dt().strftime("%Y-%m-%dT%H:%M:%SZ")

    def plan_packages(self, workdir: Path) -> tuple[list[dict], list[dict]]:
        """Each package's newest release that is at least cooldown_days old, not only its newest one: a
        package released every few days would never move. Then the newer ones that still wait.
        Never plans a downgrade."""
        def dated(change: dict) -> dt.datetime | None:
            released = _pypi_release_date(change["name"], change["new"])
            change["released"] = released.strftime("%Y-%m-%d") if released else "unknown"
            return released
        now = _packages_in(workdir / "uv.lock")
        settled, young, after = [], [], dict(now)
        for change in _diff(now, self._resolved(workdir, "--exclude-newer", self.cutoff_arg())):
            name, old, new = change["name"], change["old"], change["new"]
            if new is None:
                settled.append(change)  # no longer needed
                after.pop(name)
            elif old is None or _version_key(new) > _version_key(old):
                # An unknown release date (PyPI unreachable, or not a PyPI package) never counts as
                # settled: the cooling-off period is a safety control, so in doubt the package waits.
                released = dated(change)
                if released is not None and released <= self.cutoff_dt():
                    settled.append(change)
                    after[name] = new
                else:
                    young.append(change)
        try:  # only to say what waits
            latest = self._resolved(workdir)
        except (StepFailed, subprocess.SubprocessError, OSError):
            self.say("could not list the newer releases that still wait")
            latest = {}
        waits = {c["name"] for c in young}
        for change in _diff(after, latest):
            old, new = change["old"], change["new"]
            if old and new and change["name"] not in waits and _version_key(new) > _version_key(old):
                dated(change)
                young.append(change)
        return settled, young

    def lock_settled(self, workdir: Path, settled: list[dict]) -> None:
        """Re-lock allowing only the settled packages to move, each to its planned version."""
        names = [f"{c['name']}=={c['new']}" for c in settled if c["new"]]
        if not settled:
            return
        args = [a for n in names for a in ("--upgrade-package", n)]
        lock = workdir / "uv.lock"
        before, had = lock.read_text(), _packages_in(lock)
        # With the cutoff, what a package newly needs is old enough too.
        self.run(self.uv(), "lock", *args, "--exclude-newer", self.cutoff_arg(), "--quiet", cwd=workdir)
        got = _packages_in(lock)
        if any(n in got and _version_key(got[n]) < _version_key(v) for n, v in had.items()):
            lock.write_text(before)  # a version already here is younger than the cutoff: it stays
            self.run(self.uv(), "lock", *args, "--quiet", cwd=workdir)
            # Without the cutoff, only what was planned may move: else nothing does, and all of it waits.
            planned = {(c["name"], c["new"]) for c in settled}
            if any(c["new"] and (c["name"], c["new"]) not in planned for c in _diff(had, _packages_in(lock))):
                lock.write_text(before)

    def settle(self, workdir: Path, settled: list[dict]) -> tuple[list[dict], list[dict]]:
        """Lock the settled packages: (what really changed, what could not move). A package can be tied
        to another one that still waits, so being old enough does not mean that it can be installed."""
        before = _packages_in(workdir / "uv.lock")
        self.lock_settled(workdir, settled)
        changed = _diff(before, _packages_in(workdir / "uv.lock"))
        released = {(c["name"], c["new"]): c.get("released") for c in settled}
        for c in changed:
            c["released"] = released.get((c["name"], c["new"]))
        done = {(c["name"], c["new"]) for c in changed}
        return changed, [c for c in settled if c["new"] and (c["name"], c["new"]) not in done]

    def check(self) -> dict:
        """What an update would change, without changing anything."""
        from . import modellock
        self.ensure_locks()  # restoring a lock deleted by git is not an update
        runtime, runtime_young = self.check_runtime()
        settled, young = self.plan_packages(PROJECT_DIR)
        with tempfile.TemporaryDirectory() as tmp:
            for f in ("pyproject.toml", "uv.lock"):
                shutil.copy2(PROJECT_DIR / f, Path(tmp) / f)
            (Path(tmp) / "README.md").write_text("x")
            settled, tied = self.settle(Path(tmp), settled)
        young += tied
        model_changes = []
        for repo in modellock.required_repos(self.cfg):
            cur = modellock.revision(repo)
            new, date = modellock._newest_settled_commit(repo, self.cooldown_days)
            if cur != new:
                model_changes.append({"repo": repo, "old": cur, "new": new, "date": date})
        return {"runtime": runtime, "packages": settled, "waiting": runtime_young + young, "models": model_changes,
                "held": self.held()}

    def cutoff_dt(self) -> dt.datetime:
        return dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=self.cooldown_days)

    def sync_models(self) -> list[dict]:
        """Move the model pins, in a process of its own: a download can only be stopped from outside."""
        args = ["--cooldown-days", f"{self.cooldown_days:g}", *(["--config", self.config] if self.config else [])]
        out = self.run(sys.executable, "-m", "imageserver.modellock", *args, timeout=12 * 3600)
        return json.loads(out.strip().splitlines()[-1])

    def apply(self, restart: bool = True) -> dict:
        started = time.time()
        with stopping.exclusive(PROJECT_DIR) as mine:
            if not mine:  # the one that is running writes the status
                self.say("another update or model download is running; nothing done")
                return {"result": "busy", "error": "another update or model download is running"}
            with stopping.stoppable():
                try:
                    return self._apply(restart, started)
                except (KeyboardInterrupt, stopping.Interrupted):  # before the first change
                    return self._interrupted({"started": _now(), "cooldown_days": self.cooldown_days,
                                              "runtime": [], "packages": [], "models": []}, started)

    def _interrupted(self, status: dict, started: float) -> dict:
        status.update(result="interrupted", runtime=[], packages=[], models=[], error="stopped before anything was installed")
        self.say("stopped before anything was installed; nothing changed")
        return self._finish(status, started)

    def _apply(self, restart: bool, started: float) -> dict:
        from . import modellock
        try:
            self.ensure_locks()
        except (StepFailed, subprocess.TimeoutExpired) as e:  # nothing changed yet, nothing to roll back
            self.say(f"FAILED: could not restore or create the lock files: {str(e).splitlines()[0] if str(e) else type(e).__name__}")
            return self._finish({"started": _now(), "cooldown_days": self.cooldown_days, "result": "failed",
                                 "runtime": [], "packages": [], "models": [], "error": str(e)[-2000:]}, started)
        backup = self.log_dir / "update-backup"
        shutil.rmtree(backup, ignore_errors=True)
        backup.mkdir(parents=True)
        for f in LOCKED_FILES:
            if (PROJECT_DIR / f).exists():
                shutil.copy2(PROJECT_DIR / f, backup / f)
        status = {"started": _now(), "cooldown_days": self.cooldown_days, "result": None,
                  "runtime": [], "packages": [], "models": [], "error": None}
        own_uv = PROJECT_DIR / ".tools" / "bin" / "uv"
        if own_uv.exists():
            shutil.copy2(own_uv, backup / "uv")  # rolling back must not need the network
        installing = False
        try:
            self.say(f"checking uv and Python (only releases at least {self.cooldown_days:g} days old)")
            status["runtime"], runtime_young = self.check_runtime()
            if status["runtime"]:
                self.pin_runtime(status["runtime"])
            self.say(f"checking packages (only releases at least {self.cooldown_days:g} days old)")
            settled, young = self.plan_packages(PROJECT_DIR)
            status["packages"], tied = self.settle(PROJECT_DIR, settled)
            status["waiting"] = runtime_young + young + tied
            status["held"] = self.held()
            for y in status["waiting"]:
                self.say(f"waiting: {y['name']} {y['new']} (released {y['released']}: "
                         + ("tied to a package that waits)" if y in tied else "too recent or unknown)"))
            self.say("checking models")
            status["models"] = self.sync_models()
            if not status["runtime"] and not status["packages"] and not status["models"]:
                status["result"] = "up-to-date"
                self.say("everything is up to date")
                self.clean_up()
                return self._finish(status, started)
            for r in status["runtime"]:
                self.say(f"{r['name']}: {r['old']} -> {r['new']}")
            for p in status["packages"]:
                self.say(f"package {p['name']}: {p['old'] or '-'} -> {p['new'] or 'removed'}")
            for m in status["models"]:
                self.say(f"model {m['repo']}: {(m['old'] or '-')[:10]} -> {(m['new'] or 'removed')[:10]} ({m['date']})")
            previous.begin(PROJECT_DIR)
            self.say("installing")
            installing = True
            self.script("sync_env")
            self.say("running unit tests")
            self.run(sys.executable, "-m", "pytest", "-q", "-x", "tests", "--ignore=tests/e2e", timeout=900)
            if restart:
                self.restart_and_selftest()
            if os.environ.get("IMAGE_SERVER_UPDATE_SIMULATE_FAILURE"):  # to test the rollback
                raise StepFailed("simulated failure (IMAGE_SERVER_UPDATE_SIMULATE_FAILURE)")
            stopping.ignore()  # it worked: a stop no longer undoes it
            status["result"] = "updated"
            try:
                self._keep_previous(backup)
            except Exception as e:  # noqa: BLE001 - the update itself is good
                self.say(f"could not keep the previous version: {str(e).splitlines()[0] if str(e) else type(e).__name__}")
            self.clean_up()
            self.say("update complete")
        except (Exception, KeyboardInterrupt, stopping.Interrupted) as e:  # noqa: BLE001 - always roll back
            stopping.ignore()
            if not installing:  # so only the lock files can have changed
                self._restore_locks(backup)
                modellock.pin_main_refs()
                previous.discard(PROJECT_DIR)
                if not isinstance(e, Exception):
                    return self._interrupted(status, started)
                status.update(result="failed", runtime=[], packages=[], models=[], error=str(e)[-2000:] or type(e).__name__)
                self.say(f"FAILED: {StepFailed(status['error']).reason()}; nothing was installed")
                return self._finish(status, started)
            status["error"] = str(e)[-2000:]
            self.say(f"FAILED: {StepFailed(str(e) or type(e).__name__).reason()}; rolling back")
            try:
                self._restore_locks(backup)
                # Name the old Python even if it was not pinned before: .venv may follow "the newest 3.14".
                self.pin_runtime([{"name": "python", "new": r["old"]} for r in status["runtime"] if r["name"] == "python"])
                if (backup / "uv").exists():
                    own_uv.unlink(missing_ok=True)
                    shutil.copy2(backup / "uv", own_uv)
                if not previous.restore_env(PROJECT_DIR):  # needs no network
                    self.script("sync_env")
                modellock.pin_main_refs()
                if restart:
                    self.restart_and_selftest()
                status["result"] = "rolled-back"
                self.say("rolled back to the previous versions; service is healthy")
            except Exception as e2:  # noqa: BLE001
                status["result"] = "failed"
                status["error"] += f"\nrollback also failed: {e2}"[-1500:]
                self.say(f"ROLLBACK FAILED: {e2}; see {self.log_dir / 'update.log'}")
        return self._finish(status, started)

    def _restore_locks(self, backup: Path) -> None:
        for f in LOCKED_FILES:
            if (backup / f).exists():
                shutil.copy2(backup / f, PROJECT_DIR / f)
            else:
                (PROJECT_DIR / f).unlink(missing_ok=True)

    def restart_and_selftest(self) -> None:
        self.say("restarting the service")
        self.run("/bin/bash", str(PROJECT_DIR / "scripts" / "image-server.sh"), "restart", timeout=600)
        self.say("self-test")
        out = self.run(str(PROJECT_DIR / ".venv" / "bin" / "python"), "-m", "imageserver.cli", "selftest",
                       *(["--config", self.config] if self.config else []), timeout=600)
        for line in out.strip().splitlines():
            self.say("  " + line)

    def _finish(self, status: dict, started: float) -> dict:
        status["finished"] = _now()
        status["duration_s"] = round(time.time() - started)
        status["tools"] = _tool_versions()
        if "held" not in status:  # this run did not get to look: keep what the last one found
            status["held"] = versions.last_held(self.log_dir / "update-status.json")
        (self.log_dir / "update-status.json").write_text(json.dumps(status, indent=1) + "\n")
        with open(self.log_dir / "update.log", "a") as f:
            f.write("\n".join(self.lines) + "\n")
        _trim(self.log_dir / "update.log", 2000)
        return status


# --- helpers ----------------------------------------------------------------------------------

def _end_group(p: subprocess.Popen) -> None:
    """End a program and everything it started: asked first, then forced."""
    for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
        try:
            os.killpg(p.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            p.communicate(timeout=wait)
            return
        except (subprocess.TimeoutExpired, ValueError):
            continue


def _uv_env() -> dict[str, str]:
    return {"UV_PYTHON_INSTALL_DIR": str(PROJECT_DIR / ".python"), "UV_CACHE_DIR": str(PROJECT_DIR / ".uv-cache"),
            "UV_PYTHON_PREFERENCE": "only-managed", "UV_PYTHON_INSTALL_BIN": "0"}


def _packages_in(lock: Path) -> dict[str, str]:
    out, name = {}, None
    for line in lock.read_text().splitlines():
        if line.startswith("name = "):
            name = line.split('"')[1]
        elif line.startswith("version = ") and name:
            out[name] = line.split('"')[1]
            name = None
    return out


def _model_pins(folder: Path) -> dict[str, str]:
    path = folder / "models.lock.json"
    try:
        return {r: e["revision"] for r, e in json.loads(path.read_text()).get("repos", {}).items()}
    except (OSError, ValueError, KeyError):
        return {}


def _size(folder: Path) -> int:
    return sum(f.lstat().st_blocks * 512 for f in folder.rglob("*") if not f.is_symlink()) if folder.is_dir() else 0


def _diff(before: dict[str, str], after: dict[str, str]) -> list[dict]:
    names = sorted(set(before) | set(after))
    return [{"name": n, "old": before.get(n), "new": after.get(n)} for n in names if before.get(n) != after.get(n)]


def _version_key(v: str) -> tuple:
    """Orders versions, also 1.0rc1 (before 1.0) and 1.0.post1 (after it)."""
    number, rest = re.match(r"([\d.]*)(.*)", v.split("+")[0]).groups()
    parts = [int(x) for x in number.split(".") if x]
    while parts and parts[-1] == 0:
        parts.pop()
    stage = 0 if not rest else 1 if rest.lstrip(".-_").startswith("post") else -1
    return tuple(parts), stage, [int(x) for x in re.findall(r"\d+", rest)]


def _version(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


def _uv_releases() -> dict[str, dt.datetime]:
    """Final releases of uv on PyPI (not withdrawn ones) and when they came out."""
    import urllib.request
    with urllib.request.urlopen("https://pypi.org/pypi/uv/json", timeout=20) as r:
        releases = json.load(r)["releases"]
    return {v: min(dt.datetime.fromisoformat(f["upload_time_iso_8601"].replace("Z", "+00:00")) for f in files)
            for v, files in releases.items()
            if re.fullmatch(r"\d+\.\d+\.\d+", v) and files and not any(f.get("yanked") for f in files)}


def _python_releases(listed: list[dict]) -> dict[str, dt.datetime]:
    """From `uv python list`: version and build date, which is part of the download address."""
    out = {}
    for p in listed:
        built = re.search(r"/download/(\d{8})/", p.get("url") or "")
        if built and p["implementation"] == "cpython" and p["variant"] == "default" and re.fullmatch(r"[\d.]+", p["version"]):
            out[p["version"]] = (dt.datetime.strptime(built[1], "%Y%m%d").replace(tzinfo=dt.timezone.utc)
                                 + dt.timedelta(days=1))  # only the day is known: count from its end
    return out


def _pypi_release_date(name: str, version: str) -> dt.datetime | None:
    """Upload time of that release on PyPI (None if not a PyPI package, e.g. a direct URL)."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=20) as r:
            files = json.load(r).get("urls", [])
        times = [f["upload_time_iso_8601"] for f in files if f.get("upload_time_iso_8601")]
        return min(dt.datetime.fromisoformat(t.replace("Z", "+00:00")) for t in times) if times else None
    except Exception:
        return None


def _now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _tool_versions() -> dict[str, str]:
    p = subprocess.run([sys.executable, "--version"], capture_output=True, text=True)
    return {"python": p.stdout.strip().removeprefix("Python ")}  # the installed one, not this process


def _trim(path: Path, keep_lines: int) -> None:
    lines = path.read_text().splitlines()
    if len(lines) > keep_lines:
        path.write_text("\n".join(lines[-keep_lines:]) + "\n")


# --- schedule ---------------------------------------------------------------------------------

WEEKDAYS = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}


def enable_schedule(weekday: str, at: str, cooldown_days: float, log_dir: Path) -> str:
    hour, minute = (int(x) for x in at.split(":"))
    day = WEEKDAYS[weekday[:3].lower()]
    UPDATE_PLIST.parent.mkdir(parents=True, exist_ok=True)
    UPDATE_PLIST.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{UPDATE_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>{PROJECT_DIR}/imagectl</string><string>update</string>
    <string>--cooldown-days</string><string>{cooldown_days:g}</string>
  </array>
  <key>WorkingDirectory</key><string>{PROJECT_DIR}</string>
  <key>ExitTimeOut</key><integer>1200</integer>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string></dict>
  <key>StartCalendarInterval</key>
  <dict><key>Weekday</key><integer>{day}</integer><key>Hour</key><integer>{hour}</integer>
        <key>Minute</key><integer>{minute}</integer></dict>
  <key>StandardOutPath</key><string>{log_dir}/update-launchd.log</string>
  <key>StandardErrorPath</key><string>{log_dir}/update-launchd.log</string>
</dict>
</plist>
""")
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{UPDATE_LABEL}"], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", domain, str(UPDATE_PLIST)], check=True)
    return f"weekly on {weekday[:3].capitalize()} at {hour:02d}:{minute:02d}"


def disable_schedule() -> bool:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{UPDATE_LABEL}"], capture_output=True)
    existed = UPDATE_PLIST.exists()
    UPDATE_PLIST.unlink(missing_ok=True)
    return existed


def schedule_description() -> str | None:
    if not UPDATE_PLIST.exists():
        return None
    import plistlib
    p = plistlib.loads(UPDATE_PLIST.read_bytes())
    c = p["StartCalendarInterval"]
    day = next(k for k, v in WEEKDAYS.items() if v == c["Weekday"])
    cd = p["ProgramArguments"][-1]
    return f"weekly on {day.capitalize()} at {c['Hour']:02d}:{c['Minute']:02d}, cooling-off {cd} days"

# --- for programs (--json) --------------------------------------------------------------------

def changes_json(c: dict) -> dict:
    """What `check()` found, as `update --check --json` gives it (docs of the tool contract)."""
    def item(what: str, x: dict) -> dict:
        return {"what": what, "name": x.get("name") or x.get("repo"), "old": x.get("old") or None,
                "new": x.get("new") or None, "released": x.get("released") or x.get("date") or None}
    return {"changes": [item("runtime", x) for x in c.get("runtime", [])] + [item("package", x) for x in c["packages"]]
            + [item("model", x) for x in c.get("models", [])],
            "waiting": [item("package", x) for x in c["waiting"]],
            "problems": c.get("problems", []), "note": c.get("note"), "held": c.get("held", [])}


def schedule_json(log_dir: Path) -> dict:
    """The weekly update and its last run, as `autoupdate status --json` gives them."""
    import plistlib
    out: dict = {"enabled": UPDATE_PLIST.exists(), "weekday": None, "time": None, "last": None,
                 "previous": previous.about(PROJECT_DIR), "held": versions.last_held(log_dir / "update-status.json")}
    if out["enabled"]:
        c = plistlib.loads(UPDATE_PLIST.read_bytes())["StartCalendarInterval"]
        out["weekday"] = next(k for k, v in WEEKDAYS.items() if v == c["Weekday"])
        out["time"] = f"{c['Hour']:02d}:{c['Minute']:02d}"
    try:
        st = json.loads((log_dir / "update-status.json").read_text())
    except (OSError, ValueError):
        return out
    if st.get("finished") and st.get("result"):
        error = str(st.get("error") or "").strip()
        out["last"] = {"finished": st["finished"], "result": st["result"],
                       "ok": st["result"] in ("updated", "up-to-date", "went-back"),
                       "changed": sum(len(st.get(k) or []) for k in ("runtime", "packages", "models")),
                       "error": StepFailed(error).reason()[:300] if error else None}
    return out
