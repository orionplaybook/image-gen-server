"""imagectl models discover, add and remove, with a fake Hugging Face, on a config in a temporary folder."""

import datetime as dt
import json
import os
import signal
import subprocess
import sys
from types import SimpleNamespace

import pytest

from imageserver import cli, engines, modellock, modelset, stopping
from imageserver.config import load_config

NOW = dt.datetime.now(dt.timezone.utc)
KLEIN = ["base_model:black-forest-labs/FLUX.2-klein-4B", "base_model:quantized:black-forest-labs/FLUX.2-klein-4B"]
HUB = {
    "mflux-community/flux2-klein-4b-mflux-q6": ([*KLEIN, "license:apache-2.0"], 6_590_000_000, 5),
    "mflux-community/flux-3-image-klein-mflux-q4": (["base_model:black-forest-labs/flux-3-image-klein", "license:other"], 5_330_000_000, 40),
    "mflux-community/z-image-turbo-controlnet-union-2-1-mflux-q4": (["base_model:Tongyi-MAI/Z-Image-Turbo"], 8_200_000_000, 6),
    "mflux-community/qwen-image-mflux-q4": (["base_model:Qwen/Qwen-Image"], 9_000_000_000, 7),
    "mflux-community/untagged": ([], 4_000_000_000, 8),
}


@pytest.fixture
def hub(monkeypatch):
    import huggingface_hub

    class Api:
        def list_models(self, author, search, **kw):
            assert author == "mflux-community"
            return [SimpleNamespace(id=r, tags=t, downloads=1, pipeline_tag="text-to-image", last_modified=NOW - dt.timedelta(days=d))
                    for r, (t, _, d) in HUB.items() if not search or search in r]

        def model_info(self, repo, files_metadata=False, expand=None):
            if repo not in HUB:
                raise type("RepositoryNotFoundError", (Exception,), {})("404")
            return SimpleNamespace(tags=HUB[repo][0], siblings=[SimpleNamespace(rfilename="a", size=HUB[repo][1])])
    monkeypatch.setattr(huggingface_hub, "HfApi", Api)


@pytest.fixture
def models(tmp_path, cfg, capsys, monkeypatch, hub):
    """imagectl models …: (exit code, JSON object or text, stderr); .local is config.local.toml."""
    monkeypatch.setattr(modellock, "LOCK_PATH", tmp_path / "models.lock.json")
    monkeypatch.setattr(modellock, "REGISTRY", tmp_path / "downloaded.json")
    monkeypatch.setattr(modellock, "cached_repos", lambda: {})
    monkeypatch.setattr(modelset, "_on_disk", lambda repo: 0)
    monkeypatch.setattr(modelset, "_free", lambda: 100e9)
    state = SimpleNamespace(local=tmp_path / "config.local.toml", synced=[], deleted=[])
    monkeypatch.setattr(modellock, "delete_cached", lambda r: state.deleted.append(r) or 1)
    monkeypatch.setattr(modellock, "sync", lambda c, **kw: state.synced.append(modellock.required_repos(c)))

    def go(*argv):
        capsys.readouterr()
        code = cli.main(["--config", str(tmp_path / "config.toml"), "models", *argv])
        out, err = capsys.readouterr()
        if "--json" in argv:
            assert out.count("\n") == 1, out
            return code, json.loads(out), err
        return code, out, err
    state.run, state.loaded, state.asked, state.queued = go, [], [], 0

    class Service:  # never the real one, which may be running on this Mac
        def __init__(self, *a, **kw): pass

        def request(self, method, path, *a, **kw):
            state.asked.append(path)
            if path == "/health":
                return 200, {}, json.dumps({"models": state.loaded, "queued": state.queued}).encode()
            return 200, {}, b'{"unloaded": true}'
    monkeypatch.setattr(cli, "Client", Service)
    monkeypatch.setattr(cli, "client", lambda args: Service())
    state.config = lambda: load_config(tmp_path / "config.toml")
    return state


def test_discover_lists_what_the_server_can_run(models):
    code, obj, _ = models.run("discover", "--json")
    klein, flux3 = obj["candidates"]
    assert code == 0 and klein["repo"].endswith("klein-4b-mflux-q6") and klein["supported"] is True
    assert klein["kind"] == "image" and klein["size_gb"] == 6.59 and klein["licence"] == "apache-2.0"
    assert "licence" not in klein["note"] and flux3["note"].endswith("check the licence")
    assert len(models.run("discover", "--json", "--days", "30")[1]["candidates"]) == 1
    assert models.run("discover", "--json", "--search", "nothing")[1]["candidates"] == []
    everything = {c["repo"].split("/")[1]: c["supported"] for c in models.run("discover", "--all", "--json")[1]["candidates"]}
    assert everything["qwen-image-mflux-q4"] is False and everything["untagged"] is False
    assert everything["z-image-turbo-controlnet-union-2-1-mflux-q4"] is False  # same base model, other code


def test_a_search_also_shows_what_the_server_cannot_run_and_says_so(models):
    qwen, = models.run("discover", "--json", "--search", "qwen")[1]["candidates"]
    assert qwen["supported"] is False and qwen["size_gb"] is None and "does not support Qwen-Image" in qwen["note"]
    untagged, = models.run("discover", "--json", "--search", "untagged")[1]["candidates"]
    assert untagged["supported"] is False and "does not say" in untagged["note"]
    control, = models.run("discover", "--json", "--search", "controlnet")[1]["candidates"]
    assert "guide picture" in control["note"]
    assert engines.why_not("o/x", ["base_model:Qwen/Qwen-Image-2.1"]).startswith("mflux can run Qwen-Image-2.1, but")
    assert models.run("discover", "--json", "--search", "qwen", "--days", "3")[1]["candidates"] == []


def test_add_works_out_the_family_and_the_memory(models):
    models.local.write_text("# mine\n[images]\nmin_free_gb = 4\n")
    code, obj, _ = models.run("add", "small", "mflux-community/flux2-klein-4b-mflux-q6", "--json")
    m = models.config().models["small"]
    assert code == 0 and obj["name"] == "small" and obj["removable"] is True and obj["licence"] == "apache-2.0"
    assert m.family == "flux2-klein-4b" and m.memory_gb == 8.5 and not m.only_by_name  # 6.59 x 1.25, up to a half
    assert "mflux-community/flux2-klein-4b-mflux-q6" in models.synced[0]
    assert models.run("remove", "small", "--yes")[0] == 0
    assert models.local.read_text() == "# mine\n[images]\nmin_free_gb = 4\n"
    assert models.deleted == ["mflux-community/flux2-klein-4b-mflux-q6"]


def test_a_licence_to_check_means_only_by_name(models):
    code, _, err = models.run("add", "flux3", "mflux-community/flux-3-image-klein-mflux-q4")
    assert code == 0 and "check it allows your use" in err and models.config().models["flux3"].only_by_name


def test_add_refusals_change_nothing(models, monkeypatch):
    def refused(*argv):
        code, obj, _ = models.run("add", *argv, "--json")
        assert code == 1 and not models.local.exists()
        return obj["error"]["code"]
    good = "mflux-community/flux2-klein-4b-mflux-q6"
    assert refused("klein", good) == "exists" and refused("gpt-image-1", good) == "exists"
    assert refused("a b", good) == "invalid_name" and refused("x", "fake/zed") == "exists" and refused("x") == "usage"
    assert refused("x", "mflux-community/qwen-image-mflux-q4") == "unsupported"
    assert refused("x", "mflux-community/untagged") == "unsupported" and refused("x", "nobody/nothing") == "not_found"
    with stopping.exclusive(modellock.LOCK_PATH.parent):
        assert refused("x", good) == "busy"
    monkeypatch.setattr(modelset, "_free", lambda: 9e9)
    assert refused("x", good) == "disk_full" and models.synced == []
    monkeypatch.setattr(modelset, "_free", lambda: 100e9)

    def broken(cfg, **kw):
        raise OSError("network is down")
    monkeypatch.setattr(modellock, "sync", broken)
    assert refused("x", good) == "download_failed"


def test_family_and_memory_can_be_given(models):
    code, _, _ = models.run("add", "x", "mflux-community/untagged", "--family", "z-image-turbo", "--memory-gb", "7")
    assert code == 0 and models.config().models["x"].memory_gb == 7


def test_the_default_models_are_never_removed(models, tmp_path):
    code, _, err = models.run("remove", "klein", "--yes", "--keep-files")
    assert code == 1 and "is the default model, which cannot be removed" in err
    config = tmp_path / "config.toml"  # as shipped: one default for making, another for editing
    config.write_text(config.read_text().replace('default = "klein"', 'default = "zed"\nedit_default = "klein"').replace(
        '"gpt-image-1" = "klein"', '"gpt-image-1" = "big"'))
    assert "default model for edits" in models.run("remove", "klein", "--yes")[2]
    assert "is the default model," in models.run("remove", "zed", "--yes")[2]
    assert "still used by the name 'gpt-image-1'" in models.run("remove", "big", "--yes")[2]
    assert not models.local.exists() and models.deleted == []


def test_a_model_that_came_with_the_tool_is_turned_off_and_on(models):
    assert models.run("remove", "zed")[0] == 1  # nobody to ask, and no --yes
    code, out, _ = models.run("remove", "zed", "--yes")
    assert code == 0 and "add it back with: imagectl models add zed" in out and models.deleted == ["fake/zed"]
    assert models.local.read_text() == "[models.zed]\nenabled = false\n" and "zed" not in models.config().models
    offered, = models.run("list", "--json")[1]["available"]
    assert (offered["name"], offered["repo"], offered["kind"]) == ("zed", "fake/zed", "image")
    code, obj, _ = models.run("add", "any-name", "fake/zed", "--json")
    assert models.run("list", "--json")[1]["available"] == []
    assert code == 0 and obj["name"] == "zed" and models.config().models["zed"].memory_gb == 12


def test_a_model_set_in_a_private_file_is_left_alone(models, tmp_path):
    private = tmp_path / "private.toml"
    private.write_text("[models.zed]\nenabled = true\n")
    models.local.write_text(f'include = "{private}"\n')
    code, _, err = models.run("remove", "zed", "--yes")
    assert code == 1 and "another settings file" in err and models.local.read_text().count("\n") == 1


PROGRAM = """
import sys, time, types
from pathlib import Path
import huggingface_hub
info = types.SimpleNamespace(tags=["license:mit", "base_model:Tongyi-MAI/Z-Image-Turbo"], siblings=[types.SimpleNamespace(rfilename="a", size=10)])
huggingface_hub.HfApi = lambda *a, **k: types.SimpleNamespace(model_info=lambda *a, **k: info)
from imageserver import cli, modellock
base = Path(sys.argv[1])
modellock.LOCK_PATH, modellock.REGISTRY = base / "models.lock.json", base / "downloaded.json"
def sync(cfg, **kw):
    print("DOWNLOADING", file=sys.stderr, flush=True)
    time.sleep(30)
modellock.sync = sync
sys.exit(cli.main(["--config", str(base / "config.toml"), "models", "add", "probe", "fake/new", "--json"]))
"""


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGKILL])
def test_a_stopped_add_leaves_nothing(cfg, tmp_path, sig):
    env = os.environ | {"HF_HOME": str(tmp_path / "hf")}
    p = subprocess.Popen([sys.executable, "-c", PROGRAM, str(tmp_path)], env=env, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    seen = ""
    while "DOWNLOADING" not in seen:
        line = p.stderr.readline()
        assert line, seen
        seen += line
    p.send_signal(sig)
    out, _ = p.communicate(timeout=10)
    if sig != signal.SIGKILL:
        assert p.returncode == 1 and json.loads(out)["error"]["code"] == "interrupted"
    assert not (tmp_path / "config.local.toml").exists() and not (tmp_path / "models.lock.json").exists()


SMALL = "mflux-community/flux2-klein-4b-mflux-q6"


def shipped(tmp_path):
    """As in config.toml: one default for making, another for editing."""
    config = tmp_path / "config.toml"
    config.write_text(config.read_text().replace('default = "klein"', 'default = "zed"\nedit_default = "klein"').replace(
        '"gpt-image-1" = "klein"', '"gpt-image-1" = "zed"'))


def uses(models):
    return {m["name"]: [u["for"] for u in m["can_default"]] for m in models.run("list", "--json")[1]["models"]}


def test_the_default_for_new_images_and_the_one_for_edits(models, tmp_path):
    shipped(tmp_path)
    models.run("add", "small", SMALL)
    assert uses(models) == {"zed": [], "klein": ["create"], "big": [], "small": ["create", "edit"]}
    code, out, _ = models.run("default", "small", "--for", "edit")
    now = models.config()
    assert code == 0 and "for edits, instead of klein" in out and (now.images.default, now.images.edit_default) == ("zed", "small")
    assert models.run("remove", "klein", "--yes")[0] == 0  # not a default any more
    code, out, _ = models.run("default", "small")
    now = models.config()
    assert code == 0 and "new images and edits, instead of zed" in out and now.images.default == "small"
    assert now.aliases["gpt-image-1"] == "small" and uses(models) == {"zed": ["create"], "big": [], "small": []}
    assert models.run("default", "zed")[0] == 0 and models.config().resolve_for_edit(None).name == "small"
    assert "cannot be removed" in models.run("remove", "small", "--yes")[2]


def test_a_default_that_edits_keeps_the_edits(models):
    """The default is klein, which makes and edits; zed only makes."""
    models.run("add", "small", SMALL)
    assert uses(models)["small"] == ["create"]
    assert "also does the edits" in models.run("default", "small", "--for", "edit")[2]
    assert models.run("default", "zed")[0] == 0 and models.config().resolve_for_edit(None).name == "klein"
    for argv, why in ((("big",), "only enlarges"), (("zed", "--for", "edit"), "cannot edit"), (("nope",), "no model named")):
        code, _, err = models.run("default", *argv)
        assert code == 1 and why in err
    assert "already the default" in models.run("default", "zed")[1]


def test_rename(models):
    models.local.write_text("# mine\n")
    models.run("add", "small", SMALL)
    assert {m["name"]: m["renamable"] for m in models.run("list", "--json")[1]["models"]} == {
        "klein": False, "zed": False, "big": False, "small": True}
    models.run("default", "small")
    code, out, _ = models.run("rename", "small", "quick")
    now = models.config()
    assert code == 0 and "must now ask for 'quick'" in out and "small" not in models.local.read_text()
    assert now.images.default == now.images.edit_default == now.aliases["gpt-image-1"] == "quick" and now.models["quick"].repo == SMALL
    before = models.local.read_text()
    for argv, why in ((("klein", "x"), "keeps its name"), (("quick", "zed"), "already"), (("quick", "a/b"), "letters"), (("nope", "x"), "no model")):
        code, _, err = models.run("rename", *argv)
        assert code == 1 and why in err and models.local.read_text() == before
    models.run("default", "klein")
    assert models.run("remove", "quick", "--yes")[0] == 0 and models.local.read_text().startswith("# mine\n")


def test_the_default_set_in_a_private_file_is_left_alone(models, tmp_path):
    private = tmp_path / "private.toml"
    private.write_text('[images]\ndefault = "klein"\n')
    models.local.write_text(f'include = "{private}"\n')
    code, _, err = models.run("default", "zed")
    assert code == 1 and "another settings file" in err and models.local.read_text().count("\n") == 1


def test_a_model_in_memory_leaves_it_before_it_is_removed(models):
    models.loaded, models.queued = ["zed"], 1
    code, _, err = models.run("remove", "zed", "--yes")
    assert code == 1 and "Remove the model when it is done" in err and models.deleted == [] and not models.local.exists()
    models.queued = 0
    code, out, _ = models.run("remove", "zed", "--yes")
    assert code == 0 and "zed left memory" in out and "/v1/unload?model=zed" in models.asked and models.deleted == ["fake/zed"]


def test_what_comes_with_the_server_but_is_off_is_offered_with_its_size(tmp_path):
    """The real config.toml, without this Mac's own settings."""
    base = tmp_path / "config.toml"
    base.write_text((cli.PROJECT_DIR / "config.toml").read_text())
    offered = {m["name"]: m for m in cli._models_json(load_config(base), {}, [])["available"]}
    assert set(offered) == {"z-image-small", "upscaler"} and all(m["size_gb"] > 5 for m in offered.values())
    assert offered["upscaler"]["kind"] == "upscale" and offered["upscaler"]["licence"] == "Apache-2.0"
