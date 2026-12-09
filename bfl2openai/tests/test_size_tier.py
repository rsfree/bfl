"""size 像素写法 → 分辨率档位（tier_for_long_edge）。

背景（2026-10-26 矩阵测试抓到）：/v1/images/edits 传 size=1024x1024，输出却是
1536×1536 —— size 只决定宽高比，输出像素由 resolution 档位（默认 1.5k）决定。
OpenAI 客户端按 size 预期像素，这里把「像素长边」映射到最近的档位
（1024→1k / 1536→1.5k / 2048→2k，更大走既有升采样复合）。
显式 resolution 永远优先；比例写法（"3:2"）不参与映射。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bfl2openai import server  # noqa: E402
from bfl2openai.bridging import (  # noqa: E402
    long_edge_of_size,
    normalize_resolution,
    tier_for_long_edge,
)

TESTS_DIR = Path(__file__).resolve().parent
SAMPLE = TESTS_DIR / "sample_input.png"


@pytest.fixture(autouse=True)
def _noauth(monkeypatch):
    monkeypatch.setattr(server, "API_KEY", "")


@pytest.fixture()
def client():
    return TestClient(server.app)


@pytest.mark.parametrize(("px", "tier"), [
    # 768 档是上游真实存在的档位（native `768sq` 实测真出 768x768，
    # 2026-10-27）。此前缺这一档，OpenAI 客户端传 size=768 会被上舍入
    # 到 1k 拿 1024²，"按 size 给像素"的约定就破了。
    (None, None), (0, None), (512, "768sq"), (768, "768sq"), (1024, "1k"),
    (1025, "1.5k"), (1536, "1.5k"), (1537, "2k"), (2048, "2k"),
    (2049, None), (4096, None),
])
def test_tier_mapping(px, tier):
    assert tier_for_long_edge(px) == tier


@pytest.mark.parametrize(("size", "edge", "tier"), [
    # 上游 studio 的 UI 标签（768 / 1K / 1.5K / 2K）——客户端照着界面传参时
    # 必须换成 line 值，否则 "2K" 会静默落默认 1.5k 档拿 1536²。
    ("2K", 2048, "2k"), ("2k", 2048, "2k"),
    ("1K", 1024, "1k"), ("1.5K", 1536, "1.5k"), ("768", 768, "768sq"),
    # 官方/legacy 写法仍按原样工作
    ("1MP", 1024, "1k"), ("2MP", 2048, "2k"), ("768sq", 768, "768sq"),
])
def test_size_aliases_resolve_to_tiers(size, edge, tier):
    assert normalize_resolution(size) == tier
    assert long_edge_of_size(size) == edge
    assert tier_for_long_edge(long_edge_of_size(size)) == tier


@pytest.mark.parametrize(("size", "edge", "tier"), [
    ("2048x2048", 2048, "2k"), ("1536×1024", 1536, "1.5k"),
    ("768x768", 768, "768sq"),
])
def test_pixel_size_still_maps_through_long_edge(size, edge, tier):
    """像素写法不经别名表，仍走长边映射（两条路互不干扰）。"""
    assert normalize_resolution(size) is None
    assert long_edge_of_size(size) == edge
    assert tier_for_long_edge(long_edge_of_size(size)) == tier


@pytest.mark.parametrize(("size", "edge"), [
    ("3:2", None), ("auto", None), ("", None), (None, None),
    ("4096x4096", 4096),          # 像素写法仍走长边，交给上层 422
])
def test_size_aliases_do_not_invent_edges(size, edge):
    assert long_edge_of_size(size) == edge


@pytest.fixture()
def fake_job(monkeypatch):
    seen: dict = {}

    async def _job(**kwargs):
        seen.update(kwargs)
        return JSONResponse({"created": 1, "data": [{"b64_json": "AA=="}]})

    monkeypatch.setattr(server, "run_job", _job)
    return seen


def test_generations_pixel_size_picks_tier(client, fake_job):
    r = client.post("/v1/images/generations",
                    json={"prompt": "x", "size": "1024x1024"})
    assert r.status_code == 200
    assert fake_job["resolution"] == "1k"
    assert "upscale_to" not in fake_job


def test_generations_pixel_1536_maps_to_15k(client, fake_job):
    client.post("/v1/images/generations",
                json={"prompt": "x", "size": "1536x1024"})
    assert fake_job["resolution"] == "1.5k"


def test_generations_pixel_2048_maps_to_2k(client, fake_job):
    client.post("/v1/images/generations",
                json={"prompt": "x", "size": "2048x2048"})
    assert fake_job["resolution"] == "2k"


def test_generations_ratio_size_keeps_default_tier(client, fake_job):
    client.post("/v1/images/generations", json={"prompt": "x", "size": "3:2"})
    assert fake_job["resolution"] == "1.5k"


def test_generations_explicit_resolution_wins(client, fake_job):
    client.post("/v1/images/generations",
                json={"prompt": "x", "size": "1024x1024", "resolution": "2k"})
    assert fake_job["resolution"] == "2k"


def test_generations_huge_pixel_is_rejected(client, fake_job):
    """MPS removed: 4096px cannot be served, so reject before generation."""
    r = client.post("/v1/images/generations",
                    json={"prompt": "x", "size": "4096x4096"})
    assert r.status_code == 422
    assert fake_job == {}


def test_generations_tier_label_size_picks_tier(client, fake_job):
    """size="2K"（UI 标签）必须出 2048²，不能静默落默认 1.5k（2026-12-09）。"""
    r = client.post("/v1/images/generations",
                    json={"prompt": "x", "size": "2K"})
    assert r.status_code == 200
    assert fake_job["resolution"] == "2k"


def test_generations_ui_resolution_alias_is_normalized(client, fake_job):
    """resolution="768" 是 UI 写法，上游 line 值是 768sq。"""
    r = client.post("/v1/images/generations",
                    json={"prompt": "x", "resolution": "768"})
    assert r.status_code == 200
    assert fake_job["resolution"] == "768sq"


def test_generations_unknown_resolution_is_rejected(client, fake_job):
    """未知档位不再透传给上游：错误要早到、且不消耗生成额度。"""
    r = client.post("/v1/images/generations",
                    json={"prompt": "x", "resolution": "ultra"})
    assert r.status_code == 422
    assert "resolution must be one of" in r.text
    assert fake_job == {}


def test_generations_over_2k_resolution_keeps_capability_error(client, fake_job):
    """4k/uhd 仍走 over_2k_error，不降级成参数错误。"""
    for bad in ("4k", "8k", "uhd"):
        r = client.post("/v1/images/generations",
                        json={"prompt": "x", "resolution": bad})
        assert r.status_code == 422
        assert "supports up to 2K" in r.text
    assert fake_job == {}


def test_edits_tier_label_size_picks_tier(client, fake_job):
    with SAMPLE.open("rb") as fh:
        r = client.post("/v1/images/edits",
                        files={"image": ("in.png", fh, "image/png")},
                        data={"prompt": "warmer", "size": "1.5K"})
    assert r.status_code == 200
    assert fake_job["resolution"] == "1.5k"


def test_edits_pixel_size_picks_tier(client, fake_job):
    with SAMPLE.open("rb") as fh:
        r = client.post("/v1/images/edits",
                        files={"image": ("in.png", fh, "image/png")},
                        data={"prompt": "warmer", "size": "1024x1024"})
    assert r.status_code == 200
    assert fake_job["resolution"] == "1k"


def test_edits_explicit_resolution_wins(client, fake_job):
    with SAMPLE.open("rb") as fh:
        r = client.post("/v1/images/edits",
                        files={"image": ("in.png", fh, "image/png")},
                        data={"prompt": "warmer", "size": "1024x1024",
                              "resolution": "1.5k"})
    assert r.status_code == 200
    assert fake_job["resolution"] == "1.5k"


def test_expired_result_token_returns_410_without_upstream(client, monkeypatch):
    """产物 URL 的 blob TTL 24h；过期后不能拿 hash 去上游换一个 502。"""
    called = {}

    async def fake_fetch(*a, **kw):
        called["fetch"] = True
        raise AssertionError("must not hit upstream for an expired local token")

    monkeypatch.setattr(server.upstream, "fetch_media", fake_fetch)
    r = client.get("/v1/images/results/" + "a" * 32)
    assert r.status_code == 410
    assert "expired" in r.text
    assert not called
