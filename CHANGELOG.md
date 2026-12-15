# Changelog

本项目的所有重要变更都记录在这里。
格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [SemVer](https://semver.org/lang/zh-CN/)。

## [1.3.5] - 2026-12-15

### Added

- **客户端真实 `User-Agent` 原样透传开关（`preserve_client_ua`）**：
  - 新增 `preserve_client_ua` 配置项（默认 `false` 保持向后兼容，可按需开启）：开启后对携带非空 `User-Agent` 的客户端（例如官方新版交互式 Codex 桌面端经 Magpie 转发）原样透传其真实 `User-Agent`，不再降级覆写为旧版 `codex_cli_rs/0.50.0`，并在 `/healthz` 与启动日志中暴露该状态。
  - 请求头转发时统一去重大小写变体的 `user-agent` 头，同时将有效 `User-Agent` 透传至超窗摘要请求 `summarize_text`。
- **HTTP/1.1 `Transfer-Encoding: chunked` 请求体解码支持**：
  - `_read_body` 新增 RFC 9112 分块请求体读取（兼容 `chunked` + `gzip`/`deflate` 组合），兼容 Go / Magpie 等上游代理的流式转发场景。
- **专项回归测试**：新增 `test/test_codex_compat.py`（10 项单元与 loopback 端到端测试），覆盖 `preserve_client_ua`、Codex 工具项无损渲染、`reasoning` 同拍防劈开、`chunked + gzip` 转发及 `prompt_cache_key` 缓存统计。

### Fixed

- **官方 Codex `response_item` 折叠与首包兼容修复**：
  - 修复 `_content_text` 遗漏 `tool_search_output.tools`（及 `result`/`results`）键导致工具搜索结果在折叠后变为`（空输出）`的缺陷，实测 100% 无损保留。
  - 增强 `_safe_cut_points`：新增 `reasoning` 同拍防劈开保护，绝不把 `reasoning` 与紧随其后的 `function_call` / `custom_tool_call` / `tool_search_call` / `assistant` 拆散。
  - 扩展 `_sse_verdict` 对 `response.output_item.added` 的识别范围，从仅识别 `function_call` 扩展至全部 `*_call`（含 `custom_tool_call`、`tool_search_call`、`local_shell_call`）。
- **Codex 会话级与非流式 JSON 缓存统计修复**：
  - 增强 `_CacheMeter`（新增 `feed_json()` 与 `finish()`），修复非流式 JSON（含多行缩进）及无尾换行 SSE 末行漏记 `usage` 的问题。
  - `_forward` 记账优先提取请求体 `prompt_cache_key` 作为稳定会话键，使官方 Codex 经 Magpie 转发后的会话命中率可在 `gateway.log` 与 `/__gateway/cache_stats` 准确追踪。

## [1.3.4] - 2026-12-14

### Added

- **星匣鉴权过载（`503 API_KEY_AUTH_OVERLOADED`）及正文前瞬时故障无感重试（最多 5 次）**：
  - 默认 `retry_attempts` 提升至 `6`（1 次首发 + 最多重试 5 次）；`/healthz` 新增声明 `preoutput-retry-v1` 与 `stream-retry-bridge-v1`。
  - 插件对新版网关发送 `X-Xcapi-Managed-Retry: dsh-stream` 协同标记：正文前瞬时 503/5xx/429 及开场 `upstream_error` 由网关静默重试消化（`API_KEY_AUTH_OVERLOADED` 首次 0.8s 快退避），DSH 界面无感；若 5 次耗尽仍失败，网关附加 `X-Xcapi-Retries-Exhausted` 与 `Retry-After: 15` 防止 DSH 二次叠乘。
- **SSE 流中途瞬时上游错误自动恢复（最多 5 次）**：
  - 新增 `stream_normalize_errors`（默认 `true`），在 SSE 中继流中逐事件识别中途出现的瞬时上游失败（如 `upstream_error: Upstream request failed`、`server_error`、`overloaded` 等，严格豁免额度不足/401/403/400 等永久错误），规范化为 `upstream SSE stream failed (...)`，精准触发 DSH `TRANSPORT` 自动重跑当前步（`maxRetries: 5`），不再无故终止任务。

### Fixed

- 修复 `_read_json_prefix` 处理 HTTP 503/5xx 顶层无 `"error"` 包装 JSON（如 `{"code":"API_KEY_AUTH_OVERLOADED"}`）时未透传 `failed=True` 导致跳过错误码精准识别的缺陷。
- 修复 Chat Completions 工具流分片暂存期中途遭遇上游错误事件时未先 flush 再规范化的问题。

## [1.3.3] - 2026-12-14

### Added

- **高水位惰性冻结 + 纯追加不可变块（`sticky_fold` / `fold_target: "auto"`）**：
  - 将 `unit_limit` 与 `chat_unit_limit` 默认高水位提升至 `90`（`sticky_tail_units: 20`）；折叠后在尾部再次越线前严格逐字节复用已冻结块，重折频次降低 ~87.5%，并在 `/healthz` 暴露 `sticky-fold-v1`。
  - `fold_target: "auto"` 对现代全段前缀缓存模型（如 `gpt-6.3-*`、`deepseek-*`）默认落地为 `input` 头部不可变 `user` 块（计 0 单元、不膨胀 `instructions`、不撑爆 `response.created`），对老 `gpt-6.1-*` 自动落地为 `instructions` 纯追加块。
  - 新增并行工具调用 `call_id` / `tool_calls` 闭合检测、逐块 SHA-1 前缀防分叉自愈及原子持久化 `fold_state.json`（40 会话 / 8 MB 上限），历史内容 100% 无损。
- **安全协作排空与守护控制（`lifecycle.py` / `safe_gateway.ps1`）**：引入带本机令牌鉴权的 `/__gateway/drain` 排空端点、`supervisor-v1` 状态协作与 `managed-retry-v1` 边界，杜绝升级时强杀在用网关进程。
- **专项隔离回归测试**：新增 `test/test_sticky_fold.py`、`test/test_gateway_integrity.py`、`test/test_gateway_deadline.py`、`test/test_gateway_transport.py`、`test/test_lifecycle.py`、`test/test_watcher_ownership.py`。

### Fixed

- 修复 `index.js` 中 `llm-pi-ai/request-headers` waterfall 监听未调用 `next()` 导致的请求头准备异常，以及 PTC 模式下 `installToolGuards` / `sanitizeSessionArgs` 漏覆盖 `session_*` 工具和 `setupMagpieBridge` 凭陈旧 PID 跳过启动的问题。
- 修复 `_forward` 收到 400 超窗错误触发 `budget_scale=0.55` 重试时误传已改写 `body`，以及 `flatten_shrink` 在负预算或触发超窗压缩后被 `flatten_split_messages` 覆写丢弃压缩结果的缺陷。
- 强化 `_content_text` / `_render` / `_msg_text` 无损提取（保留 `call_id`、`action`/`command`、`refusal`、图片/文件占位与未知非空条目）。

## [1.3.2] - 2026-12-12

### Fixed

- **HTTP 200 后才出现的瞬时上游失败自动重试**：星匣有时先返回 200，再在 SSE 里发送
  `response.failed` / `upstream_error`（例如 `Upstream service temporarily unavailable`）。
  网关现在会在向客户端写任何正文前缓冲 SSE 开头，识别到失败就整请求重发；客户端只看到最终成功结果。
- 非流式 `application/json` 响应里的瞬时错误（`{"error":{"type":"upstream_error"...}}`）同样会重试。
- 已经输出正文后才发生的失败不会重试，避免重复文本或重复执行工具调用。
- `stream_prebuffer_ms` 默认 6 分钟，覆盖上游约 5.5 分钟才报 `Upstream response stream timed out` 的场景；
  正常请求一旦出现正文立即放行，不会额外等待。

### Changed

- `test/build_zip.py` 从 `package.json` 读取版本号，不再写死 1.3.0。

## [1.3.1] - 2026-12-12

### Fixed

- `magpie_discover.py` 不再只信任 `~/.config/magpie/gateway.json` 里记录的地址：即使 PID 还活着，
  也会校验该端口确实由 Magpie 进程在监听；端口已变但文件未更新时回退到实时监听端口。
- `magpie_bridge.ps1` 重复部署时保留 `known_magpie_ports` / `known_bridge_ports`，
  `index.js` 启动和周期重写都会合并并读取历史端口，Magpie 换端口后所有客户端配置仍能被改到当前桥接地址。
- 桥接端口与 Magpie 当前端口相同时（插件启动或 `config_watch.py` 发现时）自动改用新的空闲端口，避免请求在本地自指循环；
  旧桥接端口会保留在历史列表里用于修正客户端配置。

### Changed

- **Magpie 端口不再写死**：`gateway/magpie_discover.py` 在运行时从
  `~/.config/magpie/gateway.json` 发现 Magpie 监听地址，文件缺失或 PID 过期时回退到
  Magpie 进程的实时监听端口；桥接端口首次从空闲回环端口中选择并持久化到
  `bridge_state.json`。
- `config_watch.py` 会跟随 Magpie 端口变化，动态更新桥接 `gateway_config.json` 和所有
  客户端配置，并把旧端口记入历史列表；同时把直接写 `https://api.xingchiapi.com` 的
  客户端配置改到主网关。
- `index.js` / `magpie_bridge.ps1` / `install.ps1` 移除 `3425`/`3457` 固定端口默认值，
  改为运行时发现。

## [1.3.0] - 2026-12-12

通用接管：不再只保护 `xingchiapi` 一条线，Magpie 本机模型也自动走折叠网关。

### Added

- **Magpie 本机上游桥接（3457 → 3425）**：新增 `gateway/magpie_bridge.ps1` 和第二个网关实例配置。
  `install.ps1 -Magpie` / `-All` 会部署并启动它，插件每次启动也会自动部署。
- **配置文件自动修复**：新增 `gateway/config_watch.py`，每 3 秒把 `~/.dsh/settings.yaml`、
  `~/.dsh/profiles/*/cordis.patch.yml`、`~/.codex/config.toml` 里的
  `http://127.0.0.1:3425` 改回 `http://127.0.0.1:3457`（单实例锁，重复启动安全）。
- **插件内置兜底**：`index.js` 启动时和每 5 秒也会做同样的本地 URL 修复，覆盖 watcher 尚未启动的窗口。
- **双网关配置**：`magpiePort`（默认 3457）、`magpieUpstream`（默认 `http://127.0.0.1:3425`）、
  `magpieDest` 可在插件 config 中覆盖。

### Fixed

- `cordis.patch.yml` 的插件名从 `@local/xcapi-gateway` 改为 `dsh-xcapi-gateway`，与
  `package.json` 的 `name` 一致；此前从 GitHub 安装时因名称不匹配可能加载不到。
- `install.ps1` / `uninstall.ps1` 同时覆盖主网关和 Magpie 网关，并在卸载时恢复所有 `.bak-gw` 备份。

## [1.2.1] - 2026-12-12

DSH 兼容性修复：把两类高频中断在插件层消化掉。

### Added

- **DSH provider 自动补 `streamIdleTimeoutMs`**：插件启动时扫描 `~/.dsh/settings.yaml` 和
  `~/.dsh/profiles/*/cordis.patch.yml`，把指向 `127.0.0.1:3455` 的 provider 的 `streamIdleTimeoutMs`
  提升到 1800000（30 分钟），并通过 `settings.update('llm-pi-ai', ...)` 热更新当前进程。
  修复长推理时报 `pi-ai stream idle timeout after 300000ms`。
  `install.ps1 -Dsh` 也会执行同样的补丁，保证在 DSH 启动前生效。
- **agent 工具参数清洗**：每个 agent 创建时给 `write` / `edit` / `apply_patch` / `pwsh` / `bash`
  注册 scoped wrapper。模型若带空 `justification`（或只带 justification 不带 `sandbox_permissions`），
  自动删掉这组参数，按默认不提权策略执行，不再报 `invalid justification: expected a non-empty sentence`。

## [1.2.0] - 2026-12-12

缓存命中率专项：把历史对话搬进 `instructions` 前缀，并给出可核对的缓存统计。

### Added

- **`flatten_into_instructions`**（默认 `true`）：折叠时把老轮次原文按批搬进 `instructions`，
  `input` 只保留最近几轮。`instr_fold_block`（默认 5）轮才追加一批，批内指令逐字节不变，缓存可跨请求命中。
  旧的结构化 user 消息折叠保留为兜底（`flatten_split_messages`）。
- **`GET /__gateway/cache_stats`**：JSON 统计；加 `?format=html` 是网页。记录总请求/输入/缓存读/命中率、
  按模型命中率与实测上限 `ceiling_observed`，以及最近 500 条请求。
- **`install.ps1 -Restart`**：升级 gateway.py 后强制重启已运行的网关；不带时保护正在工作的会话不被中断。

### Fixed

- 上游 `cached_tokens` 的实测口径写清楚：单个请求的上限是 `input × 2/3`（约 67%），且**只缓存
  `instructions` / system 前缀**，`input` 里的 user/assistant 消息完全不参与缓存。按轮拆 user 消息的旧方案实测只有 11.6%–11.8%。
  新方案 45–100 轮实测 41%–65.8%（冷热混合；100 轮 200 单元已超过上游 100 上限并成功发出）。80%+ 在 `gpt-6.1-sol` 上不可达，不是网关问题。

### Changed

- 插件启动时若检测到 `gateway.py` 被更新，会停掉旧进程再拉起新进程，避免升级后仍跑旧代码。

## [1.0.1] - 2026-12-11

为提交到 [dsh-plugin.org](https://dsh-plugin.org/) 插件市场做的结构适配。功能没变。

### Changed

- **插件移到仓库根目录**：根目录现在是插件包（`package.json` + `index.js` + `cordis.patch.yml`），
  不再放在 `dsh-plugin/` 子目录。插件市场只扫描仓库根目录的 `package.json`，嵌套结构无法被识别。
- **删除重复载荷**：`dsh-plugin/gateway/` 与 `gateway/` 原本是同一份代码的两份拷贝（靠 `tools/sync-payload.ps1` 同步），
  现在只保留 `gateway/`，同步脚本一并删除。
- 包名从 `@local/xcapi-gateway` 改为 `dsh-xcapi-gateway`，去掉 `private`，补齐 `license` / `repository` / `keywords`，
  为后续发布 npm 包做准备（发到 npm 后才会出现在 DSH 的插件中心）。
- README 增加收录声明与 `dsh plugin --profile web add github:jayceng168/learngit` 源码安装命令。

### Note

- 从本仓库源码安装得到的包名是 `dsh-xcapi-gateway`；此前以 `@local/xcapi-gateway` 本地链接安装的实例不受影响，
  两者不要同时启用。

## [1.0.0] - 2026-12-11

首个可用版本。下面每一条都对着真实上游验证过，不是设计意图。

### Added

- **`gateway/` 独立网关**（Python，`127.0.0.1:3455`）
  - 同时接受 `POST /v1/responses`（Codex / DSH 的 responses 线协议）与 `POST /v1/chat/completions`（Magpie 的 chat 线协议），
    两条线各自计数、各自折叠。
  - `GET /healthz` 返回 `{"ok": true, ...}`，供安装脚本区分“网关在跑”和“旧代理占着端口”。
- **轮次折叠**：单元数超过 `unit_limit`（默认 85）时，把最老的轮次整段渲染成文本塞进一条消息，
  最近 `tail_units`（默认 40）保持结构化。内容一条不删。
- **上下文预算保护**：折叠后仍超 `max_prompt_tokens`（默认 900k）时，按窗口调用模型做摘要
  （`summary_window_tokens` / `summary_keep_ratio` / `summary_ratio`），摘要带磁盘缓存；摘要失败退回截断并标注省略量。
- **上游重试**：`429 / 5xx / 524 / 连接重置 / 读超时` 指数退避重试（默认 3 次，最多 4 次），
  响应头 `X-Xcapi-Retried` 记录次数。
- **UA 伪装**：默认 `codex_cli_rs/0.50.0`，可用 `user_agent` 覆盖。
- **`gateway/install.ps1` + `install.cmd`**：一键探测并接线 DSH / Codex / Magpie，改前备份 `*.bak-gw`；
  `-DryRun` 只打印将要做的事；`uninstall.ps1` / `uninstall.cmd` 还原。
- **`dsh-plugin/`**：DSH bundle。装进 DSH 后每次启动自动部署网关、拉起进程、轮询健康，
  并顺带接好 Codex 与 Magpie；已接线则不重复改，不覆盖用户改过的 `gateway_config.json`。
- **`tools/sync-payload.ps1`**：把 `gateway/` 的载荷同步进插件包，带 `-Check` 漂移检测。
- **`gateway/manage.ps1`**：`status` / `start` / `stop` / `restart` / `log` / `test`。

### Verified

- 上游的拒绝阈值实测为 **单元数 ≥ 100**（99 通过 / 100 返回 400），单元 = assistant 消息 + 各类 `*_call` 条目；
  纯 user 消息不计入。
- 把 200 轮对话折叠成 0 个单元后请求返回 200，且模型仍能答出埋在早期轮次里的标记串（`ZEBRA-7731`）——
  证明折叠是无损的。
- 真实流量连续 26 次折叠，0 次 400。
- 重试路径用桩服务验证：503 ×2 → 第 3 次 200，耗时 2.0 秒。
- 网关自测：`responses` 线 120 单元 → 40 单元，`chat` 线 121 → 42，工具调用与输出始终成对。
- 摘要路径：7628 token 的早期段落压到 697 token，关键标记（`Bluefin-42`、`900000`）保留。

### Known limitations

- 上游那条限制本身没有被删掉，只是请求不再触发它；上游换口径就得跟着改。
- 只保护**走网关**的流量，直连 `api.xingchiapi.com` 的客户端照旧撞墙。
- 折叠后老的工具调用是文本形态，内容完整但结构化语义弱化。
- 流已经开始后再中断无法重试，只能靠客户端重发。
- Magpie 会周期性重写自己的配置，被改回时重跑 `install.ps1 -Magpie`。
- Codex 没有请求改写钩子，只能通过 `model_providers` 指过来；三个客户端的扩展点不同，
  所以不存在"一个进程内插件同时改三条线"的形态。
- DSH 插件以 `link:` 方式安装，仓库目录不能移动或删除，否则插件加载失败。

[Unreleased]: https://github.com/jayceng168/learngit/compare/v1.3.4...HEAD
[1.3.4]: https://github.com/jayceng168/learngit/compare/v1.3.3...v1.3.4
[1.3.3]: https://github.com/jayceng168/learngit/compare/v1.3.2...v1.3.3
[1.3.2]: https://github.com/jayceng168/learngit/compare/v1.3.1...v1.3.2
[1.3.1]: https://github.com/jayceng168/learngit/releases/tag/v1.3.1
[1.0.1]: https://github.com/jayceng168/learngit/releases/tag/v1.0.1
[1.0.0]: https://github.com/jayceng168/learngit/releases/tag/v1.0.0
