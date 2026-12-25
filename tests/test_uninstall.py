"""scripts/uninstall.sh on a copy of the scripts, with a home folder and a launchctl of its own."""
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[1] / "scripts"


@pytest.mark.parametrize("ours", [True, False])
def test_uninstall_removes_the_weekly_update_of_this_copy(tmp_path, ours):
    project, home, bin_ = (tmp_path / n for n in ("project", "home", "bin"))
    agents = home / "Library" / "LaunchAgents"
    for d in (project / "scripts", agents, bin_):
        d.mkdir(parents=True)
    for n in ("common.sh", "uninstall.sh"):
        shutil.copy(SCRIPTS / n, project / "scripts" / n)
    fake = bin_ / "launchctl"
    fake.write_text(f'#!/bin/sh\necho "$@" >> "{tmp_path}/calls"\n[ "$1" = bootout ]\n')
    fake.chmod(0o755)
    update = agents / "local.image-server.update.plist"
    update.write_text(f"<string>{project if ours else '/elsewhere'}/imagectl</string><string>update</string>")
    service = agents / "local.test-server.plist"
    service.write_text("x")
    env = {"HOME": str(home), "PATH": f"{bin_}:/usr/bin:/bin", "IMAGE_SERVER_LABEL": "local.test-server"}
    r = subprocess.run(["/bin/bash", str(project / "scripts" / "uninstall.sh")], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert not service.exists() and update.exists() is not ours
    assert ("local.image-server.update" in (tmp_path / "calls").read_text()) is ours
    assert "Images: stopped, and removed from the background services." in r.stdout
    assert ("Images: removed its weekly update." in r.stdout) is ours and "Images: kept its settings, tokens" in r.stdout


def test_an_unknown_option_changes_nothing(tmp_path):
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "IMAGE_SERVER_LABEL": "local.test-server"}
    r = subprocess.run(["/bin/bash", str(SCRIPTS / "uninstall.sh"), "--purg"], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and "unknown option: --purg" in r.stderr and not r.stdout
