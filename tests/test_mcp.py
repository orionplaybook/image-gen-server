import base64
import io
import json

import pytest
from PIL import Image

from test_http import png

ACCEPT = {"Accept": "application/json, text/event-stream"}


@pytest.fixture
def call(client):
    def _call(tool, consumer="tester", **arguments):
        r = client.post("/mcp", headers={**ACCEPT, **client.as_(consumer)}, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}})
        result = r.json()["result"]
        texts = [c["text"] for c in result["content"] if c["type"] == "text"]
        images = [c for c in result["content"] if c["type"] == "image"]
        return (texts[0], None) if result.get("isError") else (json.loads(texts[0]), images)
    return _call


def test_tools(client):
    r = client.post("/mcp", headers=ACCEPT, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools = {t["name"]: t for t in r.json()["result"]["tools"]}
    assert set(tools) == {"create_image", "edit_image", "upscale_image", "get_image", "prepare_upload", "list_models"}
    assert "outputSchema" not in tools["create_image"]


def test_create_with_preview(call):
    out, images = call("create_image", prompt="a fox", size="landscape", count=2)
    assert out["status"] == "done" and len(out["images"]) == len(images) == 2
    preview = Image.open(io.BytesIO(base64.b64decode(images[0]["data"])))
    assert images[0]["mimeType"] == "image/jpeg" and max(preview.size) == 768
    assert Image.open(out["images"][0]["file"]).size == (1280, 832)
    assert call("create_image", prompt="a fox", preview=False)[1] == []


def test_slow_job_is_collected_later(call):
    out, images = call("create_image", prompt="slow", wait_s=0)
    assert out["status"] in ("queued", "running") and not images
    done, images = call("get_image", job_id=out["job_id"], wait_s=20)
    assert done["status"] == "done" and len(images) == 1


def test_a_long_wait_is_cut_short(call, monkeypatch):
    """Asked to wait as long as the client does, the answer would come just too late."""
    monkeypatch.setattr("imageserver.mcp_server.MAX_WAIT_S", 0.01)
    out, _ = call("create_image", prompt="slow", wait_s=600)
    assert out["status"] in ("queued", "running")
    monkeypatch.undo()
    assert call("get_image", job_id=out["job_id"], wait_s=600)[0]["status"] == "done"


def test_jobs_belong_to_their_consumer(call):
    out, _ = call("create_image", prompt="a fox")
    text, images = call("get_image", "boxed", job_id=out["job_id"])
    assert images is None and "[unknown_job]" in text


def test_edit_by_path_and_by_upload(call, client, made):
    out, _ = call("create_image", "boxed", prompt="a fox", preview=False)
    file = out["images"][0]["file"]
    assert call("edit_image", "boxed", prompt="bluer", images=[file])[0]["status"] == "done"
    up, _ = call("prepare_upload", "boxed", path="/tmp/my photo.png")
    assert "'/tmp/my photo.png'" in up["command"]
    assert "[upload_missing]" in call("edit_image", "boxed", prompt="x", images=[up["file"]])[0]
    path = up["upload_url"][len("http://testserver"):]
    assert client.put(path, content=png(), headers={"Authorization": ""}).status_code == 200
    assert client.put(path, content=png()).status_code == 409
    assert "[unknown_upload]" in call("edit_image", "tester", prompt="x", images=[up["file"]])[0]
    out, _ = call("edit_image", "boxed", prompt="combine", images=[file, up["file"]])
    assert out["status"] == "done" and len(made()[-1]["images"]) == 2


def test_paths_outside_the_folders_are_refused(call, tmp_path, cfg):
    secret = tmp_path / "secret.png"
    secret.write_bytes(png())
    call("create_image", prompt="x")
    link = cfg.images.folders.output_dir / "link.png"
    link.symlink_to(secret)
    boxed, _ = call("create_image", "boxed", prompt="x")
    inside = tmp_path / "agent" / "Images" / boxed["images"][0]["file"].rsplit("/", 1)[1]
    for f in (str(secret), str(link), f"{cfg.images.folders.output_dir}/../../secret.png", "relative.png",
              str(tmp_path / "nothing.png"), str(inside), boxed["images"][0]["file"]):
        assert "[path_not_allowed]" in call("edit_image", prompt="x", images=[f])[0], f
    assert "[path_not_allowed]" in call("edit_image", "boxed", prompt="x", images=["/data/Images/../../secret.png"])[0]


def test_edit_picks_a_model_that_can(call, cfg, made):
    cfg.images.default = "zed"
    out, _ = call("create_image", prompt="x")
    assert out["model"] == "zed"
    out, _ = call("edit_image", prompt="x", images=[out["images"][0]["file"]])
    assert out["model"] == "klein"
    assert "[cannot_edit]" in call("edit_image", prompt="x", images=[out["images"][0]["file"]], model="zed")[0]


def test_list_models(call):
    out, _ = call("list_models", "boxed")
    assert out["saved_in"] == "/data/Images" and out["models"][0]["edits"]


def test_links_use_the_address_the_client_used(client):
    r = client.post("/mcp", headers={**ACCEPT, "Host": "image-relay:8120"}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "prepare_upload", "arguments": {"path": "a"}}})
    assert json.loads(r.json()["result"]["content"][0]["text"])["upload_url"].startswith("http://image-relay:8120/")
