import asyncio
import datetime as dt
import stat

import pytest

from imageserver import cli, jobs, memory
from imageserver.config import load_config, warnings
from imageserver.runtime import Runtime
from imageserver.tokens import TokenStore


def test_parse_size():
    size = lambda s, like=None: jobs.parse_size(s, 2_360_000, like)  # noqa: E731
    assert size(None) == size("auto") == size("square") == (1024, 1024)
    assert size("1000x1000") == (992, 992) or size("1000x1000") == (1008, 1008)
    assert size("auto", (3000, 2000)) == (1248, 832) or size("auto", (3000, 2000))[0] > 1200
    assert size("auto", (9000, 100))[0] <= 2048
    assert size("16:9") == size(" 32 : 18 ") == (1280, 720) and size("9:16") == (720, 1280)
    assert size("1:1") == (1024, 1024) and size("4:3") == (1152, 864) and size("3:2") == (1248, 832)
    assert size("4:1") == (2048, 512) and size("1:4") == (512, 2048)
    for a in range(1, 100):
        for b in range(1, 100):
            if 1 / 4 <= a / b <= 4:
                w, h = size(f"{a}:{b}")
                assert abs(w / h / (a / b) - 1) < 0.03 and 600_000 < w * h < 1_600_000, (a, b, w, h)
    for bad in ("0x0", "1024", "1024x", "99999x99999", "-5x5", "16:0", "0:9", "16:", "9:2", "1:5", "16:9:4", "100:90"):
        with pytest.raises(jobs.ImageError):
            size(bad)


def test_file_name():
    now = dt.datetime(2026, 1, 2, 3, 4, 5)
    assert jobs.file_name("../../etc/passwd", now).startswith("20260102-030405-etc-passwd-")
    assert "/" not in jobs.file_name("a/b", now) and "-image-" in jobs.file_name("日本", now)
    assert len(jobs.file_name("word " * 500, now)) < 90


def test_consumer_table_needs_an_output_folder(tmp_path):
    p = tmp_path / "config.toml"
    base = '[images]\ndefault="k"\n[models.k]\nrepo="a/b"\nfamily="z-image-turbo"\nmemory_gb=1\n'
    p.write_text(base + '[images.consumers.x]\nclient_dir="/data"\n')
    with pytest.raises(ValueError, match="output_dir is missing"):
        load_config(p)
    for bad in ('output_dir="/"', 'output_dir="relative"', 'output_dir="/a"\nclient_dir="rel"'):
        p.write_text(base + f"[images.consumers.x]\n{bad}\n")
        with pytest.raises(ValueError):
            load_config(p)


def test_include_and_warnings(tmp_path):
    p, extra = tmp_path / "config.toml", tmp_path / "private.toml"
    p.write_text('[images]\ndefault="k"\ntypo=1\n[models.k]\nrepo="a/b"\nfamily="z-image-turbo"\nmemory_gb=1\n')
    (tmp_path / "config.local.toml").write_text(f'include = "{extra}"\n')
    with pytest.raises(FileNotFoundError):
        load_config(p)
    extra.write_text(f'[images.consumers.ann]\noutput_dir="{tmp_path}/nope/Images"\n')
    cfg = load_config(p)
    assert cfg.images.folders_for("ann").output_dir == tmp_path / "nope" / "Images"
    text = "\n".join(warnings(cfg, set()))
    assert "typo" in text and "neither" in text and "no token has this name" in text


def test_shipped_config_is_valid():
    from imageserver.config import PROJECT_DIR
    import shutil, tempfile  # noqa: E401
    with tempfile.TemporaryDirectory() as d:  # without this machine's config.local.toml
        shutil.copy(PROJECT_DIR / "config.toml", d)
        cfg = load_config(f"{d}/config.toml")
    assert not cfg.unknown and cfg.server.host == "127.0.0.1" and cfg.resolve_for_edit("gpt-image-2").spec.edits


def test_tokens(tmp_path):
    s = TokenStore(tmp_path / "t" / "tokens.json")
    t = s.add("ann")
    assert t.startswith("is-") and s.consumer(t) == "ann" and s.consumer("is-x") is None and t not in s.path.read_text()
    assert stat.S_IMODE(s.path.stat().st_mode) == 0o600
    with pytest.raises(ValueError):
        s.add("ann")
    assert s.revoke("ann") and s.consumer(t) is None


def test_memory_reading_stays_inside_its_buffer():
    """macOS writes the whole rusage_info_v4 (296 bytes). A buffer 8 bytes too small once let it
    overwrite Python's own memory: crashes later, in the garbage collector or at exit."""
    import ctypes
    import os
    guarded = (ctypes.c_uint8 * 1024)(*([0xAA] * 1024))
    assert ctypes.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage(os.getpid(), 4, ctypes.byref(guarded)) == 0
    written = len(bytes(guarded).rstrip(b"\xaa"))
    assert 240 < written <= ctypes.sizeof(memory._RusageV4) == 296


def test_memory_reading():
    import os
    assert 0 < memory.available_gb() < 2000
    now, peak = memory.footprint_gb(os.getpid())
    assert 0 < now <= peak + 0.01 < 10


def test_idle_worker_is_ended(cfg, made, monkeypatch, tmp_path):
    from imageserver import runtime
    real = asyncio.sleep
    monkeypatch.setattr(runtime.asyncio, "sleep", lambda s: real(0.05))
    cfg.images.idle_unload_s = 0.3

    async def go():
        r = Runtime(cfg)
        await r.start()
        job = {"prompt": "x", "seed": 1, "steps": 2, "width": 256, "height": 256, "images": [], "out": str(tmp_path / "o.png")}
        await r.run(cfg.models["klein"], job)
        assert r.loaded() == ["klein"]
        pid = r._worker.proc
        for _ in range(40):
            await real(0.05)
        assert r.loaded() == [] and pid.returncode is not None
        await r.stop()
    asyncio.run(go())


def test_cli_saves_and_refuses_to_overwrite(client, cfg, monkeypatch, tmp_path, capsys):
    class Through(cli.Client):
        def request(self, method, path, body=None, headers=None):
            h = {**(headers or {}), "Authorization": f"Bearer {self.token}" if self.token else ""}
            r = client.request(method, path, content=body, headers=h)
            return r.status_code, dict(r.headers), r.content
    monkeypatch.setattr(cli, "Client", Through)
    base = ["--config", str(tmp_path / "config.toml")]
    out = tmp_path / "x.jpg"
    assert cli.main([*base, "create", "a fox", "-o", str(out)]) == 0 and out.read_bytes()[:2] == b"\xff\xd8"
    token = cfg.server.tokens_file.with_name("imagectl.token")
    assert stat.S_IMODE(token.stat().st_mode) == 0o600
    before = out.read_bytes()
    assert cli.main([*base, "create", "a fox", "-o", str(out)]) == 1 and out.read_bytes() == before
    assert cli.main([*base, "edit", str(out), "bluer", "--count", "2"]) == 0
    capsys.readouterr()
    n = len(list(cfg.images.folders.output_dir.iterdir()))
    assert cli.main([*base, "selftest"]) == 0, capsys.readouterr().out
    assert len(list(cfg.images.folders.output_dir.iterdir())) == n  # it removed only its own
