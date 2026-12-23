"""scripts/upgrade.sh on a copy of the scripts, with stand-ins for uv, the server and the restart."""
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[1] / "scripts"


@pytest.mark.parametrize("folder, script", [
    (".", "./project/scripts/upgrade.sh"), ("project", "scripts/upgrade.sh"),
    ("project/scripts", "./upgrade.sh"), ("/", "{tmp}/project/scripts/upgrade.sh")])
def test_upgrade_restarts_the_server_from_any_folder(tmp_path, folder, script):
    project = tmp_path / "project"
    (project / "scripts").mkdir(parents=True)
    (project / ".venv" / "bin").mkdir(parents=True)
    (project / "uv.lock").write_text("")
    for n in ("common.sh", "upgrade.sh"):
        shutil.copy(SCRIPTS / n, project / "scripts" / n)

    def stand_in(path, line):
        path.write_text(f"#!/bin/sh\n{line}\n")
        path.chmod(0o755)
    stand_in(tmp_path / "uv", "exit 0")
    stand_in(project / ".venv" / "bin" / "python", "exit 1")
    stand_in(project / ".venv" / "bin" / "image-server", "exit 0")
    for n in ("image-server.sh", "health-check.sh"):
        stand_in(project / "scripts" / n, f'echo "{n} $*" >> "{tmp_path}/calls"')
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "IMAGE_SERVER_UV": str(tmp_path / "uv")}
    r = subprocess.run(["/bin/bash", script.format(tmp=tmp_path)], cwd=tmp_path / folder, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "calls").read_text() == "image-server.sh restart\nhealth-check.sh \n"
