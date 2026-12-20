import pytest

from imageserver.config import load_config
from imageserver.jobs import ImageError, upscaled_size
from test_http import create, png
from test_mcp import call  # noqa: F401 - a fixture


def up(client, size=(300, 200), **data):
    return client.post("/v1/images/upscales", data=data, files={"image": ("a.png", png(size), "image/png")})


def test_upscale_over_http(client, made):
    r = up(client)
    assert r.status_code == 200 and r.json()["size"] == "600x400" and r.json()["model"] == "big"
    assert made()[0]["sizes"] == [[300, 200]] and "-upscaled-" in r.json()["data"][0]["file"]
    assert up(client, scale="1.5").json()["size"] == "450x300"
    for bad in ("0.5", "1", "nan", "inf", "x"):
        assert up(client, scale=bad).status_code == 400, bad


def test_source_is_not_scaled_down_first(client, made):
    """Editing gives a model one megapixel; enlarging must start from all of them."""
    assert up(client, (1600, 1000), scale="1.5").json()["size"] == "2400x1500"
    assert made()[0]["sizes"] == [[1600, 1000]]


def test_twice_by_default_and_no_upper_limit():
    assert upscaled_size((1024, 1024), None) == (2048, 2048)
    assert upscaled_size((4032, 3024), None) == (8064, 6048)
    assert upscaled_size((500, 300), 10) == (5000, 3000)
    for bad in (1, 0, -2, float("nan"), float("inf")):
        with pytest.raises(ImageError, match="above 1"):
            upscaled_size((500, 300), bad)


def test_large_results_need_more_memory(client, made, free, monkeypatch):
    from imageserver import runtime
    real = runtime.asyncio.sleep
    monkeypatch.setattr(runtime.asyncio, "sleep", lambda s: real(min(s, 0.01)))
    free[0] = 15.1  # 12 + 3 is enough for 2048x2048
    assert up(client, (1024, 1024)).status_code == 200
    r = up(client, (1024, 1024), scale="3")
    text = r.json()["error"]["message"]
    assert r.status_code == 503 and "3072x3072 needs 18" in text and "x20" in text and "fits now" in text
    free[0] = 18.2
    assert up(client, (1024, 1024), scale="3").json()["size"] == "3072x3072"
    free[0] = 14
    assert "upscaler" not in up(client).json()["error"]["message"] and len(made()) == 2


def test_upscale_over_mcp(call, client):  # noqa: F811
    out, _ = call("create_image", "boxed", prompt="x", size="512x512")
    out, images = call("upscale_image", "boxed", image=out["images"][0]["file"])
    assert out["status"] == "done" and out["size"] == "1024x1024" and len(images) == 1
    assert out["images"][0]["file"].startswith("/data/Images/")
    assert "[path_not_allowed]" in call("upscale_image", "boxed", image="/etc/passwd")[0]


def test_upscaler_neither_draws_nor_edits(call, client, made):  # noqa: F811
    assert create(client, model="big").status_code == 400
    assert "[cannot_create]" in call("create_image", prompt="x", model="big")[0]
    r = client.post("/v1/images/edits", data={"prompt": "x", "model": "big"}, files={"image": ("a.png", png(), "image/png")})
    assert r.status_code == 400 and not made()


def test_upscaler_cannot_be_the_default(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[images]\ndefault="k"\n[models.k]\nrepo="a/b"\nfamily="seedvr2-3b"\nmemory_gb=1\n')
    with pytest.raises(ValueError, match="only enlarges"):
        load_config(p)
