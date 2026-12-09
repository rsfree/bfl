"""Official FLUX 3.1 request shape on the native endpoint.

Docs: https://docs.bfl.ai/flux_3_1/flux31_image_overview
OpenAPI: https://api.bfl.ai/openapi.json (Flux31ImageInputs)

The playground upstream only knows model/speed/boxes/references, so this file
pins both halves: official fields that ARE honoured (mode, resolution, size,
boxes, output_format) and those that must fail loudly instead of being
silently dropped (mask, grounding, safety_tolerance, webhooks).
"""

from __future__ import annotations

import base64
import io
import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from bfl2openai import native

_png = io.BytesIO()
Image.new("RGB", (256, 256), (20, 120, 200)).save(_png, format="PNG")
PNG = _png.getvalue()
_jpg = io.BytesIO()
Image.new("RGB", (80, 80), (200, 80, 40)).save(_jpg, format="JPEG")
JPEG = _jpg.getvalue()
DATA_URI = "data:image/png;base64," + base64.b64encode(PNG).decode()

_canvas = io.BytesIO()
Image.new("RGB", (256, 256), (0, 0, 255)).save(_canvas, format="PNG")
CANVAS = _canvas.getvalue()

#: 512 地板之上的一张画布：用于断言"字节未被重编码"的用例。图生图的
#: 画布 <512 会被适配层放大（2026-12-09），小画布不能用于这类断言。
_canvas_big = io.BytesIO()
Image.new("RGB", (640, 640), (0, 0, 255)).save(_canvas_big, format="PNG")
CANVAS_BIG = _canvas_big.getvalue()

_mask = io.BytesIO()
_m = Image.new("L", (256, 256), 0)
_m.paste(255, (64, 64, 192, 192))
_m.save(_mask, format="PNG")
MASK = _mask.getvalue()

_black = io.BytesIO()
Image.new("L", (256, 256), 0).save(_black, format="PNG")
BLACK_MASK = _black.getvalue()

_red = io.BytesIO()
Image.new("RGB", (256, 256), (255, 0, 0)).save(_red, format="PNG")
RED = _red.getvalue()


@pytest.fixture()
def api(monkeypatch):
    monkeypatch.setattr(native.browser_egress_client, "configured", lambda: True)
    monkeypatch.setattr(native, "NATIVE_API_KEY", "")
    native.set_default_model("flux-3-1-image", "fast")
    seen: dict = {}

    async def fake_generate(**kwargs):
        seen.update(kwargs)
        return JPEG if kwargs.get("output_format") == "jpeg" else JPEG

    async def fake_ref(ref):
        text = str(ref)
        if "black-mask" in text:
            return BLACK_MASK
        if "canvas-big" in text:
            return CANVAS_BIG
        if "mask" in text:
            return MASK
        if "canvas" in text:
            return CANVAS
        return PNG

    monkeypatch.setattr(native, "_BROWSER_GENERATE", fake_generate)
    monkeypatch.setattr(native, "_reference_png", fake_ref)
    app = FastAPI()
    native.register(app)
    with TestClient(app) as client:
        yield client, seen


def _poll(client: TestClient, token: str) -> dict:
    body = {}
    for _ in range(300):
        body = client.get("/v1/get_result", params={"id": token}).json()
        if body.get("status") in ("Ready", "Error"):
            return body
        time.sleep(0.01)
    return body


def _submit(client, body, path="/v1/flux-3.1-image"):
    r = client.post(path, json=body)
    assert r.status_code == 200, r.text
    return _poll(client, r.json()["id"])


def test_official_and_hyphen_paths_are_aliases(api):
    client, _ = api
    for path in ("/v1/flux-3.1-image", "/v1/flux-3-1-image", "/v1/flux-3-image"):
        assert _submit(client, {"prompt": "x", "resolution": "1MP"},
                       path=path)["status"] == "Ready"


def test_mode_maps_to_speed(api):
    client, seen = api
    _submit(client, {"prompt": "x", "mode": "quality"})
    assert seen["speed"] == "quality"
    _submit(client, {"prompt": "x", "mode": "fast"})
    assert seen["speed"] == "fast"


def test_resolution_enum_and_2k_ceiling(api):
    client, seen = api
    _submit(client, {"prompt": "x", "resolution": "1MP"})
    assert seen["resolution"] == "1k"
    _submit(client, {"prompt": "x", "resolution": "2MP"})
    assert seen["resolution"] == "2k"
    for bad in ("4MP", "8MP", "12MP", "16MP", "4k", "qhd", "uhd"):
        r = client.post("/v1/flux-3.1-image",
                        json={"prompt": "x", "resolution": bad})
        assert r.status_code == 422, bad
        text = r.text.lower()
        assert "not available" in text or "4k resolution is available" in text
        assert "bfl" not in text and "anonymous" not in text and "playground" not in text


def test_ui_tier_labels_are_accepted(api):
    """上游 UI 显示 768/1K/1.5K/2K；照着界面传参不该 422（2026-12-09）。"""
    client, seen = api
    _submit(client, {"prompt": "x", "resolution": "768"})
    assert seen["resolution"] == "768sq"
    _submit(client, {"prompt": "x", "resolution": "2K"})   # 大小写混写也命中
    assert seen["resolution"] == "2k"


def test_hd_resolution_sets_exact_pixels(api):
    client, seen = api
    body = _submit(client, {"prompt": "x", "resolution": "hd"})
    assert body["status"] == "Ready"
    assert seen["resolution"] == "1.5k"
    out = client.get(body["result"]["sample"]).content
    assert Image.open(io.BytesIO(out)).size == (1280, 720)


def test_official_aspect_ratio_enum(api):
    client, seen = api
    _submit(client, {"prompt": "x", "aspect_ratio": "2:1"})
    assert seen["aspect_ratio"] == "2:1"
    r = client.post("/v1/flux-3.1-image",
                    json={"prompt": "x", "aspect_ratio": "3:1"})
    assert r.status_code == 422


def test_official_bbox_is_ymin_xmin_ymax_xmax(api):
    client, seen = api
    _submit(client, {
        "prompt": "x",
        "bounding_boxes": [{"id": "a", "bbox": [0.1, 0.2, 0.4, 0.6],
                            "desc": "a red cube"}],
    })
    boxes = json.loads(seen["boxes_json"])
    assert boxes[0]["box"] == {"x": 0.2, "y": 0.1, "w": 0.4, "h": 0.3}


def test_mask_grounding_safety_webhook_are_rejected(api):
    client, _ = api
    cases = [
        {"prompt": "x", "grounding": "auto"},
        {"prompt": "x", "safety_tolerance": 5},
        {"prompt": "x", "webhook_url": "https://example.com/hook"},
    ]
    for body in cases:
        r = client.post("/v1/flux-3.1-image", json=body)
        assert r.status_code == 422, body


def test_output_format_png_is_honoured(api):
    client, _ = api
    body = _submit(client, {"prompt": "x", "output_format": "png"})
    out = client.get(body["result"]["sample"]).content
    assert out[:8] == b"\x89PNG\r\n\x1a\n"
    assert Image.open(io.BytesIO(out)).format == "PNG"


def test_official_defaults_are_quality_and_jpeg(api):
    client, seen = api
    body = _submit(client, {"prompt": "x"})
    assert seen["speed"] == "quality"
    out = client.get(body["result"]["sample"]).content
    assert out[:3] == b"\xff\xd8\xff"
    assert Image.open(io.BytesIO(out)).format == "JPEG"


def test_legacy_path_keeps_fast_default(api):
    client, seen = api
    _submit(client, {"prompt": "x"}, path="/v1/flux-3-image")
    assert seen["speed"] == "fast"


def test_mask_simulation_keeps_outside_pixels(api, monkeypatch):
    client, seen = api

    async def red_gen(**kwargs):
        seen.update(kwargs)
        return RED

    monkeypatch.setattr(native, "_BROWSER_GENERATE", red_gen)
    r = client.post("/v1/flux-3.1-image", json={
        "prompt": "make the center red",
        "images": ["canvas"],
        "mask": "mask",
    })
    assert r.status_code == 200, r.text
    body = _poll(client, r.json()["id"])
    assert body["status"] == "Ready", body
    out = client.get(body["result"]["sample"]).content
    im = Image.open(io.BytesIO(out)).convert("RGB")
    assert im.size == (256, 256)
    # outside the 64..192 box stays the blue canvas exactly
    assert im.getpixel((10, 10)) == (0, 0, 255)
    assert im.getpixel((128, 128)) == (255, 0, 0)
    assert seen["ref_mode"] == "single"


def test_mask_requires_match_first_image(api):
    client, _ = api
    for body in (
        {"prompt": "x", "images": ["canvas"], "mask": "mask",
         "resolution": "1MP"},
        {"prompt": "x", "images": ["canvas"], "mask": "mask",
         "aspect_ratio": "16:9"},
    ):
        r = client.post("/v1/flux-3.1-image", json=body)
        assert r.status_code == 422, body


def test_mask_black_or_jpeg_is_422(api):
    client, _ = api
    r = client.post("/v1/flux-3.1-image", json={
        "prompt": "x", "images": ["canvas"], "mask": "black-mask"})
    assert r.status_code == 422
    assert "no pixels" in r.text
    r = client.post("/v1/flux-3.1-image", json={
        "prompt": "x", "images": ["canvas"], "mask": "mask",
        "output_format": "jpeg"})
    assert r.status_code == 422
    assert "requires output_format=png" in r.text


def test_mask_with_reference_keeps_canvas_as_main(api, monkeypatch):
    client, seen = api

    async def red_gen(**kwargs):
        seen.update(kwargs)
        return RED

    monkeypatch.setattr(native, "_BROWSER_GENERATE", red_gen)
    r = client.post("/v1/flux-3.1-image", json={
        "prompt": "x", "images": ["canvas-big", "ref"], "mask": "mask"})
    assert r.status_code == 200, r.text
    assert _poll(client, r.json()["id"])["status"] == "Ready"
    assert seen["ref_mode"] == "single"
    # 画布在 512 地板之上 ⇒ 原字节直发，零重编码
    assert seen["image_png"] == CANVAS_BIG
    assert len(seen["refs"]) == 1


def test_4k_error_is_generic_and_does_not_leak_upstream(api):
    client, _ = api
    r = client.post("/v1/flux-3.1-image",
                    json={"prompt": "x", "resolution": "4k"})
    assert r.status_code == 422
    text = r.text.lower()
    assert "4k resolution is available" in text
    assert "bfl" not in text
    assert "anonymous" not in text
    assert "playground" not in text


def test_upstream_4k_403_is_sanitized(monkeypatch):
    from bfl2openai import server
    from bfl2openai.browser_egress_client import BrowserEgressError

    exc = BrowserEgressError(
        'submit 403: {"error":"4K resolution is available to BFL accounts only."}',
        status=403)
    resp = server.wrap_browser_egress_error(exc)
    assert resp.status_code == 422
    body = resp.body.decode().lower()
    assert "4k resolution is available" in body
    assert "bfl" not in body
    assert "accounts" not in body
