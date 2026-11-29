"""整池枯竭挡板：确认枯竭后必须快速失败，不能每个请求都各自重跑 6 次换槽。

背景（2026-11-29）：429 的 p50 耗时 204s —— 每次换槽都要重跑一次 `pg.goto`
（15–25s），6 次就是 150s。整池真的没额度时，所有并发请求都在重复同一件事，
32 页产能被吃光。挡板把「已验证的结论」共享出去，窗口内直接 429。
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bfl2openai import browser_egress_client as bec  # noqa: E402
from bfl2openai import egress_pool as ep  # noqa: E402
from bfl2openai import server  # noqa: E402


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("BFL2OPENAI_POOL_HOST", "pool.example.cn")
    monkeypatch.setenv("BFL2OPENAI_POOL_PASS", "x")
    monkeypatch.setenv("BFL2OPENAI_POOL_SLOTS", "2")
    monkeypatch.delenv("REDIS_URL", raising=False)
    ep.reset_backend()
    server._INFLIGHT.clear()
    server._STICKY["slot"] = 0
    yield
    server._INFLIGHT.clear()
    ep.reset_backend()


def test_mark_and_clear_roundtrip():
    async def run():
        assert await ep.exhausted_left() == 0
        await ep.mark_exhausted(60)
        left = await ep.exhausted_left()
        assert 50 < left <= 60
        await ep.clear_exhausted()
        assert await ep.exhausted_left() == 0

    asyncio.run(run())


def test_probe_token_is_rate_limited():
    async def run():
        await ep.mark_exhausted(60)
        assert await ep.take_probe_token() is True    # 第一个放行去试探
        assert await ep.take_probe_token() is False   # 窗口内不再放第二个

    asyncio.run(run())


def test_exhausted_window_fails_fast_without_calling_sidecar(monkeypatch):
    """挡板期内不得调用 sidecar —— 这正是省下那 150s 的地方。"""
    calls: list[int] = []

    async def fake_generate(*_a, **_kw):
        calls.append(1)
        raise bec.BrowserEgressError("sidecar should not be reached", 429)

    async def fake_ready() -> bool:
        return True

    monkeypatch.setattr(ep, "ready", fake_ready)
    monkeypatch.setattr(bec, "generate", fake_generate)

    async def run():
        await ep.mark_exhausted(60)
        await ep.take_probe_token()   # 消耗掉窗口内唯一的探测名额
        with pytest.raises(bec.BrowserEgressError) as ei:
            await server._browser_generate(prompt="x")
        assert ei.value.status == 429
        # 必须带短 Retry-After（不是换日那么长），否则客户端会睡过头
        assert ei.value.retry_after == ep.EXHAUST_WINDOW_S
        assert calls == []

    asyncio.run(run())


def test_low_hit_early_giveup_does_not_set_banner():
    """候选池小于阈值时的早退不能打挡板 —— 否则会抢在 note_429 三次确认之前
    把请求全挡掉，槽位永远拿不到「已耗尽」的记账（见 _give_up_daily 注释）。"""
    async def run():
        with pytest.raises(bec.BrowserEgressError):
            await server._give_up_daily(2, confirmed=False)
        assert await ep.exhausted_left() == 0

        with pytest.raises(bec.BrowserEgressError):
            await server._give_up_daily(3, confirmed=True)
        assert await ep.exhausted_left() > 0

    asyncio.run(run())
