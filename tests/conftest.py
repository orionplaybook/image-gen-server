"""Fixtures: a config in a temporary folder and a stand-in for the model process, so everything but
the models themselves is tested. Nothing here may touch real files: HOME is a temporary folder."""

from __future__ import annotations

import ctypes
import json
import os
import platform
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


def _graphics_chip() -> bool:
    """MLX aborts the whole process (a crash report, no Python error) if it finds no Metal device."""
    if platform.system() != "Darwin":
        return True
    find = ctypes.CDLL("/System/Library/Frameworks/Metal.framework/Metal").MTLCreateSystemDefaultDevice
    find.restype = ctypes.c_void_p
    return bool(find())


if not _graphics_chip():
    pytest.exit("No access to the graphics chip, which MLX needs: run the tests outside the sandbox.", returncode=3)

from imageserver import memory, runtime
from imageserver.app import create_app
from imageserver.config import load_config
from imageserver.tokens import TokenStore

REAL_HOME = Path(os.path.expanduser("~")).resolve()
HERE = Path(__file__).resolve().parent

CONFIG = """
[server]
tokens_file = "{tmp}/private/tokens.json"
log_dir = "{tmp}/logs"
[images]
default = "klein"
output_dir = "{tmp}/Pictures/image-gen"
max_upload_mb = 4
[images.consumers.boxed]
output_dir = "{tmp}/agent/Images"
client_dir = "/data/Images"
[images.consumers.gone]
output_dir = "{tmp}/no-such-folder/Images"
[models.klein]
repo = "fake/klein"
family = "flux2-klein-4b"
memory_gb = 10
[models.zed]
repo = "fake/zed"
family = "z-image-turbo"
memory_gb = 12
[models.big]
repo = "fake/big"
family = "seedvr2-3b"
memory_gb = 12
[aliases]
"gpt-image-1" = "klein"
"""


@pytest.fixture(autouse=True)
def safe_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for k in [k for k in os.environ if k.startswith("IMAGE_SERVER_")]:
        monkeypatch.delenv(k)
    original = TokenStore._save

    def guarded(self, entries):
        assert REAL_HOME not in self.path.resolve().parents or tmp_path.resolve() in self.path.resolve().parents
        original(self, entries)
    monkeypatch.setattr(TokenStore, "_save", guarded)


@pytest.fixture
def free(monkeypatch):
    """Free memory the server sees; tests change free[0]."""
    value = [64.0]
    monkeypatch.setattr(memory, "available_gb", lambda: value[0])
    return value


@pytest.fixture
def cfg(tmp_path):
    (tmp_path / "Pictures").mkdir()
    (tmp_path / "agent").mkdir()
    path = tmp_path / "config.toml"
    path.write_text(CONFIG.format(tmp=tmp_path))
    return load_config(path)


@pytest.fixture
def made(tmp_path, monkeypatch, free):
    """What the stand-in model process was asked to do, and by which process."""
    log = tmp_path / "fake.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    real = runtime.asyncio.create_subprocess_exec

    async def start(_python, _m, _module, family, folder, **kw):
        kw["env"]["FAKE_LOG"] = str(log)
        return await real(sys.executable, str(HERE / "fake_worker.py"), family, folder, **kw)
    monkeypatch.setattr(runtime.asyncio, "create_subprocess_exec", start)
    monkeypatch.setattr(runtime, "model_folder", lambda repo: Path("/models") / repo)
    return lambda: [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []


@pytest.fixture
def client(cfg, made):
    store = TokenStore(cfg.server.tokens_file)
    names = {n: store.add(n) for n in ("tester", "boxed", "gone")}
    with TestClient(create_app(cfg)) as c:
        c.as_ = lambda n: {"Authorization": f"Bearer {names[n]}"}
        c.headers.update(c.as_("tester"))
        yield c


# --- this machine's own files -------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _own_model_lock(tmp_path_factory, monkeypatch):
    """The pins and the list of downloads are this machine's state: every test gets its own."""
    from imageserver import modellock
    folder = tmp_path_factory.mktemp("machine")
    monkeypatch.setattr(modellock, "LOCK_PATH", folder / "models.lock.json")
    monkeypatch.setattr(modellock, "REGISTRY", folder / "downloaded.json")


@pytest.fixture(autouse=True, scope="session")
def _real_files_stay_as_they_are():
    """Fails the run if a test changed a file of the installed server."""
    root = Path(__file__).resolve().parents[1]
    real = [root / n for n in ("models.lock.json", "runtime.lock", "uv.lock", "config.toml", "config.local.toml")]
    read = lambda: {p.name: p.read_bytes() if p.exists() else None for p in real}  # noqa: E731
    before = read()
    yield
    changed = [n for n, data in read().items() if data != before[n]]
    assert not changed, f"a test changed real files of this server: {changed}"


@pytest.fixture(autouse=True)
def _tests_stay_in_their_own_process(monkeypatch):
    """`logs` becomes its script; a test that gets there by mistake would end the whole run."""
    def refuse(path, args):
        raise AssertionError(f"a test tried to become {args}")
    monkeypatch.setattr("os.execv", refuse)
