# FLUX 3.1 接入 + 直连出口方案（v2 优化稿）

> 状态：**Phase 0 首轮已落地（2026-12-07 18:5x），Phase 1/2 未动**。
> 基线 v1（2026-12-05）来自用户粘贴的方案；本稿补充 2026-12-07 的实测/代码核对，
> 并重排了落地顺序。落地范围见 §13。
> 证据文件：`analysis/NOTES.md`、`analysis/FLUX3-MAP.md`、
> `browser_egress/main.py`、`bfl2openai/server.py`、`deploy/core-2/docker-compose.yml`。

---

## 0. 结论先行

1. **3.1 不是"要不要接"，而是"已经在接"**：playground 的前端默认模型已改成
   `flux-3-1-image`（JS 常量 `p="flux-3-1-image"`，UI 默认 FLUX 3.1，Speed 默认
   FAST，Resolution 默认 1K）。而本服务**从不发 `model` 字段**
   （`browser_egress_client.generate()` 无该参数，sidecar `GenReq.model` 留空即不发），
   ⇒ 线上跑的是哪个模型，取决于上游默认值，**当前不受我们控制**。这是 P0，先钉死。
2. **v1 的方向对，顺序错**。正确顺序是：
   **Phase 0（半天）接 3.1 参数 → Phase 1（1 天）把轮询/取图从 page 移走 →
   Phase 2（2~3 天）铸 token 直连提交**。v1 把最高风险的 BotID 方案放在第一步，
   而前两步的风险和收益比明显更好。
3. **v1 有三处必须先修的硬伤**：直连走 `FALLBACK_PROXY` 会**绕过 2090 额度账本**；
   把影子模式做成"真实直连提交"会**双倍消耗上游额度**；
   观测日志里打印原始 `x-is-human` **等于把凭证写进日志**。

三个需要拍板的点见 §11。

---

## 1. 事实校准（v1 → v2）

| 项 | v1 写法 | 2026-12-07 核对 | 证据 |
|---|---|---|---|
| 上游模型枚举 | `flux-3-1-image` / `flux-3-image` / `flux-3-image-klein` | ✅ 正确 | 侧车回显 Zod：`Expected 'flux-3-1-image' \| 'flux-3-image' \| 'flux-3-image-klein'` |
| 上游默认模型 | "默认 3.1" | ✅ 前端默认 `flux-3-1-image`；**服务端 API 缺省值未验证** | image-studio JS：`p="flux-3-1-image"` |
| 外部命名 | 未区分 | `flux-3.1-image`（点）是官方 API 叫法；上游表单只认 `flux-3-1-image`（连字符） | docs + JS enum |
| Speed | `speed=fast \| quality`，仅 3.1 | ✅ 正确，默认 `fast` | JS：`f=r.k5(["fast","quality"]),g="fa…"` |
| Resolution | `768sq/1k/1.5k/2k`，无 4k | ✅ 正确（JS 有 4k 但 `exclude(["4k"])`）；**UI 默认 1k** | bsk 实测菜单 + JS |
| 页面池 | "8 页 × 3 实例 = 24" | ❌ 现网是 **11/11/10 = 32 页** | compose `BFL2OPENAI_EGRESS_PAGES` |
| app worker | "3 worker" | ❌ 现网默认 **6**（`GUNICORN_WORKERS`） | `gunicorn_conf.py` |
| 代理层 | 把 `FALLBACK_PROXY` 与 2090 池混为一谈 | ❌ 两层：**2090 slot**（稳定 IP、有账本、30/日）与 **2088 轮换**（逐连接换 IP、无账本） | `egress_pool.slot_proxy_url()`、compose 注释 |
| GET 是否受 429 影响 | "GET 不需要 token，不受影响" | ❌ token 不需要 ≠ 不限流；sidecar 轮询段专门处理 `poll_429` | `browser_egress/main.py` poll 分支 |
| 影子模式成本 | "直连结果丢弃只打点" | ❌ 真实提交会产生任务、消耗额度；影子必须**不提交** | 上游契约：submit 即建任务 |
| 出口容量 | "24 条出口 ⇒ 约 240 次" | ❌ 应按 2090 槽位算：可用 ~588 × 30/日 | 2026-12-01 巡检 `usable 437/588` |

---

## 2. 对抗审查：v1 的 9 个问题

### P0-1 直连绕过额度账本（最严重）

v1 §5.5 让直连走 `FALLBACK_PROXY`（2088 轮换）。这层**没有 IP 归属、没有日额度记账**；
而调度、封禁、`cap_left`、30 分钟解封、整池挡板全部依赖 2090 槽位账本
（`egress_pool.note_success/note_429`）。一旦直连成为主路径：

- 同一 IP 的真实消耗不再计入 `used_today` ⇒ 面板与封禁判断失真；
- 直连打满的 IP 不会被标冷却，后续 sidecar 请求继续撞 429；
- 「整池枯竭」挡板永远不会触发，长尾会退化回 2026-11 月之前的形态。

**修法（本稿采用）**：直连不走 2088，走**同槽位的 socks5**：

```python
slot = await egress_pool.acquire()          # 现有调度
proxy = egress_pool.slot_proxy_url(slot.slot)  # socks5h://poolclient-123:...
# curl_cffi session(proxy=proxy) + x-is-human
await egress_pool.note_success(slot.slot)   # 或 note_429(...)
```

`server._browser_generate()` 的换槽/记账逻辑可以原样复用，只把
`browser_egress_client.generate(proxy_slot=...)` 换成直连函数。**零新增账本**。

### P0-2 模型静默漂移

适配器不发 `model`，上游默认已指向 3.1。也就是说**老客户调 `flux-precise-edit`
现在可能已经在出 3.1 的图**——画风、速度、成本都变了，但我们没有任何记录。

**修法**：Phase 0 第一步就显式发 `model`，并按下面的路由表钉死；
在灰度前先用一单真实请求确认上游 3.0/3.1 的耗时与产物差异（约 2 张额度）。

### P0-3 跨 IP 轮询未验证（Phase 1 的前置）

v1 的混合方案隐含一个假设：submit 在 A IP，status/media 可以在 B IP 取。
v1 只验证了「GET 不需要 token」，**没有验证 pollToken/imageToken 不绑 IP**。
这是 Phase 1 的 go/no-go，成本 1 张图。**先验，再写代码。**

### P1-1 minter 页会打乱页面池与自检

sidecar 的 `pages_ready` 是部署脚本的等待条件（11/11/10），槽位扫描也按页/槽对应。
v1 说"多开 1 个 context（PAGES+1）"：

- `pages_ready` 变 12，`deploy.sh` 等 11 会提前放行或一直等；
- 该页不参与 `/generate` 池，但会出现在页计数里 ⇒ 面板与健康检查口径漂移；
- 若它复用 2090 出口，还会占一个未登记的 IP。

**修法**：minter 独立容器（或独立 context 且明确排除在 `pages_ready` 与槽位扫描之外），
出口单独指定，**不进入 2090 账本**；`/healthz` 单独给 `minter_ready`。

### P1-2 token 写日志 = 凭证泄漏

v1 §7 的日志样例 `token=…` 会把 `x-is-human` 原值落到容器 stdout / 请求面板。
它是可复用的门禁凭证，泄漏面等于整个内网 + 日志备份。

**修法**：只记 `token_hash[:8]`、`token_age_s`、`mint_ms`、`mint_id`；原值只在内存与请求头里。

### P1-3 6 个 worker = 6 份 token 缓存

v1 假设"进程内单例"。现网 6 worker，会出现 6 份缓存、6 次铸 token、6 个 singleflight，
TTL 到期时同时打 minter 页。**修法**：Redis 共享（项目已有 `store.py`）+ 抢锁 + 随机抖动；
拿不到锁的 worker 等 200ms 复用结果，失败再降级 sidecar。

### P1-4 `EGRESS_MODE` 命名冲突

`server.py` 已有请求级开关 `X-Bfl-Egress: legacy|pool`（`_EGRESS_MODE`），
含义是"旧 2088 路径 vs 2090 池"。v1 又提出 `BFL2OPENAI_EGRESS_MODE=sidecar|auto|direct`，
两个"egress mode"语义不同，排障时必然误读。

**修法**：新开关改名 `BFL2OPENAI_SUBMIT_PATH=sidecar|direct|auto`，
请求级灰度用 `X-Bfl-Submit: direct`；旧 `X-Bfl-Egress` 保持原义。

### P1-5 延迟承诺没有并发证据

5.19s / 6.71s 是**单发、无排队**的结果；生产 13.3s 是探针在真实调度下的结果。
两者差的 7~8s 里有多少是侧车排队、多少是上游波动，没有拆开。
在 8/16/32 并发下复测之前，**不能承诺 P50 ≤6s**；本稿只承诺"Phase 1 后 page 占用从
~30s 降到 ~2s"，这是可由代码证明的。

### P1-6 默认分辨率与默认模型不要和基础设施同批上线

- 默认 1.5k → 1k 是**对外行为变更**（输出从 1536² 变 1024²，像素少 56%）；
- 默认模型 3.0 → 3.1 是**画风与成本变更**（quality 档价格翻倍）。

两件事都应该独立成 PR、独立公告，不能混在"直连优化"里一起灰。

### P1-7 影子模式会双倍消耗

v1 §8 的"影子：正常走 sidecar，同时异步直连一次做对比"——直连的 submit 是真实提交，
会在上游创建第二个任务、消耗第二份额度。匿名面每天只有 30 次，影子跑 24h 足以把池打空。

**修法**：影子只做**不产生任务**的部分：铸 token + 用同一个 prompt 走一次
`status` 探针（或直接跳过，Phase 2 用 1% 真实分流代替影子）。

---

## 3. 优化后的路线（三段式）

```
Phase -1  钉死模型（小时级，hotfix）
   └─ 显式 model=flux-3-image（保持现状）或 flux-3-1-image（切新模型，需拍板）

Phase 0   3.1 参数接入（0.5d，零基础设施风险）
   ├─ sidecar: GenReq.speed + SUBMIT_JS append("speed", ...)
   ├─ adapter: 模型路由表（external → upstream + speed）
   ├─ /v1/models、响应头、README、单测
   └─ 可独立发布，不影响现有链路

Phase 1   submit / poll 拆分（1d，先做 1 张图的跨 IP 验证）
   ├─ sidecar 新增 /submit，只做提交，立即返回 pollToken
   ├─ app 用同一 slot 的 socks5 轮询 status + 取 media
   └─ page 占用从 ~30s 降到 ~2s ⇒ 吞吐提升，P50 改善

Phase 2   token 铸取 + 直连提交（2~3d，Phase 1 不达标才做）
   ├─ sidecar /token（CDP 拦截，不产生任务）
   ├─ TokenProvider（Redis 共享、TTL、403 失效）
   └─ 直连 submit 走 2090 同槽位，保留账本与换槽
```

**为什么 Phase 1 优先于 Phase 2**：现在 page 的时间构成里，submit 只占 ~1.7s，
轮询 2~20s、取图 0.5~110s 都挂在 page 上。把后两段移走，**不改 BotID、不改出口**，
就能把 page 周转提高一个数量级；Phase 2 只是把最后 1.7s 也搬走，收益递减但风险最高。

---

## 4. Phase -1 / 0：3.1 参数接入（可直接落地）

### 4.1 路由表（对外名字 → 上游字段）

| 对外 model | 上游 `model` | `speed` | 说明 |
|---|---|---|---|
| `flux-precise-edit`（规范名） | `flux-3-1-image` | `fast` | 新默认；若拍板保守则改 `flux-3-image` |
| `flux-3.1-image` / `flux-3.1` | `flux-3-1-image` | `fast` | 官方叫法（点号） |
| `flux-3.1-image-quality` | `flux-3-1-image` | `quality` | 显式高质量档 |
| `flux-3-image` / `flux-3` | `flux-3-image` | 不发 | 保留 3.0 语义 |
| `flux-kontext-max` / `flux-kontext-pro` | `flux-3-image` | 不发 | 历史别名，维持旧行为 |
| `flux-3-image-klein` | `flux-3-image-klein` | 不发 | 可选；1k 面未验证，先只开 768 |
| 未登记名字 | 默认路由 | 默认 | 保持宽松模式；strict 模式仍 404 |

**命名陷阱**：客户端写 `flux-3.1-image`（点），上游只认 `flux-3-1-image`（连字符）。
2026-11-16 已经因为 `flux-3-klein` 少一段吃过 400；这次在路由表里显式双向映射，
并在 `/v1/models` 里只暴露点号写法。

### 4.2 sidecar 改动

```python
class GenReq(BaseModel):
    ...
    model: str | None = None
    speed: str | None = None     # 仅 3.1 发；fast|quality

# SUBMIT_JS
if (speed) fd.append("speed", speed);
```

- 3.0 / klein 不传 `speed`（上游对它们没有该字段，避免 400）。
- 3.1 的 `source` 建议带 `?source=image_studio` 与官网一致；**先验证不带也能出图**
  （我们 2026-12-07 的枚举探针走的是无 source 路径，能过应用层，但没跑到出图）。

### 4.3 适配器改动

- `MODEL_ALIASES` 升级为 `MODEL_ROUTES`：`name -> {upstream_model, speed}`；
  未命中回落默认路由（保持现有宽松语义）。
- `stamp_model()` 的 `X-Bfl-Model-Resolved` 改为实际 upstream 值，
  新增 `X-Bfl-Speed`；两者都不回显 token。
- `/v1/models`：规范名 + 3.1 两个条目 + 3.0/klein 条目；`root` 只给真正的同模型别名。
- 原生端点：可选新增 `/v1/flux-3.1-image`（官方同名），
  `mode` 映射 `fast|quality`；`/v1/flux-3-image` 保持原语义不动。

### 4.4 默认值

| 项 | 建议 | 理由 |
|---|---|---|
| 默认分辨率 | **保持 1.5k**，新增显式 `1k` | 1.5k→1k 是 56% 像素削减，属对外变更 |
| 默认 speed | `fast` | 与 UI 一致；quality 贵一倍，只显式开 |
| 默认模型 | 见 §11 决策 1 | 建议切 3.1，但单独公告 |

### 4.5 验收

- 单测：路由表 6 条、speed 只在 3.1 出现、strict 模式、`/v1/models` 形状、响应头。
- 真实出图：3.1 fast 768²/1k 各 1 张，记录耗时与尺寸；3.0 同参数对照 1 张。
- 回归：klein 768² 1 张；多参考图 1 单（确认 3.1 的 references 仍按文件名配对）。

---

## 5. Phase 1：submit / poll 拆分

### 5.1 契约

```
POST /submit   （sidecar 内部接口）
  body = 现有 GenReq
  200  {"pollToken": "...", "eta_s": 8.0, "slot": 123}
  4xx/5xx 与 /generate 同语义
```

- sidecar 提交成功后**立即释放 page**，不再轮询、不再取图；
- app 侧用 `upstream.poll_once()` + `upstream.fetch_media()` 完成剩余两步；
- 两步都走**同一 slot 的 socks5**（`slot_proxy_url`），保证 429 归属正确；
- 失败语义：poll 阶段 429 走指数退避（沿用 sidecar 现有节奏 3s→1.2s→0.8s），
  451/422 立即上行，page 崩溃与 app 无关。

### 5.2 前置验证（0.5d，1 张图）

1. sidecar 提交一单，拿到 `pollToken`；
2. 在 app 容器（不同出口）用 curl_cffi 轮询 status → media；
3. 成功即 go；若 403/404，说明 token 绑 IP，Phase 1 退回"sidecar 只轮询不取图"的折中版。

### 5.3 收益与代价

- page 占用：`submit(1.7s) + poll(2~20s) + media(0.5~110s)` → `submit(1.7s)`；
- 32 页的周转从 ~30s/单 提到 ~2s/单，吞吐上限提高约一个数量级；
- 代价：app 需要管理在途轮询（内存 + deadline），侧车的 `inflight` 语义要拆成
  `submit_inflight` 与 `poll_inflight`；面板字段同步。

---

## 6. Phase 2：token 铸取 + 直连提交

### 6.1 TokenProvider（修正 v1）

- **共享**：Redis `bfl:xishuman`，TTL 60s，`SET NX` 抢锁；抢不到等 200ms 复用。
- **失效**：直连 submit 403 ⇒ `invalidate` + 强制刷新一次；仍 403 ⇒ 本次回退 sidecar。
- **不记录原值**：日志只写 hash 前 8 位与 age。
- **TTL**：60s 起步；上线后按 403 率调到 120~180s，不做"永久缓存"。

### 6.2 minter 页（修正 v1）

- 独立容器 `bfl-token-minter`（同镜像、不同 entrypoint），**不加入 page 池**，
  不参与 `pages_ready`、不参与 2090 槽位扫描；
- 出口单独配置（可用 2088 轮换），只负责加载页面 + CDP 拦截；
- `POST /token` 只在 `bfl_net` 内网可达（compose 无 ports 映射），
  如未来多租户再加共享密钥。

### 6.3 直连提交

```python
async def direct_generate(slot, token, **kwargs):
    proxy = egress_pool.slot_proxy_url(slot.slot)
    # curl_cffi impersonate=chrome + x-is-human
    # POST /api/flux3-image/generate?source=image_studio
```

- 走现有 `_next_slot` / `note_success` / `note_429`，**不新建账本**；
- 429：`note_429(daily_hint=...)` 后换槽，连续 3 次回退 sidecar；
- 403：先判 token 失效（invalidate + 刷新一次），再判出口（换槽）；
- `BFL2OPENAI_BROWSER_PRIMARY=1` 目前让 app 完全跳过 curl_cffi，
  直连模式必须显式覆盖这个开关，不能靠"顺手改默认值"。

### 6.4 403/429 预算

- 每次直连尝试前检查 deadline 余量（沿用 `_TRANSIENT_MIN_S=45`）；
- 直连 + sidecar 的总尝试次数仍受 `BFL2OPENAI_SLOT_ATTEMPTS` 约束，
  避免"两条路径各试 6 次"把 300s 预算烧光。

---

## 7. 观测（不带凭证）

每次任务一行：

```
path=direct|sidecar slot=123 model=flux-3-1-image speed=fast
token_age_s=12 token_hash=ab12cd34 mint_ms=912
submit_ms=… poll_ms=… media_ms=… total_ms=… http=… attempts=…
```

`/healthz.egress`：

```jsonc
{"submit_path":"auto","direct_ok_5m":118,"direct_403_5m":2,"direct_429_5m":1,
 "token_age_s":12,"token_refresh_total":37,"minter_ready":true}
```

告警阈值沿用 v1，但把 `direct_403` 的判据改成"**刷新 token 后仍 403** 的比例"，
否则 token 正常轮换会被误报。

---

## 8. 灰度与回滚（修正影子模式）

| 阶段 | 动作 | 观察 |
|---|---|---|
| Phase 0 | 只加路由与参数，默认路径不变 | 3.1 单模型成功率、耗时、产物尺寸 |
| Phase 1 | `X-Bfl-Submit: hybrid` 按请求 1% → 10% → 100% | page 占用、poll 429、P95 |
| Phase 2 | `X-Bfl-Submit: direct` 1% → 10% → 50% | 403/429、token 刷新、账本一致性 |

- **不做"真实提交的影子"**；要对比就在 1% 真实流量上对比，不额外造单。
- 回滚：`BFL2OPENAI_SUBMIT_PATH=sidecar` + 重启 app（30s）；sidecar 不重建。
- 回滚演练：先在预发把 100% 切 direct 再切回，确认在途轮询不丢结果。

---

## 9. 测试计划（增补）

| 层 | 用例 |
|---|---|
| 单测 | 路由表双向映射；speed 只随 3.1；`/v1/models` 形状；strict；响应头 |
| 单测 | TokenProvider：缓存命中/过期/singleflight/Redis 锁/403 失效/超时降级 |
| 单测 | 直连路径的 note_success/note_429 记账（mock 429/403） |
| 集成 | 跨 IP poll（Phase 1 go/no-go，1 张图） |
| 集成 | 3.1 fast/quality 各 1 张；3.0 对照 1 张；klein 768 1 张 |
| 压测 | 8/16/32 并发，记录 P50/P95、429 率、page 占用 |
| 回归 | 现有 393 例全量；重点 `test_model_aliases`、`test_native*`、`test_egress_pool*` |

---

## 10. 工作量（重排）

| PR | 内容 | 预估 | 依赖 |
|---|---|---|---|
| 1 | 钉死 model + 3.1 路由表 + speed + `/v1/models` + 文档（Phase -1/0） | 0.5d | 无 |
| 2 | sidecar `GenReq.speed` + `SUBMIT_JS` + 单测 | 0.2d | PR1 可并行 |
| 3 | 跨 IP poll 验证脚本（1 张图） | 0.2d | 无 |
| 4 | sidecar `/submit` + app 轮询迁移（Phase 1） | 1d | PR3 go |
| 5 | minter 容器 + `/token` + TokenProvider（Phase 2） | 1.5d | PR4 数据 |
| 6 | 直连提交 + 账本复用 + 灰度（Phase 2） | 1d | PR5 |

总计：**Phase 0 ≈ 0.7d，Phase 1 ≈ 1.2d，Phase 2 ≈ 2.5d**（不含观察窗口）。

---

## 11. 需要拍板

1. **默认模型**：切 3.1（`flux-precise-edit` → `flux-3-1-image`）还是先钉 3.0？
   建议：**切 3.1，但单独发公告**；3.0 通过 `flux-3-image` 保留。
2. **默认分辨率**：保持 1.5k（建议）还是跟 UI 改 1k？
   1.5k→1k 省 56% 像素，但输出尺寸变化会打断下游。
3. **quality 是否透出**：建议只开请求头 `X-Bfl-Speed: quality`，
   不放进 OpenAI 的 `model` 名里，避免"换个名字价格翻倍"的隐性计费。

---

## 12. 证据索引

- 模型枚举：2026-12-07 18:44 侧车回显
  `Expected 'flux-3-1-image' | 'flux-3-image' | 'flux-3-image-klein'`。
- 前端默认：`image-studio` chunk
  `precise-editing-9f2fdea249092327.js`：
  `p="flux-3-1-image"`、`f=r.k5(["fast","quality"]),g="fast"`、
  `resolution:…default("1k")`、`s.exclude(["4k"])`。
- UI：bsk 实测 Model=FLUX 3.1 / Speed=FAST|QUALITY / Resolution=768|1K|1.5K|2K。
- 页面池：compose `EGRESS_PAGES 11/11/10`；worker 6（`gunicorn_conf.py`）。
- 账本：`egress_pool.slot_proxy_url()`、`note_success()`、`note_429()`。
- 现有 egress 开关：`server.py` `_EGRESS_MODE` / `X-Bfl-Egress`。

---

## 13. 落地记录（2026-12-07）

**Phase 0 已完成，未部署。** 改动：

1. `server.py`：新增 `MODEL_ROUTES`（external → upstream / speed / mps）；
   `/v1/models` 按 `root` 分组；`run_job` 指纹纳入 model/speed；
   OpenAI 两个门在提交前拦 3.1 的 >2k 请求（422，不是 503）。
2. `browser_egress_client.py` / `browser_egress/main.py`：`model` 与 `speed`
   透传到上游表单；3.1 的 model 枚举是 `flux-3-1-image`。
3. `native.py` / `async_images.py`：原生与异步门同样显式下发 model；
   默认路由为 3.1 时，4k/8k 与 >2k 精确尺寸在提交前 422。
4. 测试：`test_model_aliases.py` 新增 3.1 路由/422 用例；
   `test_browser_egress.py` 钉住 model/speed；`test_native.py` 钉住 3.1 不碰 MPS。
5. 全量测试：**406 passed / 1 failed**，失败项为 HEAD 既有的
   `test_async_images::test_success_uploads_to_cos…`（COS 预签名，与本次无关）。

**默认仍是 3.0（`flux-precise-edit` → `flux-3-image`）**；3.1 通过
`flux-3.1-image` / `flux-3.1-image-quality` 显式选择。要切默认，改
`BFL2OPENAI_UPSTREAM_MODEL=flux-3-1-image` 或把 `BFL2OPENAI_MODEL` 指向
3.1 路由名即可（两者都会自动关闭 MPS）。

---

## 14. 变更记录：MPS 全移除 / 3.1-only（2026-12-07 19:0x）

用户决策：**该服务 MPS 全部移除；模型全部走 image-studio 端点；只实现 3.1，
其他模型 fast 兜底。** 已落地（未部署）：

- 删除 `bfl2openai/upscale.py`（MPS + COS 全部代码）与所有引用；
  原生/OpenAI/异步三条路径的 4k-8k 复合、超分轮询、COS 转存全部移除。
- 产物改为本地 blob（24h）：`/v1/images/results/{token}` 与
  `/v1/flux3-image/results/{token}` 直接代出。
- 分辨率上限 2k：`resolution=4k|8k`、`size`/`width` 长边 >2048 → 422
  （提交前，不消耗额度）。
- 上游统一 `https://flux-tools.bfl.ai/image-studio`：
  `POST /api/flux3-image/generate?source=image_studio`，
  sidecar `PAGE_URL` 与 Referer 同步改为 `/image-studio`。
- 模型只实现 3.1：`MODEL_ID=flux-3.1-image`，上游 `flux-3-1-image`，
  默认 `speed=fast`；`flux-3.1-image-quality` 显式走 quality；
  `flux-precise-edit` / `flux-3-image` / `flux-3` / klein / kontext 全部
  兜底到 3.1 fast（只保留名字，不再切模型）。
- 测试：全量 **385 passed**，6 个 `test_store_spill` 环境错误为既有问题
  （pytest 临时目录 EEXIST，与本变更无关）。

**风险**：image-studio 页面与 precise-editing 的交互差异未在真实浏览器回归；
sidecar 的 `INIT_JS` 能否在该页正常 patch fetch，需要部署前用 1 张图验证。

### 14.1 多形态测试补充（2026-12-07 19:1x）

同步门 5 种形态全部通过：t2i 16:9、i2i 编辑、多参考、mask 区域编辑、boxes 区域编辑。
测试中发现并修复两个问题：

1. **mask 的 `source` 枚举**：3.1 只接受 `user|detection|assistant`，
   `mask_to_boxes` 原来发 `"mask"` → 400。已改为 `"user"`。
2. **异步门绕过 sidecar**：`/async/v1/images/generations` 原来直接调
   `upstream.submit_generation`（curl_cffi），线上必 403。已改为 sidecar 在位时
   走 `native._BROWSER_GENERATE`，与同步门同一条出口/账本。

本机单 IP 累计约 10 次 submit 后触发 429（`lhr1::`），异步成功路径与原生 i2i
未能在本地跑完；需在生产 2090 池上补验。

### 14.2 生产池 canary 补验（2026-12-07 19:3x）

在 core-2 用临时容器（不动生产）验证新代码 + 2090 池 slot 37：

- 原生异步 t2i：Ready 3 轮，768×768
- 原生异步 i2i：Ready 5 轮，苹果变绿正确
- 原生异步多图（canvas + reference）：Ready 3 轮，两物体同框
- `/async/v1/images/generations`：202 → success 3 轮

四项均走 image-studio `source=image_studio`、`model=flux-3-1-image`、
`speed=fast`。临时容器/镜像/隧道已清理，生产仍为 0.2.131。

### 14.3 原生端点对齐官方 FLUX 3.1（2026-12-07 19:4x）

按 docs.bfl.ai + api.bfl.ai/openapi.json 的 `Flux31ImageInputs` 补齐：

- 路由：`/v1/flux-3.1-image`、`/v1/flux-3-1-image`、历史 `/v1/flux-3-image`
- 兑现：mode / resolution 官方枚举 / aspect_ratio 官方枚举 / width·height /
  bounding_boxes（0~1 `y_min,x_min,y_max,x_max`，旧 0~1000 兼容）/ output_format
- 422：mask、grounding≠off、safety_tolerance≠2、webhook、from/src_bbox
  （上游 Playground 只有 boxes，不伪造 mask 语义）
- 2k 匿名上限仍是硬边界：4MP/4k/qhd/uhd 与长边 >2048 都 422

真实 canary：`/v1/flux-3.1-image` + 1MP + fast + png + 官方 bbox →
1024×1024 PNG，4 轮 Ready。临时容器/镜像已清理，生产仍 0.2.131。
