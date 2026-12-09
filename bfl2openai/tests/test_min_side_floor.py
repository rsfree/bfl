"""输入图短边地板：上游对 `images` 每一项校验 ≥256×256。

生产实测（2026-12-01 13:54）：一次多图请求被上游 422 拒绝
`Images[2] dimensions must be at least 256x256 pixels`；sidecar 把它折成 502，
对外只剩 "upstream temporarily unavailable"，客户端于是无脑重试。两条都要修：

  1. 地板在 `payload.normalize_image` 落地（短边不足等比放大到 256，
     且降档梯子不得把短边压到 256 以下）；
  2. 上游 422 原样上行 → 适配层映射 400 invalid_request_error。
"""

from __future__ import annotations

import io
import json
import os
import random
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bfl2openai import browser_egress_client as bec  # noqa: E402
from bfl2openai import payload  # noqa: E402
from bfl2openai import server  # noqa: E402


def png(size=(64, 64), color=(200, 40, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def dims(data: bytes) -> tuple[int, int]:
    return Image.open(io.BytesIO(data)).size


def noise_png(size=(6000, 300)) -> bytes:
    """不可压缩噪声：稳定超过单张预算，逼出降档梯子。"""
    random.seed(11)
    im = Image.frombytes("RGB", size, random.randbytes(size[0] * size[1] * 3))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


# ---------------------------------------------------------------- 地板本身


def test_tiny_image_is_upscaled_to_floor():
    out, ctype = payload.normalize_image(png((64, 64)))
    assert ctype == "image/png"
    assert min(dims(out)) >= payload.UPSTREAM_MIN_SIDE


def test_thin_banner_keeps_aspect_and_gets_floor():
    """2000×120 的横幅：短边补到 256，长边按同比例放大，不裁剪。"""
    out, _ = payload.normalize_image(png((2000, 120)))
    w, h = dims(out)
    assert h == payload.UPSTREAM_MIN_SIDE
    assert abs(w / h - 2000 / 120) < 0.02


def test_budget_ladder_never_drops_below_floor():
    """超预算的长条图：梯子长边 768 会把 300px 短边压到 38 —— 地板必须赢。"""
    raw = noise_png()
    assert len(raw) > payload.UPSTREAM_BODY_BUDGET
    out, _ = payload.normalize_image(raw)
    assert min(dims(out)) >= payload.UPSTREAM_MIN_SIDE


def test_extreme_strip_is_padded_not_blown_up():
    """20×60000 这类长条：放大到短边 256 会是 196MP（≈590MB），必须改补边。"""
    out, _ = payload.normalize_image(png((20, 60000)))
    w, h = dims(out)
    assert min(w, h) == payload.UPSTREAM_MIN_SIDE
    assert max(w, h) <= payload._FLOOR_MAX_LONG_EDGE
    assert w * h <= 8_000_000


def test_image_at_floor_passes_through_unchanged():
    """256×256 恰好合法：不重编码（字节完全相同）。"""
    raw = png((256, 256))
    out, _ = payload.normalize_image(raw)
    assert out == raw


def test_refs_only_path_applies_floor():
    _, refs = payload.fit_body_budget(b"", [png((80, 40)), png((512, 512))])
    assert [min(dims(r)) for r in refs] == [256, 512]
    assert dims(refs[0]) == (512, 256)       # 等比放大：80×40 -> 512×256
    assert refs[1] == png((512, 512))        # 已合法：原样不重编码


# ---------------------------------------------------------------- 端到端


@pytest.fixture()
def sidecar(monkeypatch):
    seen: dict = {}

    async def fake_generate(**kwargs):
        seen.clear()
        seen.update(kwargs)
        return png((256, 256), (0, 0, 0))

    monkeypatch.setattr(server, "API_KEY", "")
    monkeypatch.setattr(server, "_BROWSER_PRIMARY", True)
    monkeypatch.setattr(server, "REF_BRANCH", "multi")
    monkeypatch.setattr(bec, "configured", lambda: True)
    monkeypatch.setattr(bec, "generate", fake_generate)
    return seen


def test_edits_sidecar_receives_floored_refs(sidecar):
    """三张图（第 3 张 64×64，复现 Images[2]）：下发前必须都 ≥256。"""
    client = TestClient(server.app)
    r = client.post(
        "/v1/images/edits",
        files=[
            ("image", ("a.png", png((512, 512)), "image/png")),
            ("image", ("b.png", png((800, 200)), "image/png")),
            ("image", ("c.png", png((64, 64)), "image/png")),
        ],
        data={"prompt": "merge them", "response_format": "b64_json",
              "size": "1024x1024"},
    )
    assert r.status_code == 200, r.text
    assert len(sidecar["refs"]) == 3
    # canvas 512×512 原样；800×200 -> 1024×256；64×64 -> 256×256
    assert [min(dims(b)) for b in sidecar["refs"]] == [512, 256, 256]
    assert dims(sidecar["refs"][2]) == (256, 256)


def test_generations_data_uri_below_floor_is_floored(sidecar):
    """单图是 canvas（不是 reference），同样要过地板。"""
    import base64

    uri = "data:image/png;base64," + base64.b64encode(png((40, 30))).decode()
    client = TestClient(server.app)
    r = client.post("/v1/images/generations", json={
        "prompt": "x", "image": [uri], "response_format": "b64_json"})
    assert r.status_code == 200, r.text
    # 图生图画布走面积地板（上游生成期硬下限，2026-12-09）：40×30 先补到
    # 短边 256，再按面积放大到 ≥512²。只断言面积，不锁死具体像素。
    w, h = dims(sidecar["image_png"])
    assert w * h >= payload.I2I_CANVAS_MIN_AREA


# ---------------------------------------------------------------- 错误语义


def test_422_from_sidecar_maps_to_400(monkeypatch):
    """上游 422 是输入问题：400 + 可执行文案，不能是 502 通用文案。"""
    monkeypatch.setattr(server, "API_KEY", "")
    monkeypatch.setattr(server, "_BROWSER_PRIMARY", True)
    monkeypatch.setattr(bec, "configured", lambda: True)

    async def fail(**kwargs):
        raise bec.BrowserEgressError(
            'browser egress 422: {"error":"submit 422: {\\"detail\\":[{'
            '\\"loc\\":[\\"body\\",\\"images\\"],\\"msg\\":\\"Images[2] '
            'dimensions must be at least 256x256 pixels\\"}]}"}', 422)

    monkeypatch.setattr(bec, "generate", fail)
    client = TestClient(server.app)
    r = client.post("/v1/images/generations",
                    json={"prompt": "x", "size": "1024x1024"})
    assert r.status_code == 400, r.text
    body = r.json()["error"]
    assert body["type"] == "invalid_request_error"
    # 文案给可执行的判据：图生图画布的面积下限（0.26MP ≈ 512²）
    assert "0.26MP" in body["message"] and "512x512" in body["message"]
    assert "Images[2]" not in r.text, "不得泄漏上游原文"


def test_413_status_without_text_is_still_413(monkeypatch):
    monkeypatch.setattr(server, "API_KEY", "")
    monkeypatch.setattr(server, "_BROWSER_PRIMARY", True)
    monkeypatch.setattr(bec, "configured", lambda: True)

    async def fail(**kwargs):
        raise bec.BrowserEgressError('browser egress 413: {"error":"too big"}', 413)

    monkeypatch.setattr(bec, "generate", fail)
    client = TestClient(server.app)
    r = client.post("/v1/images/generations",
                    json={"prompt": "x", "size": "1024x1024"})
    assert r.status_code == 413, r.text


def test_native_bridge_422_is_actionable(monkeypatch):
    """native 桥把 422 写成可执行原因，不透传上游原文。"""
    import asyncio

    from bfl2openai import native, store

    async def fail(**kwargs):
        raise bec.BrowserEgressError(
            'browser egress 422: submit 422: {"detail":[{"loc":["body","images"]}]}',
            422)

    monkeypatch.setattr(bec, "generate", fail)
    monkeypatch.setattr(native, "_BROWSER_GENERATE", fail)
    asyncio.run(native._bridge_run(
        "tok422", png((256, 256)), "x", [], "1:1", "1k", "i2i", None, None,
        "http://proxy/x"))
    rec = asyncio.run(store.get("bridge:tok422"))
    assert rec["status"] == "error"
    assert "256x256" in rec["error"]
    assert "detail" not in rec["error"]
