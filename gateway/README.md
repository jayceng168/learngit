# xcapi-gateway

本地网关：让 **DSH / Codex CLI / Magpie** 这类 OpenAI 兼容客户端在星匣（xingchiapi）这类中转上
不再撞「100 轮会话上限」，并顺手把偶发的 5xx / 524 / 连接重置自动重试掉。

> 结论先说清楚：`session_turn_limit_exceeded` 是**上游服务端**的限制，客户端里没有开关。
> 本网关不改上游，而是在**请求发出前**把对话重新组织，让它的计数永远不越线——内容不删。

---

## 1. 它到底做了什么

```
DSH / Codex / Magpie
        │  OpenAI API（responses 或 chat/completions）
        ▼
  xcapi-gateway  127.0.0.1:3455
        │  ① UA 伪装成 codex_cli_rs/0.50.0（星匣只认这个 UA）
        │  ② 轮次折叠：把老对话原样渲染成文本，塞进 1 条消息（不丢内容）
        │  ③ 超上下文预算时才摘要 / 截断（可配）
        │  ④ 429/5xx/524/连接重置 自动重试（指数退避）
        ▼
  api.xingchiapi.com
```

三条处理路径，优先级从高到低：

| 情况 | 处理 | 是否有信息损失 |
|---|---|---|
| assistant 消息数 + 工具调用数 > `unit_limit` | **折叠**：老轮次整段渲染成文本，塞进 `instructions` 前缀（每 `instr_fold_block` 轮一个稳定块，缓存块内前缀），`input` 只保留最近 `tail_units` 轮 | 无 |
| 折叠后仍超上下文预算 | 按窗口**摘要**（调模型压缩，带缓存） | 有，但保留要点 |
| 摘要失败 | 才退回截断，并明确标注省略了多少 | 有 |

实测口径（星匣）：`assistant 消息数 + 各类 *_call 条目数 ≥ 100` 就报
`session_turn_limit_exceeded`。网关默认把上限定在 85，留出余量。

---

## 2. 安装

两种装法，装完都是「什么都不用管」：

**A. 作为 DSH 插件装（推荐，有 DSH 的机器）**

`dsh-xcapi-gateway` 是一个标准 DSH bundle：在 **插件 → 添加插件** 里选目录
`D:\my-projects\xcapi-gateway`，或：

```
plugin_manager(action: "install_bundle", target: "D:\\my-projects\\xcapi-gateway")
```

装完插件在每次启动时自己完成：把网关装到 `%LOCALAPPDATA%\xcapi-gateway`、拉起
`127.0.0.1:3455`、给 Codex 补 provider、把 Magpie 的 `base` 指过来。缺什么补什么，
已经对了就不动，不会覆盖你手改的 `gateway_config.json`。

**B. 双击脚本（没有 DSH 的机器）**

```
install.cmd        # 双击，自动探测 DSH / Codex / Magpie 并全部接线
uninstall.cmd      # 还原
```

也可以带参数手动跑：

```powershell
# 全部接线（DSH + Codex + Magpie）
powershell -ExecutionPolicy Bypass -File install.ps1 -All

# 只接某一个
powershell -ExecutionPolicy Bypass -File install.ps1 -Dsh
powershell -ExecutionPolicy Bypass -File install.ps1 -Codex
powershell -ExecutionPolicy Bypass -File install.ps1 -Magpie

# 顺便把 Codex 的默认模型切到网关
powershell -ExecutionPolicy Bypass -File install.ps1 -Codex -SwitchCodex -CodexModel gpt-6.1-sol

# 只看会改什么，不落盘
powershell -ExecutionPolicy Bypass -File install.ps1 -All -DryRun
```

脚本会做六件事：

1. 复制 `gateway.py` / `run.py` / `gateway_config.json` 到 `%LOCALAPPDATA%\xcapi-gateway`
2. 写开机自启 `Startup\xcapi-gateway.vbs`（并清掉旧的 `xcapi-proxy.vbs`）
3. **DSH**：把 `~/.dsh/profiles/*/cordis.patch.yml` 里指向上游的 `baseURL` 换成 `http://127.0.0.1:3455/v1`
4. **Codex**：在 `~/.codex/config.toml` 追加 `[model_providers.xcapi-gateway]`（`-SwitchCodex` 才改默认模型）
5. **Magpie**：把 `~/.cache/magpie/models/*.json` 里 `"base": "https://api.xingchiapi.com/v1"` 换成网关地址
6. 启动网关并探活 `GET /healthz`

首次改写客户端配置前保留 `*.bak-gw` 备份。`*.bak-gw.sha256` 存储备份和最近可验证写入的 SHA-256 摘要。

### 回滚

```powershell
powershell -ExecutionPolicy Bypass -File uninstall.ps1
```

若启用了 DSH 插件，请先禁用它。脚本停止网关和监视器、删除自启，再对已知客户端配置逐个校验并还原。手动改动、备份不符、缺少校验记录或文件已删除时会跳过并提示，请自行对照备份检查路由。最后删除主网关和桥接运行目录（`-KeepFiles` 可保留）。

---

## 3. 配置（`gateway_config.json`）

| 键 | 默认 | 说明 |
|---|---|---|
| `listen_host` / `listen_port` | `127.0.0.1` / `3455` | 网关监听地址 |
| `up_scheme` / `up_host` / `up_port` | `https` / `api.xingchiapi.com` / `443` | 上游 |
| `user_agent` | `codex_cli_rs/0.50.0 (Mac OS 15.0; arm64)` | 伪装 UA，星匣只放行这一族 |
| `enabled` | `true` | 总开关；关掉就是纯转发 |
| `mode` | `flatten` | `flatten`=折叠成文本（无损）；`drop`=丢中间轮次（有损） |
| `unit_limit` | `85` | 触发折叠的轮次阈值（上游硬线是 100） |
| `tail_units` | `40` | 保留多少轮「结构化」的最近对话 |
| `flatten_into_instructions` | `true` | 折叠进 `instructions` 前缀（缓存命中更高）；`false` 退回旧的结构化 user 消息折叠 |
| `instr_fold_block` | `5` | 每多少轮旧历史合成一个稳定指令块（块内前缀不变，缓存才命中） |
| `max_prompt_tokens` | `900000` | 请求预算；超了才摘要/截断 |
| `reserve_output_tokens` | `40000` | 给回复预留的 token |
| `overflow_mode` | `summarize` | 超预算时先摘要；设 `truncate` 直接截断 |
| `summary_window_tokens` / `summary_ratio` / `summary_keep_ratio` | `120000` / `0.06` / `0.45` | 摘要窗口、压缩比、保留比 |
| `chat_enabled` / `chat_unit_limit` | `true` / `85` | `/v1/chat/completions` 的折叠开关与阈值 |
| `retry_attempts` / `retry_backoff_ms` / `retry_max_wait_ms` | `3` / `1500` / `30000` | 总尝试次数、退避初值、单次等待上限；支持秒数和 HTTP 日期两种 `Retry-After` |
| `retry_status` | `[429,500,502,503,504,520,521,522,523,524]` | 候选状态码；识别到额度耗尽等永久错误时不重试 |
| `stream_prebuffer_ms` / `stream_prebuffer_bytes` | `360000` / `1048576` | HTTP 200 SSE、JSON 的预读时间和字节上限；SSE 无正文超限按故障处理，大 JSON 原样转发 |

每次请求都会重新读取上游和重试配置。修改监听端口时，`run.py` 会重启它管理的网关子进程；变更监听地址或升级程序代码需另行重启。

---

## 4. 日常控制

```powershell
cd $env:LOCALAPPDATA\xcapi-gateway
powershell -ExecutionPolicy Bypass -File manage.ps1 status     # 进程 / 健康 / 当前配置
powershell -ExecutionPolicy Bypass -File manage.ps1 restart    # 重启（改代码后用）
powershell -ExecutionPolicy Bypass -File manage.ps1 stop
powershell -ExecutionPolicy Bypass -File manage.ps1 log -Lines 50
powershell -ExecutionPolicy Bypass -File manage.ps1 test       # 打一发真实请求
```

自检：

```powershell
curl.exe -s http://127.0.0.1:3455/healthz     # {"ok":true}
```

日志里出现这些就说明生效了：

```
FLATTEN units 160 -> 40  folded_items=121 kept_turns=0  ~250000 tok
CHAT-FOLD msgs 121 -> 42
!! upstream 524 ... -> retry 1/3 in 1.5s
```

响应头 `X-Xcapi-Proxy-Trim` 会带回本次折叠的摘要（如 `units 160->40 flat`）。

---

## 5. 各客户端接线细节

### DSH

`~/.dsh/profiles/<profile>/cordis.patch.yml` 里的 provider：

```yaml
      xingchiapi:
        apiKeyEnv: XINGCHIAPI_API_KEY
        api: openai-responses
        baseURL: http://127.0.0.1:3455/v1     # ← 指向网关
```

改完要重启 DSH（或重新加载 profile）。

### Codex CLI

`~/.codex/config.toml`：

```toml
[model_providers.xcapi-gateway]
name = "xcapi-gateway"
base_url = "http://127.0.0.1:3455/v1"
wire_api = "responses"
env_key = "XINGCHIAPI_API_KEY"
```

再把顶层 `model_provider` / `model` 指过去（或 `install.ps1 -Codex -SwitchCodex`）。
注意：Codex 里 magpie 那套配置（`openai_base_url`、`model_catalog_json`）不会被删，
想彻底走网关就把 `model_provider` 换掉。

### Magpie

magpie 的模型定义在 `~/.cache/magpie/models/*.json`，把 `"base"` 换成网关地址即可。
**magpie 会定期从上游刷新这些文件**，刷新后可能把 `base` 改回去——重跑一次
`install.ps1 -Magpie` 就行。

---

## 6. 诚实的限制

- 上限在**上游**。网关只是让请求不越线，不能「解锁」上游本身；上游改规则就得跟着改。
- 折叠是「搬位置」不是「删除」：内容都在，但老对话变成了纯文本，模型看到的结构
  （tool_call 配对）会弱化。最近 `tail_units` 轮仍是原样结构化，继续干活够用。
- 摘要路径（超上下文预算时）才真正有损，日志里会写 `OVERFLOW summarized`。
- 只保护**指向网关的流量**。客户端如果绕过网关直连上游，照样会被限。
- 流式中途断开（已返回 200 后）无法重试，只能记 `!! relay err`。
- 中转方可能检测/风控这类改写；用不用、用到什么程度，自己权衡。
