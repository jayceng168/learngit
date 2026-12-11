# Changelog

本项目的所有重要变更都记录在这里。
格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [SemVer](https://semver.org/lang/zh-CN/)。

## [Unreleased]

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

[Unreleased]: https://github.com/jayceng168/learngit/compare/v1.0.1...HEAD
[1.0.1]: https://github.com/jayceng168/learngit/releases/tag/v1.0.1
[1.0.0]: https://github.com/jayceng168/learngit/releases/tag/v1.0.0
