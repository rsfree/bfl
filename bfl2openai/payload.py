"""转发前图片规范化：压进上游 body 预算，同时把短边抬到上游硬地板。

两条上游墙，方向相反：

1. **体积上限** —— flux-tools 是 Vercel serverless，请求体上限 ≈4.5MB（实测
   2026-10-14：4MB multipart 可过，5MB 起 413 FUNCTION_PAYLOAD_TOO_LARGE）。
   客户端传来大图（相机原图、4k 截图）在自家 nginx 放行后全数撞死；编辑不需要
   原始分辨率，模型侧反正会重采样，降采样把"必然 413"变成"拿到图"。
2. **尺寸下限** —— 上游对 `images` 每一项校验 ≥256×256，短边不足直接 422
   `Images[N] dimensions must be at least 256x256 pixels`（实测 2026-10-09，
   校验在配费之前，不消耗额度）。官方 openapi 未写这条；客户端传图标、横幅、
   长条图（64×64、2000×120 这类）必然踩中。2026-12-01 生产上就是这么挂的。

**短边地板优先于长边上限**：长边超出降档梯子只是体积风险（还能再走 JPEG），
短边 <256 是确定性的整单失败。所以顺序固定为「先落地板，再谈预算」。

策略：
  1. 短边 ≥256 且 ≤budget：原样（零重编码，只读文件头取尺寸）
  2. 短边 <256：等比放大到短边 256（极端长宽比改居中补透明边，见
     `_FLOOR_MAX_LONG_EDGE`，避免 256×768000 = 196MP 打爆 worker）
  3. 超 budget：PIL 重编码 PNG，长边 2048 → 1536 → 1024 → 768（只降不升）
  4. 仍超：JPEG q=85/75 同梯度（编辑参考图对压缩不敏感）
  5. PIL 不可用或图片无法解码：原样透传（transparent degrade，让上游错误说话）
"""

from __future__ import annotations

import io
import logging

log = logging.getLogger("bfl2openai.payload")

#: 上游 multipart 总预算取 4.0MB（实测上限 4.5MB，留 multipart 开销余量）
UPSTREAM_BODY_BUDGET = 4_000_000
_LONG_EDGE_LADDER = (2048, 1536, 1024, 768)

#: 上游 `images` 每一项的短边地板（实测 2026-10-09，openapi 未记录）。
UPSTREAM_MIN_SIDE = 256

#: 图生图**画布**的面积地板（2026-12-09 线上实测，openapi 未记录）。
#: 与 submit 的 256 短边地板是两回事：小画布能通过 submit，但在**生成阶段**
#: 才 422。实测样本（是否成功按画布面积）：
#:   400×400 = 160k  失败
#:   480×480 = 230k  失败
#:   640×480 = 307k  成功（短边只有 480，所以判据不是短边）
#:   512×512 = 262k  成功
#: ⇒ 阈值落在 (230k, 262k]，取 512² 作为触发与落地的唯一目标：低于它等比
#: 放大到 ≥262k，已知尺寸一个不动（640×480、512×512 都不会进这条路）。
I2I_CANVAS_MIN_AREA = 512 * 512

#: 地板放大的长边上限。超过它说明是极端长条（如 20×60000）：此时放大到
#: 短边 256 会得到 196MP（内存 ≈590MB），改「原分辨率居中补边」，代价只是
#: 画面两侧多出透明带，内容本身不缩放、不裁剪。
_FLOOR_MAX_LONG_EDGE = 16384


def _size_of(data: bytes) -> tuple[int, int] | None:
    """只读文件头拿尺寸；Pillow 缺失或不可解码返回 None。

    `Image.open` 懒加载：返回对象不解码像素，`.size` 只解析头部
    （PNG 的 IHDR / JPEG 的 SOF），快路径代价在亚毫秒级。
    """
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(io.BytesIO(data)) as im:
            return im.size
    except Exception:  # noqa: BLE001 - 坏图交给 decode 阶段统一兜
        return None


def _keep_alpha(im):
    """保留 alpha 的调色板/灰度直接可用；其余（CMYK、16bit…）退 RGB。"""
    if im.mode in ("RGB", "RGBA", "L", "LA"):
        return im
    if im.mode == "P" and "transparency" in im.info:
        return im.convert("RGBA")
    return im.convert("RGB")


def _apply_floor(im, min_side: int = UPSTREAM_MIN_SIDE):
    """短边补到 `min_side`：常规图等比放大，极端长条居中补透明边。"""
    if min(im.size) >= min_side:
        return im
    from PIL import Image

    longest, shortest = max(im.size), min(im.size)
    scale = min_side / shortest
    if longest * scale <= _FLOOR_MAX_LONG_EDGE:
        return im.resize((max(min_side, round(im.width * scale)),
                          max(min_side, round(im.height * scale))),
                         Image.LANCZOS)
    if longest > _FLOOR_MAX_LONG_EDGE:
        shrink = _FLOOR_MAX_LONG_EDGE / longest
        im = im.resize((max(1, round(im.width * shrink)),
                        max(1, round(im.height * shrink))), Image.LANCZOS)
    canvas = Image.new("RGBA",
                       (max(im.width, min_side), max(im.height, min_side)),
                       (0, 0, 0, 0))
    canvas.paste(im.convert("RGBA"),
                 ((canvas.width - im.width) // 2,
                  (canvas.height - im.height) // 2))
    return canvas


def _grow_to_area(im, min_area: int):
    """等比放大到面积 ≥ min_area（调用前短边已经过地板，长边不会失控）。"""
    if im.width * im.height >= min_area:
        return im
    from PIL import Image
    import math

    scale = math.sqrt(min_area / (im.width * im.height))
    return im.resize((max(1, round(im.width * scale)),
                      max(1, round(im.height * scale))), Image.LANCZOS)


def _fit_within(size: tuple[int, int], long_edge_cap: int) -> tuple[int, int] | None:
    """只降不升地压到长边 ≤ cap；会破坏短边地板时返回 None（该档不可用）。"""
    longest = max(size)
    if longest <= long_edge_cap:
        return None
    scale = long_edge_cap / longest
    target = (max(1, round(size[0] * scale)), max(1, round(size[1] * scale)))
    if min(target) < UPSTREAM_MIN_SIDE:
        return None
    return target


def normalize_image(data: bytes,
                    budget: int = UPSTREAM_BODY_BUDGET,
                    min_side: int = UPSTREAM_MIN_SIDE,
                    min_area: int = 0) -> tuple[bytes, str]:
    """返回 (image_bytes, content_type)。降不下来的极端情况原样透传。

    `min_side` 是 submit 阶段的短边地板（256）。
    `min_area` 是**图生图画布**的面积地板（见 I2I_CANVAS_MIN_AREA）：
    低于它等比放大到 ≥min_area，0 = 不启用。
    """
    size = _size_of(data)
    if (size is not None and len(data) <= budget
            and min(size) >= min_side
            and (not min_area or size[0] * size[1] >= min_area)):
        return data, "image/png"
    if size is None:
        # Pillow 不可用 / 坏图：没有尺寸就无法满足地板，只能原样透传
        log.warning("image %.1fMB has no readable size (undecodable or "
                    "Pillow missing); forwarding as-is", len(data) / 1e6)
        return data, "image/png"
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        im.load()
    except Exception:
        log.warning("image %.1fMB reported %dx%d but undecodable; "
                    "forwarding as-is", len(data) / 1e6, *size)
        return data, "image/png"
    if (len(data) <= budget and min(im.size) >= min_side
            and (not min_area or im.width * im.height >= min_area)):
        return data, "image/png"        # 头部与解码一致：仍可零重编码
    popped = _keep_alpha(im)
    floored = _apply_floor(popped, min_side)
    if min_area:
        floored = _grow_to_area(floored, min_area)
    if floored.size != popped.size:
        log.warning("input image %dx%d below upstream floor "
                    "(side>=%d, area>=%d); normalized to %dx%d",
                    im.width, im.height, min_side, min_area, *floored.size)
    resized = floored
    # 候选：先试地板尺寸本身（小图放大后往往直接合法），再逐级降档；
    # `_fit_within` 只降不升，且会破坏地板时返回 None（该档不可用）。
    candidates = [floored.size]
    for long_edge in _LONG_EDGE_LADDER:
        target = _fit_within(floored.size, long_edge)
        if target is not None and target != candidates[-1]:
            candidates.append(target)
    for target in candidates:
        resized = floored if target == floored.size \
            else floored.resize(target, Image.LANCZOS)
        buf = io.BytesIO()
        resized.save(buf, "PNG", optimize=True)
        out = buf.getvalue()
        if len(out) <= budget:
            log.info("normalized %.1fMB -> PNG %dx%d (%.2fMB)",
                     len(data) / 1e6, *resized.size, len(out) / 1e6)
            return out, "image/png"
    flat = resized.convert("RGB") if resized.mode not in ("RGB", "L") else resized
    for quality in (85, 75):
        buf = io.BytesIO()
        flat.save(buf, "JPEG", quality=quality)
        out = buf.getvalue()
        if len(out) <= budget:
            log.info("normalized %.1fMB -> JPEG q%d %dx%d (%.2fMB)",
                     len(data) / 1e6, quality, *flat.size, len(out) / 1e6)
            return out, "image/jpeg"
    return out, "image/jpeg"   # 最后一级也超：交由上游裁决


def normalize_image_joint(main: bytes, refs: list[bytes],
                          main_min_side: int = UPSTREAM_MIN_SIDE,
                          main_min_area: int = 0
                          ) -> tuple[bytes, list[bytes]]:
    """主图 + N 张参考图共享上游 body 预算。

    分配：主图 60%，参考图均分剩余；各图独立走降档梯子。
    预算常量整体下调（multipart 开销按 N 张线性增长，留 25% 余量）。
    `main_min_side` 给图生图的画布用（见 I2I_CANVAS_MIN_SIDE）。
    """
    n = max(1, len(refs))
    total = int(UPSTREAM_BODY_BUDGET * 0.75)          # 3.0MB 实际可用
    main_budget = int(total * 0.6)
    ref_budget = max(300_000, (total - main_budget) // n)
    out_main, _ = normalize_image(main, budget=main_budget,
                                  min_side=main_min_side,
                                  min_area=main_min_area)
    out_refs = [normalize_image(r, budget=ref_budget)[0] for r in refs]
    return out_main, out_refs


def content_type_of(data: bytes) -> str:
    """按魔数判断图片类型（normalize 的 JPEG 兜底需要正确标注部件类型）。"""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    return "image/png"


def fit_body_budget(main: bytes, refs: list[bytes],
                    main_min_side: int = UPSTREAM_MIN_SIDE,
                    main_min_area: int = 0
                    ) -> tuple[bytes, list[bytes]]:
    """主图 + 参考图压进上游 body 预算（两条提交路径共用同一套规则）。

    背景（2026-10-26）：浏览器出口路径当初直接转发原始字节，绕过了这里的
    规范化 —— 11.5MB 的图本可压到 2.76MB，实际吃上游 413。凡是要发到上游
    的字节，都必须先过这一关。短边地板同样在这一关落地（2026-12-01）。

    分配与 normalize_image_joint 一致：主图 60%，参考图均分剩余 25% 余量里
    的部分；无主图时整份预算给参考图（composition 降级语义）。

    `main_min_side` / `main_min_area`：图生图的画布把面积地板传
    `I2I_CANVAS_MIN_AREA`（见常量注释），其余（t2i / composition）不启用。
    """
    refs = [r for r in refs if r]
    if not refs:
        return ((normalize_image(main, min_side=main_min_side,
                                 min_area=main_min_area)[0]
                 if main else b""), [])
    if main:
        main_out, refs_out = normalize_image_joint(
            main, refs, main_min_side=main_min_side,
            main_min_area=main_min_area)
        return main_out, refs_out
    budget = max(300_000, int(UPSTREAM_BODY_BUDGET * 0.75) // max(1, len(refs)))
    return b"", [normalize_image(r, budget=budget)[0] for r in refs]
