# xcapi-gateway

长会话保活。装好这个插件，本机所有走星匣的客户端就都不会再撞「100 轮」那道墙。

## 它解决什么

上游按**请求体内容**计数：`assistant` 消息数 + 工具调用数 ≥ 100 就返回 400
`session_turn_limit_exceeded`。这个计数发生在服务端、在请求收到之后，所以
客户端侧唯一的干预点是**请求发出之前**。

插件在本机装一个很小的网关（`%LOCALAPPDATA%\xcapi-gateway`），把请求里最老的
历史折叠成一段带标记的文本再转发。计数降下来了，内容一条不丢。

## 装完会发生什么

1. 主网关程序被复制到 `%LOCALAPPDATA%\xcapi-gateway`，Magpie 桥接到
   `%LOCALAPPDATA%\xcapi-gateway-magpie`（首次安装时）。
2. 主网关拉起并监听 `127.0.0.1:3455`（xingchiapi 上游）；Magpie 桥监听一个运行时选定的
   空闲回环端口，上游从 `~/.config/magpie/gateway.json` 发现（文件缺失或 PID 过期时，
   退回到 Magpie 进程的实时监听端口）。桥接端口若被 Magpie 或其他进程占用，会自动换到
   新的空闲端口并记入 `known_bridge_ports`。
3. 检测到 `~/.codex/config.toml` 就追加 `[model_providers.xcapi-gateway]`
   这一段（**不**改你当前的 `model_provider`，切不切由你决定）。
4. 检测到 `~/.cache/magpie/models/*.json` 且上游仍直连星匣，就把 `base`
   改到主网关（Magpie 是路由层，这是它的接入点）。
5. 首次改写客户端文件前保留 `*.bak-gw`。插件、安装脚本和监视器共用 `*.bak-gw.sha256`，记录原始备份和最近一次可验证写入的摘要。卸载时对不上就跳过，不覆盖后续编辑。

插件会在启动时及每 5 秒把 DSH / Codex 等客户端里指向 Magpie 旧地址的 `baseURL`
改到当前桥接地址；独立进程 `config_watch.py` 也会每 3 秒做同样的事。Magpie 换端口时，
监视器会更新 `bridge_state.json` 和桥接的 `gateway_config.json`，并记录最近的旧端口。
上游端口可热更新；监听端口变化会让 `run.py` 重启自己的子进程。
插件每次刷新都重新读取端口；仅在 `/healthz` 的服务名、监听端口和上游端口匹配后才切换路由。
直接写 `https://api.xingchiapi.com` 的客户端配置由监视器在主网关检查通过后改到主网关。

## 三条处理路径

| 情况 | 做法 | 是否有损 |
|---|---|---|
| 折叠后仍塞得进预算 | 老历史变文本，`tail_units` 条保持原样 | 无损（内容全在） |
| 单轮就超长 | 分窗调模型摘要，结果按窗口缓存 | 摘要，可回溯原文 |
| 还是超 | 截断 | 有损，最后手段 |

以下情况默认最多尝试 3 次（含首次）；优先解析 `Retry-After` 的秒数或 HTTP 日期，否则从 1.5 秒开始指数退避，单次等待默认不超过 30 秒：

- HTTP 临时限流 `429`、配置的 `5xx`、连接重置、读超时、TLS 握手超时。
- **HTTP 200 的 SSE 开头**是 `response.failed` / `upstream_error`：向客户端写任何正文之前先缓冲，
  识别到瞬时失败才重发；看到 `response.output_text.delta` 等正文事件立即放行。缓冲上限默认
  6 分钟 / 1 MB（`stream_prebuffer_ms` / `stream_prebuffer_bytes`）。
- **HTTP 200 的 JSON** 是 `{"error":{"type":"upstream_error"...}}`：同样整请求重发。

已识别的额度耗尽、鉴权或权限错误不会重试。预读超时、断流、SSE 只见心跳就达到上限或限额内 JSON 不完整时，按瞬时失败处理；过大的 JSON 原样转发。正文已经开始输出后再失败不重试，避免重复文本或重复执行工具调用。

## 限制

- 上游那条限制本身没有被删掉，只是请求不再触发它；上游换口径就得跟着改。
- 只保护**走网关**的流量。直连 `api.xingchiapi.com` 的客户端照旧撞墙。
- 折叠后老的工具调用是文本形态，内容完整但结构化语义弱化。
- 正文已经开始输出后再中断，无法重试（只能靠客户端重发）。
- Magpie 会周期性重写自己的配置；`config_watch.py` 每 3 秒自动修回，并跟随 Magpie 端口变化，不再需要手工重跑。

## 排查

```
%LOCALAPPDATA%\xcapi-gateway\gateway.log   网关：折叠、重试、上游状态
%LOCALAPPDATA%\xcapi-gateway\plugin.log    插件：安装、启动、接线
```

手动控制：`powershell -File manage.ps1 status|restart|log|test`
