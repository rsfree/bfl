"""`n` 容错：解析不出来静默按 1。

背景（2026-12-09 线上实测）：`{"prompt":"x","n":"abc"}` 返回
`500 {"error":{"message":"internal error: ValueError"}}` —— `int()` 的
类型错误漏到了客户端。调用方参数写错不是服务故障，口径是与 OpenAI 一致地
「静默为 1」，而不是 400/500。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bfl2openai import server  # noqa: E402


@pytest.fixture(autouse=True)
def _noauth(monkeypatch):
    monkeypatch.setattr(server, "API_KEY", "")


@pytest.fixture()
def client():
    return TestClient(server.app)


@pytest.fixture()
def fake_job(monkeypatch):
    """拦住 run_job：只观察它收到的 n，不触发任何上游调用。"""
    seen: dict = {}

    async def _job(**kwargs):
        seen.update(kwargs)
        return JSONResponse({"created": 1, "data": [{"b64_json": "AA=="}]})

    monkeypatch.setattr(server, "run_job", _job)
    return seen


@pytest.mark.parametrize(("raw", "want"), [
    # 解析失败一律 1（原来这四条里 "abc"/列表会 500，"" 会落到 or 1）
    ("abc", 1), ("", 1), ([], 1), ({}, 1), ("2.5", 1), (None, 1),
    # 解析成功但越界：交给既有的 max(1, min(n, 4)) 收敛
    (0, 1), (-3, 1), (True, 1),
    ("3", 3), (2, 2), (2.9, 2),
    (5, 4), (99, 4),
])
def test_n_is_coerced_not_500(client, fake_job, raw, want):
    payload = {"prompt": "x"}
    if raw is not None:
        payload["n"] = raw
    r = client.post("/v1/images/generations", json=payload)
    assert r.status_code == 200, r.text
    assert fake_job["n"] == want


def test_coerce_n_direct():
    assert server.coerce_n("abc") == 1
    assert server.coerce_n(None) == 1
    assert server.coerce_n("3") == 3
