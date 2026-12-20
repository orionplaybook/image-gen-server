"""Update everything the service runs on, safely: Python itself and uv (runtime.lock), Python
packages (uv.lock) and models (models.lock.json), with a cooling-off period, tests, a live
self-test, and automatic rollback.

  imagectl update            check for updates and apply them
  imagectl update --check    only report what would change
  imagectl autoupdate enable [--weekday sun --time 02:30]   run `update` weekly via launchd

Steps of an update:
  1. Back up pyproject.toml and the lock files.
  2. Move uv to its newest release, and Python to the newest patch release that this uv offers (a uv
     release only knows the Pythons that existed when it was made), then each package in uv.lock
     to its newest release, but only if that release is at least `cooldown_days` old (younger ones
     wait, nothing moves backwards), and each model pin to its newest commit at least that old.
  3. Nothing changed: stop. Otherwise install the new environment and models.
  4. Run the unit tests, restart the service, run `imagectl selftest` against it.
  5. Any failure: restore the backups, reinstall the previous environment, restart, self-test.

Every run writes update-status.json (for monitoring) and appends to update.log, both in the
service's log folder. The lock files are local to this machine (never committed); the backup in the
log folder (update-backup/) is the previous version. Not updated here: the minor version of Python
(3.14 to 3.15 is a change to pyproject.toml).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .config import PROJECT_DIR, load_config

LOCKED_FILES = ("pyproject.toml", "uv.lock", "models.lock.json", "runtime.lock")
UPDATE_LABEL = "local.image-server.update"
UPDATE_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{UPDATE_LABEL}.plist"


class StepFailed(Exception):
    pass


class Updater:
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
        self._log(msg)

    def run(self, *cmd: str, env: dict | None = None, timeout: float = 1800, cwd=None) -> str:
        e = {**os.environ, **_uv_env(), **(env or {})}
        e.pop("HF_HUB_OFFLINE", None)  # updates need the network
        p = subprocess.run(cmd, cwd=cwd or PROJECT_DIR, capture_output=True, text=True, env=e, timeout=timeout)
        if p.returncode != 0:
            raise StepFailed(f"{' '.join(Path(c).name if i == 0 else c for i, c in enumerate(cmd))} failed:\n"
                             + (p.stderr or p.stdout)[-1500:])
        return p.stdout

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

    def packages(self) -> dict[str, str]:
        lock = (PROJECT_DIR / "uv.lock").read_text()
        out, name = {}, None
        for line in lock.splitlines():
            if line.startswith("name = "):
                name = line.split('"')[1]
            elif line.startswith("version = ") and name:
                out[name] = line.split('"')[1]
                name = None
        return out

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
        if minor:
            listed = self.run(uv, "tool", "run", "--from", f"uv=={uv_version}", "uv", "python", "list", minor[1],
                              "--only-downloads", "--all-versions", "--output-format", "json")
            pick("python", platform.python_version(), _python_releases(json.loads(listed)))
        return settled, young

    def check_runtime(self) -> tuple[list[dict], list[dict]]:
        """plan_runtime, but a failure to look does not hold up the packages and models."""
        try:
            return self.plan_runtime()
        except Exception as e:  # noqa: BLE001
            self.say(f"could not check for a new Python: {str(e).splitlines()[0] if str(e) else type(e).__name__}")
            return [], []

    def pin_runtime(self, changes: list[dict]) -> None:
        if not changes:
            return
        path = PROJECT_DIR / "runtime.lock"
        pins = dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line) if path.exists() else {}
        pins.update({c["name"]: c["new"] for c in changes})
        path.write_text("".join(f"{k}={v}\n" for k, v in sorted(pins.items())))

    def drop_old_pythons(self, keep: set[str]) -> None:
        for d in (PROJECT_DIR / ".python").glob("cpython-*.*.*-*"):
            version = d.name.split("-")[1]
            if version not in keep and not d.is_symlink():
                try:
                    self.run(self.uv(), "python", "uninstall", version)
                    self.say(f"removed Python {version}, no longer needed")
                except (StepFailed, subprocess.TimeoutExpired) as e:
                    self.say(f"could not remove Python {version}: {str(e).splitlines()[-1]}")

    def plan_packages(self, workdir: Path) -> tuple[list[dict], list[dict]]:
        """Resolve the newest versions in a scratch copy of the project, then split the changes
        into settled ones (released at least cooldown_days ago) and too-young ones. Never plans a
        downgrade: a package whose newest version is too young simply stays where it is."""
        with tempfile.TemporaryDirectory() as tmp:
            for f in ("pyproject.toml", "uv.lock"):
                shutil.copy2(workdir / f, Path(tmp) / f)
            (Path(tmp) / "README.md").write_text("x")
            self.run(self.uv(), "lock", "--upgrade", "--quiet", cwd=tmp)
            latest = _packages_in(Path(tmp) / "uv.lock")
        settled, young = [], []
        for change in _diff(_packages_in(workdir / "uv.lock"), latest):
            if change["new"] is None:
                settled.append(change)  # no longer needed
                continue
            released = _pypi_release_date(change["name"], change["new"])
            change["released"] = released.strftime("%Y-%m-%d") if released else "unknown"
            # An unknown release date (PyPI unreachable, or not a PyPI package) never counts as
            # settled: the cooling-off period is a safety control, so in doubt the package waits.
            if released is not None and released <= self.cutoff_dt():
                settled.append(change)
            else:
                young.append(change)
        return settled, young

    def lock_settled(self, workdir: Path, settled: list[dict]) -> None:
        """Re-lock allowing only the settled packages to move."""
        names = [c["name"] for c in settled if c["new"]]
        if not names:
            return
        args = [a for n in names for a in ("--upgrade-package", n)]
        self.run(self.uv(), "lock", *args, "--quiet", cwd=workdir)

    def check(self) -> dict:
        """What an update would change, without changing anything."""
        from . import modellock
        self.ensure_locks()  # restoring a lock deleted by git is not an update
        runtime, runtime_young = self.check_runtime()
        settled, young = self.plan_packages(PROJECT_DIR)
        model_changes = []
        for repo in modellock.required_repos(self.cfg):
            cur = modellock.revision(repo)
            new, date = modellock._newest_settled_commit(repo, self.cooldown_days)
            if cur != new:
                model_changes.append({"repo": repo, "old": cur, "new": new, "date": date})
        return {"runtime": runtime, "packages": settled, "waiting": runtime_young + young, "models": model_changes}

    def cutoff_dt(self) -> dt.datetime:
        return dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=self.cooldown_days)

    def apply(self, restart: bool = True) -> dict:
        from . import modellock
        started = time.time()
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
        try:
            before = self.packages()
            self.say(f"checking uv and Python (only releases at least {self.cooldown_days:g} days old)")
            status["runtime"], runtime_young = self.check_runtime()
            if status["runtime"]:
                self.pin_runtime(status["runtime"])
            self.say(f"checking packages (only releases at least {self.cooldown_days:g} days old)")
            settled, young = self.plan_packages(PROJECT_DIR)
            status["waiting"] = runtime_young + young
            for y in status["waiting"]:
                self.say(f"waiting: {y['name']} {y['new']} (released {y['released']}: too recent or unknown)")
            self.lock_settled(PROJECT_DIR, settled)
            status["packages"] = _diff(before, self.packages())
            self.say("checking models")
            status["models"] = modellock.sync(self.cfg, update=True, cooldown_days=self.cooldown_days, quiet=True)
            if not status["runtime"] and not status["packages"] and not status["models"]:
                status["result"] = "up-to-date"
                self.say("everything is up to date")
                return self._finish(status, started)
            for r in status["runtime"]:
                self.say(f"{r['name']}: {r['old']} -> {r['new']}")
            for p in status["packages"]:
                self.say(f"package {p['name']}: {p['old'] or '-'} -> {p['new'] or 'removed'}")
            for m in status["models"]:
                self.say(f"model {m['repo']}: {(m['old'] or '-')[:10]} -> {(m['new'] or 'removed')[:10]} ({m['date']})")
            self.say("installing")
            self.script("sync_env")
            self.say("running unit tests")
            self.run(sys.executable, "-m", "pytest", "-q", "-x", "tests", "--ignore=tests/e2e", timeout=900)
            if restart:
                self.restart_and_selftest()
            if os.environ.get("IMAGE_SERVER_UPDATE_SIMULATE_FAILURE"):  # to test the rollback
                raise StepFailed("simulated failure (IMAGE_SERVER_UPDATE_SIMULATE_FAILURE)")
            for r in status["runtime"]:
                if r["name"] == "python":
                    self.drop_old_pythons(keep={r["old"], r["new"]})
            status["result"] = "updated"
            self.say("update complete")
        except (StepFailed, subprocess.TimeoutExpired, Exception) as e:  # noqa: BLE001 - always roll back
            status["error"] = str(e)[-2000:]
            self.say(f"FAILED: {str(e).splitlines()[0] if str(e) else type(e).__name__}; rolling back")
            try:
                for f in LOCKED_FILES:
                    if (backup / f).exists():
                        shutil.copy2(backup / f, PROJECT_DIR / f)
                    else:
                        (PROJECT_DIR / f).unlink(missing_ok=True)
                # Name the old Python even if it was not pinned before: .venv may follow "the newest 3.14".
                self.pin_runtime([{"name": "python", "new": r["old"]} for r in status["runtime"] if r["name"] == "python"])
                # Name the old Python even if it was not pinned before: .venv may follow "the newest 3.14".
                self.pin_runtime([{"name": "python", "new": r["old"]} for r in status["runtime"] if r["name"] == "python"])
                if (backup / "uv").exists():
                    own_uv.unlink(missing_ok=True)
                    shutil.copy2(backup / "uv", own_uv)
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
        (self.log_dir / "update-status.json").write_text(json.dumps(status, indent=1) + "\n")
        with open(self.log_dir / "update.log", "a") as f:
            f.write("\n".join(self.lines) + "\n")
        _trim(self.log_dir / "update.log", 2000)
        return status


# --- helpers ----------------------------------------------------------------------------------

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


def _diff(before: dict[str, str], after: dict[str, str]) -> list[dict]:
    names = sorted(set(before) | set(after))
    return [{"name": n, "old": before.get(n), "new": after.get(n)} for n in names if before.get(n) != after.get(n)]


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
