"""BFL official native API (docs.bfl.ai) endpoints over the playground upstream.

POST /v1/flux-3-image          official native generate/edit submit
GET  /v1/get_result?id=        official native polling
GET  /v1/flux3-image/results/{imageToken}   the URL `result.sample` points at

Contract (api.bfl.ai/openapi.json, fetched 2026-10-09 -- see
analysis/bfl_openapi.json):

  request   application/json
    prompt             string, required
    images             string | [string] (http(s) URL or base64), 1..10
    width / height     exact pixels, [256, 6256]; <=16.8 MP for t2i and
                       <=4 MP with reference images; set together and
                       override resolution + aspect_ratio (openapi 2026-10-22)
    aspect_ratio       default "auto"
    resolution         enum 768sq | 1k | 1.5k | 2k, default "1k"
    safety_tolerance   int 0..4 (default 2)      -- accepted, dropped
    grounding          bool (default true)       -- accepted, dropped
    version            "latest"                  -- accepted, dropped
    bounding_boxes     NOT in the official spec: a convenience extension of
                       this adapter, [{"id","bbox":[x1,y1,x2,y2],"desc"}]
                       in 0..1000 coordinates (the docs' own box spelling),
                       mapped onto the playground's region form field.

  submit reply   AsyncResponse  {"id", "polling_url", "cost", "input_mp"}
  poll reply     {"id", "status": "Pending|Reasoning|Generating|Ready|Error|
                 "Request Moderated"|"Content Moderated"|..., "result",
                 "progress", "details"}; on Ready, result.sample is a URL.

Bounding boxes / layout (docs pages flux3_image_layout, flux3_image_bounding_boxes)
are PROMPT conventions, not API fields: the caller embeds
`{"id","bbox":[x1,y1,x2,y2],"desc"}` rows (0..1000 coordinates) as JSON inside
`prompt`, with `<id>` placeholders naming each region and `<ref_image_N>`
naming reference images. Those prompts ride through untouched -- the model
consumes them directly. The structured `bounding_boxes` extension above is
the one path that reaches the playground's own region channel (per-region
instructions instead of prompt text).

Verified against the playground upstream (2026-10-09): tiers 768sq=768^2,
1k=1024^2, 1.5k=1536^2, 2k=2048^2; `4k` is refused anonymously and
403 "4K resolution is available to BFL accounts only." Tiers other than
1.5k were measured through this adapter's own submit path (i2i, 256px input,
aspect auto).

Known bounds:
  * `images` without http(s)/data/base64 spellings is refused locally.
  * text-to-image (no `images`) submits with mode="t2i" and no file part --
    the playground UI never exercises that mode, so it is UNVERIFIED; an
    upstream refusal surfaces verbatim.
  * webhooks are not supported (poll only); `safety_tolerance`, `grounding`
    and `version` are accepted for drop-in compatibility but have no
    playground counterpart.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
import json
import logging
import os
import re
import time
import uuid

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from PIL import Image

from . import store
from . import upstream
from . import bridging
from . import browser_egress_client
from . import payload as payload_mod
from .payload import normalize_image
from . import uploads as uploads_mod

log = logging.getLogger("bfl2openai.native")

#: 上游错误原文只进日志，对外一律通用文案。原文会泄漏 CF ray id（`sin1::…`，
#: 暴露出口机房区域）、上游 Zod 枚举、内部拓扑与代理 URL（2026-11-17 加固）。
_TIMEOUT_MSG = "upstream temporarily unavailable"
_RAY_RE = re.compile(r"\b[a-z]{3}\d{1,2}::[0-9A-Za-z_-]+")
_SECRET_RE = re.compile(r"(?:socks5h?|https?|wss?)://[^@\s/]+@")


def _redact_upstream(text: object, limit: int = 400) -> str:
    s = _SECRET_RE.sub("<redacted>://", str(text))
    s = _RAY_RE.sub("<ray>", s)
    return s[:limit]


def _upstream_502(exc: object) -> JSONResponse:
    """上游失败对外只回通用文案；细节打日志（脱敏后）。"""
    log.warning("upstream failure: %s", _redact_upstream(exc))
    return JSONResponse(status_code=502, content={"detail": _TIMEOUT_MSG})

PUBLIC_BASE = os.environ.get("BFL2OPENAI_PUBLIC_BASE", "").rstrip("/")

NATIVE_API_KEY = os.environ.get("BFL_NATIVE_API_KEY", "")  # optional enforcement
RESOLUTIONS = ("768sq", "1k", "1.5k", "2k")
MAX_IMAGES = 10

#: 原生端点使用的上游模型（server.py 启动时注入）。本服务只跑 FLUX 3.1，
#: 匿名上限 2k；MPS 已移除，超过 2k 的请求在提交前 422。
_DEFAULT_MODEL = {"upstream": "flux-3-1-image", "speed": "fast"}


def set_default_model(upstream: str, speed: str | None = None) -> None:
    _DEFAULT_MODEL.update(upstream=upstream, speed=speed)


def default_model() -> dict:
    return dict(_DEFAULT_MODEL)


def _model_fields() -> dict[str, str]:
    fields = {"model": _DEFAULT_MODEL["upstream"]}
    if _DEFAULT_MODEL["speed"]:
        fields["speed"] = _DEFAULT_MODEL["speed"]
    return fields

#: 原生端点的「异步桥」：submit 立刻回 id，生成在后台任务里跑浏览器出口
#: sidecar，get_result 读任务状态。上游 2026-10-26 起封 curl_cffi 指纹，
#: 原生方言直连必 502（矩阵测试实测）——sidecar 在，桥就是唯一的活路；
#: sidecar 不在（本地开发）才回落原有直连路径。
_BRIDGE_TTL_RUNNING = 1800
_BRIDGE_TTL_DONE = 3600
#: 墓碑：状态过期后仍能由 id 解析出产物链接。必须与 blob TTL
#: (86400) 对齐——bridge:{id} 只活 1h，而图能活 24h，中间的 23h 里
#: 用 id 查图会掉进 get_result 的上游兜底分支（把我们的 uuid 当上游
#: pollToken 打过去）→ 上游 400 → 502（2026-10-27 实测复现）。
_BRIDGE_TOMBSTONE_TTL = 86400
_BRIDGE_TASKS: set = set()  # 持强引用防 GC（asyncio 只存弱引用）

#: 桥任务看门狗：后台 task 只活在 gunicorn worker 内存里，容器重建 / worker
#: 被 kill / sidecar 页面池空转时它会直接消失，Redis 里的 bridge:{id} 却
#: 永远停在 generating，客户端会无限轮询（2026-11-05 生产实测三个任务卡死）。
#: 超过这个秒数仍无终态就明确回 Error，让调用方放弃而不是空等。
_BRIDGE_STALE_S = float(os.environ.get("BFL2OPENAI_BRIDGE_STALE_S", "300"))


def _check_x_key(request: Request) -> None:
    """Honours the official `x-key` header; enforces only when configured."""
    if not NATIVE_API_KEY:
        return
    if request.headers.get("x-key") != NATIVE_API_KEY:
        raise HTTPException(status_code=401, detail="Invalid x-key")


def _png_bytes(ctx_image_data: bytes, source: str) -> bytes:
    """Normalize a reference image to PNG (the playground's file spelling).

    解码失败统一抛 ValueError：PIL 的 UnidentifiedImageError 继承 OSError
    （MRO: UnidentifiedImageError -> OSError -> Exception），**不是**
    ValueError，漏出去会穿过所有 `except (ValueError, ...)` 变成 500 纯文本
    （2026-10-27 实测：坏 base64 图 -> "Internal Server Error" 21 字节）。
    调用方按 ValueError 映射 422 / 丢弃参考图。
    """
    try:
        img = Image.open(io.BytesIO(ctx_image_data))
        fmt = img.format
        if fmt == "PNG":
            return ctx_image_data
        buf = io.BytesIO()
        img.convert("RGBA").save(buf, format="PNG")
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"undecodable image ({source}): {type(exc).__name__}: {exc}") from exc
    log.info("converted %s input %s to png", fmt, source)
    return buf.getvalue()


async def _reference_png(ref: str) -> bytes:
    """One official `images` entry (URL, data URI, base64 or @image# handle)."""
    if ref.startswith("@image#"):
        # 2026-12-09：句柄此前只在 prompt 里解析，`images`/`image` 直接
        # 放句柄会落到下面的 base64 分支报错。README 承诺了这条，补上。
        raw = await uploads_mod.load_handle_bytes(ref)
        if raw is None:
            raise ValueError(f"unknown or expired image reference: {ref}")
        return _png_bytes(raw, ref[:60])
    if ref.startswith("data:"):
        _, _, payload = ref.partition(",")
        try:
            raw = base64.b64decode(payload)
        except (binascii.Error, ValueError):
            raise ValueError("images data URI payload is not valid base64")
    elif ref.startswith(("http://", "https://")):
        raw = await upstream.fetch_url(ref)
    else:
        try:
            raw = base64.b64decode(ref, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError(
                "images entries must be http(s) URLs, data URIs or base64 "
                f"(got scheme {ref.split(':', 1)[0][:16]!r})"
            )
    return _png_bytes(raw, ref[:60])


MAX_BOXES = 32


def ref_error_message(exc: Exception) -> str:
    """引用图错误 → 可回给客户端的文案（2026-12-09）。

    `ValueError` 是**格式**问题，文案本身安全且能告诉调用方怎么改
    （"must be http(s) URLs, data URIs or base64"）。URL 拉取失败抛的是
    `UpstreamError`，原文带着出口代理与 curl 特征（线上实测客户端收到
    `ProxyError: ... cannot complete SOCKS5`）—— 那条只落日志。
    """
    if isinstance(exc, ValueError):
        return str(exc)
    return ("reference image could not be loaded "
            "(unreachable URL, or the payload is not an image)")

#: official FLUX 3.1 enums (openapi 2026-12-07)
OFFICIAL_ASPECT_RATIOS = frozenset({
    "21:9", "2:1", "16:9", "3:2", "7:5", "4:3", "5:4", "1:1",
    "4:5", "3:4", "5:7", "2:3", "9:16", "1:2", "9:21",
    "match_first_image", "auto",
})
#: official resolution -> (playground tier, exact target when it has pixel meaning)
#: 键统一小写，客户端大小写混写（"2K"/"1mp"）都能命中官方写法。
OFFICIAL_RESOLUTION_TIERS = {
    "1mp": ("1k", None), "1k": ("1k", None), "auto": ("1k", None),
    "2mp": ("2k", None), "2k": ("2k", None),
    "hd": ("1k", (1280, 720)), "fhd": ("2k", (1920, 1080)),
    # legacy adapter tiers stay accepted for the old /v1/flux-3-image clients;
    # "768" 是上游 studio UI 上显示的标签（line 值是 768sq），照着界面传参的
    # 客户端不该吃 422。
    "768": ("768sq", None), "768sq": ("768sq", None), "1.5k": ("1.5k", None),
}
#: 超过 2k 的档位（大写 MP / 小写 k 混写，查找前统一小写给上面的表命中）
OFFICIAL_RESOLUTION_UNSUPPORTED = frozenset({
    "4mp", "8mp", "12mp", "16mp", "4k", "8k", "qhd", "uhd",
})
FOUR_K_MESSAGE = ("4K resolution is available on the standard service; "
                  "this endpoint supports up to 2K")


def _image_size(media: bytes) -> tuple[int, int] | None:
    try:
        with Image.open(io.BytesIO(media)) as im:
            return im.size
    except Exception:  # noqa: BLE001
        return None


def _display_resolution(key: str) -> str:
    """查找键 -> 官方展示写法（只有面积档位是 "数字 + MP"）。"""
    return key[:-2] + "MP" if key.endswith("mp") else key


def _resolution_enum_names() -> str:
    """resolution 枚举的展示文案（查找键小写，展示用官方写法）。"""
    keys = (set(OFFICIAL_RESOLUTION_TIERS)
            | set(OFFICIAL_RESOLUTION_UNSUPPORTED)
            | {"match_first_image"})
    return ", ".join(sorted(_display_resolution(k) for k in keys))


def _official_resolution(value: object, first_size: tuple[int, int] | None
                         ) -> tuple[str | None, tuple[int, int] | None, str | None]:
    """Map an official 3.1 `resolution` onto the anonymous playground tiers.

    Anything above 2k is a capability boundary of this deployment, not a
    parameter error — return an explicit message so callers can downgrade.
    写法大小写不敏感（客户端会传 "2K"/"1mp"），查找前统一小写。
    """
    raw = str(value or "auto").strip().lower()
    if raw in ("4k", "uhd"):
        return None, None, FOUR_K_MESSAGE
    if raw in OFFICIAL_RESOLUTION_UNSUPPORTED:
        return None, None, (f"resolution {raw} is not available on this "
                            "endpoint; maximum is 2K")
    if raw == "match_first_image":
        if first_size is None:
            return None, None, "resolution match_first_image requires images"
        if max(first_size) > MAX_LONG_EDGE:
            return None, None, (f"first image long edge {max(first_size)}px is "
                                "not available on this endpoint; maximum is 2K")
        tier, _ = _tier_for_exact(*first_size)
        return tier, first_size, None
    mapped = OFFICIAL_RESOLUTION_TIERS.get(raw)
    if mapped is None:
        return None, None, "resolution must be one of " + _resolution_enum_names()
    return mapped[0], mapped[1], None


def _encode_media(media: bytes, fmt: str | None) -> bytes:
    """Honour official output_format locally (upstream has no such knob)."""
    if fmt not in ("jpeg", "png"):
        return media
    try:
        im = Image.open(io.BytesIO(media))
        im.load()
    except Exception as exc:  # noqa: BLE001 - never fail a paid generation here
        log.warning("output_format=%s skipped (undecodable): %s", fmt, exc)
        return media
    buf = io.BytesIO()
    if fmt == "jpeg":
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        im.save(buf, format="JPEG", quality=95)
    else:
        if im.mode not in ("RGB", "RGBA", "L"):
            im = im.convert("RGB")
        im.save(buf, format="PNG")
    return buf.getvalue()


def _media_type(media: bytes) -> str:
    if media[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if media[:4] == b"RIFF" and media[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _mask_bitmap(mask_png: bytes, size: tuple[int, int]) -> Image.Image:
    """Official mask -> L bitmap at the canvas size (white=editable)."""
    im = Image.open(io.BytesIO(mask_png)).convert("L")
    if im.size != size:
        im = im.resize(size, Image.BILINEAR)
    return im


def _mask_empty(mask: Image.Image) -> bool:
    return mask.getextrema()[1] == 0


def _composite_mask(gen_bytes: bytes, canvas_bytes: bytes,
                    mask_png: bytes) -> bytes:
    """i2i + paste-back: outside mask keeps the canvas pixel-exactly.

    Official semantics: white (255) = edited, black (0) = images[0] verbatim,
    gray = linear blend. Output MUST be PNG; JPEG would re-encode the locked
    pixels.
    """
    src = Image.open(io.BytesIO(canvas_bytes)).convert("RGBA")
    gen = Image.open(io.BytesIO(gen_bytes)).convert("RGBA")
    if gen.size != src.size:
        gen = gen.resize(src.size, Image.LANCZOS)
    mask = _mask_bitmap(mask_png, src.size)
    out = Image.composite(gen, src, mask)
    buf = io.BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue()


def _boxes_native(rows) -> list[dict]:
    """Official 3.1 boxes -> the playground's normalized region form.

    Official 3.1 uses normalized [y_min, x_min, y_max, x_max]; the legacy
    adapter contract used 0..1000 [x1, y1, x2, y2]. Both keep working: values
    outside 0..1 are treated as the legacy 0..1000 form.
    """
    if not isinstance(rows, list):
        raise ValueError("bounding_boxes must be an array")
    if len(rows) > MAX_BOXES:
        raise ValueError(f"at most {MAX_BOXES} bounding_boxes")
    out = []
    for item in rows:
        if not isinstance(item, dict):
            raise ValueError("each bounding_boxes entry must be an object")
        if item.get("from") is not None or item.get("src_bbox") is not None:
            raise ValueError(
                "bounding_boxes from/src_bbox (reference-object edits) are not "
                "supported by this upstream; use prompt + tgt_bbox instead")
        bbox = item.get("bbox") if item.get("bbox") is not None else item.get("tgt_bbox")
        if not isinstance(bbox, list) or len(bbox) != 4:
            raise ValueError("each bounding_boxes entry needs bbox:[4 numbers]")
        vals = [float(v) for v in bbox]
        if max(abs(v) for v in vals) > 1.0:
            # legacy 0..1000, x1,y1,x2,y2
            x1, y1, x2, y2 = (v / 1000.0 for v in vals)
        else:
            # official 3.1, normalized y_min,x_min,y_max,x_max
            y1, x1, y2, x2 = vals
        out.append(
            {
                "id": item.get("id") or upstream.new_box_id(),
                "box": {
                    "x": round(min(1.0, max(0.0, x1)), 4),
                    "y": round(min(1.0, max(0.0, y1)), 4),
                    "w": round(min(1.0, max(0.0, x2 - x1)), 4),
                    "h": round(min(1.0, max(0.0, y2 - y1)), 4),
                },
                "instruction": str(item.get("desc") or ""),
                "source": "user",
            }
        )
    return out


# ---- exact size (width/height) -------------------------------------------
#: docs.bfl.ai `/v1/flux-3-image` (openapi 2026-11-27): `width`/`height` are
#: exact pixels in [256, 6256]; the pixel budget is 16.8 MP for text-to-image
#: and 4 MP once reference images are attached. Both override `resolution`
#: and `aspect_ratio`.
#:
#: The playground upstream we reverse-engineered (2026-10-09) exposes only
#: tier + ratio. So an exact size is honoured as:
#:   tier  = smallest playground tier whose long edge covers max(w, h)
#:   ratio = nearest legal enum
#:   bytes = cover-crop to w:h, then LANCZOS to exactly w x h
#: That keeps the API contract ("you get the pixels you asked for") without
#: inventing an upstream knob that does not exist. Sizes the tier already
#: produces bit-for-bit (2048x2048 on 2k) skip the re-encode entirely.
EXACT_MIN_SIDE = 177          # official 3.1: 0.25MP area, within 8:1
EXACT_MIN_PIXELS = 250_000
EXACT_MAX_SIDE = 6256
EXACT_MAX_PIXELS = 16_822_272
EXACT_MAX_PIXELS_REFS = 4_194_304

#: Long-edge ceiling of each anonymous tier (square-equivalent).
_TIER_EDGES = (("768sq", 768), ("1k", 1024), ("1.5k", 1536), ("2k", 2048))
MAX_LONG_EDGE = _TIER_EDGES[-1][1]


#: Slot-aware generator injected by server.py at import time (it owns the
#: 2090 pool, lease ledger and 403/429 rotation). Falls back to the plain
#: sidecar client when native runs standalone (unit tests / local dev).
_BROWSER_GENERATE = None


def set_browser_generate(fn) -> None:
    """Wire the pool-aware generator without a native -> server import cycle."""
    global _BROWSER_GENERATE
    _BROWSER_GENERATE = fn


class _SizeError(ValueError):
    """A width/height pair that violates the official contract."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.message = message


def _as_pixels(value: object) -> int | None:
    """JSON number -> int, rejecting bools and fractional values."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _parse_exact_size(payload: dict, has_refs: bool) -> tuple[int, int] | None:
    """Validate the official width/height pair; None when neither is sent.

    Raises ``_SizeError`` for half a pair, non-integers, out-of-range sides
    and over-budget areas. Budgets are the documented ones: 16.8 MP for
    text-to-image, 4 MP when reference images ride along.
    """
    raw_w, raw_h = payload.get("width"), payload.get("height")
    if raw_w is None and raw_h is None:
        return None
    if raw_w is None or raw_h is None:
        raise _SizeError("width", "width and height must be set together")
    width, height = _as_pixels(raw_w), _as_pixels(raw_h)
    for field, value in (("width", width), ("height", height)):
        if value is None:
            raise _SizeError(field, f"{field} must be an integer")
        if not EXACT_MIN_SIDE <= value <= EXACT_MAX_SIDE:
            raise _SizeError(
                field,
                f"{field} must be between {EXACT_MIN_SIDE} and {EXACT_MAX_SIDE}")
    if width * height < EXACT_MIN_PIXELS:
        raise _SizeError(
            "width",
            f"width x height must be at least {EXACT_MIN_PIXELS} pixels")
    if max(width, height) / min(width, height) > 8:
        raise _SizeError("width", "width / height must be within 8:1")
    budget = EXACT_MAX_PIXELS_REFS if has_refs else EXACT_MAX_PIXELS
    if width * height > budget:
        suffix = " with reference images" if has_refs else ""
        raise _SizeError(
            "width",
            f"width x height must be at most {budget} pixels{suffix}")
    return width, height


def _aspect_for_size(width: int, height: int) -> str:
    """Nearest legal upstream ratio; exact pixel error is absorbed later."""
    return bridging.nearest_ratio(width / height)


def _tier_for_exact(width: int, height: int) -> tuple[str, int | None]:
    """Smallest tier covering the requested long edge (<= 2k)."""
    edge = max(width, height)
    for name, cap in _TIER_EDGES:
        if edge <= cap:
            return name, None
    # 调用方已在提交前拦掉 >2048；这里只作兜底，不再有 MPS 复合。
    return "2k", None


def _fit_exact(media: bytes, width: int, height: int) -> bytes:
    """Return PNG bytes at exactly ``width x height``.

    Cover-crop to the target ratio first (a 2:1 target served by a 1:1 tier
    must lose top/bottom, not squash), then LANCZOS to the exact size. A
    no-op when the tier already produced the requested pixels, so the common
    2048x2048 case keeps the upstream bytes untouched.
    """
    try:
        im = Image.open(io.BytesIO(media))
        im.load()
    except Exception as exc:  # noqa: BLE001 - never fail a paid generation here
        log.warning("exact-size fit skipped (undecodable %d bytes): %s",
                    len(media), exc)
        return media
    if im.size == (width, height):
        return media
    target = width / height
    current = im.width / im.height
    if abs(current - target) > 1e-6:
        if current > target:
            keep = max(1, round(im.height * target))
            left = (im.width - keep) // 2
            im = im.crop((left, 0, left + keep, im.height))
        else:
            keep = max(1, round(im.width / target))
            top = (im.height - keep) // 2
            im = im.crop((0, top, im.width, top + keep))
    if im.size != (width, height):
        im = im.resize((width, height), Image.LANCZOS)
    if im.mode not in ("RGB", "RGBA", "L"):
        im = im.convert("RGB")
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


async def _bridge_run(token: str, image_png: bytes, prompt: str, boxes: list[dict],
                      aspect_ratio: str, resolution: str, mode: str,
                      reference_images: list[tuple[bytes, str]] | None,
                      proxy_sample: str,
                      target_size: tuple[int, int] | None = None,
                      upstream_model: str | None = None,
                      speed: str | None = None,
                      output_format: str | None = None,
                      mask_png: bytes | None = None,
                      ref_mode: str | None = None) -> None:
    """后台跑 sidecar 生成，终态写进 bridge:{token}（get_result 消费）。

    多图归一化与 server.run_job 一致：canvas 与 references 互斥（上游
    composition 语义），带参考图时 canvas 并入首位、mode 置 t2i。
    """
    key = f"bridge:{token}"
    try:
        if reference_images and image_png and ref_mode != "single":
            reference_images = [(image_png, "canvas.png"), *reference_images]
            image_png = b""
            mode = "t2i"
        gen_resolution = bridging.ensure_resolution_capacity(aspect_ratio, resolution)
        # 同一套上传预算（桥也直连 sidecar，不走 upstream 的 normalize）；
        # 图生图的画布另走 512 地板（上游生成期硬下限，2026-12-09）。
        fit_main, fit_refs = payload_mod.fit_body_budget(
            image_png or b"", [b for b, _ in (reference_images or [])],
            main_min_side=(payload_mod.I2I_CANVAS_MIN_SIDE
                           if mode == "i2i" else payload_mod.UPSTREAM_MIN_SIDE),
            main_target_side=(payload_mod.I2I_CANVAS_TARGET_SIDE
                              if mode == "i2i" else None))
        # server.py injects its pool-aware wrapper: native requests must lease
        # a 2090 slot like every other door, otherwise they are stuck on the
        # 32 sidecar pages and burn them (429) while 410 slots sit idle
        # (2026-11-27: three 2048 probes all hit "today's 30 free generations").
        generate = _BROWSER_GENERATE or browser_egress_client.generate
        media = await generate(
            image_png=fit_main, prompt=prompt, aspect_ratio=aspect_ratio,
            resolution=gen_resolution, mode=mode,
            boxes_json=json.dumps(boxes) if boxes else None,
            refs=fit_refs,
            ref_mode=ref_mode,
            model=upstream_model or _DEFAULT_MODEL["upstream"],
            speed=speed if speed is not None else _DEFAULT_MODEL["speed"])
        sample: str | None = None
        if target_size:
            media = await asyncio.to_thread(_fit_exact, media, *target_size)
        if mask_png is not None and image_png:
            media = await asyncio.to_thread(
                _composite_mask, media, image_png, mask_png)
        if output_format:
            media = await asyncio.to_thread(_encode_media, media, output_format)
        # MPS/COS 已移除：产物统一落本地 blob（24h），由
        # /v1/flux3-image/results/{token} 代出。
        await store.put_blob(f"bridge_bytes:{token}", media, ttl_s=86400)
        sample = proxy_sample
        await store.put(key, {"status": "ready", "sample": sample},
                        ttl_s=_BRIDGE_TTL_DONE)
        await store.put(f"bridge_done:{token}", {"sample": sample},
                        ttl_s=_BRIDGE_TOMBSTONE_TTL)
        log.info("native bridge done token=%s %d bytes", token[:16], len(media or b""))
    except browser_egress_client.BrowserEgressError as exc:
        # 422 是上游对 images 的校验（短边 <256px 等）：给调用方可执行的原因，
        # 不要把上游原文（含 CF ray / 内部结构）写进 details。
        msg = str(exc)
        if exc.status == 403 and "4K resolution" in msg:
            msg = ("4K resolution is available on the standard service; "
                   "this endpoint supports up to 2K")
        elif exc.status == 422:
            msg = ("input images rejected by upstream: each image must be at "
                   "least 256x256 pixels")
        await store.put(key, {"status": "error", "error": msg[:300]},
                        ttl_s=_BRIDGE_TTL_DONE)
        log.warning("native bridge failed token=%s status=%s: %s",
                    token[:16], exc.status, _redact_upstream(exc))
    except Exception as exc:  # noqa: BLE001
        await store.put(key, {"status": "error", "error": f"bridge: {exc}"[:300]},
                        ttl_s=_BRIDGE_TTL_DONE)
        log.exception("native bridge crashed token=%s", token[:16])


def register(app: FastAPI) -> None:
    @app.post("/v1/flux-3-image")
    @app.post("/v1/flux-3.1-image")      # official FLUX 3.1 path
    @app.post("/v1/flux-3-1-image")      # hyphen spelling used by some SDKs
    async def flux_3_image(request: Request, payload: dict):
        _check_x_key(request)
        # Official 3.1 defaults (mode=quality, output_format=jpeg) apply on the
        # official paths; the legacy /v1/flux-3-image keeps this deployment's
        # fast default for existing channels.
        official_path = request.url.path in ("/v1/flux-3.1-image",
                                             "/v1/flux-3-1-image")
        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return JSONResponse(
                status_code=422,
                content={"detail": [{"loc": ["body", "prompt"],
                                     "msg": "Field required"}]},
            )
        # ---- official FLUX 3.1 fields that the playground upstream lacks ----
        # Everything the upstream cannot honour is rejected explicitly instead
        # of being silently dropped (image-adapter invariant 2).
        mode = payload.get("mode")
        if mode is not None and mode not in ("fast", "quality"):
            return JSONResponse(
                status_code=422,
                content={"detail": [{"loc": ["body", "mode"],
                                     "msg": "mode must be fast or quality"}]},
            )
        safety = payload.get("safety_tolerance", 2)
        if safety is not None:
            if isinstance(safety, bool) or not isinstance(safety, int) \
                    or not 0 <= safety <= 6:
                return JSONResponse(
                    status_code=422,
                    content={"detail": [{"loc": ["body", "safety_tolerance"],
                                         "msg": "must be an integer in [0, 6]"}]},
                )
            if safety != 2:
                return JSONResponse(
                    status_code=422,
                    content={"detail": [{"loc": ["body", "safety_tolerance"],
                                         "msg": "safety_tolerance is not supported "
                                                "by this upstream; omit it or use 2"}]},
                )
        grounding = payload.get("grounding", "off")
        if grounding not in ("off", "auto", "force"):
            return JSONResponse(
                status_code=422,
                content={"detail": [{"loc": ["body", "grounding"],
                                     "msg": "grounding must be off, auto or force"}]},
            )
        if grounding != "off":
            return JSONResponse(
                status_code=422,
                content={"detail": [{"loc": ["body", "grounding"],
                                     "msg": "grounding is not supported by this "
                                            "upstream; use off"}]},
            )
        explicit_format = payload.get("output_format")
        output_format = explicit_format
        if output_format is None and official_path:
            output_format = "jpeg"
        if output_format is not None and output_format not in ("jpeg", "png"):
            return JSONResponse(
                status_code=422,
                content={"detail": [{"loc": ["body", "output_format"],
                                     "msg": "output_format must be jpeg or png"}]},
            )
        if payload.get("webhook_url") or payload.get("webhook_secret"):
            return JSONResponse(
                status_code=422,
                content={"detail": [{"loc": ["body", "webhook_url"],
                                     "msg": "webhooks are not supported; poll "
                                            "polling_url instead"}]},
            )
        if payload.get("version") not in (None, "latest"):
            return JSONResponse(
                status_code=422,
                content={"detail": [{"loc": ["body", "version"],
                                     "msg": "only version=latest is supported"}]},
            )
        mask = payload.get("mask")
        if mask is not None and (not isinstance(mask, str) or not mask.strip()):
            return JSONResponse(
                status_code=422,
                content={"detail": [{"loc": ["body", "mask"],
                                     "msg": "mask must be a non-empty string"}]},
            )

        images = payload.get("images")
        if images is None:
            refs = []
        elif isinstance(images, str):
            refs = [images]
        elif isinstance(images, list):
            refs = images
        else:
            return JSONResponse(
                status_code=422,
                content={"detail": [{"loc": ["body", "images"],
                                     "msg": "string or array of strings"}]},
            )
        if len(refs) > MAX_IMAGES:
            return JSONResponse(
                status_code=422,
                content={"detail": [{"loc": ["body", "images"],
                                     "msg": f"at most {MAX_IMAGES} images"}]},
            )

        # `@image#N:name` handles from /v1/uploads: rewritten into the BFL
        # `<ref_image_K>` placeholders (layout convention) and appended to
        # images after any caller-supplied ones.
        try:
            prompt, refs = await uploads_mod.resolve_handles_async(prompt, refs or None)
            refs = refs or []
        except HTTPException:
            raise
        if len(refs) > MAX_IMAGES:
            return JSONResponse(
                status_code=422,
                content={"detail": [{"loc": ["body", "images"],
                                     "msg": f"at most {MAX_IMAGES} images "
                                            f"(uploads included)"}]},
            )

        # Preflight size/resolution errors before downloading any image: a
        # 4k request with a bad reference should say "4k", not "undecodable".
        raw_res = payload.get("resolution")
        # 写法规整成小写再判定："2K"/"1mp" 是客户端常见写法（UI 标签与官方
        # 枚举混用），大小写不该决定 422 与否。
        res_key = "" if raw_res is None else str(raw_res).strip().lower()
        if res_key and res_key not in ("auto", "match_first_image"):
            if res_key in OFFICIAL_RESOLUTION_UNSUPPORTED:
                msg = (FOUR_K_MESSAGE if res_key in ("4k", "uhd")
                       else f"resolution {raw_res} is not available on this "
                            f"endpoint; maximum is {MAX_LONG_EDGE}px")
                return JSONResponse(
                    status_code=422,
                    content={"detail": [{"loc": ["body", "resolution"],
                                         "msg": msg}]},
                )
            if res_key not in OFFICIAL_RESOLUTION_TIERS:
                return JSONResponse(
                    status_code=422,
                    content={"detail": [{"loc": ["body", "resolution"],
                                         "msg": "resolution must be one of "
                                                + _resolution_enum_names()}]},
                )
        if payload.get("width") is not None or payload.get("height") is not None:
            try:
                pre_size = _parse_exact_size(payload, has_refs=bool(refs))
            except _SizeError as exc:
                return JSONResponse(
                    status_code=422,
                    content={"detail": [{"loc": ["body", exc.field],
                                         "msg": exc.message}]},
                )
            if pre_size and max(pre_size) > MAX_LONG_EDGE:
                return JSONResponse(
                    status_code=422,
                    content={"detail": [{"loc": ["body", "width"],
                                         "msg": f"long edge {max(pre_size)}px is not "
                                                f"available on this endpoint; maximum is "
                                                f"{MAX_LONG_EDGE}px"}]},
                )

        if mask is not None:
            if not refs:
                return JSONResponse(
                    status_code=422,
                    content={"detail": [{"loc": ["body", "mask"],
                                         "msg": "mask requires images"}]},
                )
            if len(refs) > 9:
                return JSONResponse(
                    status_code=422,
                    content={"detail": [{"loc": ["body", "images"],
                                         "msg": "with mask, images takes at most 9"}]},
                )
            if explicit_format == "jpeg":
                return JSONResponse(
                    status_code=422,
                    content={"detail": [{"loc": ["body", "output_format"],
                                         "msg": "mask requires output_format=png; "
                                                "JPEG would re-encode the locked pixels"}]},
                )
            # 仿真路径：上游只认 boxes，没有像素 mask 旋钮。生成后按 mask
            # 回贴，保证 mask 外像素与 images[0] 完全相等。
            output_format = "png"

        try:
            png = await _reference_png(refs[0]) if refs else None
        except (ValueError, OSError, upstream.UpstreamError) as exc:
            log.warning("images[0] rejected: %s", exc)
            return JSONResponse(
                status_code=422,
                content={"detail": [{"loc": ["body", "images"],
                                     "msg": ref_error_message(exc)}]},
            )

        # 多参考图：refs[1:] 转发为 references 文件部件（上游按部件+filename
        # 配对，实测 2026-10-14）。逐张下载失败不阻塞主图——丢弃并记日志。
        reference_images = []
        for idx, ref in enumerate(refs[1:], start=2):
            try:
                ref_png = await _reference_png(ref)
                ref_name = f"ref_{idx}.png"
                m = re.match(r"@image#\d+:(.+)", str(ref))
                if m:
                    ref_name = m.group(1)
                reference_images.append((ref_png, ref_name))
            except (ValueError, OSError, upstream.UpstreamError) as exc:
                log.warning("reference #%d dropped (fetch failed): %s", idx, exc)

        first_size = _image_size(png) if png else None

        mask_png: bytes | None = None
        if mask is not None:
            try:
                mask_png = await _reference_png(mask)
            except (ValueError, OSError, upstream.UpstreamError) as exc:
                log.warning("mask rejected: %s", exc)
                return JSONResponse(
                    status_code=422,
                    content={"detail": [{"loc": ["body", "mask"],
                                         "msg": ref_error_message(exc)}]},
                )
            if first_size is None:
                return JSONResponse(
                    status_code=422,
                    content={"detail": [{"loc": ["body", "mask"],
                                         "msg": "mask requires images"}]},
                )
            if _mask_empty(_mask_bitmap(mask_png, first_size)):
                return JSONResponse(
                    status_code=422,
                    content={"detail": [{"loc": ["body", "mask"],
                                         "msg": "mask selects no pixels"}]},
                )
            if payload.get("width") is not None or payload.get("height") is not None:
                try:
                    requested = _parse_exact_size(payload, has_refs=bool(refs))
                except _SizeError as exc:
                    return JSONResponse(
                        status_code=422,
                        content={"detail": [{"loc": ["body", exc.field],
                                             "msg": exc.message}]},
                    )
                if requested != first_size:
                    return JSONResponse(
                        status_code=422,
                        content={"detail": [{"loc": ["body", "width"],
                                             "msg": "with mask, width/height must equal "
                                                    f"images[0] ({first_size[0]}x{first_size[1]})"}]},
                    )
            if payload.get("resolution") not in (None, "auto", "match_first_image"):
                return JSONResponse(
                    status_code=422,
                    content={"detail": [{"loc": ["body", "resolution"],
                                         "msg": "with mask, resolution must be "
                                                "match_first_image or auto"}]},
                )
            if payload.get("aspect_ratio") not in (None, "auto", "match_first_image"):
                return JSONResponse(
                    status_code=422,
                    content={"detail": [{"loc": ["body", "aspect_ratio"],
                                         "msg": "with mask, aspect_ratio must be "
                                                "match_first_image or auto"}]},
                )
            target_size = first_size
            if max(target_size) > MAX_LONG_EDGE:
                return JSONResponse(
                    status_code=422,
                    content={"detail": [{"loc": ["body", "mask"],
                                         "msg": f"images[0] long edge {max(target_size)}px is "
                                                f"not available on this endpoint; maximum is "
                                                f"{MAX_LONG_EDGE}px"}]},
                )
            resolution, _ = _tier_for_exact(*target_size)
            aspect_ratio = _aspect_for_size(*target_size)
        else:
            try:
                target_size = _parse_exact_size(payload, has_refs=bool(refs))
            except _SizeError as exc:
                return JSONResponse(
                    status_code=422,
                    content={"detail": [{"loc": ["body", exc.field],
                                         "msg": exc.message}]},
                )
            if target_size:
                if max(target_size) > MAX_LONG_EDGE:
                    return JSONResponse(
                        status_code=422,
                        content={"detail": [{"loc": ["body", "width"],
                                             "msg": f"long edge {max(target_size)}px is not "
                                                    f"available on this endpoint; maximum is "
                                                    f"{MAX_LONG_EDGE}px"}]},
                    )
                resolution, _ = _tier_for_exact(*target_size)
                aspect_ratio = _aspect_for_size(*target_size)
            else:
                resolution, fixed_size, err = _official_resolution(
                    payload.get("resolution"), first_size)
                if err:
                    return JSONResponse(
                        status_code=422,
                        content={"detail": [{"loc": ["body", "resolution"],
                                             "msg": err}]},
                    )
                if fixed_size:
                    target_size = fixed_size
                    if max(target_size) > MAX_LONG_EDGE:
                        return JSONResponse(
                            status_code=422,
                            content={"detail": [{"loc": ["body", "resolution"],
                                                 "msg": f"{max(target_size)}px is not available "
                                                        f"on this endpoint; maximum is "
                                                        f"{MAX_LONG_EDGE}px"}]},
                        )
                    resolution, _ = _tier_for_exact(*target_size)
                    aspect_ratio = _aspect_for_size(*target_size)
                else:
                    aspect_ratio = str(payload.get("aspect_ratio") or "auto")
                    if aspect_ratio == "match_first_image":
                        if first_size is None:
                            return JSONResponse(
                                status_code=422,
                                content={"detail": [{"loc": ["body", "aspect_ratio"],
                                                     "msg": "match_first_image requires images"}]},
                            )
                        aspect_ratio = _aspect_for_size(*first_size)
                    elif aspect_ratio not in OFFICIAL_ASPECT_RATIOS:
                        return JSONResponse(
                            status_code=422,
                            content={"detail": [{"loc": ["body", "aspect_ratio"],
                                                 "msg": "must be one of "
                                                        + ", ".join(sorted(OFFICIAL_ASPECT_RATIOS))}]},
                        )

        boxes_raw = payload.get("bounding_boxes")
        try:
            boxes = _boxes_native(boxes_raw) if boxes_raw else []
        except ValueError as exc:
            return JSONResponse(
                status_code=422,
                content={"detail": [{"loc": ["body", "bounding_boxes"],
                                     "msg": str(exc)}]},
            )

        if browser_egress_client.configured():
            # 异步桥：受理即回 id，生成在后台跑 sidecar（上游封 curl_cffi
            # 指纹后，直连 submit 恒 403 => 502；桥让原生方言恢复可用）。
            token = uuid.uuid4().hex
            await store.put(f"bridge:{token}",
                            {"status": "generating", "started_at": time.time()},
                            ttl_s=_BRIDGE_TTL_RUNNING)
            proxy_base = PUBLIC_BASE or str(request.base_url).rstrip("/")
            task = asyncio.create_task(_bridge_run(
                token, png or b"", prompt, boxes,
                aspect_ratio,
                resolution,
                "i2i" if png else "t2i",
                reference_images or None,
                f"{proxy_base}/v1/flux3-image/results/{token}",
                target_size,
                _DEFAULT_MODEL["upstream"],
                mode or ("quality" if official_path else _DEFAULT_MODEL["speed"]),
                output_format,
                mask_png=mask_png,
                ref_mode="single" if mask_png else None))
            _BRIDGE_TASKS.add(task)
            task.add_done_callback(_BRIDGE_TASKS.discard)
            # 🔴 必须用 PUBLIC_BASE：nginx 反代下 request.base_url 是 http，
            # 回给客户端的 polling_url 会在 :80 吃 301（官方客户端不一定跟随
            # 重定向，2026-11-05 生产实测连吃 15 次 301 轮询不到终态）。
            base = PUBLIC_BASE or str(request.base_url).rstrip("/")
            return JSONResponse(
                {
                    "id": token,
                    "polling_url": f"{base}/v1/get_result?id={token}",
                    "cost": None,
                    "input_mp": None,
                    "output_mp": None,
                }
            )
        try:
            # 直连兜底（sidecar 不在时）：同一套 3.1 参数。
            fields = _model_fields()
            if mode:
                fields["speed"] = mode
            elif official_path:
                fields["speed"] = "quality"
            poll_token = await upstream.submit_generation(
                image_png=png or b"",
                prompt=prompt,
                boxes=boxes,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                mode="i2i" if png else "t2i",
                reference_images=reference_images or None,
                extra_form_fields=fields,
            )
            meta: dict = {}
            if target_size:
                meta.update(w=target_size[0], h=target_size[1])
            if output_format:
                meta["fmt"] = output_format
            if mask_png is not None and png:
                meta["mask"] = True
                await store.put_blob(f"mask:{poll_token}", mask_png, ttl_s=3600)
                await store.put_blob(f"canvas:{poll_token}", png, ttl_s=3600)
            if meta:
                await store.put(f"exact:{poll_token}", meta, ttl_s=3600)
        except upstream.UpstreamError as exc:
            return _upstream_502(exc.message)

        base = PUBLIC_BASE or str(request.base_url).rstrip("/")
        return JSONResponse(
            {
                "id": poll_token,
                "polling_url": f"{base}/v1/get_result?id={poll_token}",
                "cost": None,
                "input_mp": None,
                "output_mp": None,
            }
        )

    @app.get("/v1/get_result")
    async def get_result(request: Request, id: str):
        # 🔴 故意不校验 x-key：polling_url 是「能力 URL」(capability URL)。
        # 官方 BFL 协议里 submit 带 x-key，但客户端拿到 polling_url 之后是
        # 裸 GET，不会再带任何自定义头 —— 这里要求 x-key 会让官方 SDK /
        # new-api 渠道的每一次轮询都 401（2026-11-05 生产实测：无头
        # 401 {"detail":"Invalid x-key"}；2026-10-27 线上日志 401×25）。
        #
        # 安全模型：id 本身就是凭证。桥路径为 uuid4 hex（128 bit 不可枚举），
        # 直连路径为上游 pollToken（高熵）。且产物端点
        # /v1/flux3-image/results/{token} 本来就不鉴权，
        # 在这里加 x-key 保护不了任何资源，只会挡住状态查询。
        # 真正需要保护的「创建生成任务」仍由 /v1/flux-3-image 的 x-key 兜住。
        # 三个状态键一次 MGET：高频轮询（客户端每 2-3s 一次）下把每轮
        # 3 次 Redis RTT 压到 1 次。桥路径全程零上游请求，状态只在 Redis。
        bridge, tomb = await store.mget(
            [f"bridge:{id}", f"bridge_done:{id}"])

        # 异步桥任务：生成跑在 sidecar 后台任务里，这里只读状态（零上游请求）
        if bridge:
            out = {"id": id, "progress": None, "details": None, "preview": None}
            if bridge.get("status") == "ready":
                out["status"] = "Ready"
                out["result"] = {"sample": bridge["sample"]}
            elif bridge.get("status") == "error":
                out["status"] = "Error"
                out["details"] = {"error": bridge.get("error") or "unknown"}
            elif time.time() - bridge.get("started_at", 0) > _BRIDGE_STALE_S:
                # 旧记录没有 started_at 也按过期处理：直接清掉历史僵尸 key。
                out["status"] = "Error"
                out["details"] = {
                    "error": "generation timed out (worker lost or egress unavailable)"}
            else:
                out["status"] = "Generating"
            return JSONResponse(out)

        # 墓碑：状态记录已过期，但产物还在本地 blob（24h）。没有这个分支，
        # 1h-24h 之间的查询会掉到最下面的上游兜底，把我们的 uuid 当成
        # 上游 pollToken 发一次真实请求，然后 502。
        if tomb:
            return JSONResponse({
                "id": id, "progress": None, "details": None, "preview": None,
                "status": "Ready", "result": {"sample": tomb["sample"]}})

        # 轮询合并缓存：多租户并发下，同一 token 的密集轮询（客户每 2-3s
        # 一次）只透传上游一次。生成中缓存 3s；终态缓存 120s（生成完成后
        # 的重复轮询全部零上游请求——429 风暴的主源就是这里的 1:1 透传）。
        cache_key = f"pollcache:{id}"
        state = await store.get(cache_key)
        if state is None:
            try:
                state = await upstream.poll_once(id)
            except upstream.UpstreamError as exc:
                if "invalid or expired" in str(exc).lower():
                    # 不是上游故障，是"查不到这个任务"（我们的 uuid 过期 /
                    # 客户端编造 id）。语义应为 404：让客户端明确放弃而不是
                    # 当 502 无限重试。负缓存 300s —— 否则每次重试都会向上游
                    # 发一次真实请求（实测每次 1.3-1.7s，且永不缓存）。
                    await store.put(cache_key, {"status": "gone"}, ttl_s=300)
                    return JSONResponse(status_code=404,
                                        content={"detail": "unknown or expired result id"})
                return _upstream_502(exc.message)
            ttl = 120 if state.get("status") in ("ready", "error") else 3
            await store.put(cache_key, state, ttl_s=ttl)

        status = state.get("status")
        if status == "gone":
            return JSONResponse(status_code=404,
                                content={"detail": "unknown or expired result id"})
        out = {"id": id, "progress": None, "details": None, "preview": None}
        if status == "ready":
            out["status"] = "Ready"
            # 产物持久化：playground media token 分钟级过期，代理链接会随之
            # 失效。MPS/COS 已移除 ⇒ 首次 Ready 时把字节落本地 blob（24h），
            # 由 /v1/flux3-image/results/{token} 代出。
            if not state.get("persisted_url"):
                media = await upstream.fetch_media(state["imageToken"])
                exact = await store.get(f"exact:{id}")
                if exact:
                    if exact.get("w") and exact.get("h"):
                        media = await asyncio.to_thread(
                            _fit_exact, media, int(exact["w"]), int(exact["h"]))
                    if exact.get("mask"):
                        mask_blob = await store.get_blob(f"mask:{id}")
                        canvas_blob = await store.get_blob(f"canvas:{id}")
                        if mask_blob and canvas_blob:
                            media = await asyncio.to_thread(
                                _composite_mask, media, canvas_blob, mask_blob)
                    if exact.get("fmt"):
                        media = await asyncio.to_thread(
                            _encode_media, media, exact["fmt"])
                await store.put_blob(
                    f"bridge_bytes:{state['imageToken']}", media, ttl_s=86400)
                # PUBLIC_BASE 优先：nginx 后面 request.base_url 会是 http，
                # 交给调用方一个 http 链接会在 :80 吃 301（矩阵测试实测）。
                base = PUBLIC_BASE or str(request.base_url).rstrip("/")
                state["persisted_url"] = (
                    f"{base}/v1/flux3-image/results/{state['imageToken']}")
                # 回写缓存：否则每次轮询都会重新下载上游 media（token 未过期前）。
                await store.put(cache_key, state, ttl_s=120)
            out["result"] = {"sample": state["persisted_url"]}
        elif status == "error":
            out["status"] = "Error"
            out["details"] = {"error": state.get("error") or "unknown"}
        else:
            out["status"] = "Pending"
        return JSONResponse(out)

    @app.get("/v1/flux3-image/results/{image_token}")
    async def native_sample(image_token: str):
        blob = await store.get_blob(f"bridge_bytes:{image_token}")
        if blob:
            return Response(content=blob, media_type=_media_type(blob))
        if re.fullmatch(r"[0-9a-f]{32}", image_token):
            # 本服务的 bridge uuid：blob TTL 24h，过期后它不可能是上游 token。
            return JSONResponse(status_code=410,
                                content={"detail": "result expired or not found"})
        try:
            media = await upstream.fetch_media(image_token)
        except upstream.UpstreamError as exc:
            return _upstream_502(exc.message)
        return Response(content=media, media_type=_media_type(media))

    # NOTE: no standalone upscale endpoint. MPS was removed on 2026-12-07;
    # requests above the 2k ceiling are rejected with 422 at submit time.
