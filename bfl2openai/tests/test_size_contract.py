"""`size` 契约、载体校验与引用图脱敏（2026-12-09 线上全形态实测后补）。

三条被实测暴露的行为，在这是**判据**而不是描述：

1. `size` 是意图，上游只有「档位 + 比例」：t2i 传 1920x1080 实际出 1536x864，
   i2i 更是保画布。产物必须被拉到请求像素（比例一致时），并回
   `size` / `size_requested` / `size_applied` 三件套。
2. 非法 `response_format` 曾静默归一成 b64 —— 期待 url 的客户端会解析失败。
3. 引用图拉取失败时，`str(exc)` 把 SOCKS5 代理栈回给了客户端。
"""

from __future__ import annotations

import base64
import io
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bfl2openai import browser_egress_client as bec  # noqa: E402
from bfl2openai import native, server, uploads  # noqa: E402
from bfl2openai import payload as payload_mod  # noqa: E402
from bfl2openai.upstream import UpstreamError  # noqa: E402


def _png(w: int, h: int) -> bytes:
    im = Image.new("RGB", (w, h), "#3a6fd8")
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


UPSTREAM_1536x864 = _png(1536, 864)     # t2i 1920x1080 请求的真实落点
UPSTREAM_640x480 = _png(640, 480)       # i2i 保画布
_IMG_640x480_B64 = base64.b64encode(UPSTREAM_640x480).decode()


@pytest.fixture()
def sidecar(monkeypatch):
    """走 browser egress 分支；不碰 curl_cffi、不碰真上游。"""
    monkeypatch.setattr(server, "_BROWSER_PRIMARY", True)
    monkeypatch.setattr(bec, "configured", lambda: True)
    monkeypatch.setattr(server, "API_KEY", "")
    monkeypatch.setattr(bec, "generate", _fake_generate)
    return monkeypatch


async def _fake_generate(**kwargs):
    # i2i 保画布（线上实测），t2i 走档位——两条分支的落点像素不同。
    return UPSTREAM_640x480 if kwargs.get("mode") == "i2i" \
        else UPSTREAM_1536x864


# ---------------------------------------------------------- 纯函数：重采样


def test_exact_size_is_native_and_untouched():
    media, size, applied = server._apply_requested_size(UPSTREAM_1536x864,
                                                       (1536, 864))
    assert applied == "native"
    assert size == (1536, 864)
    assert media is UPSTREAM_1536x864        # 不重编码


def test_same_ratio_is_resampled_to_exact_pixels():
    media, size, applied = server._apply_requested_size(UPSTREAM_1536x864,
                                                       (1920, 1080))
    assert applied == "resampled"
    assert size == (1920, 1080)
    with Image.open(io.BytesIO(media)) as im:
        assert im.size == (1920, 1080)


def test_ratio_mismatch_keeps_canvas_instead_of_cropping():
    """i2i 画布 640x480 要 1024x1024：裁切会毁构图，只如实回 ratio_only。"""
    media, size, applied = server._apply_requested_size(UPSTREAM_640x480,
                                                       (1024, 1024))
    assert applied == "ratio_only"
    assert size == (640, 480)
    assert media is UPSTREAM_640x480


def test_no_requested_size_leaves_bytes_alone():
    media, size, applied = server._apply_requested_size(UPSTREAM_640x480, None)
    assert applied == "native" and size is None and media is UPSTREAM_640x480


def test_jpeg_source_stays_jpeg_after_resample():
    """上游产物是 JPEG；重采样后必须仍是 JPEG（别把 1MB 变 5MB 的 PNG）。"""
    buf = io.BytesIO()
    Image.new("RGB", (1536, 864), "#3a6fd8").save(buf, "JPEG", quality=90)
    media, size, applied = server._apply_requested_size(buf.getvalue(),
                                                       (1920, 1080))
    assert applied == "resampled" and size == (1920, 1080)
    with Image.open(io.BytesIO(media)) as im:
        assert im.format == "JPEG" and im.size == (1920, 1080)


def test_undecodable_payload_degrades_without_raising():
    media, size, applied = server._apply_requested_size(b"\x89PNG-fake",
                                                       (1024, 1024))
    assert applied == "native" and size is None and media == b"\x89PNG-fake"


# ---------------------------------------------------------- 端到端：三件套


def test_generations_reports_size_triplet_and_usage(sidecar):
    client = TestClient(server.app)
    r = client.post("/v1/images/generations",
                    json={"prompt": "x", "size": "1920x1080"})
    assert r.status_code == 200, r.text
    body = r.json()
    item = body["data"][0]
    assert item["size"] == "1920x1080", item
    assert item["size_requested"] == "1920x1080"
    assert item["size_applied"] == "resampled"
    # usage 至少要有真实可观测的计量
    assert body["usage"]["generated_images"] == 1
    # quality 档位不能只靠耗时猜
    assert r.headers.get("X-Bfl-Speed") in ("fast", "quality")


def test_i2i_reports_ratio_only(sidecar):
    client = TestClient(server.app)
    r = client.post("/v1/images/generations", json={
        "prompt": "x", "image": _IMG_640x480_B64, "size": "1024x1024"})
    assert r.status_code == 200, r.text
    item = r.json()["data"][0]
    assert item["size"] == "640x480"
    assert item["size_applied"] == "ratio_only"


def test_quality_alias_is_visible_in_header(sidecar):
    client = TestClient(server.app)
    r = client.post("/v1/images/generations",
                    json={"prompt": "x", "model": "flux-3.1-image-quality"})
    assert r.status_code == 200, r.text
    assert r.headers["X-Bfl-Speed"] == "quality"
    assert r.headers["X-Bfl-Model-Resolved"] == "flux-3.1-image"


# ---------------------------------------------------------- 档位修正


@pytest.mark.parametrize(("mode", "ratio", "asked", "want"), [
    # i2i 避开 768sq：上游 i2i + 768 档 + 小画布会 422（2026-12-09 线上实测）
    ("i2i", "1:1", "768sq", "1k"),
    ("i2i", "1:1", "1k", "1k"),
    # t2i 的 768 档是真实可用的（探针每 30 分钟就在用）
    ("t2i", "1:1", "768sq", "768sq"),
    # 既有的 1k 表外比例升档不能被带走
    ("i2i", "16:9", "1k", "2k"),
])
def test_effective_resolution(mode, ratio, asked, want):
    assert server.effective_resolution(mode, ratio, asked) == want


# ---------------------------------------------------------- 画布 512 地板


def test_i2i_canvas_below_area_floor_is_upscaled():
    """400px 画布（160k 面积）：submit 能过、生成期必挂 —— 先放大。"""
    out, _ct = payload_mod.normalize_image(
        _png(400, 400), min_area=payload_mod.I2I_CANVAS_MIN_AREA)
    with Image.open(io.BytesIO(out)) as im:
        assert im.size[0] * im.size[1] >= payload_mod.I2I_CANVAS_MIN_AREA


def test_square_480_is_upscaled_despite_ok_short_edge():
    """480×480（230k）线上实测失败、640×480（307k）成功 ⇒ 判据是面积。"""
    data = _png(480, 480)
    out, _ct = payload_mod.normalize_image(
        data, min_area=payload_mod.I2I_CANVAS_MIN_AREA)
    assert out is not data
    with Image.open(io.BytesIO(out)) as im:
        assert im.size == (512, 512)


def test_common_4_3_canvas_is_not_resampled():
    """640×480（307k）本身就能成功，不能被无谓重采样。"""
    data = _png(640, 480)
    out, _ct = payload_mod.normalize_image(
        data, min_area=payload_mod.I2I_CANVAS_MIN_AREA)
    assert out is data


def test_t2i_floor_is_still_256():
    """放大只作用于图生图画布：t2i 的 400px 不该被无谓重采样。"""
    out, _ct = payload_mod.normalize_image(_png(400, 400))
    assert out is not None
    with Image.open(io.BytesIO(out)) as im:
        assert im.size == (400, 400)


def test_small_canvas_is_upscaled_and_disclosed(sidecar):
    """放大必须回显：客户端要知道产物基于一张重采样过的输入。"""
    client = TestClient(server.app)
    r = client.post("/v1/images/generations", json={
        "prompt": "x", "image": base64.b64encode(_png(400, 400)).decode(),
        "size": "1024x1024"})
    assert r.status_code == 200, r.text
    assert r.json()["data"][0]["input_resized"] == "400x400->512x512"


# ---------------------------------------------------------- 载体枚举


@pytest.mark.parametrize("bad", ["png", "base64", 1, []] )
def test_invalid_response_format_is_rejected_before_generation(sidecar, bad):
    client = TestClient(server.app)
    r = client.post("/v1/images/generations",
                    json={"prompt": "x", "response_format": bad})
    assert r.status_code == 400, r.text
    assert "response_format" in r.json()["error"]["message"]


# ---------------------------------------------------------- 上传句柄


@pytest.mark.asyncio
async def test_image_accepts_upload_handle():
    info = await uploads.store_upload_async(_png(320, 320), "ref.png", 1)
    png = await native._reference_png(info["ref"])
    assert png.startswith(b"\x89PNG")


@pytest.mark.asyncio
async def test_unknown_handle_is_a_format_error():
    with pytest.raises(ValueError, match="unknown or expired"):
        await native._reference_png("@image#99:nope.png")


def test_generations_accepts_upload_handle(sidecar):
    info = uploads.store_upload(_png(320, 320), "ref.png", 1)
    client = TestClient(server.app)
    r = client.post("/v1/images/generations",
                    json={"prompt": "x", "image": info["ref"]})
    assert r.status_code == 200, r.text


# ---------------------------------------------------------- 脱敏


def test_ref_error_message_hides_transport_details():
    exc = UpstreamError(
        "fetch failed after 2 attempts: ProxyError: Failed to perform, "
        "curl: (97) cannot complete SOCKS5 connection to pool.example.com")
    msg = native.ref_error_message(exc)
    for leak in ("SOCKS5", "ProxyError", "curl", "pool.example.com"):
        assert leak not in msg
    assert "could not be loaded" in msg


def test_ref_error_message_keeps_format_guidance():
    msg = native.ref_error_message(
        ValueError("images entries must be http(s) URLs, data URIs or base64"))
    assert "must be http(s) URLs" in msg
