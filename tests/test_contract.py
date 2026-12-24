"""imagectl as the Orion Playbook Toolkit app drives it (orion-tool.json, contract 1): --json gives one
object on standard output and nothing else, failures are {"error": {"code", "message"}} with exit 1,
and the quick commands exit 0 when the service is stopped. Everything runs on the test config in a
temporary folder; the model cache, the lock file and the service are stand-ins."""

import json
import re
from pathlib import Path

import pytest

from imageserver import __version__, cli, modellock

ROOT = Path(__file__).resolve().parents[1]
MODEL_KEYS = {"name", "kind", "repo", "revision", "default", "loaded", "size_gb", "memory_gb", "aliases",
              "description", "licence", "removable", "renamable", "can_default", "used_by", "default_for", "details"}
STATUS_KEYS = {"installed", "running", "url", "service", "version", "memory_gb", "loaded_models", "message", "details",
               "processes", "runs_on"}


@pytest.fixture
def run(tmp_path, cfg, capsys, monkeypatch):
    """imagectl on the test config: (exit code, the one JSON object or the text on stdout, stderr)."""
    monkeypatch.setattr(modellock, "cached_repos", lambda: {"fake/klein": 8_600_000_000, "fake/old": 1_000_000_000})
    monkeypatch.setattr(modellock, "downloaded", lambda: {"fake/klein", "fake/old"})
    monkeypatch.setattr(modellock, "load", lambda path=None: {"fake/klein": {"revision": "abc123", "date": "2026-11-01"}})
    monkeypatch.setattr(modellock, "delete_cached", lambda repo: pytest.fail("nothing may be deleted"))
    monkeypatch.setattr(cli, "_agent", lambda label: ("not_loaded", {}))

    def go(*argv):
        capsys.readouterr()
        code = cli.main(["--config", str(tmp_path / "config.toml"), *argv])
        out, err = capsys.readouterr()
        if "--json" in argv:
            assert out.endswith("\n") and out.count("\n") == 1, f"not one line on stdout: {out!r}"
            return code, json.loads(out), err
        return code, out, err
    return go


@pytest.fixture
def stopped(monkeypatch):
    """Nothing answers on the service's address."""
    def refuse(self, *a, **kw):
        raise cli.CliError("cannot reach image-server")
    monkeypatch.setattr(cli.Client, "request", refuse)


@pytest.fixture
def running(client, monkeypatch):
    """The service answers, through the test app."""
    class Through(cli.Client):
        def request(self, method, path, body=None, headers=None):
            r = client.request(method, path, content=body, headers=headers or {})
            return r.status_code, dict(r.headers), r.content
    monkeypatch.setattr(cli, "Client", Through)


def test_manifest_matches_the_command():
    m = json.loads((ROOT / "orion-tool.json").read_text())
    assert m["contract"] == cli.CONTRACT and m["id"] == cli.TOOL_ID and m["kind"] == "server"
    assert (ROOT / m["ctl"]).is_file() and (ROOT / m["install"]["script"]).is_file()
    assert m["mcp"]["path"] == "/mcp"
    assert set(m["features"]) == {"status", "config", "tokens", "models", "models.discover", "models.add",
                                  "models.remove", "models.unload", "models.default", "models.rename", "service", "selftest", "update", "update.back", "autoupdate", "logs", "gallery"}


def test_help_names_every_promised_command(capsys):
    with pytest.raises(SystemExit) as done:
        cli.main(["--help"])
    text = capsys.readouterr().out
    assert done.value.code == 0
    for word in ("version", "status", "config", "tokens", "models", "start", "stop", "restart", "selftest",
                 "update", "autoupdate", "logs"):
        assert re.search(rf"(?<![\w-]){word}(?![\w-])", text), word


def test_version(run):
    code, obj, err = run("version", "--json")
    assert code == 0 and obj == {"tool": "image", "version": __version__, "contract": 1}
    code, out, _ = run("version")
    assert code == 0 and __version__ in out


def test_status_when_stopped_is_not_a_failure(run, stopped):
    code, obj, _ = run("status", "--json")
    assert code == 0 and set(obj) <= STATUS_KEYS
    assert obj["running"] is False and obj["installed"] in (True, False) and obj["service"] == "not_loaded"
    assert obj["url"] == "http://127.0.0.1:8120" and obj["loaded_models"] == [] and obj["message"].endswith("imagectl start")
    code, out, _ = run("status")
    assert code == 0 and "not answering" in out


def test_status_when_running(run, running):
    code, obj, _ = run("status", "--json")
    assert code == 0 and set(obj) <= STATUS_KEYS
    assert obj["running"] is True and obj["memory_gb"] == 0 and obj["message"] == "Running, no model in memory."
    assert [x["name"] for x in obj["runs_on"]] == ["Python", "mflux", "MLX"] and all(x["version"] for x in obj["runs_on"])
    assert obj["version"] == __version__ and obj["details"]["queued"] == 0
    assert obj["details"]["running_version"] == __version__


def test_config_has_addresses_and_no_secret(run, tmp_path):
    (tmp_path / "config.local.toml").write_text(f'[server]\ntls_cert = "{tmp_path}/cert.pem"\n'
                                                f'tls_key = "{tmp_path}/secret-key.pem"\n')
    code, obj, _ = run("config", "--json")
    assert code == 0 and set(obj) <= {"url", "mcp_url", "files", "settings", "saves_to", "details"}
    assert obj["url"] == "https://127.0.0.1:8120" and obj["mcp_url"] == obj["url"] + "/mcp"
    assert obj["files"] == [str(tmp_path / "config.toml"), str(tmp_path / "config.local.toml")]
    assert obj["settings"]["server"]["tls_key"] == "set" and "secret-key" not in json.dumps(obj)
    assert obj["settings"]["images"]["default"] == "klein" and "klein" in obj["settings"]["models"]
    # Where the app's gallery looks: a client with its own folder never sees the others' images.
    assert obj["saves_to"]["folder"] == obj["settings"]["images"]["folders"]["output_dir"]
    assert obj["saves_to"]["clients"] == {n: f["output_dir"] for n, f in obj["settings"]["images"]["consumers"].items()} != {}
    assert any("no token has this name" in w for w in obj["details"]["warnings"])
    code, out, _ = run("config")
    assert code == 0 and out.startswith("config files: ")


def test_tokens(run, cfg):
    code, obj, err = run("tokens", "add", "orion-toolkit", "--json")
    assert code == 0 and set(obj) == {"name", "token"} and obj["name"] == "orion-toolkit"
    assert obj["token"].startswith("is-") and "shown once" in err
    assert cli.TokenStore(cfg.server.tokens_file).consumer(obj["token"]) == "orion-toolkit"
    code, again, _ = run("tokens", "add", "orion-toolkit", "--json")
    assert code == 1 and again["error"]["code"] == "exists" and again["error"]["message"][0].isupper()
    code, bad, _ = run("tokens", "--json", "add", "Not A Name")
    assert code == 1 and bad["error"]["code"] == "invalid_name"
    code, listed, _ = run("tokens", "list", "--json")
    assert code == 0 and [t["name"] for t in listed["tokens"]] == ["orion-toolkit"]
    assert set(listed["tokens"][0]) == {"name", "created"} and listed["tokens"][0]["created"].endswith("Z")
    assert obj["token"] not in json.dumps(listed) and "sha256" not in json.dumps(listed)
    code, out, _ = run("tokens", "list")  # the plain forms as before
    assert code == 0 and out.startswith("orion-toolkit ")
    code, out, _ = run("tokens", "add", "other")
    assert code == 0 and out.strip().startswith("is-")


def test_tokens_list_when_empty(run):
    assert run("tokens", "list", "--json")[:2] == (0, {"tokens": []})


def test_models(run, stopped):
    code, obj, _ = run("models", "list", "--json")
    assert code == 0 and [m["name"] for m in obj["models"]] == ["klein", "zed", "big"]
    for m in obj["models"]:
        assert set(m) <= MODEL_KEYS and m["loaded"] is False
    assert obj["unused"] == [{"repo": "fake/old", "size_gb": 1.0}]
    klein, zed, big = obj["models"]
    assert (klein["removable"], zed["removable"], big["removable"]) == (False, True, True)  # never the default
    assert (klein["kind"], zed["kind"], big["kind"]) == ("image", "image", "upscale")
    assert (klein["used_by"], zed["used_by"], big["used_by"]) == (["create_image", "edit_image"], ["create_image"], [])
    assert (klein["default_for"], zed["default_for"], big["default_for"]) == (["create_image", "edit_image"], [], [])
    assert klein["default"] is True and zed["default"] is False and klein["aliases"] == ["gpt-image-1"]
    assert klein["revision"] == "abc123" and klein["size_gb"] == 8.6 and klein["memory_gb"] == 10
    assert zed["revision"] is None and zed["size_gb"] is None and klein["details"]["edits"] is True
    assert run("models", "--json")[1] == obj  # `models` alone lists, as before
    code, out, _ = run("models")
    assert code == 0 and out.startswith("klein (default)") and "fake/old" in out
    assert run("models", "list")[1] == out
    with pytest.raises(SystemExit) as usage:
        cli.main(["models", "clean", "--json"])  # clean has no JSON form; nothing is deleted
    assert usage.value.code == 2
    code, _, err = run("models", "clean")  # no terminal to ask in: says what answers the question
    assert code == 1 and "add --yes" in err


def test_model_licence_from_its_notes():
    assert cli._licence("Fast. (FLUX.2 klein 4B, Apache-2.0)") == "Apache-2.0"
    assert cli._licence("No licence here.") is None and cli._licence("") is None


def test_models_loaded_when_running(run, running, client):
    client.post("/v1/images/generations", json={"prompt": "a fox", "size": "256x256"})
    code, obj, _ = run("models", "list", "--json")
    assert code == 0 and {m["name"]: m["loaded"] for m in obj["models"]} == {"klein": True, "zed": False, "big": False}
    code, status, _ = run("status", "--json")
    assert status["loaded_models"] == [{"name": "klein", "memory_gb": 10}] and status["memory_gb"] == 10


def test_broken_config_is_an_error_object(run, tmp_path):
    (tmp_path / "config.toml").write_text("[images\n")
    for argv in (("status", "--json"), ("config", "--json"), ("tokens", "list", "--json"), ("models", "list", "--json")):
        code, obj, err = run(*argv)
        assert code == 1 and obj["error"]["code"] == "config_invalid" and obj["error"]["message"], argv
    assert run("version", "--json")[0] == 0  # needs no configuration


@pytest.fixture
def answer(monkeypatch):
    """The service answers /health with the given JSON (an older server may leave out the pids)."""
    def set_health(health: dict):
        def request(self, method, path, body=None, headers=None):
            assert (method, path) == ("GET", "/health")
            return 200, {}, json.dumps({"status": "ok", "models": [], "queued": 0, "version": "x"} | health).encode()
        monkeypatch.setattr(cli.Client, "request", request)
    return set_health


def agent(monkeypatch, fields: dict | None):
    """launchctl print, faked: loaded with these top-level fields, or not loaded (None)."""
    monkeypatch.setattr(cli, "_agent", lambda label: ("loaded", fields) if fields is not None else ("not_loaded", {}))


def test_status_processes_when_running_with_a_pid(run, answer, monkeypatch):
    agent(monkeypatch, {"state": "running", "pid": "4242", "runs": "1"})
    answer({"pid": 4242, "worker_pid": 4343})
    code, obj, _ = run("status", "--json")
    assert code == 0 and set(obj) <= STATUS_KEYS
    assert obj["processes"] == [{"name": "image server", "pid": 4242, "role": "tool"},
                                {"name": "image worker", "pid": 4343, "role": "tool"}]
    code, out, _ = run("status")  # the plain form as before
    assert code == 0 and out.splitlines()[0] == "launchd agent local.image-server: running, pid 4242, started 1 time(s)"
    assert "processes" not in out and "4343" not in out


def test_status_processes_launchd_comes_first_then_health(run, answer, monkeypatch):
    agent(monkeypatch, {"state": "running", "pid": "4242"})
    answer({"pid": 999, "worker_pid": None})  # no model in memory: no worker
    assert run("status", "--json")[1]["processes"] == [{"name": "image server", "pid": 4242, "role": "tool"}]
    agent(monkeypatch, None)  # started by hand, not by launchd: the server's own answer
    assert run("status", "--json")[1]["processes"] == [{"name": "image server", "pid": 999, "role": "tool"}]


def test_status_processes_when_running_without_a_pid(run, answer, monkeypatch):
    agent(monkeypatch, {"state": "running"})
    answer({})  # an older server: its health answer has no pids
    code, obj, _ = run("status", "--json")
    assert code == 0 and obj["running"] is True and "processes" not in obj
    answer({"pid": "not a number", "worker_pid": True})
    assert "processes" not in run("status", "--json")[1]


def test_status_processes_when_stopped(run, stopped, monkeypatch):
    agent(monkeypatch, None)
    code, obj, _ = run("status", "--json")
    assert code == 0 and obj["running"] is False and "processes" not in obj
    agent(monkeypatch, {"state": "not running", "last exit code": "1"})  # loaded, but no process
    assert "processes" not in run("status", "--json")[1]


def test_status_processes_from_the_real_health_route(run, running, client):
    import os
    code, obj, _ = run("status", "--json")
    assert obj["processes"] == [{"name": "image server", "pid": os.getpid(), "role": "tool"}]
    client.post("/v1/images/generations", json={"prompt": "a fox", "size": "256x256"})
    worker = client.get("/health").json()["worker_pid"]
    assert isinstance(worker, int) and worker != os.getpid()
    assert run("status", "--json")[1]["processes"][1] == {"name": "image worker", "pid": worker, "role": "tool"}


def test_logs_becomes_its_script_so_stopping_it_leaves_nothing(monkeypatch):
    from imageserver import cli as command
    seen = {}
    monkeypatch.setattr("os.execv", lambda path, cmd: seen.update(cmd=cmd))
    monkeypatch.setattr(command.subprocess, "call", lambda cmd, **k: 0)
    command.run_script("any.sh", "logs", "100")
    assert seen["cmd"][0] == "/bin/bash" and seen["cmd"][2:] == ["logs", "100"]


def test_the_version_is_the_same_everywhere():
    import tomllib
    from pathlib import Path

    from imageserver import __version__
    root = Path(__file__).parents[1]
    assert tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"] == __version__
    if not (root / "uv.lock").exists():  # made by the install, not kept in git
        return
    own = [p for p in tomllib.loads((root / "uv.lock").read_text())["package"] if p["name"] == "image-gen-server"]
    assert [p["version"] for p in own] == [__version__]


def test_models_unload(run, running, client):
    client.post("/v1/images/generations", json={"prompt": "a fox"})
    code, out, _ = run("models", "unload", "zed")
    assert code == 0 and "is not in memory" in out
    code, out, _ = run("models", "unload", "klein")
    assert code == 0 and "left memory" in out and client.get("/health").json()["models"] == []
    code, _, err = run("models", "unload", "nope")
    assert code == 1 and "no model named" in err


def test_models_unload_when_stopped(run, stopped):
    code, _, err = run("models", "unload", "klein")
    assert code == 1 and "not running" in err
