"""bfl2openai — OpenAI Images API compatibility layer over flux-tools.bfl.ai
precise editing (reverse-engineered /api/flux3-image/* endpoints).

Exposed endpoints
-----------------
POST /v1/images/edits       image edit (core mapping; supports global prompt,
                            OpenAI mask -> region boxes, and a `boxes`
                            extension param for precise per-region edits)
POST /v1/images/generations text-to-image (upstream is used without an input
                            image, mode="t2i"; unverified — the playground
                            only exposes i2i)
GET  /v1/images/results/{imageToken}   proxy for the generated image bytes
GET  /v1/models             model list (canonical id + aliases)
GET  /healthz

Run:  uvicorn bfl2openai.server:app --host 127.0.0.1 --port 8977
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
from contextlib import asynccontextmanager
import os
from contextvars import ContextVar
import re
import time
from typing import Literal

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response

from . import browser_egress_client
from . import egress_pool
from . import payload
from . import upstream
from . import native
from . import bridging
from . import uploads
from . import async_images
from . import logring
from . import metrics
from . import probe
from . import reqlog
from . import store
from .bridging import (
    image_to_png,
    long_edge_of_size,
    mask_to_boxes,
    normalize_resolution,
    parse_boxes,
    parse_size_dims,
    size_to_aspect_ratio,
    tier_for_long_edge,
)
from .upstream import UpstreamError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("bfl2openai")
#: 面板「运行日志」的数据源（内存环 + Redis 汇总，见 logring.py）
logring.install()

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # 探针在 lifespan 里启动：on_event 已被 FastAPI 标记 deprecated，
    # 而 requirements 是 fastapi>=0.110（会随 pip 升到最新），不能赌它还在。
    probe.start()
    # 槽位→IP 映射定时重建（默认 12h）。多 worker 靠 Redis 同一时间桶抢锁，
    # 只有一个进程真正扫描；关闭用 BFL2OPENAI_POOL_SCAN_ENABLE=0。
    egress_pool.start_scan_scheduler()
    # 入口绑定自检：前置机/节点清单一换，账本里的 slot→IP 就全部失效。
    asyncio.create_task(_watch_entry_binding())
    yield


#: 入口绑定自检状态（见 `_watch_entry_binding`）。挂在 /healthz 上。
_ENTRY_BINDING: dict = {"state": "pending", "checked_at": 0.0}
#: 自检周期（秒）。gost_front 的 nodes 清单被改 = 全池 slot→IP 重排，
#: 半小时内必须能发现，否则只会表现为「配额莫名提前用光」。
ENTRY_CHECK_INTERVAL_S = float(os.environ.get("BFL2OPENAI_ENTRY_CHECK_S", "1800"))


async def _verify_entry_binding() -> dict:
    """比对「账本里 slot N 的 IP」与「实测出口 IP」。

    为什么需要：2090/2091 的选路是 `crc32(用户名) % 节点数`，结果同时取决于
    **前置机**和**节点清单**。两者任一变化，同一个 slot 的出口 IP 就变了，
    而 used/quota 是按 IP 记账的 —— 账面会以为旧 IP 还有额度，真实新 IP
    却在无人计数的情况下被消耗（配额提前穿底）；已加载页面握着的挑战凭据
    也会跨 IP 失效。

    只做观测：不一致写 ERROR 并挂到 /healthz，不阻断请求 —— 让它先被人看见，
    由运维决定重扫还是切回。真正要拦住的是「静默变账」。
    """
    slot_no = int(os.environ.get("BFL2OPENAI_ENTRY_CHECK_SLOT", "1"))
    try:
        slot = await egress_pool.get_slot(slot_no)
        if slot is None or not slot.ip:
            return {"state": "no_table"}
        actual = await egress_pool.probe_slot_ip(slot_no)
        if not actual:
            return {"state": "probe_failed", "expected": slot.ip}
        if actual == slot.ip:
            return {"state": "ok", "expected": slot.ip, "actual": actual}
        log.error(
            "入口绑定不一致：slot %03d 账本=%s 实测=%s。前置机或 "
            "gost_front 的节点清单已被更换 ⇒ 全池 slot→IP 重排，"
            "必须重扫槽位表（POST /panel/api/scan）并清 IP 记账。",
            slot_no, slot.ip, actual)
        return {"state": "mismatch", "expected": slot.ip, "actual": actual}
    except Exception as exc:  # noqa: BLE001 - 自检失败不能影响服务
        return {"state": f"error:{type(exc).__name__}"}


async def _watch_entry_binding() -> None:
    await asyncio.sleep(20)          # 让扫描调度与首发请求先跑
    while True:
        result = await _verify_entry_binding()
        _ENTRY_BINDING.clear()       # 保持同一对象引用，healthz 读的是它
        _ENTRY_BINDING.update(result, checked_at=time.time())
        await asyncio.sleep(ENTRY_CHECK_INTERVAL_S)


app = FastAPI(title="bfl2openai", version="0.2.0", lifespan=_lifespan)
#: 面板「请求记录」：只测耗时/状态，不消费请求体（见 reqlog.py）
reqlog.install(app)
native.register(app)
uploads.register(app)
async_images.register(app)
# 运维面：入口层 nginx 对 /panel 直接 404，只能走 SSH 隧道访问。
from . import panel  # noqa: E402 - 必须在 app 建好之后注册

app.include_router(panel.router)
# 别名前缀：入口 nginx 只拦 /panel/api/，/pq/ 可直达应用
app.include_router(panel.alt_router)

MODEL_ID = os.environ.get("BFL2OPENAI_MODEL", "flux-3.1-image")
API_KEY = os.environ.get("BFL2OPENAI_API_KEY", "")  # optional; empty = auth disabled
UPSTREAM_BASE = os.environ.get("BFL2OPENAI_UPSTREAM", upstream.DEFAULT_BASE)
#: nginx 反代下 request.base_url 是 http；产物 URL 必须用公网 https 基址。
PUBLIC_BASE = os.environ.get("BFL2OPENAI_PUBLIC_BASE", "").rstrip("/")

#: 本服务只实现 FLUX 3.1（image-studio 端点）。所有对外模型名都兜底到它，
#: 默认 speed=fast；只有显式的 quality 名字才走 quality。
UPSTREAM_MODEL = os.environ.get(
    "BFL2OPENAI_UPSTREAM_MODEL", "flux-3-1-image")
DEFAULT_SPEED = os.environ.get("BFL2OPENAI_UPSTREAM_SPEED", "fast")

#: 只换名字、不换模型。保留历史叫法，避免存量渠道 404。
DEFAULT_MODEL_ALIASES = (
    "flux-3.1,flux-3.1-image-quality,"
    "flux-precise-edit,flux-3-image,flux-3,"
    "flux-kontext-max,flux-kontext-pro,flux-3-image-klein"
)

#: 显式 quality 档的名字；其余一律 fast。
QUALITY_MODELS = {"flux-3.1-image-quality"}


def _env_list(name: str, default: str) -> list[str]:
    """逗号分隔的环境变量 → 去空白、去重（忽略大小写）、保留原拼写的列表。"""
    out: list[str] = []
    seen: set[str] = set()
    for chunk in os.environ.get(name, default).replace(";", ",").split(","):
        value = chunk.strip()
        if value and value.lower() not in seen:
            seen.add(value.lower())
            out.append(value)
    return out


MODEL_ALIASES = _env_list("BFL2OPENAI_MODEL_ALIASES", DEFAULT_MODEL_ALIASES)

#: 未登记模型名的处置。默认放行（兜底 3.1 fast）；置 1 则 404。
_MODEL_STRICT = os.environ.get("BFL2OPENAI_MODEL_STRICT", "") == "1"


def model_ids() -> list[str]:
    """对外公布的全部模型名：规范名在前，历史别名去重后跟。"""
    ids = [MODEL_ID]
    seen = {MODEL_ID.lower()}
    for alias in MODEL_ALIASES:
        if alias.lower() not in seen:
            seen.add(alias.lower())
            ids.append(alias)
    return ids


def model_root(mid: str) -> str | None:
    """`/v1/models` 的 root：所有名字都是同一个 3.1 模型的别名。"""
    return None if mid == MODEL_ID else MODEL_ID


def model_route(name: str | None) -> dict:
    """请求里的 `model` → 路由信息（本服务只有 3.1 一个上游）。

    未登记名字默认兜底到 3.1 fast；strict 模式才 404。
    """
    requested = (name or "").strip()
    low = requested.lower()
    alias = None
    known = not requested or low == MODEL_ID.lower()
    if not known:
        for candidate in MODEL_ALIASES:
            if low == candidate.lower():
                alias, known = candidate, True
                break
    return {
        "requested": requested,
        "resolved": MODEL_ID,
        "alias": alias,
        "known": known,
        "denied": bool(requested) and not known and _MODEL_STRICT,
        "upstream": UPSTREAM_MODEL,
        "speed": "quality" if low in QUALITY_MODELS else DEFAULT_SPEED,
    }


def stamp_model(resp: JSONResponse, route: dict) -> JSONResponse:
    """把「请求了什么名字 / 实际跑的是哪个模型」写进响应头。

    别名命中时客户端可据此确认没有落到别的渠道；未登记名字留一条日志，
    用来发现客户端/网关的拼写漂移（不落 prompt，不侵犯客户内容）。
    """
    if route["requested"]:
        resp.headers["X-Bfl-Model-Requested"] = route["requested"][:64]
        resp.headers["X-Bfl-Model-Resolved"] = route["resolved"]
        if not route["known"]:
            log.info("unregistered model %r accepted as %s (lenient mode)",
                     route["requested"][:64], route["resolved"])
    # speed 是实际执行档位。不看这个头，quality 到底有没有生效只能靠耗时猜
    # （2026-12-09 线上实测的盲区）—— 无条件写，和 model 头分开。
    resp.headers["X-Bfl-Speed"] = route["speed"] or DEFAULT_SPEED
    return resp


# ---------------------------------------------------------------- auth


async def check_auth(request: Request) -> None:
    if not API_KEY:
        return
    auth = request.headers.get("authorization", "")
    if auth != f"Bearer {API_KEY}":
        raise HTTPException(
            status_code=401,
            detail={"error": {"message": "Incorrect API key provided.", "type": "invalid_request_error"}},
        )


# ---------------------------------------------------------------- helpers


def _media_type(media: bytes) -> str:
    if media[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if media[:4] == b"RIFF" and media[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def openai_error(status: int, message: str, err_type: str = "invalid_request_error") -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"message": message, "type": err_type}})


def over_2k_error() -> JSONResponse:
    """本服务已移除 MPS：超过 2k 的请求无法满足。

    playground 只有 768sq/1k/1.5k/2k 四档；不静默降级，也不返回 503
    （这不是"服务不可用"，是能力边界）。422 最准确。
    """
    return openai_error(
        422,
        "4K resolution is available on the standard service; "
        "this endpoint supports up to 2K",
        "invalid_request_error",
    )


def upstream_model_fields(model: str, speed: str | None = None) -> dict[str, str]:
    """上游表单里的模型字段。`speed` 只有 3.1 认（fast|quality）。"""
    fields = {"model": model}
    if speed:
        fields["speed"] = speed
    return fields


#: 对外错误文案的唯一来源。上游原文**只进日志**，因为它会泄漏：
#:   - CF ray id（`sin1::mqx5x-…` 直接暴露出口机房区域）
#:   - 上游 Zod 报错的枚举清单（等于把内部契约交出去）
#:   - 内部拓扑（`browser egress 500` / `127.0.0.1:8011`）
#:   - 代理 URL（万一异常信息里带了 user:pass）
_SAFE_ERRORS = {
    "content_policy_violation": "content rejected by upstream policy",
    "rate_limit": "upstream quota exhausted; retry later",
    "upstream_timeout": "upstream timeout; retry later",
    "upstream_unavailable": "upstream temporarily unavailable",
    "upstream_rejected": "upstream rejected the request",
    "invalid_request": "invalid or expired request token; submit a new job",
}

#: 429 响应的 Retry-After 秒数（OpenAI 语义：客户端据此退避）。
#: 上游配额是「当天耗尽」，这里给 60s 而不是 3600 —— 出口池会换 IP/换页，
#: 短期内确有恢复可能；给太大等于让客户端一小时内不再尝试。
_RETRY_AFTER_S = "60"

#: 连续多少个出口 IP 报「今日额度已用完」就判定整池枯竭。
#: 依据：usable/primary < 5% 时换 3 个槽位仍失败的概率 > 95%，
#: 继续换只是把 60s 的失败拖成 210s（2026-11-22 实测 208~216s）。
_DAILY_HITS_LIMIT = 3

#: 日额度早退后的「抢救」次数：只从当天真实出过图（n_ok>0）、本地还有余额
#: 的槽位里挑。2026-11-27 实测：连撞 3 个日额度就早退，但池里 slot 50 仍能
#: 出图（24s）——「多数死、少数活」的尾部被 3 次硬截断丢掉了。
#: 抢救的尝试计入 _SLOT_ATTEMPTS（默认 6），不会回到 2026-11-22 的 210s 长尾；
#: 预算不足 _SCAVENGE_MIN_BUDGET_S 时直接放弃，避免拖过 nginx 300s。
_SCAVENGE_ATTEMPTS = int(os.environ.get("BFL2OPENAI_SCAVENGE_ATTEMPTS", "3"))
_SCAVENGE_MIN_BUDGET_S = float(
    os.environ.get("BFL2OPENAI_SCAVENGE_MIN_BUDGET_S", "20"))

#: 429 语义兜底识别。显式 kind/status 之外，旧版 sidecar 会把上游 429 折叠进
#: 502 的错误文本里（`submit 429: ...`），滚动发布期间必须靠文案兜住。
#: 只参与「→ 429」的判定，绝不参与对外文案。
_RATE_LIMIT_RE = re.compile(
    r"(?:\bHTTP\s*429\b|\bsubmit\s*429\b|\brate[_ -]?limit"
    r"|\bquota\b|\btoo many requests\b)", re.I)

_SECRET_RE = re.compile(r"(?:socks5h?|https?|wss?)://[^@\s/]+@")
#: CF 边缘 ray id（`sin1::mqx5x-1794…`）前缀是机房代码，等于暴露出口区域。
_RAY_RE = re.compile(r"\b[a-z]{3}\d{1,2}::[0-9A-Za-z_-]+")

#: 上游固定文案 → 标准词。日志里保留原文没意义（都是已知分类），
#: 而 `You've used today's 30 free generations` 这类句子会把额度规则写进日志。
#: 正则必须吃到整句尾巴，否则脱敏后仍残留「明天再来」这条规则。
_PHRASE_MAP = (
    (re.compile(r"you'?ve used today'?s \d+ free generations"
                r"(?:[.!\s]*please come back tomorrow)?", re.I),
     "<quota_exhausted>"),
    (re.compile(r"\btoo many requests\b", re.I), "<rate_limited>"),
    (re.compile(r"\baccess denied\b", re.I), "<access_denied>"),
    (re.compile(r"\bcontent moderation\b", re.I), "<moderation_rejected>"),
)

#: 内部 kind → 对外 type。只放行 OpenAI 规范的词汇，
#: 其余一律 api_error（避免 access_denied / composition 这类内部词外泄）。
_PUBLIC_TYPE = {
    "invalid_request_error": "invalid_request_error",
    "content_policy": "content_policy_violation",
    "rate_limit": "rate_limit_error",
}


def _public_type(kind: str) -> str:
    return _PUBLIC_TYPE.get(kind, "api_error")


def _redact(text: str, limit: int = 400) -> str:
    """日志用：清 URL 凭据、CF ray id，并把上游固定文案归一成标准词。

    对外响应不要用它 —— 用 _SAFE_ERRORS 的固定文案。
    """
    s = _SECRET_RE.sub("<redacted>://", str(text))
    s = _RAY_RE.sub("<ray>", s)
    for pat, token in _PHRASE_MAP:
        s = pat.sub(token, s)
    return s[:limit]


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """兜底：未捕获异常一律回 JSON 错误体，而不是纯文本 500。

    Starlette 默认的 500 是 21 字节纯文本 "Internal Server Error"：OpenAI
    客户端按 JSON 解析会得到空 message，把"我们自己的 bug"误判成"网关
    整体不可用"。这里至少给出异常类型，且日志里有完整 traceback。
    """
    log.exception("unhandled error on %s %s", request.method, request.url.path)
    return openai_error(500, f"internal error: {type(exc).__name__}",
                        "server_error")


def wrap_upstream_error(exc: UpstreamError) -> JSONResponse:
    # 内容审核（moderation）是客户端内容问题：422 让调用方明确知道
    # "换内容"而不是"重试"（此前误映射为 502，客户会无效重试且监控失真）。
    if exc.kind == "content_policy":
        # 451 Unavailable For Legal Reasons：内容合规拒绝的 HTTP 标准语义
        log.warning("moderation rejected: %s", _redact(exc.message, 300))
        return openai_error(451, _SAFE_ERRORS["content_policy_violation"],
                            "content_policy_violation")
    # 上游配额 / 限流：对齐 OpenAI 语义回 429 + Retry-After，让客户端退避。
    # 2026-11-17 之前这里一律 502，客户端把"额度耗尽"当"服务故障"持续重试，
    # 一个下午放大出 718 次 504 + 242 次 502。
    if exc.kind == "rate_limit" or (
            exc.kind != "invalid_request_error"
            and _RATE_LIMIT_RE.search(str(exc.message))):
        log.warning("upstream rate limited: %s", _redact(exc.message, 400))
        resp = openai_error(429, _SAFE_ERRORS["rate_limit"], "rate_limit_error")
        resp.headers["Retry-After"] = _RETRY_AFTER_S
        return resp
    if exc.kind == "invalid_request_error":
        # 严格脱敏：上游 token 失效原文含内部标识，只在服务端日志里留原生记录
        log.warning("upstream invalid request: %s", _redact(exc.message, 400))
        return openai_error(400, _SAFE_ERRORS["invalid_request"],
                            "invalid_request_error")
    log.warning("upstream error kind=%s status=502: %s",
                exc.kind, _redact(exc.message))
    return openai_error(502, _SAFE_ERRORS["upstream_unavailable"],
                        _public_type(exc.kind))


def wrap_browser_egress_error(
        exc: browser_egress_client.BrowserEgressError) -> JSONResponse:
    """sidecar 失败 → 客户端有意义的码。

    历史行为：browser_egress_client 抛裸 RuntimeError，run_job 只捕
    UpstreamError / 裸 RuntimeError ⇒ 冒到 ASGI 层变 500 + 21 字节空体。客户端
    拿不到原因，会把"上游暂时不可用"当"服务端崩溃"。生产 2026-10-26
    实测 50 次，其中 34 次真实原因是多图契约 400、10 次是匿名配额 429。

    映射依据：
      - 451：内容审核/合规拒绝（sidecar 已把上游 422 归一成 451）→ 客户换内容
      - 429：上游匿名配额耗尽 → 客户端退避，而不是立刻重试
      - 0  ：传输层（连接/超时）→ 504，语义是"等得到但没等到"
      - 其它：上游契约/内部错误 → 502，重试有意义但不该被当成 4xx
    """
    log.warning("browser egress failure status=%s: %s",
                exc.status, _redact(exc, 400))
    # 429：上游匿名配额 / 边缘限流耗尽 → 客户端退避。
    # 兼容滚动发布期的新旧版本混跑：旧 sidecar 会把上游 429 折叠成 502 的 body，
    # 这里按文案兜底，否则 429 语义会重新丢回 502。
    if exc.status == 429 or (exc.status == 502
                             and _RATE_LIMIT_RE.search(str(exc))):
        resp = openai_error(429, _SAFE_ERRORS["rate_limit"], "rate_limit_error")
        # 整池枯竭时给换日时间（小时级）；其余 429 仍是 60s，因为换 IP
        # 短期内确有恢复可能。
        resp.headers["Retry-After"] = str(
            getattr(exc, "retry_after", None) or _RETRY_AFTER_S)
        return resp
    if exc.status == 403 and "4K resolution" in str(exc):
        return openai_error(
            422,
            "4K resolution is available on the standard service; "
            "this endpoint supports up to 2K",
            "invalid_request_error")
    if exc.status == 451:
        return openai_error(451, _SAFE_ERRORS["content_policy_violation"],
                            "content_policy_violation")
    if exc.status == 422 and "moderation" in str(exc):
        # 上游用 422 同时表达「审核拒绝」和「参数不合法」两种语义，判据在
        # body 的 code=moderation / moderationKind（2026-12-09 15:05 线上
        # 12 连发全是前者）。这一条必须排在下面的参数分支前面，滚动发布
        # 期旧 sidecar 仍可能把 422 原样送来。
        return openai_error(451, _SAFE_ERRORS["content_policy_violation"],
                            "content_policy_violation")
    if exc.status == 422:
        # 上游参数/档位校验失败。已知两种成因，都是客户端可修的输入问题：
        #   1. `images` 某项短边 <256px（submit 阶段就拒）；
        #   2. 图生图的画布短边 <512px —— submit 收下，生成阶段才 422
        #      （2026-12-09 实测：400px 必错，512px 起正常，openapi 未记录）。
        # 重试无用，502 只会让客户端无限重试并算成"网关故障"。
        return openai_error(
            400,
            "upstream rejected the request parameters; for image editing the "
            "input's short edge must be at least 512px (256px passes upload "
            "but fails generation), and the size tier must fit the input",
            "invalid_request_error")
    if exc.status == 413 or "413" in str(exc) \
            or "Request Entity Too Large" in str(exc):
        # 上游 body 上限：重试无用，必须让调用方缩图（此前笼统报 502，
        # 客户端会当成服务故障无限重试）。
        return openai_error(413, "payload too large for upstream; "
                                 "downscale the input images", "invalid_request_error")
    if exc.status == 503:
        # sidecar 明确说"现在不可用"（rebind 超时 / 熔断）：503 比 502 准确，
        # 且 Retry-After 让客户端有序退避，而不是立刻再打一轮。
        resp = openai_error(503, _SAFE_ERRORS["upstream_unavailable"], "api_error")
        resp.headers["Retry-After"] = "10"
        return resp
    if exc.status == 0:
        resp = openai_error(504, _SAFE_ERRORS["upstream_timeout"],
                            "api_error")
        resp.headers["Retry-After"] = "10"
        return resp
    return openai_error(502, _SAFE_ERRORS["upstream_unavailable"],
                        "api_error")


def coerce_n(value) -> int:
    """`n` 容错：解析不出来就**静默按 1**，不把类型错误漏成 500。

    2026-12-09 线上实测 `n:"abc"`（以及 list/dict 这类 JSON 值）会让
    `int()` 抛 ValueError/TypeError，客户端拿到 `500 internal error`。
    调用方参数写错不是服务故障，口径定为「静默为 1」（用户 2026-12-09 定）；
    解析成功的值照旧交给 `max(1, min(n, 4))` 收敛。
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return 1


def _apply_requested_size(media: bytes,
                          requested: tuple[int, int] | None
                          ) -> tuple[bytes, tuple[int, int] | None, str]:
    """把产物像素拉齐到客户端 `size`，并给出「兑现方式」。

    上游只有「档位 + 比例」两个旋钮，`size` 只是意图：
      - t2i `1920x1080` 落 1.5k，实际出 1536×864；
      - i2i 保画布，档位只当上限（512/640 的输入原样返回，`size` 完全不放大）。
    OpenAI 客户端按 `size` 预期像素，所以最后一公里由我们自己补：

      比例一致（±2%）→ LANCZOS 重采样到精确像素，applied="resampled"
      比例不一致     → **不裁不补**（改构图比丢像素更糟），applied="ratio_only"

    返回 (bytes, 真实宽高, applied)。PIL 不可用或解码失败时原样返回，
    applied 留 "native"（宁可少做一步，不能把图弄坏）。
    """
    if not requested:
        return media, None, "native"
    try:
        from PIL import Image

        im = Image.open(io.BytesIO(media))
        im.load()
        w, h = im.size
        if (w, h) == tuple(requested):
            return media, (w, h), "native"
        target_w, target_h = requested
        src_ratio, tgt_ratio = w / h, target_w / target_h
        if abs(src_ratio - tgt_ratio) > 0.02 * max(src_ratio, tgt_ratio):
            return media, (w, h), "ratio_only"
        resized = im.convert("RGB") if im.mode not in ("RGB", "RGBA", "L") \
            else im
        resized = resized.resize((target_w, target_h), Image.LANCZOS)
        buf = io.BytesIO()
        if media[:3] == b"\xff\xd8\xff":
            resized.convert("RGB").save(buf, "JPEG", quality=95)
        else:
            resized.save(buf, "PNG", optimize=True)
        log.info("requested size honoured by resampling %dx%d -> %dx%d",
                 w, h, target_w, target_h)
        return buf.getvalue(), (target_w, target_h), "resampled"
    except Exception as exc:  # noqa: BLE001 - 重采样只是锦上添花
        log.warning("requested-size resample skipped (%s)", exc)
        return media, None, "native"


def _parse_long_side(size: str | None) -> int | None:
    """`size` 的长边像素，None 表示比例写法/垃圾值。

    两种写法都认（bridging.long_edge_of_size）：像素写法 "1536x1024"（分隔符
    x / × / *，与宽高比解析共用一套，否则 "1536×1024" 会「比例对了但长边丢了」），
    以及上游 UI 的档位标签 "2K"/"1K"/"1.5K" —— 后者若落到 None，请求会静默
    降级到默认 1.5k 档。
    """
    return long_edge_of_size(size)


#: 超过 2k 的写法：保留原有能力边界错误（over_2k_error），不当参数错误。
_OVER_2K_RESOLUTIONS = frozenset({"4k", "8k", "4mp", "8mp", "12mp", "16mp",
                                  "qhd", "uhd"})


def _gate_resolution(raw: object) -> tuple[str | None, JSONResponse | None]:
    """OpenAI 门的显式 `resolution`：别名归一化 + 白名单校验。

    归一化把 UI 标签（"768"/"2K"）和官方面积写法（1MP/2MP）收敛到 line 值，
    否则 "768" 会原样透传给 sidecar/上游 —— 错误要么晚到（上游 5xx），要么
    静默换档。未知值直接 422，和 response_format 的处理口径一致。
    返回 (档位, 错误响应)；未给值返回 (None, None)，由调用方按 size 反推。
    """
    if raw is None:
        return None, None
    token = str(raw).strip().lower()
    if not token:
        return None, None
    if token == "auto":
        # 上游的 auto 在本门没有像素含义：等同「没给档位」，按 size 反推/
        # 落默认 1.5k，避免把 auto 原样透传给不清楚它的 sidecar。
        return None, None
    if token in _OVER_2K_RESOLUTIONS:
        return token, None            # 交给 over_2k_error() 统一回 422
    tier = normalize_resolution(token)
    if tier is None:
        return None, openai_error(
            422,
            "resolution must be one of 768, 1k, 1.5k, 2k",
            "invalid_request_error",
        )
    return tier, None


#: Anonymous generation tops out at the 2k tier (long edge 2048).
#: MPS removed: anything beyond 2048 is rejected with 422.
GEN_LONG_EDGE = 2048

#: 审核诊断采样开关（默认关）。开时审核拒绝会记录 prompt 前 100 字符，
#: 用于定位高频违规词；采样期结束务必关掉（客户内容不落日志是默认原则）。
_MODERATION_DIAG = os.environ.get("BFL2OPENAI_MODERATION_DIAG", "") == "1"

#: 浏览器优先：上游指纹封禁期间（curl_cffi 恒 403 + 代理重试白耗 2-3 分钟），
#: 置 1 时直接走 browser_egress sidecar，跳过 curl_cffi 尝试链。
_BROWSER_PRIMARY = os.environ.get("BFL2OPENAI_BROWSER_PRIMARY", "") == "1"

#: 参考图分支策略（2026-11-16 官网抓包新增第二条分支；2026-11-17 起默认走新版）：
#:   "single"（默认）-> reference(单数) 文件部件 + references 退化成 id 数组 + i2i
#:                 = 官网 precise-editing 分支，canvas 作为 image 部件受保护。
#:                   **实测保真度比 composition 好约 10 倍**（墙面偏差 89→8.7），
#:                   且模糊 prompt 下不会丢物体（composition 会整幅重画成别的东西）。
#:   "multi"      -> references(复数) 文件部件 + t2i + canvas 并入 refs[0]
#:                 = 旧 composition 语义，保留作回退开关。
#: 两条都保留：single 被上游拒绝(400/422)时自动降级 multi（见 _run_job_impl）。
REF_BRANCH = os.environ.get("BFL2OPENAI_REF_BRANCH", "single")


# ---- images 门幂等（2026-11-09）------------------------------------------
# 背景：到机房 64.178.99.0/24 的 TCP 握手丢包 20–58%（实测），客户端超时
# 重试是常态。`/v1/images/generations` 是同步长请求（18–45s），没有幂等时
# 每次重试都会**真的再生成一遍**：白烧上游额度、白等一遍，两次结果还不一样。
# 这里用「参数指纹 + 单飞（singleflight）+ 结果短缓存」把重试变成廉价操作：
# 同指纹的第二个请求等第一个的结果，而不是另起炉灶。
# 边界：只能兜住「请求到了、响应没回来」；SYN 阶段就丢的请求服务端根本
# 收不到，那种只能靠客户端重试再打进来 —— 但那时重试也安全了。
_IDEM_TTL_S = int(os.environ.get("BFL2OPENAI_IDEM_TTL_S") or 900)
#: 451（内容审核拒绝）负缓存 TTL。同内容重提必然继续被拒，缓存下来
#: 直接秒回，省掉一次 10–20s 的浏览器页面占用。0 = 关闭。
_NEG_TTL_S = int(os.environ.get("BFL2OPENAI_NEG_TTL_S") or 1800)
_IDEM_LOCK_TTL_S = int(os.environ.get("BFL2OPENAI_IDEM_LOCK_TTL_S") or 900)
_IDEM_WAIT_S = float(os.environ.get("BFL2OPENAI_IDEM_WAIT_S") or 240)
#: 结果超过此体积不落 Redis：缓存会挤占任务状态空间。
#: 3MB 是旧值，而 2k b64 单图中位 **7.7MB**（2026-11-13 线上实测 n=244）——
#: 最常见的成功响应恰好落在缓存之外，幂等对它们完全失效，客户端每次重试都
#: 重新生成一张、白烧上游配额。这里放宽到 12MB（覆盖 p90），并用
#: `_IDEM_BIG_TTL_S` 给大体积结果一个很短的 TTL：Redis 的
#: maxmemory-policy=volatile-ttl 优先淘汰 TTL 最短的键，大图缓存会先于
#: `bridge:*`（TTL 1800/3600）被淘汰，不会把任务状态挤掉。
_IDEM_MAX_CACHE_BYTES = int(
    os.environ.get("BFL2OPENAI_IDEM_MAX_CACHE_BYTES") or 12_000_000)
#: 大体积结果的缓存寿命（秒）。幂等窗口只需覆盖「客户端重试间隔」，
#: 留 15 分钟没有收益，只会长期占着每条 7~12MB 的内存。
_IDEM_BIG_TTL_S = int(os.environ.get("BFL2OPENAI_IDEM_BIG_TTL_S") or 180)
_IDEM_BIG_BYTES = 3_000_000
#: 锁心跳：leader 执行期间每 N 秒刷新一次锁的 ts。
#: 没有心跳时，进程被重启（发版 / OOM / worker 回收）会在 Redis 里留下一条
#: 活到 TTL 结束的「僵尸锁」：后续同指纹请求只能干等到 `_IDEM_WAIT_S` 再收
#: 504，而那个任务其实早就没人跑了。2026-11-13 03:14 发版后 a107942e 就是
#: 这么卡了 240 秒。
_IDEM_HEARTBEAT_S = float(os.environ.get("BFL2OPENAI_IDEM_HEARTBEAT_S") or 5)
#: 锁上的心跳超过这个秒数没更新 ⇒ 认定 leader 已死，follower 可以抢锁重跑。
#: 必须明显大于心跳间隔（丢一两次心跳不算死），又必须小于客户端超时。
_IDEM_STALE_S = float(os.environ.get("BFL2OPENAI_IDEM_STALE_S") or 30)


def _fp_feed(h, val) -> None:
    """把任意嵌套结构稳定地喂进 sha256（bytes 原样，其余取 repr）。"""
    if isinstance(val, bytes):
        h.update(b"b" + str(len(val)).encode() + b":")
        h.update(val)
    elif isinstance(val, (list, tuple)):
        h.update(b"l" + str(len(val)).encode() + b":")
        for item in val:
            _fp_feed(h, item)
    elif isinstance(val, dict):
        h.update(b"d" + str(len(val)).encode() + b":")
        for key in sorted(val, key=str):
            h.update(str(key).encode())
            _fp_feed(h, val[key])
    else:
        h.update(repr(val).encode())


def job_fingerprint(**parts) -> str:
    h = hashlib.sha256()
    for key in sorted(parts):
        h.update(key.encode())
        _fp_feed(h, parts[key])
    return h.hexdigest()[:32]


async def _idem_heartbeat(lock_key: str) -> None:
    """执行期间定期刷新锁的 ts，让 follower 能区分「还在跑」和「人都没了」。"""
    while True:
        await asyncio.sleep(_IDEM_HEARTBEAT_S)
        try:
            await store.put(lock_key, {"ts": time.time()}, _IDEM_LOCK_TTL_S)
        except Exception:  # noqa: BLE001 - 心跳失败不该打断生成
            return


async def _idem_lock_alive(lock_key: str) -> bool:
    """锁还在、且心跳没有过期。过期 = leader 进程已经不在了（僵尸锁）。"""
    doc = await store.get(lock_key)
    if doc is None:
        return False
    try:
        ts = float((doc or {}).get("ts") or 0)
    except (TypeError, ValueError):
        return True          # 结构不认识就当成活的，宁可等也别抢
    if ts and time.time() - ts > _IDEM_STALE_S:
        log.warning("idem lock stale (%.0fs without heartbeat), stealing",
                    time.time() - ts)
        try:
            await store.drop(lock_key)
        except Exception:  # noqa: BLE001
            pass
        return False
    return True


async def _idem_run(fp: str, produce, weight: int = 1) -> JSONResponse:
    """同指纹请求单飞：第一个执行并缓存，其余等它的结果。

    `produce` 只在拿到锁的进程里执行一次。锁用 SET NX 保证跨 worker 唯一；
    异常路径一定释放，避免一次失败把后续重试全卡死在 504 上。

    🔴 等不到结果时**不能直接 504**：锁消失（leader 抛错 / 被回收 / 超时退出）
    而没有缓存，说明这笔活现在没人干，follower 必须接管重跑。旧实现一 break
    就返回 504，等于把 leader 的一次失败放大成「所有并发重试全部 504」，
    客户端再重试又生成一轮（2026-11-12 18:34–19:02 的 40 次 504 全走这条
    路径：报文 107 字节、与 `idem wait timeout` 日志逐秒对齐，且同期
    `browser egress status=0` 计数为 0，证明上游根本没超时）。
    """
    done_key = f"idem_done:{fp}"
    neg_key = f"idem_neg:{fp}"
    lock_key = f"idem:{fp}"

    # 两轮：第一轮可能是 follower，第二轮（接管）才有机会真正执行 produce。
    for _ in (1, 2):
        cached = await store.get(done_key)
        if cached is not None:
            log.info("idem replay fp=%s", fp[:8])
            resp = JSONResponse(cached)
            resp.headers["X-Bfl-Idempotent"] = "replay"
            return resp

        # 负缓存：同指纹已被上游内容审核拒绝且还在 TTL 内 → 秒回 451。
        # 放在抢锁之前，follower 也能命中（否则 leader 拒了，follower 会接管重跑）。
        if _NEG_TTL_S > 0:
            neg = await store.get(neg_key)
            if neg is not None:
                log.info("idem negative hit fp=%s", fp[:8])
                resp = JSONResponse(neg.get("body") or {},
                                    status_code=int(neg.get("status") or 451))
                resp.headers["X-Bfl-Idempotent"] = "negative"
                return resp

        if await store.set_nx(lock_key, {"ts": time.time()}, _IDEM_LOCK_TTL_S):
            hb = asyncio.create_task(_idem_heartbeat(lock_key))
            try:
                # 闸门只罩住真正干活的 leader：follower 在等结果，不占容量；
                # 被拒的请求也不该留下幂等缓存（只缓存 451/200）。
                async with metrics.admit(weight) as ok:
                    if not ok:
                        log.warning("ingress gate full limit=%d weight=%d",
                                    metrics.GATE_LIMIT, weight)
                        resp = openai_error(
                            429, "server busy; retry shortly",
                            "rate_limit_error")
                        resp.headers["Retry-After"] = "5"
                        return resp
                    resp = await produce()
                raw = bytes(resp.body)
                if resp.status_code == 451 and _NEG_TTL_S > 0:
                    # 只缓存 451：内容审核是内容属性，同内容重提必然再拒；
                    # 429/500/504 是环境状态，缓存会把瞬时故障固化成"永久失败"。
                    try:
                        await store.put(neg_key,
                                        {"status": 451, "body": json.loads(raw)},
                                        _NEG_TTL_S)
                        log.info("idem negative cached fp=%s ttl=%d",
                                 fp[:8], _NEG_TTL_S)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("idem negative cache skipped fp=%s: %s",
                                    fp[:8], exc)
                if resp.status_code == 200 and len(raw) <= _IDEM_MAX_CACHE_BYTES:
                    ttl = _IDEM_BIG_TTL_S if len(raw) > _IDEM_BIG_BYTES else _IDEM_TTL_S
                    try:
                        await store.put(done_key, json.loads(raw), ttl)
                        log.info("idem cached fp=%s bytes=%d ttl=%d",
                                 fp[:8], len(raw), ttl)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("idem cache skipped fp=%s: %s", fp[:8], exc)
                return resp
            finally:
                hb.cancel()
                await store.drop(lock_key)

        deadline = time.time() + _IDEM_WAIT_S
        log.info("idem wait fp=%s (identical job in flight)", fp[:8])
        while time.time() < deadline:
            await asyncio.sleep(1.0)
            cached = await store.get(done_key)
            if cached is not None:
                log.info("idem replay-after-wait fp=%s", fp[:8])
                resp = JSONResponse(cached)
                resp.headers["X-Bfl-Idempotent"] = "replay"
                return resp
            if _NEG_TTL_S > 0:
                neg = await store.get(neg_key)
                if neg is not None:
                    log.info("idem negative-after-wait fp=%s", fp[:8])
                    resp = JSONResponse(neg.get("body") or {},
                                        status_code=int(neg.get("status") or 451))
                    resp.headers["X-Bfl-Idempotent"] = "negative"
                    return resp
            if not await _idem_lock_alive(lock_key):
                break
        else:
            # 锁一直在，说明 leader 确实还在跑：这次是「等不到」而非「没人干」
            log.warning("idem wait timeout fp=%s (leader still running)", fp[:8])
            await metrics.bump("idem_wait_timeout")
            resp = openai_error(
                504,
                "an identical generation is still in flight; retry in a few seconds",
                "timeout")
            resp.headers["Retry-After"] = "3"
            return resp

        # 走到这里 = 锁已消失但没缓存：leader 失败/退出，接管重跑
        log.warning("idem leader gone without result fp=%s, taking over", fp[:8])

    # 两轮都被抢走（极端并发）：让客户端退避重试，别继续压
    await metrics.bump("idem_slot_busy")
    resp = openai_error(504, "generation slot busy; retry shortly", "timeout")
    resp.headers["Retry-After"] = "2"
    return resp


#: 单个请求最多换几个槽位。429 只说明**该出口**这次不行（可能是日额度，
#: 也可能只是被细粒度频控打中），换一个继续。
#:
#: 原值 3 太浅：`acquire()` 在并发下会把多个请求指向同一批候选，抢不到
#: 租约的请求 3 次就耗尽，于是**池里还有 234 个空闲槽**时依然给客户端回 429
#: （2026-11-18 实测每分钟 8 次 "all exit slots exhausted"）。加深到 6 后，
#: 只有真正无槽可换才会失败。
_SLOT_ATTEMPTS = int(os.environ.get("BFL2OPENAI_SLOT_ATTEMPTS", "6"))

#: 单笔请求的墙钟预算（秒）。必须小于 nginx 的 proxy_read_timeout（300s）与
#: gunicorn 的 timeout（300s）：超了就不是「返回 504」，而是 nginx 回 HTML
#: 504 或 gunicorn 直接杀 worker —— 后者会丢掉在途任务，还会留下僵尸锁。
#: 2026-11-21 故障窗口里 p90 305s 的请求全部走了这条最坏路径。
_JOB_BUDGET_S = float(os.environ.get("BFL2OPENAI_JOB_BUDGET_S", "240"))

#: 瞬态错误（rebind 超时 / sidecar 500 / 传输超时）换槽重试的次数。
#: 与 _SLOT_ATTEMPTS 分开：429/403 的换槽是毫秒级，瞬态重试每次可能要
#: 花掉几十秒，必须单独设上限并受 deadline 约束。
_TRANSIENT_ATTEMPTS = int(os.environ.get("BFL2OPENAI_TRANSIENT_ATTEMPTS", "2"))
#: 剩余预算低于这个值就不再发起瞬态重试（一次冷页面重建都不够）。
_TRANSIENT_MIN_S = float(os.environ.get("BFL2OPENAI_TRANSIENT_MIN_S", "45"))

#: 请求级出口开关（灰度用）。`X-Bfl-Egress: pool` 强制走槽位，`legacy`
#: 强制走 2088。不带头时按环境变量决定 —— 这样可以在真实流量的同时验证
#: 新链路，不必为了测试把全站切过去。
_EGRESS_MODE: ContextVar[str] = ContextVar("bfl_egress_mode", default="")


@app.middleware("http")
async def _egress_mode_mw(request: Request, call_next):
    tok = _EGRESS_MODE.set(
        request.headers.get("x-bfl-egress", "").strip().lower())
    try:
        return await call_next(request)
    finally:
        _EGRESS_MODE.reset(tok)


#: 进程内黏性槽位：同一个 worker 反复用同一个出口，直到它没额度。
#: 为什么黏：换槽位就要重建 context，而 Vercel 挑战只对"活了一会儿的页面"
#: 放行。实测每次请求都换槽 → 延迟 31~98s；黏住之后页面是热的。
#: 代价：并发出口数 ≈ worker 数（6），但每个槽位仍按额度轮转，总吞吐不变。
_STICKY: dict[str, int] = {"slot": 0}


#: 与侧车同名的预绑定槽位：这些槽位在启动时已经被绑到页面上，优先用它们
#: 能直接跳过 context 重建（每次约 2s）。两边必须完全一致，否则绑了用不上。
_PREBIND: list[int] = [int(x) for x in
                       os.environ.get("BFL2OPENAI_POOL_PREBIND", "").split(",")
                       if x.strip().isdigit()]


#: 单槽位并发上限。实测单个 IP 只要约 3.5 发/分钟就会被 Vercel 边缘限速，
#: 而一次生成约 20s ⇒ 一个 IP 同时只该跑 1 个请求。
#: 并发要靠**摊到不同 IP** 拿到，不是靠一个 IP 硬扛。
_SLOT_CAP = int(os.environ.get("BFL2OPENAI_SLOT_INFLIGHT", "1"))

#: 黏性槽位最多被连续占用多少次，超过就主动让位。
#: 没有这个上限时，6 个 worker 各黏一个 IP，595 个出口里只有个位数在被
#: 反复使用 —— 它们先打满、先被 429，其余 550 个整天空闲（2026-11-24：
#: 566 个 IP 被判死时平均只出过 7 张图）。取 8 的依据：595 × 8 = 4760，
#: 覆盖单日约 6600 次提交的 72%，每个 IP 都能轮到，而单 IP 的 rebind
#: 成本被摊到 1/8（prep 中位 58s ÷ 8 ≈ 7s/次）。
_STICKY_MAX_USED = int(os.environ.get("BFL2OPENAI_STICKY_MAX_USED", "8"))
_INFLIGHT: dict[int, int] = {}

#: 每个 worker 从预绑定列表的不同位置起扫。不这么做的话 6 个 worker 会全部
#: 从第一个元素开始，集体压在同一 IP 上（实测 6 并发即触发边缘限速）。
_OFFSET = (os.getpid() + int(os.environ.get("BFL2OPENAI_SLOT_OFFSET", "0"))) % 997


def _take(n: int) -> None:
    _INFLIGHT[n] = _INFLIGHT.get(n, 0) + 1


def _release(n: int) -> None:
    v = _INFLIGHT.get(n, 0) - 1
    if v <= 0:
        _INFLIGHT.pop(n, None)
    else:
        _INFLIGHT[n] = v


def _has_room(n: int) -> bool:
    """进程内快速预筛（只用于跳过明显满载的槽位，真正的判定靠租约）。"""
    return _INFLIGHT.get(n, 0) < _SLOT_CAP


def _spaced(s, now: float | None = None) -> bool:
    """该出口距上次成功是否已过最小间隔（摊薄细粒度频控用）。

    只对**定点复用**（黏性槽位、预绑定槽位）生效：`acquire()` 内部已按同一
    规则过滤，但 sticky 会绕过它、反复选中同一个 IP —— 那正是短窗限流的
    直接成因（单 IP 超约 3.5 发/分钟即被边缘限速）。
    """
    gap = egress_pool.MIN_GAP_S
    if gap <= 0:
        return True
    return (time.time() if now is None else now) - s.last_used >= gap


async def _next_slot(exclude: set[int], prefer_proven: bool = False):
    if prefer_proven:
        # 抢救模式：只挑「当天真实出过图（n_ok>0）+ 本地还有余额」的槽位。
        # 这类槽位少，但命中率远高于随机轮转 —— 2026-11-27 实测随机 3 次
        # 全撞日额度，而账本里仍有 slot 50 可用（24s 出图）。
        # 不写 _STICKY：这类槽位接近当日上限，黏住只会更快撞墙。
        ex = set(exclude)
        for _ in range(2):
            cands = await egress_pool.acquire_many(
                12, exclude=ex, prefer_proven=True)
            if not cands:
                return None
            for s in cands:
                if _has_room(s.slot) \
                        and await egress_pool.try_lease(s.slot, _SLOT_CAP):
                    _take(s.slot)
                    return s
                ex.add(s.slot)
        return None

    # 1) 当前黏住的槽位（前提是还有并发余量）
    cur = _STICKY["slot"]
    if cur and cur not in exclude and _has_room(cur):
        s = await egress_pool.get_slot(cur)
        # 黏性不是无限的：用够 _STICKY_MAX_USED 次就让位给池子里最久没用的
        # 那个，否则少数 IP 会被长期占住、先耗尽，均摊形同虚设。
        if s is not None and s.available() and s.used < _STICKY_MAX_USED \
                and _spaced(s) \
                and await egress_pool.try_lease(s.slot, _SLOT_CAP):
            _take(s.slot)
            return s

    # 2) 预绑定槽位：从本 worker 专属的偏移开始，避免惊群
    order = _PREBIND[_OFFSET % len(_PREBIND):] + _PREBIND[:_OFFSET % len(_PREBIND)]         if _PREBIND else []
    for n in order:
        if n in exclude or not _has_room(n):
            continue
        s = await egress_pool.get_slot(n)
        if s is not None and s.available() \
                and s.used < _STICKY_MAX_USED and _spaced(s) \
                and await egress_pool.try_lease(s.slot, _SLOT_CAP):
            _STICKY["slot"] = n
            _take(s.slot)
            return s

    # 3) 正常轮转：一次快照取一批候选，本地逐个试租约。
    #    原实现一次只给一个候选、抢不到就再全量扫一遍 588 个 key，
    #    20 并发下实测 14 个请求拿不到槽（池里其实还有 233 个可用）。
    ex = set(exclude)
    for _ in range(2):
        cands = await egress_pool.acquire_many(12, exclude=ex)
        if not cands:
            break
        for s in cands:
            if _has_room(s.slot) and await egress_pool.try_lease(s.slot, _SLOT_CAP):
                _STICKY["slot"] = s.slot
                _take(s.slot)
                return s
            ex.add(s.slot)
    return None


#: 上游「当日额度耗尽」的报文特征。只有命中这些才算当天废掉，
#: 其余 429 一律按短窗限流处理（歇 90s 再试）。
_DAILY_QUOTA_HINTS = ("free generation", "come back tomorrow", "today's 30")


def _is_daily_quota(exc) -> bool:
    text = str(exc).lower()
    return any(h in text for h in _DAILY_QUOTA_HINTS)


def _seconds_until_reset() -> int:
    """距换日的秒数，用作 429 的 Retry-After。"""
    try:
        left = egress_pool.next_reset_at() - time.time()
    except Exception:  # noqa: BLE001 - 时区配置错误不该挡住错误响应
        return 3600
    return max(60, int(left))


def _daily_quota_error(daily_hits: int) -> browser_egress_client.BrowserEgressError:
    """整池日额度耗尽的统一错误（带换日 Retry-After）。"""
    return browser_egress_client.BrowserEgressError(
        f"daily quota exhausted on {daily_hits} sampled exit ips",
        429, retry_after=_seconds_until_reset())


async def _give_up_daily(daily_hits: int, *, confirmed: bool = True) -> None:
    """确认枯竭后统一收手：先打全局挡板，再抛带换日 Retry-After 的 429。

    挡板的意义是把「已经验证过的事实」共享给同批并发请求 —— 否则每个
    在途请求都要自己重跑 6 次换槽（约 150s）才得出同一个结论。

    `confirmed=False` 用于「候选池本来就小于阈值」的边角情形（单测里只有
    两个槽，撞 2 个就已无槽可换）：此时虽然要收手，但不足以断定整池枯竭，
    不能打挡板 —— 否则会抢在 `note_429` 的三次确认之前，把后续请求全挡掉，
    反而让槽位永远拿不到「已耗尽」的记账。
    """
    if confirmed:
        await egress_pool.mark_exhausted()
    raise _daily_quota_error(daily_hits)


async def _browser_generate(*, deadline: float | None = None, **kwargs) -> bytes:
    """经侧车生成，并**把成败记到出口 IP 头上**。

    未配置 2090 池时完全走原路径（2088 轮换），行为与历史一致 —— 这是
    上线时的安全阀：env 不配就不改变任何现有行为。

    配了 env 但**还没扫描**时同样走原路径：此时索引为空，按槽位调度会
    把所有请求判成"池子耗尽"并回 429。宁可退回旧行为，也不能因为部署
    顺序把整站打挂。

    错误处置：
      * 429 / 403 —— 换槽（该 IP 今天/这一刻不行）。次数走 _SLOT_ATTEMPTS。
      * 503 rebind / 500 页面超时 / 0 传输超时 —— 换槽 + 受墙钟预算约束。
        这三类在 2026-11-21 的故障窗口里占了全部 5xx：sidecar 在高负载下
        重建链路超时，旧实现直接上行成 502/504，客户端重试又放大一轮。
      * 451 / 413 / 502 契约错误 —— 立即上行，重试只会重复同一个结果。
    """
    mode = _EGRESS_MODE.get()
    if mode == "legacy":
        use_pool = False
    elif mode == "pool":
        use_pool = await egress_pool.ready()
    else:
        use_pool = egress_pool.configured() and await egress_pool.ready()

    now = time.monotonic()
    if deadline is None:
        deadline = now + _JOB_BUDGET_S
    if not use_pool:
        return await browser_egress_client.generate(deadline=deadline, **kwargs)

    # 整池枯竭挡板：同批请求里已经有一个用 6 次换槽证明了「抽到的都在日额度
    # 上」，后来的没必要各自再付 ~150s。窗口内只放极少量请求去试探恢复。
    if await egress_pool.exhausted_left() > 0:
        if not await egress_pool.take_probe_token():
            await metrics.bump("exhausted_fastfail")
            raise browser_egress_client.BrowserEgressError(
                "pool exhausted (cached verdict, probing)",
                429, retry_after=egress_pool.EXHAUST_WINDOW_S)

    tried: set[int] = set()
    last: browser_egress_client.BrowserEgressError | None = None
    transient_left = _TRANSIENT_ATTEMPTS
    transient_failed = False
    # 本轮连续撞到「今日额度已用完」的 IP 数：用于尽早收手，别烧满预算。
    daily_hits = 0
    # 日额度早退后的抢救模式：只从 proven 槽位里挑，尝试次数计入总上限。
    scavenge = False
    scavenge_left = 0
    for _ in range(_SLOT_ATTEMPTS):
        # 预算见底：再换槽也只是把请求拖到 nginx 300s，不如带着真实原因收手。
        if last is not None and time.monotonic() + _TRANSIENT_MIN_S > deadline:
            break
        slot = await _next_slot(tried, prefer_proven=scavenge)
        if slot is None:
            if daily_hits:
                # 正常轮转已经证明「随机抽到的都在日额度上」；proven 槽位
                # 也没有可用的，才认定整池真的枯竭。
                await metrics.bump("daily_quota_exhausted")
                log.warning("no proven slot left after %d daily hits "
                            "(tried=%d inflight=%d)",
                            daily_hits, len(tried), len(_INFLIGHT))
                await _give_up_daily(
                    daily_hits, confirmed=daily_hits >= _DAILY_HITS_LIMIT)
            # 全部槽位额度耗尽/冷却中：429 比 502 更接近真相。
            # 带上 tried/inflight，才能区分"池子真的空了"与"并发把候选抢光了"
            # ——这两者在旧日志里长得一模一样。
            log.warning("no slot available (tried=%d inflight=%d)",
                        len(tried), len(_INFLIGHT))
            await metrics.bump("slots_exhausted")
            raise browser_egress_client.BrowserEgressError(
                "all exit slots exhausted", 429)
        tried.add(slot.slot)
        try:
            data = await browser_egress_client.generate(
                proxy_slot=slot.slot, deadline=deadline, **kwargs)
        except browser_egress_client.BrowserEgressError as exc:
            # 429（额度/限流）与 403（出口被拒）都是"这个 IP 今天别再用"，
            # 处置一致：标记冷却 + 换下一个槽位。区别只在计数口径。
            if exc.status == 429:
                # 429 分级处置：首次只冷却、不扣额度；同一 IP 第二次仍是 429
                # 且文案带「今日额度已用完」才判定当天耗尽。理由见
                # `egress_pool.note_429` —— 一次性置满会把被细粒度频控打中的
                # 好 IP 整天枪毙（线上 341/353 只撞过一次 429 就被判死）。
                daily = _is_daily_quota(exc)
                verdict = await egress_pool.note_429(
                    slot.slot, daily_hint=daily)
                log.warning("slot %03d ip=%s 429 -> %s, rotating (n=%d)",
                            slot.slot, slot.ip, verdict, len(tried))
                if daily:
                    daily_hits += 1
                    if scavenge:
                        scavenge_left -= 1
                        if scavenge_left <= 0:
                            await metrics.bump("daily_quota_exhausted")
                            log.warning(
                                "daily quota exhausted on %d ips, scavenge "
                                "exhausted (tried=%d)", daily_hits, len(tried))
                            await _give_up_daily(daily_hits)
                    elif daily_hits >= _DAILY_HITS_LIMIT:
                        # 连撞 N 个日额度后先别整池判死：池里可能还有
                        # 「当天出过图、本地仍有余额」的少数槽位（2026-11-27
                        # 实测：3 次随机全死，slot 50 仍可出图）。用剩余
                        # 尝试次数做一轮 proven 抢救，仍失败才带换日时间收手。
                        room = _SLOT_ATTEMPTS - len(tried)
                        budget_ok = (time.monotonic() + _SCAVENGE_MIN_BUDGET_S
                                     < deadline)
                        if _SCAVENGE_ATTEMPTS > 0 and room > 0 and budget_ok:
                            scavenge = True
                            scavenge_left = min(_SCAVENGE_ATTEMPTS, room)
                            log.warning(
                                "daily quota on %d ips; scavenging %d proven "
                                "slots (tried=%d)", daily_hits, scavenge_left,
                                len(tried))
                        else:
                            # 没有可抢救的预算/候选：保持 2026-11-22 的早退，
                            # 不把 60s 的失败拖成 210s。
                            await metrics.bump("daily_quota_exhausted")
                            log.warning(
                                "daily quota exhausted on %d ips, giving up "
                                "early (tried=%d)", daily_hits, len(tried))
                            await _give_up_daily(daily_hits)
                last = exc
                continue
            if exc.status == 403:
                await egress_pool.note_rate_limited(slot.slot, field="n403")
                log.warning("slot %03d ip=%s hit 403, rotating (n=%d)",
                            slot.slot, slot.ip, len(tried))
                last = exc
                continue
            if exc.status in (0, 500, 503):
                # 只有 rebind 超时是**槽位级**证据：sidecar 明确说「这条出口
                # 建链路失败了」。其余两类证据强度不够，不能记到槽位头上：
                #   * status=0 是连不上 sidecar 实例（网络/进程），与出口无关；
                #   * 500 是页面内求值超时，页面级问题，换页往往就能救。
                # 把这两类也冷却，会在宿主过载窗口里批量误杀好 IP ——
                # 与 note_429 注释里批评的「一次 429 就整天枪毙」同款错误。
                if exc.status == 503 and "rebind" in str(exc):
                    await egress_pool.note_failure(
                        slot.slot, reason=f"rebind:{str(exc)[:60]}")
                    await metrics.bump("rebind_timeout")
                elif exc.status == 500:
                    await metrics.bump("sidecar_500")
                else:
                    await metrics.bump("transport_timeout")
                # rebind 是**槽位级**状态（该页面/该代理链路坏了），换槽比
                # 原地重试有效；500/传输超时同理，但每次可能要花几十秒，
                # 所以只在预算还够一次尝试时才做，且总次数有上限。
                if transient_left > 0 \
                        and time.monotonic() + _TRANSIENT_MIN_S < deadline:
                    transient_left -= 1
                    transient_failed = True
                    await metrics.bump("retry_transient")
                    log.warning(
                        "slot %03d transient status=%s, rotating (left=%d): %s",
                        slot.slot, exc.status, transient_left, str(exc)[:160])
                    last = exc
                    continue
            raise
        finally:
            _release(slot.slot)
            await egress_pool.drop_lease(slot.slot)
        await egress_pool.note_success(slot.slot)
        # 出图即解除整池枯竭挡板：池子里还有活口，不能再挡后面的请求。
        await egress_pool.clear_exhausted()
        if transient_failed:
            await metrics.bump("retry_ok")
        await metrics.bump("gen_ok")
        return data
    if last is not None and time.monotonic() >= deadline - 5:
        # 预算耗尽：用 0（传输层超时）语义上行，映射成 504 + Retry-After，
        # 而不是把 sidecar 的 503 包装成"上游不可用"的 502。
        await metrics.bump("budget_exhausted")
        raise browser_egress_client.BrowserEgressError(
            f"generation budget exhausted (last status={last.status})", 0) from last
    if daily_hits:
        # 循环正常走完（抢救尝试被非日额度错误消耗）：仍按「日额度枯竭」
        # 上行，确保带换日 Retry-After，而不是裸 429 让客户端 60s 后重试。
        await _give_up_daily(
            daily_hits, confirmed=daily_hits >= _DAILY_HITS_LIMIT)
    log.warning("gave up after %d slots, last=%s", len(tried),
                getattr(last, "status", None))
    raise last or browser_egress_client.BrowserEgressError(
        "all exit slots exhausted", 429)


def effective_resolution(mode: str, aspect_ratio: str, resolution: str) -> str:
    """上游实际收到的档位（当前只做一处修正：i2i 避开 768sq）。

    2026-12-09 线上实测：i2i + 768sq 在 400px 画布上 submit 受理、轮询
    才 422。同一画布换 1k 也失败 —— 所以真正的门槛是**画布短边 ≥512**
    （见 README 已知边界），档位只是叠加因素。i2i 的输出本来就由画布
    决定、768 档没有任何兑现意义，统一提到 1k 是保守规避（避免"档位把
    画布往上拉"这个未验证的边角），产物像素不变（由 size 重采样兑现）。
    """
    gen = bridging.ensure_resolution_capacity(aspect_ratio, resolution)
    if mode == "i2i" and gen == "768sq":
        return "1k"
    return gen


def _resize_note(before: bytes | None, after: bytes | None) -> str | None:
    """画布被放大过的事实（"400x400->512x512"）；没放大返回 None。

    放大是适配层替客户端做的补救（见 I2I_CANVAS_MIN_SIDE），必须让客户端
    知道产物基于一张被重采样过的输入 —— 否则它会以为模型"自己变糊了"。
    """
    if not before or not after or before is after:
        return None
    b, a = payload._size_of(before), payload._size_of(after)
    if b and a and b != a:
        return f"{b[0]}x{b[1]}->{a[0]}x{a[1]}"
    return None


async def _run_job_impl(
    image_png: bytes | None,
    prompt: str,
    boxes: list[dict],
    aspect_ratio: str,
    resolution: str,
    mode: str,
    n: int,
    response_format: str,
    request: Request,
    reference_images: list[tuple[bytes, str]] | None = None,
    upstream_model: str = UPSTREAM_MODEL,
    speed: str | None = DEFAULT_SPEED,
    requested_size: tuple[int, int] | None = None,
) -> JSONResponse:
    # 墙钟预算从进入生成实现就开始计时（含 n>1 的并发分支）。
    deadline = time.monotonic() + _JOB_BUDGET_S

    # ---- 多图（composition）归一化 -------------------------------------
    # 上游契约（2026-10-26 实测，Zod 报错暴露枚举）：mode 只有 't2i' | 'i2i'，
    # 且 canvas(`image` 部件) 与 references 互斥：
    #     i2i + canvas + refs  -> 400 "A composition must not include a canvas image."
    #     i2i + refs（无 canvas）-> 400 "An image is required for an edit."
    #     t2i + refs（无 canvas）-> 200 正常出图（1536x1536，带 C2PA）
    # 所以带参考图的请求一律降级成 composition：canvas 并入 references 首位
    # （上游前端 prompt 也是 "Edit the first reference image."），mode 置 t2i。
    #
    # 2026-11-16 官网抓包修正：上面第三条 400 的触发条件是**复数字段名**
    # `references`。官网 precise-editing 用另一条分支——文件部件名是单数
    # `reference`，`references` 退化成 id 数组（["ref","ref-2","<hash>"]），
    # 且 mode 仍是 i2i 并保留 canvas。两条分支共存，语义不同：
    #   multi  : 4 张图当素材重新画一张（画布也会被重绘）
    #   single : 编辑原图 + 注入素材（画布受保护，保真度高）
    # 单数分支依赖 sidecar 改写文件部件名；curl_cffi 路径（upstream.py）只会
    # 发复数字段名，混用必然 400，因此该分支仅在浏览器优先模式下启用。
    single_branch = (REF_BRANCH == "single" and bool(reference_images)
                     and _BROWSER_PRIMARY)
    if reference_images:
        if single_branch:
            # canvas 留在 image 部件里不动；reference_images 只放真正的素材。
            # 上游要求 references 与 reference 部件一一对应，id 由 sidecar 生成。
            mode = "i2i"
        else:
            if image_png:
                reference_images = [(image_png, "canvas.png"), *reference_images]
                image_png = None
            mode = "t2i"

    # 浏览器出口路径的上传预算：sidecar 直连上游，不走
    # upstream.submit_generation 的 normalize，这里必须自己压一遍，
    # 否则超大图直接吃上游 413（原本能压到预算内正常出图）。
    sidecar_upload: tuple[bytes | None, list[tuple[bytes, str]]] | None = None

    def fit_upload() -> tuple[bytes | None, list[tuple[bytes, str]]]:
        nonlocal sidecar_upload
        if sidecar_upload is None:
            # 图生图的画布走 512 地板（上游生成期硬下限，见
            # I2I_CANVAS_MIN_SIDE）；t2i / composition 仍是 256。
            main_out, refs_out = payload.fit_body_budget(
                image_png or b"", [b for b, _ in (reference_images or [])],
                main_min_side=(payload.I2I_CANVAS_MIN_SIDE
                               if mode == "i2i" else payload.UPSTREAM_MIN_SIDE),
                main_target_side=(payload.I2I_CANVAS_TARGET_SIDE
                                  if mode == "i2i" else None))
            names = [n for _, n in (reference_images or [])]
            sidecar_upload = (
                main_out or None,
                [(b, n) for b, n in zip(refs_out, names)],
            )
        return sidecar_upload

    async def one() -> dict[str, str]:
        gen_resolution = effective_resolution(mode, aspect_ratio, resolution)
        browser_media: bytes | None = None
        input_resized: str | None = None
        if _BROWSER_PRIMARY and browser_egress_client.configured():
            # 直连浏览器出口：跳过 curl_cffi（当前恒 403，且代理重试链要
            # 白耗 2-3 分钟）。生成图由 sidecar 直出，后处理复用原有分支。
            import uuid as _uuid
            poll_token = _uuid.uuid4().hex
            fit_main, fit_refs = fit_upload()
            input_resized = _resize_note(image_png, fit_main)
            log.info("browser-primary token=%s… (resolution=%s main=%dB refs=%d)",
                     poll_token[:10], gen_resolution, len(fit_main or b""),
                     len(fit_refs))
            # 不做任何自动降级：composition 分支已被实测证伪——它对 prompt 的
            # 名词覆盖极敏感，模糊指令下会把整幅重画成无关物体，却照样返回
            # 200 + 正常尺寸。那种"看起来成功、内容全错"的静默降级比直接报错
            # 危险得多（客户无法察觉）。失败就让错误上行。
            browser_media = await _browser_generate(
                image_png=fit_main or b"", prompt=prompt,
                aspect_ratio=aspect_ratio, resolution=gen_resolution, mode=mode,
                boxes_json=json.dumps(boxes) if boxes else None,
                refs=[b for b, _ in fit_refs],
                ref_mode="single" if single_branch else None,
                model=upstream_model, speed=speed,
                deadline=deadline)
            image_token = poll_token
        else:
            try:
                poll_token = await upstream.submit_generation(
                    image_png=image_png or b"",
                    prompt=prompt,
                    boxes=boxes,
                    aspect_ratio=aspect_ratio,
                    resolution=gen_resolution,
                    mode=mode,
                    base_url=UPSTREAM_BASE,
                    reference_images=reference_images or None,
                    extra_form_fields=upstream_model_fields(
                        upstream_model, speed),
                )
                log.info("submitted pollToken=%s… (resolution=%s)",
                         poll_token[:10], gen_resolution)
            except UpstreamError as submit_exc:
                # 上游按 HTTP/2 指纹拒绝 curl_cffi（403 Access denied）——只有
                # 真实浏览器环境能过。降级到 browser_egress sidecar。
                if (submit_exc.kind != "access_denied"
                        or not browser_egress_client.configured()):
                    raise
                import uuid as _uuid
                poll_token = _uuid.uuid4().hex
                fit_main, fit_refs = fit_upload()
                input_resized = _resize_note(image_png, fit_main)
                log.warning("fingerprint 403 from upstream; browser egress "
                            "fallback token=%s… (resolution=%s main=%dB refs=%d)",
                            poll_token[:10], gen_resolution,
                            len(fit_main or b""), len(fit_refs))
                browser_media = await _browser_generate(
                    image_png=fit_main or b"", prompt=prompt,
                    aspect_ratio=aspect_ratio, resolution=gen_resolution,
                    mode=mode,
                    boxes_json=json.dumps(boxes) if boxes else None,
                    refs=[b for b, _ in fit_refs],
                    ref_mode="single" if single_branch else None,
                    model=upstream_model, speed=speed,
                    deadline=deadline)
                image_token = poll_token
            else:
                image_token = await upstream.wait_for_result(
                    poll_token, UPSTREAM_BASE)
                log.info("ready imageToken=%s…", image_token[:10])
        media = browser_media if browser_media is not None \
            else await upstream.fetch_media(image_token, UPSTREAM_BASE)
        # 上游只认档位/比例，size 是意图；这里补最后一公里（见函数注释）。
        media, real_size, size_applied = _apply_requested_size(
            media, requested_size)
        item: dict[str, str] = {}
        if real_size:
            # `size` 只能是**产物事实**，绝不拿请求值回填（§0.2 的口径）。
            item["size"] = f"{real_size[0]}x{real_size[1]}"
        if requested_size:
            item["size_requested"] = f"{requested_size[0]}x{requested_size[1]}"
        item["size_applied"] = size_applied
        if input_resized:
            # 画布被适配层放大过（上游生成期下限 512），产物基于重采样输入。
            item["input_resized"] = input_resized
        if response_format == "url":
            # MPS 已移除，也没有 COS：产物落本地 blob（24h），由
            # /v1/images/results/{token} 代出。上游 media token 分钟级过期，
            # 不能把上游链接直接交给调用方。
            token = hashlib.sha256(image_token.encode()).hexdigest()[:32]
            await store.put_blob(f"result:{token}", media, ttl_s=86400)
            base = PUBLIC_BASE or str(request.base_url).rstrip("/")
            item["url"] = f"{base}/v1/images/results/{token}"
            return item
        item["b64_json"] = base64.b64encode(media).decode()
        return item

    try:
        if n == 1:
            data = [await one()]
        else:
            import asyncio as _aio

            results = await _aio.gather(*(one() for _ in range(n)), return_exceptions=True)
            data, first_err = [], None
            for r in results:
                if isinstance(r, Exception):
                    first_err = first_err or r
                else:
                    data.append(r)
            if not data and first_err is not None:
                raise first_err
    except UpstreamError as exc:
        # ── 原生日志（唯一允许出现上游原文的位置）─────────────────────────
        # 客户端侧一律只拿 _SAFE_ERRORS 固定文案；原文留在这里供事后归因。
        # 不要为了"统一脱敏"把这条也改成 _redact：那是排查上游契约变更的
        # 唯一线索。
        log.warning("run_job upstream error: %s", str(exc)[:300])
        if _MODERATION_DIAG and exc.kind == "content_policy":
            snippet = " ".join((prompt or "").split())[:100]
            log.warning(
                "MODERATION_DIAG prompt=%r res=%s has_image=%s refs=%d msg=%s",
                snippet, resolution, bool(image_png),
                len(reference_images or []), str(exc)[-80:])
        return wrap_upstream_error(exc)
    except browser_egress_client.BrowserEgressError as exc:
        # 同上：原生日志只落服务端（含 sidecar 原文与出口状态码）。
        log.warning("run_job browser egress error (status=%s): %s",
                    exc.status, str(exc)[:300])
        return wrap_browser_egress_error(exc)

    return JSONResponse(
        {
            "created": int(time.time()),
            "data": data,
            "usage": {
                # 真实可观测的计量：出图张数（n>1 时可能少于 n，失败项会丢）。
                # token 三件套保留 0 只为形状兼容 —— 上游没有 token 概念，
                # 填假数比填 0 更糟；按张计费的下游请读 generated_images。
                "generated_images": len(data),
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
            },
        }
    )


async def run_job(
    image_png: bytes | None,
    prompt: str,
    boxes: list[dict],
    aspect_ratio: str,
    resolution: str,
    mode: str,
    n: int,
    response_format: str,
    request: Request,
    reference_images: list[tuple[bytes, str]] | None = None,
    upstream_model: str = UPSTREAM_MODEL,
    speed: str | None = DEFAULT_SPEED,
    requested_size: tuple[int, int] | None = None,
) -> JSONResponse:
    """幂等包装：同参数请求在窗口内只真正生成一次。

    指纹只取「影响出图结果」的参数，不含 request —— 同一个 prompt 从不同
    连接打进来（客户端重试）必须命中同一笔。模型与 speed 进指纹，避免
    同一 prompt 在 fast/quality 之间串单；`requested_size` 同理（它决定
    产物是否重采样，不进指纹会让 1024 与 1920 的请求串单）。
    """
    fp = job_fingerprint(
        image_png=image_png or b"",
        prompt=prompt,
        boxes=boxes,
        aspect_ratio=aspect_ratio,
        resolution=resolution,
        mode=mode,
        n=n,
        response_format=response_format,
        reference_images=[[b, nm] for b, nm in (reference_images or [])],
        upstream_model=upstream_model,
        speed=speed or "",
        requested_size="{}x{}".format(*requested_size) if requested_size else "",
    )
    return await _idem_run(
        fp,
        lambda: _run_job_impl(
            image_png=image_png,
            prompt=prompt,
            boxes=boxes,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            mode=mode,
            n=n,
            response_format=response_format,
            request=request,
            reference_images=reference_images,
            upstream_model=upstream_model,
            speed=speed,
            requested_size=requested_size,
        ),
        weight=max(1, min(n, 4)),
    )


# ---------------------------------------------------------------- endpoints


@app.get("/healthz")
async def healthz() -> dict:
    out = {"ok": True, "model": MODEL_ID, "aliases": model_ids()[1:],
           "upstream": UPSTREAM_BASE}
    # 端到端探针摘要：`last_ok=false` + 小 `age_s` 才是真故障；
    # 读不到（Redis 抖动）不能让 healthz 500，所以整段吞异常。
    try:
        out["probe"] = await probe.summary()
    except Exception:  # noqa: BLE001
        pass
    # 入口绑定自检结果。state=mismatch 表示「账本 IP ≠ 实测 IP」，
    # 此时 used/quota 已不可信，先看它再看成功率。
    out["entry_binding"] = dict(_ENTRY_BINDING)
    return out


@app.get("/v1/probe")
async def probe_endpoint(request: Request, run: int = 0):
    """探针状态；`?run=1` 立即跑一次（要 x-key，会创建一张真实上游任务）。"""
    native._check_x_key(request)
    if run:
        return await probe.run_once()
    return await probe.status()


@app.get("/v1/models")
async def list_models(request: Request):
    await check_auth(request)
    # 别名与规范名是同一个模型，用 OpenAI 的 `root` 字段把它们挂在一起：
    # 客户端（New API / Cherry Studio 等）拿 id 建下拉，拿 root 认亲。
    return {
        "object": "list",
        "data": [
            {"id": mid, "object": "model", "owned_by": "bfl2openai",
             **({"root": root} if (root := model_root(mid)) else {})}
            for mid in model_ids()
        ],
    }


@app.post("/v1/images/edits")
async def images_edits(
    request: Request,
    # 多图两种拼法都要接：OpenAI 官方 curl 示例用可重复的 `image[]`，而
    # openai-python SDK 用重复的 `image`（实测 2026-10-20：只认后者时
    # `image[]` 直接 422 missing image）。合并后 files[0]=画布，其余=参考图。
    image: list[UploadFile] | None = File(None),
    image_bracket: list[UploadFile] | None = File(None, alias="image[]"),
    prompt: str = Form(""),
    mask: UploadFile | None = File(None),
    n: int = Form(1),
    size: str | None = Form(None),
    response_format: Literal["url", "b64_json"] | None = Form(None),
    # ---- bfl2openai extensions (beyond the OpenAI spec) ----
    boxes: str | None = Form(None),          # JSON: [{"box":{"x","y","w","h"},"instruction"}]
    aspect_ratio: str | None = Form(None),   # "auto" | "1:1" | "16:9" | ...
    resolution: str | None = Form(None),     # 缺省时按 size 像素反推档位
    mode: str = Form("i2i"),
    model: str | None = Form(None),   # 仅用于别名识别，不影响上游选择
):
    await check_auth(request)
    route = model_route(model)
    if route["denied"]:
        return openai_error(
            404, f"The model '{route['requested']}' does not exist.",
            "model_not_found")
    if not prompt and not boxes:
        return openai_error(400, "prompt (or boxes) is required")

    files: list[UploadFile] = list(image or []) + list(image_bracket or [])
    if not files:
        return openai_error(400, "image is required")

    try:
        image_png = image_to_png(await files[0].read())
        box_list = parse_boxes(boxes)
    except Exception as exc:
        return openai_error(400, f"invalid image or boxes: {exc}")

    # 多垫图：files[1:] 转发为 references 文件部件（上游按部件+filename 配对，
    # 实测 2026-10-14）。单张失败丢弃、不阻塞主图。
    reference_images: list[tuple[bytes, str]] = []
    for idx, ref_file in enumerate(files[1:], start=2):
        try:
            reference_images.append(
                (image_to_png(await ref_file.read()),
                 ref_file.filename or f"ref_{idx}.png"))
        except Exception as exc:  # noqa: BLE001
            log.warning("edits reference #%d dropped: %s", idx, exc)

    if mask is not None:
        try:
            mask_boxes = mask_to_boxes(await mask.read())
        except Exception as exc:
            return openai_error(400, f"invalid mask: {exc}")
        for b in mask_boxes:
            if not b.get("instruction"):
                b["instruction"] = prompt
        box_list = box_list + mask_boxes

    ratio = aspect_ratio or size_to_aspect_ratio(size)
    # >2k asks run the composite: generate at the 2k ceiling, then
    # MPS removed. Two spellings arrive here: size "4096x4096" (long edge
    # beyond 2048) or resolution 4k/8k -- both rejected before submission.
    long_side = _parse_long_side(size)
    # size 的像素写法/档位标签决定档位（OpenAI 客户端按 size 预期输出像素，
    # 实测 "1024x1024" 曾在默认 1.5k 档拿到 1536^2，"2K" 同样会静默落 1.5k）；
    # 比例写法不受影响，显式 resolution 永远优先（先归一化再校验）。
    resolution, res_err = _gate_resolution(resolution)
    if res_err:
        return res_err
    resolution = resolution or tier_for_long_edge(long_side) or "1.5k"
    oversize = long_side if long_side and long_side > GEN_LONG_EDGE else None
    if oversize or resolution in _OVER_2K_RESOLUTIONS:
        # MPS 已移除：超过 2k 无法满足，提交前 422。
        return over_2k_error()
    if reference_images and box_list:
        # composition 是整图语义：第一张参考图被整体编辑，逐区域 boxes
        # 在上游无处落地（真发过去也是 400）。明确拒绝好过返回一张
        # "boxes 被静默忽略"的图。
        return openai_error(
            400,
            "region editing (boxes/mask) cannot be combined with reference "
            "images: composition mode edits the first reference as a whole")
    resp = await run_job(
        image_png=image_png,
        prompt=prompt,
        boxes=box_list,
        aspect_ratio=ratio,
        resolution=resolution,
        mode=mode,
        n=max(1, min(n, 4)),
        response_format=response_format or "b64_json",
        request=request,
        reference_images=reference_images or None,
        upstream_model=route["upstream"],
        speed=route["speed"],
        requested_size=parse_size_dims(size),
    )
    return stamp_model(resp, route)


@app.post("/v1/images/generations")
async def images_generations(
    request: Request,
    payload: dict,
):
    """Text-to-image, or image-guided generation when `image` is supplied.

    `image` accepts a string or list of strings (base64 / data URI / URL /
    upload handle) -- list[0] becomes the canvas, the rest ride along as
    upstream reference parts (contract measured 2026-10-14).
    """
    await check_auth(request)
    route = model_route(payload.get("model"))
    if route["denied"]:
        return openai_error(
            404, f"The model '{route['requested']}' does not exist.",
            "model_not_found")
    prompt = str(payload.get("prompt") or "")
    if not prompt:
        return openai_error(400, "prompt is required")

    # 垫图（可选）：string | list[string] → 主图 + references
    image_field = payload.get("image")
    if isinstance(image_field, str):
        refs_in = [image_field]
    elif isinstance(image_field, (list, tuple)):
        refs_in = [str(x) for x in image_field]
    else:
        refs_in = []
    if len(refs_in) > native.MAX_IMAGES:
        return openai_error(400, f"at most {native.MAX_IMAGES} images")
    reference_images: list[tuple[bytes, str]] = []
    image_png: bytes | None = None
    for idx, ref in enumerate(refs_in):
        try:
            png = await native._reference_png(ref)
        except Exception as exc:  # noqa: BLE001
            if idx == 0:
                # 原文可能带出口代理/curl 特征（线上实测回给客户端的是
                # SOCKS5 栈信息），细节只落日志，客户端拿分类文案。
                log.warning("generations image[0] rejected: %s", exc)
                return openai_error(
                    400, f"invalid image: {native.ref_error_message(exc)}")
            log.warning("generations reference #%d dropped: %s", idx + 1, exc)
            continue
        if idx == 0:
            image_png = png
        else:
            reference_images.append((png, f"ref_{idx + 1}.png"))
    n = coerce_n(payload.get("n"))
    response_format = payload.get("response_format")
    if response_format is not None and response_format not in ("url", "b64_json"):
        # 枚举值写错就明确拒绝：静默归一成 b64 会让期待 url 的客户端
        # 解析失败，而且它拿不到「我把字段拼错了」这条信息。
        return openai_error(
            400, 'response_format must be "url" or "b64_json"')
    response_format = response_format or "b64_json"
    requested_size = parse_size_dims(payload.get("size"))
    ratio = payload.get("aspect_ratio") or size_to_aspect_ratio(payload.get("size"))
    long_side = _parse_long_side(payload.get("size"))
    # size 像素写法/档位标签决定档位（同 edits）；比例写法/未给 size 落默认档。
    resolution, res_err = _gate_resolution(payload.get("resolution"))
    if res_err:
        return res_err
    resolution = resolution or tier_for_long_edge(long_side) or "1.5k"
    oversize = long_side if long_side and long_side > GEN_LONG_EDGE else None
    if oversize or resolution in _OVER_2K_RESOLUTIONS:
        # MPS 已移除：超过 2k 无法满足，提交前 422。
        return over_2k_error()
    resp = await run_job(
        image_png=image_png,
        prompt=prompt,
        boxes=[],
        aspect_ratio=ratio,
        resolution=resolution,
        mode="i2i" if image_png else "t2i",
        n=max(1, min(n, 4)),
        response_format=response_format,
        request=request,
        reference_images=reference_images or None,
        upstream_model=route["upstream"],
        speed=route["speed"],
        requested_size=requested_size,
    )
    return stamp_model(resp, route)


@app.get("/v1/images/results/{image_token}")
async def image_result(image_token: str, request: Request):
    # 能力 URL：token 是 sha256(上游 imageToken) 前 32 hex，本身即凭证。
    # 不能校验 API key —— 客户端拿 response_format=url 的链接去下载时不会
    # 再带 Authorization（原生 /v1/flux3-image 结果端点同理）。
    blob = await store.get_blob(f"result:{image_token}")
    if blob:
        return Response(content=blob, media_type=_media_type(blob))
    if re.fullmatch(r"[0-9a-f]{32}", image_token):
        # 本服务的产物 token：blob TTL 24h，过期后上游 token 也早失效，
        # 再拿它去上游只会得到误导性的 502。
        return openai_error(410, "result expired or not found")
    try:
        media = await upstream.fetch_media(image_token, UPSTREAM_BASE)
    except UpstreamError as exc:
        return wrap_upstream_error(exc)
    return Response(content=media, media_type=_media_type(media))


# Native `/v1/flux-3-image` must use the same 2090 slot pool as this module's
# own doors: the plain sidecar client has no lease, no n403 accounting and no
# 403/429 rotation. Injected at import time (native -> server would be a cycle).
native.set_browser_generate(_browser_generate)
# 原生端点也走同一条 3.1 路由（显式发 model/speed）。
native.set_default_model(UPSTREAM_MODEL, DEFAULT_SPEED)
