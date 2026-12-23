import base64
import io
import threading
import time

import pytest
from PIL import Image


def png(size=(300, 200), mode="RGB", fmt="PNG", **kw):
    b = io.BytesIO()
    Image.new(mode, size, "red").save(b, format=fmt, **kw)
    return b.getvalue()


def create(client, prompt="a fox", **kw):
    headers = kw.pop("headers", {})
    return client.post("/v1/images/generations", json={"prompt": prompt, **kw}, headers=headers)


def test_create_returns_and_saves(client, cfg, made):
    r = create(client, 'Un renard & "forêt"', size="1024x1536", seed=5)
    assert r.status_code == 200, r.text
    item = r.json()["data"][0]
    data = base64.b64decode(item["b64_json"])
    im = Image.open(io.BytesIO(data))
    assert im.size == (1024, 1536) and item["seed"] == 5
    saved = list(cfg.images.folders.output_dir.iterdir())
    assert [str(p) for p in saved] == [item["file"]] and saved[0].read_bytes() == data
    assert "un-renard-foret" in saved[0].name
    assert "AI-generated" in im.text["Source"] and "renard" not in str(im.text)
    assert made()[0]["steps"] == 4


def test_count_seeds_formats_and_links(client):
    r = create(client, n=2, seed=9, response_format="url", output_format="webp", model="gpt-image-1", quality="high")
    items = r.json()["data"]
    assert [i["seed"] for i in items] == [9, 10] and items[0]["file"] != items[1]["file"]
    link = items[1]["url"]
    got = client.get(link[len("http://testserver"):], headers={"Authorization": ""})
    assert got.status_code == 200 and got.headers["content-type"] == "image/webp"
    assert client.get("/v1/files/wrong/0.png").status_code == 404
    assert client.get(link[len("http://testserver"):].replace("1.webp", "7.webp")).status_code == 404


@pytest.mark.parametrize("body", [
    {"size": "64x64"}, {"size": "4096x1024"}, {"size": "2048x2048"}, {"size": "big"}, {"n": 9}, {"n": 0},
    {"model": "nope"}, {"output_format": "bmp"}, {"response_format": "x"}, {"stream": True}, {"seed": -1},
    {"prompt": "  "}, {"prompt": "x" * 9000}, {"output_compression": 0}])
def test_bad_requests(client, made, body):
    r = client.post("/v1/images/generations", json={"prompt": "ok", **body})
    assert r.status_code == 400 and r.json()["error"]["message"] and not made()


def test_auth(client):
    for h in ({"Authorization": ""}, {"Authorization": "Bearer is-wrong"}):
        for method, path in (("GET", "/v1/models"), ("POST", "/v1/images/generations"), ("POST", "/mcp"),
                             ("POST", "/v1/unload")):
            assert client.request(method, path, headers=h).status_code == 401
    assert client.get("/health", headers={"Authorization": ""}).json()["models"] == []


def test_each_consumer_has_its_own_folder(client, tmp_path):
    item = create(client, headers=client.as_("boxed")).json()["data"][0]
    assert item["file"].startswith("/data/Images/")
    assert (tmp_path / "agent" / "Images" / item["file"].rsplit("/", 1)[1]).exists()


def test_missing_folder_fails_before_any_work(client, made, tmp_path):
    r = create(client, headers=client.as_("gone"))
    assert r.status_code == 500 and r.json()["error"]["code"] == "folder_unavailable"
    assert not made() and not (tmp_path / "no-such-folder").exists()


def test_edit_multipart(client, made):
    files = [("image[]", ("a.png", png((600, 300)), "image/png")), ("image[]", ("b.jpg", png(fmt="JPEG"), "image/jpeg"))]
    r = client.post("/v1/images/edits", data={"prompt": "combine", "n": "1"}, files=files)
    assert r.status_code == 200, r.text
    job = made()[0]
    assert job["sizes"] == [[600, 300], [300, 200]] and job["width"] == 1456 and job["height"] == 720
    r = client.post("/v1/images/edits", data={"prompt": "x", "model": "zed"}, files=files)
    assert r.status_code == 400 and "klein" in r.json()["error"]["message"]
    assert client.post("/v1/images/edits", data={"prompt": "x"}).status_code == 400


def test_edit_under_a_general_name_goes_to_a_model_that_can(client, cfg, made):
    cfg.images.default = cfg.aliases["gpt-image-1"] = "zed"
    files = {"image": ("a.png", png(), "image/png")}
    for data in ({"prompt": "x", "model": "gpt-image-1"}, {"prompt": "x"}):
        assert create(client, **data).json()["model"] == "zed"
        r = client.post("/v1/images/edits", data=data, files=files)
        assert r.status_code == 200 and r.json()["model"] == "klein"


def test_edit_mask_is_refused(client, made):
    files = [("image", ("a.png", png(), "image/png"))]
    r = client.post("/v1/images/edits", data={"prompt": "x"}, files=[*files, ("mask", ("m.png", png(), "image/png"))])
    assert r.status_code == 400 and "mask" in r.json()["error"]["message"]


def test_edit_refuses_what_is_not_an_image(client, made):
    for data in (b"hello", b"", b"\x89PNG\r\n\x1a\nbroken", b"<svg xmlns='http://www.w3.org/2000/svg'/>"):
        r = client.post("/v1/images/edits", data={"prompt": "x"}, files={"image": ("a.png", data, "image/png")})
        assert r.status_code == 400 and r.json()["error"]["code"] == "not_an_image"
    r = client.post("/v1/images/edits", data={"prompt": "x"}, files={"image": ("a.png", b"x" * 5_000_000)})
    assert r.status_code == 413 and not made()


def test_phone_photo_is_turned_upright_and_scaled(client, made):
    exif = Image.Exif()
    exif[0x0112] = 6
    r = client.post("/v1/images/edits", data={"prompt": "x"},
                    files={"image": ("a.jpg", png((4000, 3000), fmt="JPEG", exif=exif), "image/jpeg")})
    assert r.status_code == 200, r.text
    w, h = made()[0]["sizes"][0]
    assert h > w and w * h <= 1_100_000


def test_model_error_keeps_the_worker_and_a_crash_replaces_it(client, made):
    assert create(client).status_code == 200
    r = create(client, "refuse")
    assert r.status_code == 500 and r.json()["error"]["code"] == "generation_failed"
    assert create(client).status_code == 200
    assert len({j["pid"] for j in made()}) == 1
    assert create(client, "crash").status_code == 500
    assert create(client).status_code == 200
    assert len({j["pid"] for j in made()}) == 2


def test_another_model_replaces_the_first(client, made):
    create(client)
    assert client.get("/health").json()["models"] == ["klein"]
    create(client, model="zed")
    assert client.get("/health").json()["models"] == ["zed"]
    assert client.post("/v1/unload").json() == {"unloaded": True}
    assert client.get("/health").json()["models"] == []
    assert client.post("/v1/unload").json() == {"unloaded": False}


def test_memory_short_refuses_to_start(client, made, free, monkeypatch):
    from imageserver import runtime
    free[0] = 12.9  # klein needs 10 + 3
    real = runtime.asyncio.sleep
    monkeypatch.setattr(runtime.asyncio, "sleep", lambda s: real(min(s, 0.01)))
    r = create(client)
    assert r.status_code == 503 and r.json()["error"]["code"] == "memory_short" and not made()
    assert "13 GB" in r.json()["error"]["message"] and "No other model fits" in r.json()["error"]["message"]
    free[0] = 13.1
    assert create(client).status_code == 200


def test_memory_short_names_models_that_fit(client, cfg, made, free, monkeypatch):
    from imageserver import runtime
    real = runtime.asyncio.sleep
    monkeypatch.setattr(runtime.asyncio, "sleep", lambda s: real(min(s, 0.01)))
    free[0] = 13.1  # enough for klein, not for zed
    text = create(client, model="zed").json()["error"]["message"]
    assert "needs 15 GB" in text and "fit now: klein." in text
    cfg.models["klein"].only_by_name = True
    assert "No other model fits" in create(client, model="zed").json()["error"]["message"]


def test_watchdog_ends_a_running_model(client, free, cfg):
    timer = threading.Timer(0.5, lambda: free.__setitem__(0, 1.0))
    timer.start()
    started = time.time()
    r = create(client, "slow slow", n=4)
    assert r.status_code == 503 and r.json()["error"]["code"] == "memory_short" and time.time() - started < 3
    assert client.get("/health").json()["models"] == []
    assert not list(cfg.images.folders.output_dir.iterdir())
    free[0] = 64
    assert create(client).status_code == 200


def test_one_at_a_time_and_per_consumer_limit(client, made):
    out = []
    ts = [threading.Thread(target=lambda: out.append(create(client, "slow").status_code)) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(out) == [200] * 4 + [429] * 2 and len({j["pid"] for j in made()}) == 1


def test_body_limit(client):
    assert client.post("/v1/images/generations", content=b"x" * 1_200_000).status_code == 413


def test_openai_client(client, made):
    import openai
    c = openai.OpenAI(api_key=client.as_("tester")["Authorization"][7:], base_url="http://testserver/v1",
                      http_client=client)
    r = c.images.generate(model="gpt-image-1", prompt="a fox", size="1536x1024", quality="high", n=1)
    assert Image.open(io.BytesIO(base64.b64decode(r.data[0].b64_json))).size == (1536, 1024)
    r = c.images.edit(model="gpt-image-1", prompt="bluer", image=[("a.png", png()), ("b.png", png())])
    assert r.data[0].b64_json and len(made()[1]["sizes"]) == 2


def test_prompts_stay_out_of_the_log(client, caplog):
    caplog.set_level("DEBUG")
    create(client, "extremely private subject")
    create(client, "refuse private subject")
    assert "private" not in "".join(r.getMessage() for r in caplog.records if r.name == "imageserver")


def test_unload_one_model_by_name(client):
    create(client)
    assert client.post("/v1/unload?model=zed").json() == {"unloaded": False}
    assert client.get("/health").json()["models"] == ["klein"]
    runtime = client.app.state.runtime
    runtime._count += 1
    r = client.post("/v1/unload?model=klein")
    assert r.status_code == 409 and "being made" in r.json()["error"]["message"]
    runtime._count -= 1
    assert client.post("/v1/unload?model=klein").json() == {"unloaded": True}
    assert client.get("/health").json()["models"] == []
