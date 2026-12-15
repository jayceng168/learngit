# xcapi-gateway

装完之后，**DSH / Codex CLI / Magpie** 的长会话不会再被上游的「100 轮上限」掐断，
偶发的 5xx / 524 / 连接重置，以及 HTTP 200 后才出现的 SSE/JSON `upstream_error`，也会自动重试。

本项目授权 [DSH Plugin](https://dsh-plugin.org/) 收录本仓库，并在该站展示插件信息。

> `session_turn_limit_exceeded` 是**上游服务端**的限制（星匣这类中转），客户端里没有开关。
> 本项目不改上游，而是在**请求发出前**重新组织对话，让它的计数永远不越线——内容不删。

实测口径：`assistant 消息数 + 各类 *_call 条目数 ≥ 100` 即报错。网关默认把上限定在 85，留余量。

---

## 安装

### 作为 DSH 插件（推荐）

```
dsh plugin --profile web add github:jayceng168/learngit
```

桌面宿主把 `web` 换成 `desktop`：

```
dsh plugin --profile desktop add github:jayceng168/learngit
```

装好后重启 DSH。插件在每次启动时自己完成：把网关装到 `%LOCALAPPDATA%\xcapi-gateway`、
拉起主网关；同时探测 Magpie 当前实际监听地址（`~/.config/magpie/gateway.json`，读不到时查
Magpie 进程的实时监听端口），在它前面再起一个桥接网关，并把 DSH / Codex / Magpie 等客户端里
指向 Magpie 旧地址的 `baseURL` 自动改到桥接地址。桥接端口首次安装时从空闲回环端口里选，
平时保持不变；如果该端口被 Magpie 或其他进程占用，会自动改用新的空闲端口并同步所有客户端。
Magpie 换端口时，`config_watch.py` 会自动发现并同步桥接上游。桥接监听端口变化时，
守护进程只重启自己启动的网关子进程。新端口的 `/healthz` 必须返回匹配的服务名、监听端口和上游端口，
插件和监视器才会更新客户端地址；这项检查不代表上游模型一定可用。

> 双上游：`xingchiapi → 主网关`，`Magpie 本机 → 桥接网关`。不管你在 DSH 里选的是
> `xingchiapi` 的模型还是 Magpie 的 `auto/*` 模型，请求都会经过折叠网关，不会换个模型就漏。
> 直接写 `https://api.xingchiapi.com` 的客户端配置也会被自动改到主网关。

同时自动做两处 DSH 适配：

- 给所有指向本网关的 DSH provider 补 `streamIdleTimeoutMs: 1800000`。默认值是 300 秒，长推理/长工具链会报
  `pi-ai stream idle timeout after 300000ms`；插件启动时会同时写配置文件并热更新当前 `llm-pi-ai` 设置，
  `install.ps1 -Dsh` 也会在 DSH 启动前写入，保证第一次启动就生效。
- 在每个 agent 创建时给 `write` / `edit` / `apply_patch` / `pwsh` / `bash` 加参数清洗：模型偶尔会带空
  `justification`（或只带 justification 不带 sandbox_permissions），工具会直接报
  `invalid justification: expected a non-empty sentence`。清洗后按默认（不提权）策略执行，不再中断。

也可以直接装本地目录（当前开发目录）：

```
dsh plugin --profile web add D:\my-projects\xcapi-gateway
```

或在 **插件 → 添加插件** 里直接选本仓库目录。

### 没有 DSH 的机器

```
gateway\install.cmd      # 双击，自动探测 DSH / Codex / Magpie 并全部接线
gateway\uninstall.cmd    # 还原
```

带参数：

```powershell
powershell -ExecutionPolicy Bypass -File gateway\install.ps1 -All
powershell -ExecutionPolicy Bypass -File gateway\install.ps1 -Dsh | -Codex | -Magpie
powershell -ExecutionPolicy Bypass -File gateway\install.ps1 -All -DryRun    # 只看会改什么
powershell -ExecutionPolicy Bypass -File gateway\install.ps1 -All -Restart   # 升级代码后强制重启网关
```

`-Restart` 用于重启主网关。升级已有部署时，需在没有进行中请求时重新启动更新过的网关、守护进程和监视器，单纯复制文件不会替换运行中的代码。

卸载前先禁用 DSH 插件，避免后台再次改写。客户端首次改写前保留 `*.bak-gw`；
卸载脚本只自动还原备份和当前文件均与 `*.bak-gw.sha256` 记录相符的已知配置。
手改过、备份已变化或缺少记录的旧配置会跳过并提示，请手动比对备份，确认地址不再指向已停用的网关。

## 仓库结构

仓库根目录**就是插件包**（`package.json` + `index.js` 导出 `apply(ctx)`），
网关本体在 `gateway/`，两边是同一份代码，没有第二份副本。

```
package.json        插件清单（dsh.bundle.patch 指向 cordis.patch.yml）
index.js            插件入口：部署载荷、拉起网关、接线 Codex / Magpie
cordis.patch.yml    注入 DSH 的 bundle 补丁
gateway/            独立网关：gateway.py / run.py / config_watch.py / magpie_bridge.ps1 / 一键安装脚本
locale/             插件文案（zh / en）
docs/DETAIL.md      实现细节：折叠、摘要、重试怎么做的
```

## 它做了什么

```
DSH / Codex / Magpie
        │
        ├── xingchiapi 模型 ──────────────► xcapi-gateway      主网关（默认 127.0.0.1:3455）
        │                                     │ ① UA 伪装成 codex_cli_rs/0.50.0
        │                                     │ ② 轮次折叠：老对话搬进 instructions（不丢内容）
        │                                     │ ③ 超上下文预算时才摘要 / 截断（可配）
        │                                     │ ④ 429/5xx/524/连接重置/200 SSE失败 自动重试
        │                                     ▼
        │                                   api.xingchiapi.com
        │
        └── Magpie auto/* 模型 ───────────► magpie bridge      自动选择空闲端口
                                              │ 同一套折叠 / 重试 / 缓存逻辑
                                              ▼
                                            Magpie 当前监听地址（运行时发现）
```

插件层另外做两件事：⑤ 给所有指向本网关的 DSH provider 补
`streamIdleTimeoutMs: 1800000`（默认 300s，长推理会超时）；⑥ 给每个 agent 的
`write` / `edit` / `apply_patch` / `pwsh` / `bash` 清洗空 `justification`。
`config_watch.py` 每 3 秒检查 DSH / Codex / Magpie 等客户端配置，发现被改回 Magpie 旧地址
或直连 `api.xingchiapi.com` 时，自动改到对应的本地网关。

| 情况 | 处理 | 是否有信息损失 |
|---|---|---|
| 单元数 > `unit_limit`（默认 90） | **高水位惰性冻结 + 纯追加不可变块**：尾部再次越线前逐字节复用已有冻结块（不重折）；现代全段缓存模型默认落地为 `input` 头部不可变 `user` 块（0 单元计数、不改 `instructions`），老 `gpt-6.1-*` 自动落地为 `instructions` 纯追加块 | 无 |
| 折叠后仍超上下文预算 | 按窗口**摘要**（调模型压缩，带缓存） | 有，但保留要点 |
| 摘要失败 | 退回截断，并标注省略了多少 | 有 |

两条线都支持：`POST /v1/responses`（Codex / DSH）与 `POST /v1/chat/completions`（Magpie），
各自计数、各自折叠。`GET /healthz` 返回 `{"ok": true, ...}`。

## 实测结论

- 上游的拒绝阈值是**单元数 ≥ 100**：99 通过，100 返回 400。
- 把 200 轮对话折叠成 0 个单元后请求返回 200，且模型答出了埋在早期轮次里的标记串 `ZEBRA-7731`。
- 真实流量连续 26 次折叠，0 次 400。
- 重试路径桩测：`503 ×2 → 200`，2.0 秒。
- HTTP 200 SSE `response.failed` 桩测：第 1 次失败、第 2 次成功，客户端只收到最终正文，`X-Xcapi-Retried: 1`。
- HTTP 200 JSON `upstream_error` 桩测：同样整请求重试并返回最终结果。
- 已输出正文后再失败：原样转发、不重试，避免重复输出。
- 摘要路径：7628 token 的早期段落压到 697 token，关键标记保留。

## 缓存（命中率）

### 实测到的事实

- **单个请求的缓存命中上限是 `cached_tokens / input_tokens ≈ 2/3`（约 67%）**。10K、16K、59K token 的 prompt，在 xingchiapi 和 Magpie 上都是这个比例；换 key、换服务商、加 `prompt_cache_retention: 24h`、复用连接、加 `cache_control`、回声 `X-Codex-Turn-State` 都改变不了。
- 更精确的实测：上游**只缓存 `instructions` / system 前缀**，且只记其中约 2/3；`input` 里的 user/assistant 消息**完全不参与缓存**。
  - 5 条 user 消息 → 6 条 → 10 条，`cached_tokens` 始终只有 2,786（系统提示），新增消息 0 命中；
  - 8.8K 字符的 `instructions`，第二次请求命中 4,004 / 6,045 = 66.2%；`instructions` 末尾追加 5 字符后仍命中 3,917 = 64.7%（只失效新增的 ~87 token）。
  - 因此「按轮拆成多条 user 消息」(`flatten_split_messages`) **并不能提升缓存**；45→46 轮的实测只有 11.6%–11.8%。
- 正确的做法是 **`flatten_into_instructions: true`**：把旧轮次原文按批搬进 `instructions`（系统提示前缀），`input` 只保留最近几轮。`instructions` 每 `instr_fold_block`（默认 5）轮才追加一批，批内逐字节不变，缓存可持续命中；实测 45–100 轮在 **41%–66%**（冷热混合，冷启动首 1–2 次 0%），明显高于旧方案的 11%；100 轮（200 个单元，已超上游 100）实测仍返回 200。
- 想达到 80%+：**GPT-6.1 Sol 这个模型本身做不到**（67% 是模型/上游记账上限，换哪个网关都一样）。需要 80%+ 时只能用缓存口径更好的模型（例如 `deepseek-v4.1-flash` 实测 98%+），这不是网关能改的。

### 看真实命中率

网关按每个请求上游返回的 `usage` 记账（不是估算），汇总在：

```text
http://127.0.0.1:3455/__gateway/cache_stats          # JSON
http://127.0.0.1:3455/__gateway/cache_stats?format=html  # 网页
```

返回里包括：总请求/输入/缓存读/命中率、按模型的命中率与**实测上限**（`max_hit`），以及最近 500 条请求。目标值由 `cache_target_hit` 配置（默认 0.8）；当实测上限低于目标时，`verdict` 会明确说明这是上游/模型上限，避免把不可达目标误当成网关问题。

相关配置（`gateway_config.json`）：

| 键 | 默认 | 作用 |
|---|---|---|
| `unit_limit` / `chat_unit_limit` | `90` | 触发折叠的单元数高水位上限（离上游 100 硬限留 10 单元余量） |
| `sticky_fold` | `true` | 开启高水位惰性冻结 + 纯追加不可变块；未再次越线前逐字节复用旧块，保护前缀缓存 |
| `fold_target` | `"auto"` | 冻结块落地位置：`"auto"`（`gpt-6.3-*`/`deepseek-*` 等现代模型走 `input` 不可变 `user` 块，老 `gpt-6.1-*` 走 `instructions`）、`"input"` 或 `"instructions"` |
| `sticky_tail_units` | `20` | 触发新块冻结时保留在尾部的结构化单元数目标值 |
| `cache_stats` | `true` | 是否记录并暴露缓存统计 |
| `cache_target_hit` | `0.8` | 目标命中率，仅用于判定/展示 |
| `flatten_into_instructions` | `true` | 兼容开关（仅在 `sticky_fold: false` 时生效） |
| `instr_fold_block` | `5` | 兼容开关（仅在 `sticky_fold: false` 时生效） |
| `flatten_split_messages` | `true` | 兜底无损拆分开关（仅在超窗回退且未触发摘要/截断时生效） |
| `cache_key_fill` | `true` | 请求没带 `prompt_cache_key` 时，用 `session_id` 补一个稳定值 |
| `cache_retention` | `""` | 非空时给请求补 `prompt_cache_retention`（如 `24h`） |
| `preserve_client_ua` | `false` | 设为 `true` 时原样透传客户端自带的真实 `User-Agent`（适用于官方新版 Codex 经 Magpie 转发），同时去重大小写重复头 |

## 上游瞬时错误重试

下面的瞬时故障可在输出前由网关静默无感重试（`retry_attempts` 默认 `6`，即 1 次首发 + 最多重试 5 次；DSH 插件以 `dsh-stream` 协议协同，耗尽时附带 `X-Xcapi-Retries-Exhausted` 与 `Retry-After: 15` 避免二次叠乘）：

- HTTP 临时限流 `429`、星匣鉴权过载 `503 API_KEY_AUTH_OVERLOADED`（首次 0.8s 快恢）及 `retry_status` 中配置的服务端错误
- 连接重置、读超时、TLS 握手超时
- **HTTP 200 的 SSE 开头**出现 `response.failed` 等事件，且错误属于临时故障（如 `upstream_error`）
- **HTTP 200 的 JSON** 是 `{"error":{"type":"upstream_error"...}}`

已识别的额度不足、鉴权失败、权限不足等错误不会重复请求。例如，输出前的 `insufficient_quota` 返回 HTTP 429 和该错误码，而不是笼统的 502。网关生成的错误不会复制上游诊断原文。

SSE 和 JSON 预读超时、断流、限额内 JSON 无效或 SSE 达到字节上限仍无正文，均按临时故障处理。超过上限的大 JSON 不做完整校验，按原字节转发。
SSE 开头会缓冲到第一次出现正文事件（`response.output_text.delta`、`response.function_call_arguments.delta` 等）为止；一旦出现正文立即转发。**正文开始输出后若中途再遇到瞬时上游失败**（如 `upstream_error: Upstream request failed`），网关在 `stream_normalize_errors: true` 下将其规范化为 DSH 原生可识别的 `TRANSPORT` 瞬时流错误，由 DSH 自动丢弃半截流并重跑当前步（最多重试 5 次），不再意外终止任务；永久错误绝不改写。

| 键 | 默认 | 作用 |
|---|---|---|
| `retry_attempts` | `6` | 输出前总尝试次数（1 次首发 + 最多重试 5 次） |
| `stream_retry_on_sse` | `true` | 是否对 HTTP 200 SSE 开头的 `response.failed` 重试 |
| `stream_retry_on_json` | `true` | 是否对 HTTP 200 JSON 的错误对象重试 |
| `stream_normalize_errors` | `true` | 是否将流中途瞬时上游失败规范化为 DSH 可自动重试的 `TRANSPORT` 语义 |
| `stream_prebuffer_ms` | `360000` | 每次 HTTP 200 SSE / JSON 响应的预读等待上限（毫秒） |
| `stream_prebuffer_bytes` | `1048576` | SSE / JSON 预读上限；JSON 最多额外读 1 字节以区分刚好读完和超限 |

## 限制（如实说明）

- 上游那条限制本身没有被删掉，只是请求不再触发它；上游换口径就得跟着改。
- 只保护**走网关**的流量。手动把 `baseURL` 改回直连地址的客户端照旧撞墙；插件和
  `config_watch.py` 会自动修回，但前提是插件/监控进程在跑。
- 折叠后老的工具调用是文本形态，内容完整但结构化语义弱化。
- 正文已经开始输出后再中断无法重试（只能靠客户端重发）；网关只保证「还没输出正文」的失败可以透明重试。
- Magpie 会周期性重写自己的配置；`config_watch.py` 会每 3 秒自动修回，不再需要手工重跑。
- Codex 没有请求改写钩子，只能通过 `model_providers` 指过来；DSH 有真插件 API，
  Magpie 的接入点是它的模型注册表——三个客户端的扩展点不同，这是"一个插件"的边界。
- 需要本机有 Python（网关是 Python 写的）。
- 自动接管是**本机配置级**的：它改的是 `~/.dsh`、`~/.codex`、`~/.cache/magpie` 下的
  provider 地址，不修改上游服务端，也不拦截其他机器的流量。

## 排查

```
%LOCALAPPDATA%\xcapi-gateway\gateway.log   网关：折叠、重试、上游状态
%LOCALAPPDATA%\xcapi-gateway\plugin.log    插件：安装、启动、接线
```

手动控制：

```powershell
powershell -File gateway\manage.ps1 status|start|stop|restart|log|test
```

## 维护

`gateway/` 是唯一一份代码，改完直接提交，没有同步步骤。

## 变更记录

见 [CHANGELOG.md](CHANGELOG.md)。版本说明在 [Releases](https://github.com/jayceng168/learngit/releases)。

## License

MIT
