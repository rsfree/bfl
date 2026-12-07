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
        assert "ceiling" in r.text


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
        {"prompt": "x", "mask": DATA_URI, "images": [DATA_URI]},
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
