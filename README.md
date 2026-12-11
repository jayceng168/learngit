# xcapi-gateway

让 **DSH / Codex CLI / Magpie** 在星匣（xingchiapi）这类中转上不再撞「100 轮会话上限」，
并顺手把偶发的 5xx / 524 / 连接重置自动重试掉。

> `session_turn_limit_exceeded` 是**上游服务端**的限制，客户端里没有开关。
> 本项目不改上游，而是在**请求发出前**重新组织对话，让它的计数永远不越线——内容不删。

实测口径：`assistant 消息数 + 各类 *_call 条目数 ≥ 100` 即报错。网关默认把上限定在 85，留余量。

---

## 仓库结构

```
gateway/      独立网关：Python 实现 + 一键安装脚本（DSH / Codex / Magpie 都能接）
dsh-plugin/   DSH 插件包：装进 DSH 后自动部署并拉起网关、顺带接好 Codex 和 Magpie
tools/        维护脚本（把 gateway/ 的载荷同步进插件包）
```

## 装法一：作为 DSH 插件（推荐）

在 **插件 → 添加插件** 里选 `dsh-plugin/` 目录；或用 `plugin_manager`：

```
plugin_manager(action: "install_bundle", target: "<repo>\\dsh-plugin")
```

插件在每次启动时自己完成：把网关装到 `%LOCALAPPDATA%\xcapi-gateway`、拉起
`127.0.0.1:3455`、给 Codex 补 provider、把 Magpie 的 `base` 指过来。缺什么补什么，
已经对了就不动，不覆盖手改的 `gateway_config.json`。

## 装法二：双击脚本（没有 DSH 的机器）

```
gateway\install.cmd      # 双击，自动探测 DSH / Codex / Magpie 并全部接线
gateway\uninstall.cmd    # 还原
```

带参数：

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1 -All
powershell -ExecutionPolicy Bypass -File install.ps1 -Dsh | -Codex | -Magpie
powershell -ExecutionPolicy Bypass -File install.ps1 -All -DryRun    # 只看会改什么
```

## 它做了什么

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

| 情况 | 处理 | 是否有信息损失 |
|---|---|---|
| 单元数 > `unit_limit` | **折叠**：老轮次整段渲染成文本，最近 `tail_units` 保持结构化 | 无 |
| 折叠后仍超上下文预算 | 按窗口**摘要**（调模型压缩，带缓存） | 有，但保留要点 |
| 摘要失败 | 退回截断，并标注省略了多少 | 有 |

## 限制（如实说明）

- 上游那条限制本身没有被删掉，只是请求不再触发它；上游换口径就得跟着改。
- 只保护**走网关**的流量。直连 `api.xingchiapi.com` 的客户端照旧撞墙。
- 折叠后老的工具调用是文本形态，内容完整但结构化语义弱化。
- 流已经开始后再中断无法重试（只能靠客户端重发）。
- Magpie 会周期性重写自己的配置，被改回时重跑一次 `install.ps1 -Magpie`。
- Codex 没有请求改写钩子，只能通过 `model_providers` 指过来；DSH 有真插件 API，
  Magpie 的接入点是它的模型注册表——三个客户端的扩展点不同，这是"一个插件"的边界。

## 排查

```
%LOCALAPPDATA%\xcapi-gateway\gateway.log   网关：折叠、重试、上游状态
%LOCALAPPDATA%\xcapi-gateway\plugin.log    插件：安装、启动、接线
```

手动控制：`powershell -File manage.ps1 status|restart|log|test`

## 维护

改了 `gateway/gateway.py` 后，把载荷同步进插件包：

```powershell
powershell -File tools\sync-payload.ps1
```

## 变更记录

见 [CHANGELOG.md](CHANGELOG.md)。版本说明在 [Releases](https://github.com/jayceng168/learngit/releases)。

## License

MIT
