"""原生异步桥：文生 / 图生 / 多图生图三种形态。

上游出口用 mock（真实 2090 池的 429 与本层无关）；这里钉死的是原生
`/v1/flux-3-image` → 后台桥 → `/v1/get_result` 的形态归一化：

  t2i     无 images                  -> mode=t2i, image 空, refs=[]
  i2i     单张 images                -> mode=i2i, image=该图, refs=[]
  multi   多张 images                -> mode=t2i, image 空, canvas+refs 全进 references
"""

from __future__ import annotations

import base64
import io
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from bfl2openai import native

BUF = io.BytesIO()
Image.new("RGB", (64, 64), (30, 120, 200)).save(BUF, format="PNG")
PNG = BUF.getvalue()
DATA_URI = "data:image/png;base64," + base64.b64encode(PNG).decode()


@pytest.fixture()
def bridge(monkeypatch):
    monkeypatch.setattr(native.browser_egress_client, "configured", lambda: True)
    monkeypatch.setattr(native, "NATIVE_API_KEY", "")
    monkeypatch.setattr(native, "PUBLIC_BASE", "")
    native.set_default_model("flux-3-1-image", "fast")

    seen: dict = {}

    async def fake_generate(**kwargs):
        seen.update(kwargs)
        return PNG

    async def fake_ref(ref):
        return PNG

    monkeypatch.setattr(native, "_BROWSER_GENERATE", fake_generate)
    monkeypatch.setattr(native, "_reference_png", fake_ref)

    app = FastAPI()
    native.register(app)
    with TestClient(app) as client:
        yield client, seen


def _poll(client: TestClient, token: str) -> dict:
    for _ in range(200):
        body = client.get("/v1/get_result", params={"id": token}).json()
        if body.get("status") in ("Ready", "Error"):
            return body
        time.sleep(0.02)
    return body


def _submit(client: TestClient, body: dict) -> dict:
    r = client.post("/v1/flux-3-image", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_t2i_async(bridge):
    client, seen = bridge
    doc = _submit(client, {"prompt": "a red cube", "resolution": "768sq"})
    body = _poll(client, doc["id"])
    assert body["status"] == "Ready", body
    assert seen["mode"] == "t2i"
    assert seen["image_png"] == b""
    assert seen["refs"] == []
    assert seen["model"] == "flux-3-1-image"
    assert seen["speed"] == "fast"
    assert f"/v1/flux3-image/results/{doc['id']}" in body["result"]["sample"]


def test_i2i_async(bridge):
    client, seen = bridge
    doc = _submit(client, {
        "prompt": "make it green", "images": [DATA_URI], "resolution": "768sq"})
    body = _poll(client, doc["id"])
    assert body["status"] == "Ready", body
    assert seen["mode"] == "i2i"
    # 64px 低于图生图画布的 512 地板（上游生成期硬下限，2026-12-09）：
    # payload.normalize 会等比放大到 512。
    assert Image.open(io.BytesIO(seen["image_png"])).size == (512, 512)
    assert seen["refs"] == []


def test_multi_image_async(bridge):
    client, seen = bridge
    doc = _submit(client, {
        "prompt": "put the object next to the canvas",
        "images": [DATA_URI, DATA_URI], "resolution": "768sq"})
    body = _poll(client, doc["id"])
    assert body["status"] == "Ready", body
    # canvas 与 references 互斥：首图并入 references，mode 降为 t2i
    assert seen["mode"] == "t2i"
    assert seen["image_png"] == b""
    assert len(seen["refs"]) == 2


def test_sample_serves_the_generated_bytes(bridge):
    client, _ = bridge
    doc = _submit(client, {"prompt": "x", "resolution": "768sq"})
    _poll(client, doc["id"])
    r = client.get(f"/v1/flux3-image/results/{doc['id']}")
    assert r.status_code == 200
    assert r.content == PNG
