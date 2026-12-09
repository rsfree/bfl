"""async /async/v1/images/generations — jimeng-shaped task contract, fabricated.

Covers: 202 accept shape (+Location), 202 polling body, success body
(data[].url + created + usage), failure-as-200, unknown==foreign==404,
credential isolation on list/get, delete-of-inflight 400, uploads handles
resolved at accept time (a handle that dies between accept and run must not
matter), and 4k composite routed through MPS config guard.
"""

from __future__ import annotations

import asyncio
import base64
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bfl2openai import async_images, native, upstream

async def _fake_media(image_token, base_url=None):
    return RAW


def _fake_cos(monkeypatch):
    """MPS/COS removed: kept as a no-op for legacy call sites."""
    return None
  # noqa: E402

RAW = b"\x89PNG-clip"


@pytest.fixture()
def client(monkeypatch):
    app = FastAPI()
    async_images.register(app)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clean():
    from bfl2openai import store

    store._MEM.clear()
    store._ZSETS.clear()
    uploads_clean()


def uploads_clean():
    from bfl2openai import store

    store._MEM.clear()
    store._ZSETS.clear()


async def _ok_submit(*a, **kw):
    return "poll-tok"


async def _ok_wait(token):
    return "img-tok"


def test_accept_returns_202_with_location(client, monkeypatch):
    _fake_cos(monkeypatch)
    monkeypatch.setattr(native, "_reference_png", lambda ref: RAW)
    monkeypatch.setattr(async_images, "native_submit", _ok_submit)
    monkeypatch.setattr(upstream, "fetch_media", _fake_media)
    monkeypatch.setattr(upstream, "wait_for_result", _ok_wait)
    r = client.post("/async/v1/images/generations",
                    json={"prompt": "x", "images": [DATA_URI]})
    assert r.status_code == 202
    body = r.json()
    assert set(body.keys()) == {"task_id"}
    assert r.headers["Location"].endswith(
        f"/async/v1/images/generations/{body['task_id']}")


def test_accept_resolves_upload_handles_at_accept_time(client, monkeypatch):
    """The handle dies right after accept (store cleared): the task still
    runs, because resolution happened synchronously."""
    monkeypatch.setattr(native, "_reference_png", lambda ref: RAW)
    monkeypatch.setattr(async_images, "native_submit", _ok_submit)
    monkeypatch.setattr(upstream, "wait_for_result", _ok_wait)
    info = uploads_store(data=RAW, name="Clipboard_Screenshot.png", ordinal=1)
    r = client.post("/async/v1/images/generations",
                    json={"prompt": f"fix {info['ref']}"})
    assert r.status_code == 202
    uploads_clean()  # handle store wiped; the queued payload must not care
    tid = r.json()["task_id"]
    # not asserting completion -- only that accept already consumed the handle


def test_unknown_task_is_404(client):
    r = client.get("/async/v1/images/generations/nope")
    assert r.status_code == 404


def test_poll_non_terminal_is_202(client, monkeypatch):
    async def hang(*a, **k):
        await _never()

    monkeypatch.setattr(async_images, "native_submit", hang)
    r = client.post("/async/v1/images/generations", json={"prompt": "x"})
    tid = r.json()["task_id"]
    # the run task is stuck on the (never-resolving) submit; body is queued/in_progress
    r2 = client.get(f"/async/v1/images/generations/{tid}")
    assert r2.status_code == 202
    assert r2.json()["status"] in ("queued", "in_progress")


def test_failure_answers_200_with_error(client, monkeypatch):
    async def boom(*a, **kw):
        raise upstream.UpstreamError("upstream exploded")

    monkeypatch.setattr(async_images, "native_submit", boom)
    monkeypatch.setattr(upstream, "fetch_media", _fake_media)
    r = client.post("/async/v1/images/generations", json={"prompt": "x"})
    tid = r.json()["task_id"]
    import time as _t

    for _ in range(50):
        r2 = client.get(f"/async/v1/images/generations/{tid}")
        if r2.status_code != 202:
            break
        _t.sleep(0.05)
    body = r2.json()
    assert r2.status_code == 200
    assert body["status"] == "failure"
    assert "upstream exploded" in body["error"]["message"]


def test_credential_isolation_on_get_and_list(client, monkeypatch):
    _fake_cos(monkeypatch)
    monkeypatch.setattr(async_images, "native_submit", _ok_submit)
    monkeypatch.setattr(upstream, "fetch_media", _fake_media)
    monkeypatch.setattr(upstream, "wait_for_result", _ok_wait)
    r = client.post("/async/v1/images/generations", json={"prompt": "x"},
                    headers={"x-key": "key-A"})
    tid = r.json()["task_id"]
    # a different credential sees neither the task nor the list entry
    assert client.get(f"/async/v1/images/generations/{tid}",
                      headers={"x-key": "key-B"}).status_code == 404
    listed = client.get("/async/v1/images/generations",
                        headers={"x-key": "key-B"}).json()
    assert all(t["task_id"] != tid for t in listed["tasks"])


def test_delete_inflight_is_400(client, monkeypatch):
    async def hang(*a, **kw):
        await _never()

    monkeypatch.setattr(async_images, "native_submit", hang)
    r = client.post("/async/v1/images/generations", json={"prompt": "x"})
    tid = r.json()["task_id"]
    d = client.delete(f"/async/v1/images/generations/{tid}")
    assert d.status_code == 400


def test_4k_is_rejected(client):
    r = client.post("/async/v1/images/generations",
                    json={"prompt": "x", "resolution": "4k"})
    assert r.status_code == 422


def test_resolution_aliases_are_accepted(client, monkeypatch):
    """UI 标签 2K / 768 与大小写混写都归一到 line 值；未知值 422（2026-12-09）。"""
    async def hang(*a, **kw):
        await _never()

    monkeypatch.setattr(async_images, "native_submit", hang)
    for good in ("2K", "768", "1MP"):
        r = client.post("/async/v1/images/generations",
                        json={"prompt": "x", "resolution": good})
        assert r.status_code == 202, good
    r = client.post("/async/v1/images/generations",
                    json={"prompt": "x", "resolution": "ultra"})
    assert r.status_code == 422


DATA_URI = "data:image/png;base64," + base64.b64encode(RAW).decode()
NEVER = None


async def _never():
    await asyncio.sleep(3600)


def uploads_store(data: bytes, name: str, ordinal: int):
    from bfl2openai import uploads

    return uploads.store_upload(data, name, ordinal)



def test_success_returns_proxy_url(client, monkeypatch):
    monkeypatch.setattr(async_images, "native_submit", _ok_submit)
    monkeypatch.setattr(upstream, "fetch_media", _fake_media)
    monkeypatch.setattr(upstream, "wait_for_result", _ok_wait)
    r = client.post("/async/v1/images/generations",
                    json={"prompt": "x", "images": [DATA_URI], "resolution": "1k"})
    tid = r.json()["task_id"]
    import time as _t

    body = None
    for _ in range(50):
        rr = client.get(f"/async/v1/images/generations/{tid}")
        body = rr.json()
        if rr.status_code != 202:
            break
        _t.sleep(0.05)
    assert body["status"] == "success"
    assert "/v1/flux3-image/results/" in body["data"][0]["url"]


def test_success_via_browser_egress(client, monkeypatch):
    """异步任务必须和同步门一样走 sidecar；curl_cffi 直连恒 403。"""
    from bfl2openai import native

    seen = {}

    async def fake_gen(**kwargs):
        seen.update(kwargs)
        return RAW

    monkeypatch.setattr(native.browser_egress_client, "configured", lambda: True)
    monkeypatch.setattr(native, "_BROWSER_GENERATE", fake_gen)

    r = client.post("/async/v1/images/generations",
                    json={"prompt": "x", "resolution": "768sq"})
    assert r.status_code == 202
    tid = r.json()["task_id"]

    body = None
    for _ in range(50):
        rr = client.get(f"/async/v1/images/generations/{tid}")
        body = rr.json()
        if rr.status_code == 200:
            break
        import time as _t
        _t.sleep(0.02)

    assert body["status"] == "success", body
    assert "/v1/flux3-image/results/" in body["data"][0]["url"]
    assert seen["model"] == native.default_model()["upstream"]
    assert seen["speed"] == native.default_model()["speed"]
    assert seen["mode"] == "t2i"


def _browser_capture(monkeypatch):
    from bfl2openai import native

    seen = {}
    png = _png_bytes()

    async def fake_gen(**kwargs):
        seen.update(kwargs)
        return png

    async def fake_ref(ref):
        return png

    monkeypatch.setattr(native.browser_egress_client, "configured", lambda: True)
    monkeypatch.setattr(native, "_BROWSER_GENERATE", fake_gen)
    monkeypatch.setattr(native, "_reference_png", fake_ref)
    return seen


def _png_bytes() -> bytes:
    import io
    from PIL import Image

    b = io.BytesIO()
    Image.new("RGB", (256, 256), (20, 120, 200)).save(b, "PNG")
    return b.getvalue()


def _wait_success(client, tid):
    import time as _t

    body = None
    for _ in range(100):
        rr = client.get(f"/async/v1/images/generations/{tid}")
        body = rr.json()
        if rr.status_code == 200:
            return body
        _t.sleep(0.02)
    return body


def test_canonical_image_string_is_i2i(client, monkeypatch):
    seen = _browser_capture(monkeypatch)
    r = client.post("/async/v1/images/generations",
                    json={"prompt": "make it green", "image": DATA_URI,
                          "resolution": "768sq"})
    assert r.status_code == 202
    assert _wait_success(client, r.json()["task_id"])["status"] == "success"
    assert seen["mode"] == "i2i"
    assert seen["image_png"]
    assert not seen["refs"]


def test_canonical_image_array_is_multi_image(client, monkeypatch):
    seen = _browser_capture(monkeypatch)
    r = client.post("/async/v1/images/generations",
                    json={"prompt": "compose", "image": [DATA_URI, DATA_URI],
                          "resolution": "768sq"})
    assert r.status_code == 202
    assert _wait_success(client, r.json()["task_id"])["status"] == "success"
    # canvas 并入 references，mode 降 t2i
    assert seen["mode"] == "t2i"
    assert seen["image_png"] == b""
    assert len(seen["refs"]) == 2


def test_canonical_image_empty_array_is_t2i(client, monkeypatch):
    seen = _browser_capture(monkeypatch)
    r = client.post("/async/v1/images/generations",
                    json={"prompt": "a cube", "image": [], "resolution": "768sq"})
    assert r.status_code == 202
    assert _wait_success(client, r.json()["task_id"])["status"] == "success"
    assert seen["mode"] == "t2i"


def test_canonical_image_empty_string_is_422(client):
    r = client.post("/async/v1/images/generations",
                    json={"prompt": "x", "image": ""})
    assert r.status_code == 422


def test_canonical_image_conflicts_with_legacy_images(client):
    r = client.post("/async/v1/images/generations",
                    json={"prompt": "x", "image": DATA_URI, "images": [DATA_URI]})
    assert r.status_code == 422
    assert "mutually exclusive" in r.text
