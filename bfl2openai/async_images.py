"""`/async/v1/images/generations` — jimeng-shaped async task contract.

Contract (aligned with ~/PycharmProjects/AI/reverse/jimeng, verified in that
repo's main.py/service.py):

  POST /async/v1/images/generations        202 + {"task_id"} + Location
  GET  /async/v1/images/generations/{id}   non-terminal -> 202 {task_id, status}
                                           success      -> 200 {data:[{url}], created, usage}
                                           failure      -> 200 {task_id, status:"failure", error}
                                           unknown      -> 404
  GET  /async/v1/images/generations        this credential's task list
  DELETE /async/v1/images/generations/{id} drop a task (400 while in-flight)

Five lowercase states on the top-level `status` field -- queued /
in_progress / success / failure / canceled -- one field decides everything.
Failures answer 200 on purpose: the task completed, its RESULT is a failure;
an HTTP 5xx would trip caller retry logic for a request that did nothing
wrong. Ownership follows the bearer credential fingerprint (everybody is
"anonymous" while auth is disabled).

Body: the native generate shape (prompt*, images, aspect_ratio, resolution,
bounding_boxes) plus everything this adapter already accepts there --
`@image#N:name` upload handles are resolved at ACCEPT time (the store is
in-process; resolving early means a background task never depends on handle
survival). MPS removed: resolutions above 2k are rejected at accept time.

Execution model: one asyncio task per submission, in-memory store. A service
restart loses tasks -- the upstream is a free playground and re-running is
cheap; durable tasks would need a real store (jimeng uses SQLite) and that is
deliberately out of scope here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from . import native
from . import upstream
from . import store
from .bridging import ensure_resolution_capacity, normalize_resolution, parse_boxes

log = logging.getLogger("bfl2openai.async_images")

PUBLIC_BASE = os.environ.get("BFL2OPENAI_PUBLIC_BASE", "").rstrip("/")

_TASK_SET = "tasks:order"            # zset: member=task_id, score=created
_TASK_TTL = 86400
_MAX_TASKS = 500


def _fingerprint(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    key = request.headers.get("x-key", "")
    return auth or key or "anonymous"


def _view(rec: dict) -> tuple[int, dict[str, Any]]:
    """The one exit shape (jimeng's four deliberate choices, kept verbatim)."""
    tid = rec["task_id"]
    status = rec["status"]
    if status == "queued":
        return 202, {"task_id": tid, "status": status}
    if status == "in_progress":
        return 202, {"task_id": tid, "status": status,
                     "details": rec.get("details")}
    if status == "failure":
        return 200, {"task_id": tid, "status": "failure",
                     "error": rec.get("error") or {"message": "task failed"}}
    if status == "canceled":
        return 200, {"task_id": tid, "status": "canceled"}
    usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    return 200, {"id": tid, "status": "success", "created": rec["created"],
                 "data": rec["data"], "usage": usage}


async def _get_for_credential(task_id: str, credential: str) -> dict | None:
    rec = await store.get(f"task:{task_id}")
    # missing and foreign are the same 404 (jimeng's rule)
    if rec is None or rec["credential"] != credential:
        return None
    return rec


async def _browser_generate_media(payload: dict, resolution: str) -> bytes | None:
    """sidecar 在位时走浏览器出口（与同步门同一条路径）。

    `upstream.submit_generation` 是 curl_cffi 直连；上游 2026-10-26 起按
    HTTP/2 指纹 403，所以异步任务必须和同步门一样走 sidecar，否则线上
    永远只能拿到 403 失败。sidecar 不在（本地/测试）才回落直连。
    """
    gen = native._BROWSER_GENERATE
    if gen is None or not native.browser_egress_client.configured():
        return None
    images = [str(x) for x in (payload.get("images") or [])]
    png = await native._reference_png(images[0]) if images else b""
    refs: list[tuple[bytes, str]] = []
    for idx, ref in enumerate(images[1:], start=2):
        try:
            refs.append((await native._reference_png(ref), f"ref_{idx}.png"))
        except Exception as exc:  # noqa: BLE001 — 单张参考失败不拖垮主任务
            log.warning("async browser reference #%d dropped: %s", idx, exc)
    if refs and png:
        # composition：canvas 与 references 互斥，首图并入 references。
        refs = [(png, "canvas.png"), *refs]
        png = b""
    aspect_ratio = str(payload.get("aspect_ratio") or "auto")
    boxes = parse_boxes(payload.get("boxes"))
    model = native.default_model()
    return await gen(
        image_png=png or b"",
        prompt=payload["prompt"],
        aspect_ratio=aspect_ratio,
        resolution=ensure_resolution_capacity(aspect_ratio, resolution),
        mode="i2i" if png else "t2i",
        boxes_json=json.dumps(boxes) if boxes else None,
        refs=[b for b, _ in refs] or None,
        model=model["upstream"],
        speed=model["speed"],
    )


def _canonical_image_refs(payload: dict) -> tuple[list[str] | None, str | None]:
    """Canonical `image` (string | string[] | null) → internal refs list.

    The sync door has accepted `image` since 2026-10-14; the async door is its
    isomorphic projection and must accept the same field. `images` stays as a
    legacy alias for the native/jimeng shape. Both present is ambiguous → 422
    rather than silently preferring one.
    """
    has_image = "image" in payload
    legacy = payload.get("images")
    if has_image and legacy not in (None, [], ""):
        return None, "image and images are mutually exclusive"
    if not has_image:
        if isinstance(legacy, str):
            return ([legacy] if legacy.strip() else []), None
        if isinstance(legacy, (list, tuple)):
            return [str(x) for x in legacy], None
        return [], None
    image = payload.get("image")
    if image is None:
        return [], None
    if isinstance(image, str):
        if not image.strip():
            return None, "image must not be empty"
        return [image], None
    if isinstance(image, (list, tuple)):
        refs = [str(x) for x in image]
        if any(not r.strip() for r in refs):
            return None, "image must not contain empty values"
        return refs, None
    return None, "image must be a string or array of strings"


async def _run_task(task_id: str, payload: dict) -> None:
    rec = await store.get(f"task:{task_id}")
    if rec is None:
        return
    rec["status"] = "in_progress"
    await store.put(f"task:{task_id}", rec, ttl_s=_TASK_TTL)
    resolution = rec["resolution"]
    try:
        token: str | None = None
        media = await _browser_generate_media(payload, resolution)
        if media is not None:
            token = uuid.uuid4().hex
            log.info("async task %s generated via browser egress", task_id[:12])
        else:
            poll_token = await native_submit(payload, resolution, rec)
            image_token = await upstream.wait_for_result(poll_token)
            token = image_token
            log.info("async task %s generated (imageToken=%s…)", task_id[:12],
                     image_token[:10])
            media = await upstream.fetch_media(image_token)

        # MPS/COS 已移除：结果落本地 blob（24h），由原生结果代理代出。
        await store.put_blob(f"bridge_bytes:{token}", media, ttl_s=86400)
        data: dict[str, str] = {
            "url": f"{rec['base']}/v1/flux3-image/results/{token}"}

        rec["status"] = "success"
        rec["data"] = [data]
        rec["created"] = int(time.time())
        await store.put(f"task:{task_id}", rec, ttl_s=_TASK_TTL)
        log.info("async task %s success", task_id[:12])
    except Exception as exc:  # noqa: BLE001 - 任何异常都必须落到 failure 态，
        # 否则任务永远 in_progress（curl_cffi 超时等不在旧 except 列表，
        # asyncio task 的异常又无人 await ⇒ 静默吞掉，实测卡死 300s+）
        rec["status"] = "failure"
        rec["error"] = {"message": str(exc)[:300]}
        await store.put(f"task:{task_id}", rec, ttl_s=_TASK_TTL)
        log.warning("async task %s failed: %s", task_id[:12], exc)


async def native_submit(payload: dict, resolution: str, rec: dict) -> str:
    """Shared submit path: uploads already resolved, always FLUX 3.1."""
    prompt = payload["prompt"]
    images = payload.get("images") or []
    boxes = parse_boxes(payload.get("boxes"))
    png = await native._reference_png(images[0]) if images else b""
    # 多参考图：images[1:] 转发为 references 文件部件（单张失败即丢弃）
    reference_images = []
    for idx, ref in enumerate(images[1:], start=2):
        try:
            ref_png = await native._reference_png(ref)
            ref_name = f"ref_{idx}.png"
            m = re.match(r"@image#\d+:(.+)", str(ref))
            if m:
                ref_name = m.group(1)
            reference_images.append((ref_png, ref_name))
        except Exception as exc:  # noqa: BLE001 — 单张参考失败不拖垮主任务
            log.warning("async reference #%d dropped: %s", idx, exc)
    aspect_ratio = str(payload.get("aspect_ratio") or "auto")
    gen_resolution = ensure_resolution_capacity(aspect_ratio, resolution)
    model = native.default_model()
    fields = {"model": model["upstream"]}
    if model["speed"]:
        fields["speed"] = model["speed"]
    return await upstream.submit_generation(
        image_png=png,
        prompt=prompt,
        boxes=boxes,
        aspect_ratio=aspect_ratio,
        resolution=gen_resolution,
        mode="i2i" if images else "t2i",
        reference_images=reference_images or None,
        extra_form_fields=fields,
    )


def register(app: FastAPI) -> None:
    @app.post("/async/v1/images/generations", status_code=202)
    async def create_generation(request: Request, payload: dict):
        credential = _fingerprint(request)
        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return JSONResponse(
                status_code=422,
                content={"detail": [{"loc": ["body", "prompt"],
                                     "msg": "Field required"}]},
            )
        resolution = str(payload.get("resolution") or "1k")
        if resolution.lower() in ("4k", "8k"):
            return JSONResponse(
                status_code=422,
                content={"detail": "resolution above 2k is no longer supported; "
                                   "super-resolution has been removed"},
            )
        # 别名归一化：UI 标签（768 / 2K）与官方面积写法（1MP/2MP）都收敛到
        # line 值，否则照着上游界面传参的客户端会吃一个看不懂的 invalid resolution。
        resolution = normalize_resolution(resolution) or resolution
        if resolution not in native.RESOLUTIONS:
            return JSONResponse(
                status_code=422,
                content={"detail": [{"loc": ["body", "resolution"],
                                     "msg": "invalid resolution"}]},
            )

        refs, image_err = _canonical_image_refs(payload)
        if image_err:
            return JSONResponse(
                status_code=422,
                content={"detail": [{"loc": ["body", "image"],
                                     "msg": image_err}]},
            )
        if len(refs) > native.MAX_IMAGES:
            return JSONResponse(
                status_code=422,
                content={"detail": [{"loc": ["body", "image"],
                                     "msg": f"at most {native.MAX_IMAGES} images"}]},
            )

        # handles resolve at ACCEPT time: the background task must not depend
        # on upload-handle survival (TTL 1h, in-process).
        try:
            prompt, refs = await native.uploads_mod.resolve_handles_async(prompt, refs or None)
        except HTTPException:
            raise
        payload = {**payload, "prompt": prompt, "images": refs}
        payload.pop("image", None)

        task_id = uuid.uuid4().hex[:24]
        if await store.zcard(_TASK_SET) >= _MAX_TASKS:
            oldest = (await store.zrevrange(_TASK_SET, _MAX_TASKS - 1)) or []
            for stale in oldest:
                await store.drop(f"task:{stale}")
                await store.zrem(_TASK_SET, stale)
        rec = {
            "task_id": task_id, "credential": credential,
            "base": PUBLIC_BASE or str(request.base_url).rstrip("/"),
            "status": "queued", "resolution": resolution,
            "payload": payload,
            "created": int(time.time()), "data": [], "error": None,
            "details": None,
        }
        await store.put(f"task:{task_id}", rec, ttl_s=_TASK_TTL)
        await store.zadd(_TASK_SET, task_id, float(rec["created"]))
        asyncio.create_task(_run_task(task_id, payload))
        return JSONResponse(
            status_code=202,
            content={"task_id": task_id},
            headers={"Location": f"/async/v1/images/generations/{task_id}"},
        )

    @app.get("/async/v1/images/generations/{task_id}")
    async def get_generation(request: Request, task_id: str):
        rec = await _get_for_credential(task_id, _fingerprint(request))
        if rec is None:
            raise HTTPException(status_code=404, detail="task not found")
        status_code, body = _view(rec)
        return JSONResponse(status_code=status_code, content=body)

    @app.get("/async/v1/images/generations")
    async def list_generations(request: Request, limit: int = 50):
        credential = _fingerprint(request)
        limit = max(1, min(limit, 200))
        items = []
        for tid in await store.zrevrange(_TASK_SET, 200):
            rec = await store.get(f"task:{tid}")
            if rec and rec["credential"] == credential:
                items.append({"task_id": tid, "status": rec["status"],
                              "created": rec["created"]})
            if len(items) >= limit:
                break
        return JSONResponse({"tasks": items})

    @app.delete("/async/v1/images/generations/{task_id}")
    async def delete_generation(request: Request, task_id: str):
        rec = await _get_for_credential(task_id, _fingerprint(request))
        if rec is None:
            raise HTTPException(status_code=404, detail="task not found")
        if rec["status"] in ("queued", "in_progress"):
            return JSONResponse(
                status_code=400,
                content={"detail": "task is still running; there is no "
                                   "cancel endpoint -- deleting it would only "
                                   "hide a running, resource-consuming job"},
            )
        await store.drop(f"task:{task_id}")
        await store.zrem(_TASK_SET, task_id)
        return JSONResponse({"deleted": task_id})
