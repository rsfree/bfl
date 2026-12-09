# bfl2openai — flux-tools.bfl.ai 独立适配器（FLUX 3.1 / OpenAI Images + BFL 原生）

把 [flux-tools.bfl.ai/image-studio](https://flux-tools.bfl.ai/image-studio)
（Black Forest Labs 官方 Playground）的生成能力逆向后，包装成**独立服务**，
同时暴露两种方言：

1. **OpenAI Images API**（`/v1/images/*`）——本项目的起点；
2. **BFL 官方原生格式**（`/v1/flux-3-image` + `/v1/get_result`，对齐
   [docs.bfl.ai](https://docs.bfl.ai/flux_3/flux31_image_overview) 与
   `api.bfl.ai/openapi.json`）——官方 API 客户端可无缝换 base 指到本服务。

上游匿名可用（无需 BFL API Key），通过 `curl_cffi` Chrome 指纹通过 Vercel 检查点。

> **2026-12-07 起：只实现 FLUX 3.1，MPS 全部移除。** 所有模型名兜底到
> `flux-3-1-image` + `speed=fast`；输出上限 2k，超过 2k 的请求直接 422。
> MPS / COS / 4k-8k 复合代码已删除。

## 生成分辨率档位（2026-10-09 实测，2026-12-07 收敛到 2k）

| `resolution` | 实测输出 | 状态 |
|---|---|---|
| `768sq` | 768×768 | OK（30s） |
| `1k` | 1024×1024 | OK（40s） |
| `1.5k` | 1536×1536 | OK（Playground 默认） |
| `2k` | 2048×2048 | OK（36s） |
| `4k` / `8k` | — | **422：MPS 已移除，不支持 >2k** |

所有超过 2k 的请求（`resolution` 或 `size`/`width` 长边）在**提交前** 422，
不静默降级、不消耗生成额度。

档位别名（2026-12-09 补）：上游 studio UI 显示为 `768 / 1K / 1.5K / 2K`，
这些标签与 `1MP / 2MP` 面积写法都可作为 `resolution` 传入，`size` 也接受
`"2K"` 这类标签；大小写不敏感，内部统一归一化到上表的 line 值。

## 上传句柄与异步任务（jimeng 形状）

```
POST /v1/uploads                            multipart file（可重复）
→ {"files":[{"id","ref":"@image#1:Clipboard_Screenshot.png","filename","size","expires_in":3600}]}

POST /async/v1/images/generations           受理：202 + {"task_id"} + Location
                                            body 与同步一致：`image` 可 string | string[]
                                            （也兼容 legacy `images`）；prompt 里可写
                                            "@image#1:Clipboard_Screenshot.png" 句柄
                                            （受理时即改写为 BFL <ref_image_K> 并并入 images）
GET  /async/v1/images/generations/{task_id} 非终态 202 {task_id,status}；
                                            success 200 {data:[{url}],created,usage}；
                                            failure 200 {task_id,status:"failure",error}；
                                            未知 404（存在性与属主合并，不泄漏）
GET  /async/v1/images/generations           本凭证任务列表
DELETE /async/v1/images/generations/{task}  终态才可删；in-flight 400（上游无取消）
```

任务五态：`queued / in_progress / success / failure / canceled`（顶层 status 一个字段判全程；
失败也是 200，HTTP 5xx 会误触调用方重试）。句柄与任务都是**进程内存**（TTL 1h / 重启即失），
要持久资产请直接传 URL/base64。鉴权：跟随全局开关（默认关）；属主按凭证指纹隔离。

## 弹性（拉取回退：重试 + 代理）

所有对上游的 GET（media 取图、引用图下载）走 `_resilient_get`：
**3 次直连重试**（间隔 1s/3s，429/403/503 才重试，业务 4xx 立即返回），
之后若配置了 `BFL2OPENAI_FALLBACK_PROXY`（如轮换代理池入口）再走 **2 次代理出口**
（新会话 + 新出口 IP）。默认未配置代理，仅直连重试。

## 分辨率上限（MPS 已移除）

匿名生成上限 2k，且本服务**不再做超分**：

- 原生门：`resolution: "4k" | "8k"` → 422；`width/height` 长边 >2048 → 422
- OpenAI 门：`size` 长边 >2048（如 `"4096x4096"`）或 `resolution: "4k"|"8k"` → 422
- 异步门：同上

所有拦截都发生在提交之前，不消耗上游生成额度。产物 url 走本地 blob
（24h），不再依赖 COS。

## BFL 官方原生端点

> **2026-10-26 起走「异步桥」**：上游封 curl_cffi 指纹后，原生方言若直连必 403=>502。
> 现在 sidecar 在位时，`/v1/flux-3-image` 受理即回 `{id, polling_url}`，生成在后台任务里
> **经 2090 槽位池**跑浏览器出口（20-30s；403/429 换槽，与 `/v1/images/*` 同一套账本），
> `/v1/get_result` 只读任务状态（Generating/Ready/Error），
> Ready 的 `result.sample` 是本服务 24h blob 代理链。
> 最多 2k；超过 2k 的请求在提交前 422。sidecar 不在才回落直连。

```
POST /v1/flux-3.1-image      官方 FLUX 3.1 JSON（/v1/flux-3-1-image 同义；
                             /v1/flux-3-image 为历史别名）：
  prompt*                    string
  images                     string | string[]，URL/base64，≤10（带 mask ≤9）
  mask                       string：仿真 i2i + 回贴；white=可改、black=保留、
                             gray=线性混合；mask 时 images≤9，输出固定 PNG，
                             resolution/aspect_ratio 必须 match_first_image/auto，
                             width/height 必须等于 images[0]
  width/height               官方 0.25MP~16.8MP、≤8:1；本部署匿名上限 2048px
  aspect_ratio               官方枚举（21:9…9:21、match_first_image、auto）
  resolution                 1MP/2MP/1k/2k/hd/fhd/auto/match_first_image 可兑现；
                             4MP/8MP/12MP/16MP/4k/qhd/uhd → 422（超 2k 上限）
  mode                       fast | quality（官方路径默认 quality；别名默认 fast）
  output_format              jpeg | png（本地转码）
  bounding_boxes             官方 0~1 [y_min,x_min,y_max,x_max]，≤32；
                             from/src_bbox（参考对象移动）→ 422
  safety_tolerance           只接受缺省/2；其它值 → 422（上游无此旋钮）
  grounding                  只接受 off；auto/force → 422
  user / version             接受并忽略（version 只允许 latest）
  webhook_url/secret         **422**（本服务只支持轮询）
→ {"id","polling_url","cost":null,"input_mp":null,"output_mp":null}

GET  /v1/get_result?id=      → {"id","status":"Pending|Ready|Error","result":{"sample":url},
                                "progress","details"}
GET  /v1/flux3-image/results/{imageToken}    sample 的实际图片（JPEG/PNG 按内容）
```

说明：

- **鉴权**：`POST /v1/flux-3-image` 接受官方 `x-key` 头，设 `BFL_NATIVE_API_KEY`
  后强制校验（缺省不校验）。**`GET /v1/get_result` 永不校验** —— `polling_url`
  是能力 URL，官方客户端拿到后裸 GET、不带任何头；`id`（桥路径 uuid4 /
  直连路径上游 pollToken）即凭证。产物端点本来就是能力 URL，也免鉴权，
  在轮询上加 key 保护不了资源，只会让每次轮询 401（2026-11-05 生产实测）。
- **bounding_boxes 两种坐标都收**：官方 3.1 是 0~1 的
  `[y_min, x_min, y_max, x_max]`；历史 0~1000 的 `[x1, y1, x2, y2]` 继续兼容
  （按数值是否 >1 自动判别）。最多 32 个；`from`/`src_bbox` 参考对象移动暂不支持。
- **webhook 不支持**（仅轮询）；`images` 的 URL 输入由本服务代为下载。
- **官方 3.1 字段的实现边界**：能兑现的直接生效（mode/resolution/width/height/
  aspect_ratio/bbox/output_format）；上游没有旋钮的（grounding/safety_tolerance/
  webhook/from+src_bbox）一律 422，**不静默丢弃**。
- **mask 是仿真**：上游 Playground 只认 boxes，没有像素 mask。本服务用
  i2i 生成后按 mask 回贴：mask 外与 `images[0]` 解码像素完全相等，mask 内
  编辑力度取决于模型；gray 按比例混合。因此输出必须是 PNG（JPEG 会破坏
  未编辑像素），且输出尺寸固定为 `images[0]`。
- t2i（无 `images`）按 `mode=t2i` 提交上游，2026-11-05 公网实测已出图。
- **`width/height` 的落地方式**：Playground 上游只有「档位 + 比例」，没有精确宽高旋钮。
  本服务按「能覆盖目标长边的最小档位 + 最近合法比例」提交，拿到图后先 cover-crop
  到目标比例、再 LANCZOS 到精确像素（`2048×2048` 正好落在 2k/1:1，**不做任何重编码**）。
  长边 >2048 在提交前直接 422（MPS 已移除）。像素契约与官方一致，但非档位尺寸
  是「生成后裁切」，不是模型原生按该像素生成。

### curl 示例

> `$KEY` = 部署里的 `BFL_NATIVE_API_KEY`。**轮询不要带任何头** —— `polling_url` 本身就是凭证。
> 生成通常 8~40s；公网 `bfl.1task.cn` 的轮询会间歇性吃 25s 超时，
> 客户端必须自带重试，否则会把正常任务误判为失败。

**文生图（无 `images`）**

```bash
curl -sS https://bfl.1task.cn/v1/flux-3-image \
  -H 'Content-Type: application/json' \
  -H "x-key: $KEY" \
  -d '{"prompt":"a single red apple on a white table, studio lighting","resolution":"1k","aspect_ratio":"1:1"}'
# → {"id":"fa0719…","polling_url":"https://bfl.1task.cn/v1/get_result?id=fa0719…","cost":null,"input_mp":null}
```

**图生图（公网 URL）**

```bash
curl -sS https://bfl.1task.cn/v1/flux-3-image \
  -H 'Content-Type: application/json' \
  -H "x-key: $KEY" \
  -d '{"prompt":"same scene, warmer light","images":["https://example.com/in.png"],"resolution":"1k","aspect_ratio":"1:1"}'
```

**图生图（本地文件转 base64）**

```bash
# macOS: B64=$(base64 -i in.png | tr -d '\n')
B64=$(base64 -w0 in.png)
curl -sS https://bfl.1task.cn/v1/flux-3-image \
  -H 'Content-Type: application/json' \
  -H "x-key: $KEY" \
  -d "{\"prompt\":\"same scene, warmer light\",\"images\":[\"data:image/png;base64,$B64\"],\"resolution\":\"1k\",\"aspect_ratio\":\"1:1\"}"
```

**轮询到终态（裸 GET + 重试）**

```bash
ID=fa0719…                      # 上一步返回的 id
for i in $(seq 1 60); do
  R=$(curl -sS --retry 3 --retry-delay 1 --retry-all-errors \
        "https://bfl.1task.cn/v1/get_result?id=$ID")
  echo "$R"
  echo "$R" | grep -qE '"status":"(Ready|Error)"' && break
  sleep 3
done
```

**取图**（`result.sample` 是 24h 本地 blob 代理链）

```bash
curl -sS -L -o out.png "$(echo "$R" | python3 -c 'import json,sys;print(json.load(sys.stdin)["result"]["sample"])')"
```

## 逆向结论（上游契约）

浏览器 fetch hook + 网络抓包实测：

### 1. 提交任务

```
POST https://flux-tools.bfl.ai/api/flux3-image/generate?source=image_studio
Content-Type: multipart/form-data
（匿名，无 Authorization；但 POST 必须带 Origin/Referer/sec-fetch-* 同源头，否则 403 空体）
```

| 字段 | 类型 | 实测值 |
| --- | --- | --- |
| `mode` | string | `t2i` / `i2i` |
| `model` | string | `flux-3-1-image`（本服务固定；上游另有 `flux-3-image` / `flux-3-image-klein`） |
| `speed` | string | `fast` / `quality`（仅 3.1 认） |
| `prompt` | string | 全局指令；region 模式下可为空串 |
| `aspectRatio` | string | `auto` |
| `resolution` | string | `1k`（本服务默认），档位 768sq/1k/1.5k/2k |
| `boxes` | JSON 字符串 | `[{"id":"b-muzslh3m-4","box":{"x":0.3,"y":0.3,"w":0.4,"h":0.4},"instruction":"change the wheels to gold","source":"user"}]`（0~1 归一化坐标） |
| `image` | file(png) | 当前画布整图（约 4MB PNG） |
| `references` | JSON 字符串 | `[]`（参考图，未验证非空结构） |

响应：`{"status":"submitted","requestId":"<uuid>","pollToken":"...","prompt":"..."}`

### 2. 轮询

```
GET /api/flux3-image/status?pollToken=...
→ {"status":"pending"}
→ {"status":"ready","imageToken":"..."}     （实测约 20~30s 出图）
→ {"status":"error","error":"..."}          （如 token 非法：400 + "Invalid or expired image result token."）
```

### 3. 取图

```
GET /api/flux3-image/media?imageToken=...   → image/png 字节流
```

### 防护与鉴权

- 无需登录、无需 cookie（`/api/flux3-image/*` 三个端点全部匿名）。
- 站点前面是 Vercel Security Checkpoint：普通 curl 直接吃 HTML 拦截页；
  `curl_cffi impersonate="chrome"` 可直接通过（GET/POST 均可）。
- **POST generate 缺 `Origin`/`Referer`/`Sec-Fetch-*` 头 → 403 空体**；补上即 200。
- `/api/credits/context`、`/api/auth/refresh` 是站点计费/登录体系，适配器不需要。

## OpenAI 兼容接口

### `POST /v1/images/edits`（核心，已端到端验证）

multipart 字段：

| 字段 | 说明 |
| --- | --- |
| `image` / `image[]` | 必填（≥1 张），任意常见格式（自动转 PNG）。**重复该字段即多图生图**：多图一律走上游 composition：第 1 张作为**编辑目标**、与其余图一起按 `references` 转发，`mode` 由适配器置 `t2i`（2026-10-26 契约修订，见「已知边界」）。两种拼法都接——`image[]` 是 OpenAI 官方 curl 示例的写法，重复 `image` 是 openai-python SDK 的写法（2026-10-20 实测两者均出图） |
| `prompt` | 全局编辑指令 |
| `mask` | 可选，OpenAI 语义（透明=可编辑区）；自动求连通域外接矩形 → 上游 `boxes`，每框 instruction=prompt |
| `n` | 1~4，并发提交 |
| `size` | `1024x1024` 等 → 自动映射最近似的 `aspectRatio` |
| `response_format` | `b64_json`（默认）或 `url` |
| `boxes` **（扩展）** | 直接传上游 JSON，玩转精确区域编辑（可含每区域独立 instruction） |
| `aspect_ratio` / `resolution` / `mode` **（扩展）** | 透传上游（默认 `auto` / `1.5k` / `i2i`） |

多图生图（2026-10-20 端到端实测）：主图「白瓷马克杯+木桌」+ 参考图「黄色橡皮鸭」，
prompt 要求把鸭子放进杯子，输出同时保留了两张源的要素（杯体/木桌/光影来自主图，
鸭子造型与橙喙来自参考图），50~55s 出图。合成基准图与产物在 `saved_images/multi_ref/`。

一条命令的现成脚本：`bfl2openai/tests/curl_multi_edit.sh`（自动读 `.env` 取 key、自动
`--noproxy '*'`、解码 b64 落盘，图片数量不限）。

```sh
cd bfl2openai/tests
./curl_multi_edit.sh out.png "Put the duck into the mug" mug.png duck.png
SPELL=image ./curl_multi_edit.sh out_sdk.png "Put the duck into the mug" mug.png duck.png
```

脚本内部就是下面这条 curl（`SPELL` 只换字段名）：

```sh
curl -s --noproxy '*' -X POST http://127.0.0.1:8977/v1/images/edits \
  -H "Authorization: Bearer $BFL2OPENAI_API_KEY" \
  -F "image[]=@mug.png" -F "image[]=@duck.png" \
  -F "prompt=Put the duck into the mug" -F "resolution=1k" -F "response_format=b64_json"
```

两条拼法实跑对照（2026-10-20）：`image[]` 46s / 1.24MB，`image` 47s / 1.27MB，
画面一致（`saved_images/multi_ref/curl_bracket.png` vs `curl_sdk.png`）。

响应（OpenAI 格式）：

```json
{"created": 1791479981, "data": [{"b64_json": "..."}], "usage": {...}}
```

### 其他端点

- `POST /v1/images/generations` — 文生图，**也支持多垫图**（2026-10-25 实测）：
  `image` 可为字符串或字符串数组（base64 / data URI / URL / `@image#N` handle），
  `image[0]` 是画布、其余作为上游参考图部件转发，最多 10 张（超出 400 `at most 10 images`）。
  不传 `image` 时按 `mode=t2i` 提交。

  ⚠️ **prompt 必须明确指名要放入/改变的物体**，否则上游会近乎原样返回画布（实测模糊指令
  「把参考图里的所有物体摆到一起」的输出与画布 mean pixel diff ≈ 2~3、>32 差异像素占比 0%，
  看起来像"多图没生效"）。点名物体后两张/三张垫图都确实被消费：
  「把第二张的黄鸭放进杯子」→ 鸭子进杯；再加「第三张的红方块放到杯旁」→ 红方块出现。

  再实测（2026-10-25，8 张「动物持数字牌 1~8」竖图）：`image` 传 8 条 URL、prompt 只说
  「严格按参考图的顺序让动物一字排开合影」→ 输出只有画布那张（狮子举 1）被搬进广场，
  其余 7 张零贡献；改成逐只点名（狮子牌1／大象牌2／熊猫牌3／长颈鹿牌4／斑马牌5／
  棕熊牌6／企鹅牌7／兔子牌8）后 **8 只全部出现、顺序与牌号全对、造型与参考图同款**
  （产物 `saved_images/multi_ref_8animals/D_named_8animals.png`）。⇒ 参考图张数不是
  瓶颈（8 张照吃），瓶颈全在 prompt 有没有逐个指名物体。

  补充两轮反例（同素材，产物同在 `saved_images/multi_ref_8animals/`）：
  ① 只点名前 3 只（狮子/大象/熊猫）+「后面 5 只严格按参考图顺序依次补齐」→ 出 7 只、
  **牌 4 整只缺失**，补出来的 4 只是同款卡通猫（物种与造型全错）
  `E_partial_3named.png`；② 改成纯序号指代「从左到右依次是参考图第1张…第8张里的那只
  动物」→ 同样 7 只、牌 5 缺失，除画布狮子外全是瞎编猫 `F_index_refs.png`。
  ⇒ 上游对 references 的消费是**名词驱动**：prompt 没写出的物种不会去参考图里检索，
  「按参考图顺序」「第 N 张」这类序号指代一律无效，必须逐个写出可辨识的物种名。
  **size 像素写法决定档位（2026-10-26 补，10-27 加 768）**：`"768x768"`→768sq、
`"1024x1024"`→1k、`"1536x1024"`→1.5k、`"2048x2048"`→2k（OpenAI 客户端按 size 预期
输出像素，此前一律落默认 1.5k 档，"1024x1024" 实际出 1536²）；比例写法不受影响；
**显式 `resolution` 永远优先**；长边 >2048 直接 422（MPS 已移除）。
  长边 ≤768 一律落 768sq（上游真实档位，实测真出 768×768）；此前缺这一档，
  `size=768x768` 会被上舍入到 1k 拿 1024²。**注意档位是上舍入取档，不是逐像素精确**：
  介于两档之间的尺寸会拿到上一档的像素（如 800→1k 得 1024²）。

  `size` 两种拼法都认（2026-10-25 修）：`"3:2"` 比例写法 + `"1536x1024"` 像素写法，
  分隔符 `x` / `×` / `*` / 大小写不敏感，都走同一套解析。修前只认小写 `x` 的像素写法：
  `size:"3:2"` 静默落 `auto`（横图请求回来是 1488×2731 竖图，无报错），
  `"1536×1024"`（全角乘号）同样失效且长边也解析不到。非法值（`"foo"`、`"10:1"`）
  仍 fallback `auto`。像素写法的长边超过 2048 会直接 422（MPS 已移除），
  比例写法只影响 `aspectRatio`。映射单测见 `tests/test_size_tier.py`。

  **档位标签写法也认（2026-12-09 补）**：上游 studio 的 UI 把档位显示成
  `768 / 1K / 1.5K / 2K`，客户端照着界面传 `size: "2K"` 时按别名表换算到 line 值
  （`"768"`→`768sq`、`"1K"`→`1k`、`"1.5K"`→`1.5k`、`"2K"`→`2k`，官方面积写法
  `1MP/2MP` 同样接受）。修前这类标签解析不到长边，会静默落默认 1.5k 档——
  `size:"2K"` 实际拿 1536² 而不是 2048²，且无任何报错。

  **显式 `resolution` 走白名单（2026-12-09 补）**：`768/1k/1.5k/2k` 及别名
  （`768sq/1K/1.5K/2K/1MP/2MP`）归一化后生效；`4k/8k/uhd/4MP…` 仍回
  「supports up to 2K」的能力错误；未知值（如 `"ultra"`）提交前 422
  （此前原样透传给 sidecar/上游，错误要么晚到要么被静默换档）。
- `GET /v1/images/results/{imageToken}` — 本地 blob（24h）或上游 media 代理。
- `GET /v1/models` — 规范名 + 全部历史别名（别名用 `root` 指回规范名）。
- `GET /healthz` — `{ok, model, aliases, upstream}`。

#### 契约细节（2026-12-09 全形态实测后补齐）

**`size` 三件套回显。** 上游只有「档位 + 比例」两个旋钮，`size` 只是意图：
t2i 传 `1920x1080` 落在 1.5k 实际出 1536×864；i2i 更是**保画布、只缩不放**
（512/640 的输入原样返回，`size` 完全不放大）。响应项现在带三个字段：

```json
"data": [{ "b64_json": "…",
           "size": "1920x1080",          // 产物真实像素（事实）
           "size_requested": "1920x1080", // 客户端原话（意图）
           "size_applied": "resampled" }] // native | resampled | ratio_only
```

- 比例一致（±2%）→ 服务端 LANCZOS 重采样到精确像素，`resampled`；
- 比例不一致 → **不裁不补**（改构图比丢像素更糟），`ratio_only`，`size` 是画布事实；
- 上游原生就命中 → `native`。

**画布放大可回显。** 图生图的画布面积 <512²（约 0.26MP）时会等比放大到该下限
（上游生成期的面积判据；640×480 这类常见尺寸不受影响），此时响应项多一个
`input_resized: "400x400->512x512"`，告诉客户端产物基于重采样过的输入。

**`response_format` 是枚举。** 只收 `url` / `b64_json`（缺省 `b64_json`）；
其它值（`"png"`、数字、数组）在提交前 **400**，不再静默归一成 b64。

**`n` 容错。** `n` 解析不出来（`"abc"`、数组、对象）→ **静默按 1**，不报 500；
能解析的值仍由 `max(1, min(n, 4))` 收敛（`n=5` → 4 张）。同步端点不保证
`data` 长度等于 `n`（并发时有失败项会被丢）。

**`usage` 有真实计量。** `{"generated_images": N, "input_tokens": 0,
"output_tokens": 0, "total_tokens": 0}` —— 上游没有 token 概念，token 三件套
只为形状兼容；按张计费请读 `generated_images`。

**`image` 接受上传句柄。** `@image#N:filename`（`POST /v1/uploads` 返回的 `ref`）
可直接放进 `image`，与 native 端点的 `images` 同一套解析；未知/过期句柄 400
`unknown or expired image reference`。

**引用图失败已脱敏。** 格式错误照旧给出指引（`must be http(s) URLs, data URIs
or base64`）；URL 拉取失败（含出口代理栈信息）只回
`reference image could not be loaded`，细节只进服务端日志。

**响应头。** `X-Bfl-Model-Requested` / `X-Bfl-Model-Resolved` 之外新增
`X-Bfl-Speed: fast|quality` —— 否则 quality 档有没有生效只能靠耗时猜。

### 模型路由与别名（2026-12-07）

本服务**只实现 FLUX 3.1**（image-studio 端点）。所有对外模型名都兜底到
`flux-3-1-image`，默认 `speed=fast`；只有显式 quality 名字走 quality。

| 对外 `model` | 上游 `model` | `speed` |
|---|---|---|
| `flux-3.1-image`（规范名，`BFL2OPENAI_MODEL`） | `flux-3-1-image` | `fast` |
| `flux-3.1` | `flux-3-1-image` | `fast` |
| `flux-3.1-image-quality` | `flux-3-1-image` | `quality` |
| `flux-precise-edit` / `flux-3-image` / `flux-3` / `flux-kontext-*` / `flux-3-image-klein` | `flux-3-1-image` | `fast` |

- 每个请求都显式下发 `model`，不吃 playground 缺省值。
- **命名陷阱**：对外是点号 `flux-3.1-image`，上游枚举是连字符
  `flux-3-1-image`；写错会 400（2026-11-16 的 `flux-3-klein` 已踩过一次）。
- 列表与识别均**大小写不敏感**、忽略首尾空白；`BFL2OPENAI_MODEL_ALIASES`
  （逗号或分号分隔）可再追加历史别名。
- 响应头回写 `X-Bfl-Model-Requested` / `X-Bfl-Model-Resolved`，可确认没落到别的渠道。
- 默认**宽松**：未登记的名字照样出图（3.1 fast 兜底），只记日志；要收紧设
  `BFL2OPENAI_MODEL_STRICT=1` → 未登记名字直接 404 `model_not_found`。

### 鉴权（适配器自身）

设 `BFL2OPENAI_API_KEY` 后要求 `Authorization: Bearer <key>`；不设则不鉴权。

## 运行

```sh
/Users/betterme/.workbuddy/binaries/python/envs/default/bin/pip install -r requirements.txt
cd ..   # bfl2openai 的上级（bfl/）
/Users/betterme/.workbuddy/binaries/python/envs/default/bin/python -m uvicorn bfl2openai.server:app --host 127.0.0.1 --port 8977
```

### 快速验证

```sh
curl -s -X POST http://127.0.0.1:8977/v1/images/edits \
  -F "image=@tests/sample_input.png" \
  -F "prompt=change the background color to solid blue" \
  -F "response_format=b64_json" | python3 -c "import json,sys,base64;d=json.load(sys.stdin);open('out.png','wb').write(base64.b64decode(d['data'][0]['b64_json']))"
```

实测：提交 1.6s，生成约 26s，全链路约 33s 返回 1536×1536 PNG。

### 精确区域编辑（boxes 扩展）

```sh
curl -s -X POST http://127.0.0.1:8977/v1/images/edits \
  -F "image=@photo.png" \
  -F 'boxes=[{"box":{"x":0.3,"y":0.3,"w":0.4,"h":0.4},"instruction":"change the wheels to gold"}]' \
  -F "response_format=b64_json"
```

## 上传体积预算与短边地板（2026-10-26 / 2026-12-01）

两条提交路径（curl_cffi 直连 / 浏览器出口 sidecar）现在共用同一套预算
（`payload.fit_body_budget`）：主图 60%、参考图均分剩余，各图独立降档
（PNG 2048→1536→1024→768，再 JPEG q85/q75），总量压进 4MB。

同一关还兜住**短边地板**：上游对 `images` 每一项要求 ≥256×256，短边不足
直接 422 `Images[N] dimensions must be at least 256x256 pixels`（openapi 未记录）。
短边不足的图会被**等比放大**到 256（不裁剪、不改内容），降档梯子也不得把短边
压到 256 以下——地板优先于长边上限。典型踩坑：64×64 图标、2000×120 横幅。

> 历史回归：`BROWSER_PRIMARY=1` 上线时 sidecar 路径直接转发原始字节，
> 绕过规范化——11.5MB 的图本可压到 2.76MB 正常出图，实际吃上游
> `413 Request Entity Too Large`，还被包成 502。现已在 `server.run_job`
> 与 `native._bridge_run` 两处补齐，413 也单独映射成 `413 +
> invalid_request_error`（提示缩图），不再伪装成服务故障。
>
> 2026-12-01：上游 422（`Images[2] dimensions must be at least 256x256 pixels`）
> 曾被 sidecar 折成 502，对外只剩 "upstream temporarily unavailable"，客户端
> 于是无限重试。现 sidecar 对 413/422 原样上行，适配层映射 `400 +
> invalid_request_error`（文案点明 256×256 下限）。

## 已知边界

- **图生图的画布有面积下限（2026-12-09 线上实测）**：上游 submit 只校验 256×256
  短边，小画布要到**生成阶段**才 422。判据是**面积**不是短边 —— 480×480（230k）
  失败、640×480（307k，短边同为 480）成功。适配层按 512²（262k）为界：低于它
  等比放大到 ≥262k，已知可用的尺寸（640×480、512×512）一个不动；响应项回显
  `input_resized: "400x400->512x512"`。放大只作用于画布，t2i 与参考图仍守 256 短边地板。
- **频控/免费额度（2026-10-09 实测）**：匿名无登录，顺序 40 连发 + 瞬时 10 并发全部 200，
  当天累计 54+ 次成功提交**未触发任何限流或额度错误**，响应也无 x-ratelimit-* 头。
  即：**可观测区间内没有"每天免费 N 张"的硬上限**。唯一限制是校验型的——
  输入图 <256×256 会被 422 拒绝（不消耗额度）；适配器已在
  `payload.normalize_image` 把短边等比补到 256，正常链路不会再撞这条。站点有登录 credits 体系但匿名链路未接，
  BFL 随时可能收紧，请勿高并发滥用；复测脚本 `tests/probe_ratelimit.py`。
  **2026-10-26 修订**：已观测到 `429 You've used today's 30 free generations`（按出口 IP 计），
  早期「未触发任何限流/额度」的结论已不成立；现网靠 socks 代理池轮换出口 IP 规避。
- `references`（参考图）**2026-10-26 实测定型**：上游 `mode` 枚举只有 `t2i` | `i2i`，
  canvas（`image` 部件）与 references **互斥** —— `i2i`+canvas+refs → 400
  `A composition must not include a canvas image.`；`i2i`+refs 无 canvas → 400
  `An image is required for an edit.`；只有 **`t2i`+refs 无 canvas** 能出图。
  语义是「第一张参考图即编辑目标」（上游 prompt 模板原文 `Edit the first reference image.`）。
- **区域编辑与参考图互斥**：`boxes`/`mask` 是画布坐标指令，composition 是整图语义。
  两者同时出现时适配器直接返回 **400**，而不是让上游 400 被包成 502 且 boxes 静默失效。
- `aspectRatio` 只实测 `auto`（其余值透传由上游校验）；`resolution` 五档已全实测（见顶部档位表）。
- 上游为 BFL 官方免费 Playground，**有速率限制与内容审核**（站点计费体系未接入），
  请勿高并发滥用；商用请走 BFL 官方 API（api.bfl.ai）。
- 兼容性依赖上游未公开契约，站点改版可能失效——`analysis/` 留有抓包与前端 chunk 便于复溯。

## 目录

```
bfl2openai/
├── server.py       # FastAPI：OpenAI 兼容层
├── upstream.py     # curl_cffi 上游客户端（generate/status/media）
├── bridging.py     # mask→boxes、size→aspectRatio、图片规范化
├── requirements.txt
└── tests/          # 测试图、E2E 响应样例、结果图
analysis/           # 逆向素材：网络抓包导出、前端 JS chunk、分析笔记
```
