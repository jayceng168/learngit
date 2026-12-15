#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
xcapi 本地代理 (127.0.0.1:3455) —— 两件事：

1. UA 伪装：星匣只放行编程客户端，这里把 UA 改成 codex_cli_rs/...
2. 轮次裁剪：星匣对 /v1/responses 的请求体做「轮数」统计，
   assistant 消息数 + 工具调用(function_call 等) 数 >= 100 时直接返回
   400 session_turn_limit_exceeded，且这是服务端行为，本地无法关闭。
   计数单位是「item 条数」而不是 token，所以可以做到**不丢信息**：
   把中间的旧轮次原样改写成纯文本，塞进 1 条 user 消息（user 不计数），
   最近若干轮保持结构化（保留工具调用的语义）。这就是 mode="flatten"（默认）。
   mode="drop" 才真的丢弃旧轮次（老行为，作为兜底）。

配置：同目录 proxy_config.json（可选，改完不用重启）
  {"mode": "flatten", "unit_limit": 85, "tail_units": 40,
   "max_flatten_chars": 800000, "max_output_chars": 100000,
   "keep_first_turn": true, "inject_note": true, "enabled": true}

运行：python proxy.py    （由 run.py 守护，崩了 2 秒后自动重启）
"""
import concurrent.futures
from datetime import timezone
from email.utils import parsedate_to_datetime
import gzip
import hashlib
import hmac
import http.client
import http.server
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import ssl
import sys
import threading
import time
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
with open(__file__, "rb") as _source:
    CODE_SHA256 = hashlib.sha256(_source.read()).hexdigest()
LOG_PATH = os.path.join(HERE, "gateway.log")
CONF_PATH = os.environ.get("XCAPI_GATEWAY_CONFIG") or os.path.join(HERE, "gateway_config.json")

# 默认值；实际以 gateway_config.json 为准（install.ps1 会生成它）
UP_HOST = "api.xingchiapi.com"
UP_PORT = 443
LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = int(os.environ.get("XCAPI_GATEWAY_PORT", "3455"))
SPOOF_UA = "codex_cli_rs/0.50.0 (Mac OS 15.0; arm64)"


def up_host(c=None):
    c = c or conf()
    return str(c.get("up_host") or UP_HOST)


def ua(c=None):
    c = c or conf()
    return str(c.get("user_agent") or SPOOF_UA)


def _resolve_user_agent(headers, c=None):
    """解析发往上游的 User-Agent。

    当配置 `preserve_client_ua=True` 且客户端请求自带非空 `User-Agent` 时，
    原样透传客户端真实 `User-Agent`（如官方 Codex 自身的 `codex_cli_rs/0.177.4 ...`）；
    否则回退到配置的 `user_agent` 以保持完全向后兼容。
    """
    c = c or conf()
    if bool(c.get("preserve_client_ua", False)) and headers is not None:
        raw_ua = headers.get("User-Agent")
        if isinstance(raw_ua, str) and raw_ua.strip():
            return raw_ua.strip()
    return ua(c)

DROP = {"host", "content-length", "connection", "keep-alive", "proxy-authenticate",
        "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade",
        "content-encoding", "accept-encoding", "x-xcapi-managed-retry"}

DEFAULTS = {"enabled": True, "mode": "flatten", "unit_limit": 90, "tail_units": 40,
            "max_prompt_tokens": 900000, "reserve_output_tokens": 40000,
            "max_output_chars": 100000,
            "overflow_mode": "summarize", "summary_window_tokens": 120000,
            "summary_keep_ratio": 0.45, "summary_ratio": 0.06, "summary_max_tokens": 3000,
            "keep_first_turn": True, "inject_note": True,
            # 上游偶发 5xx / 503 鉴权过载 / 524 / 连接被重置时自动无感重试：
            # retry_attempts=6 表示 1 次首发 + 最多重试 5 次。
            "retry_attempts": 6, "retry_budget_ms": 480000,
            "retry_backoff_ms": 1500, "retry_max_wait_ms": 30000,
            "retry_status": [429, 500, 502, 503, 504, 520, 521, 522, 523, 524],
            # 星匣有时 HTTP 200 后才在 SSE 里发 response.failed（upstream_error /
            # Service temporarily unavailable）。在客户端看到任何正文前缓冲开头，
            # 识别到这种失败就整请求重发；流中途出现的瞬时上游错误则规范化为
            # DSH 可自动重试的 TRANSPORT 语义，避免任务意外终止。
            "stream_retry_on_sse": True, "stream_prebuffer_ms": 360000,
            "stream_prebuffer_bytes": 1048576, "stream_retry_on_json": True,
            "stream_normalize_errors": True,
            "stream_idle_timeout_ms": 1800000,
            # 通用：上游地址、UA 策略、监听端口、chat/completions 折叠
            # preserve_client_ua=True 时原样透传客户端真实 User-Agent（避免降级覆写新版官方 Codex UA）
            "up_host": UP_HOST, "up_port": UP_PORT, "up_scheme": "https",
            "user_agent": SPOOF_UA, "preserve_client_ua": False,
            "listen_host": LISTEN_HOST, "listen_port": LISTEN_PORT,
            "chat_enabled": True, "chat_unit_limit": 90,
            # 缓存增强：统计每个请求的真实 usage，并用高水位惰性冻结 + 纯追加不可变块
            # 维持 90%–99% 前缀缓存命中率，同时保证历史对话 100% 无损。
            "cache_stats": True, "cache_target_hit": 0.80,
            "flatten_split_messages": True, "cache_key_fill": True,
            "cache_retention": "",
            # 高水位惰性冻结 + 纯追加不可变块配置：
            # - sticky_fold=True：尾部未再次越过 unit_limit 前严格复用旧块（一字节不变），
            #   越线时仅把新增区间冻结为新块纯追加到末尾，绝不重折历史前缀。
            # - fold_target="auto"：现代全段缓存模型（如 gpt-6.3-astra / deepseek-*）默认
            #   落地为 input 头部不可变 user 块（0 单元计数、不改 instructions、不撑爆
            #   response.created）；仅老 gpt-6.1-* 自动落地到 instructions。
            "sticky_fold": True, "fold_target": "auto", "sticky_tail_units": 20,
            "flatten_into_instructions": True, "instr_fold_block": 5,
            # 模型兼容层：个别模型会给「可选」字符串参数填空串而不是省略这个键。
            # 只清洗 clean_tool_arg_keys 里点名的键，规则见 _clean_args_text。
            "clean_tool_args": True,
            "clean_tool_arg_keys": ["session_id", "sessionId"]}
_log_lock = threading.Lock()


def log(msg):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    with _log_lock:
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        try:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
        except Exception:
            pass


def conf():
    c = dict(DEFAULTS)
    try:
        with open(CONF_PATH, encoding="utf-8-sig") as f:
            c.update(json.load(f) or {})
    except Exception:
        pass
    return c


# ---------------------------------------------------------------- 缓存统计
# 上游返回的 usage 里带 input_tokens / cached_tokens。DSH 的“缓存命中率”就是
# sum(cached) / sum(input)。这里按请求记账，既写日志，也通过
# /__gateway/cache_stats 暴露给用户，避免只能靠客户端界面猜。
CACHE_STATS_PATH = os.path.join(HERE, "cache_stats.json")
_stats_lock = threading.Lock()
_stats = None
_stats_dirty = 0


def _stats_load_locked():
    global _stats
    if _stats is not None:
        return _stats
    try:
        with open(CACHE_STATS_PATH, "r", encoding="utf-8") as f:
            _stats = json.load(f)
    except Exception:
        _stats = {}
    if not isinstance(_stats, dict):
        _stats = {}
    _stats.setdefault("created", int(time.time()))
    _stats.setdefault("totals", {"requests": 0, "input": 0, "cached": 0, "output": 0})
    _stats.setdefault("models", {})
    _stats.setdefault("recent", [])
    return _stats


def _stats_save_locked():
    global _stats_dirty
    if not _stats:
        return
    try:
        tmp = CACHE_STATS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_stats, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, CACHE_STATS_PATH)
        _stats_dirty = 0
    except Exception as e:
        log("!! cache stats write err %r" % (e,))


def stats_add(model, session, path, status, inp, cached, output):
    """记录一次上游请求的真实 usage。线程安全，最多每 5 条落一次盘。"""
    global _stats, _stats_dirty
    if not conf().get("cache_stats", True):
        return
    if not inp and not cached:
        return
    hit = (float(cached) / float(inp)) if inp else 0.0
    rec = {"ts": int(time.time()), "model": str(model or "?"), "session": str(session or "")[:16],
           "path": path.split("?")[0][:80], "status": int(status or 0),
           "input": int(inp or 0), "cached": int(cached or 0), "output": int(output or 0),
           "hit": round(hit, 4)}
    with _stats_lock:
        st = _stats_load_locked()
        t = st["totals"]
        t["requests"] += 1
        t["input"] += rec["input"]
        t["cached"] += rec["cached"]
        t["output"] += rec["output"]
        m = st["models"].setdefault(rec["model"], {"requests": 0, "input": 0, "cached": 0, "max_hit": 0.0})
        m["requests"] += 1
        m["input"] += rec["input"]
        m["cached"] += rec["cached"]
        if rec["input"] >= 1024:
            m["max_hit"] = max(float(m.get("max_hit") or 0.0), hit)
        st["recent"].append(rec)
        if len(st["recent"]) > 500:
            st["recent"] = st["recent"][-500:]
        _stats_dirty += 1
        if _stats_dirty >= 5:
            _stats_save_locked()


def cache_snapshot():
    with _stats_lock:
        st = _stats_load_locked()
        _stats_save_locked()
        t = dict(st["totals"])
        total_hit = (float(t["cached"]) / float(t["input"])) if t["input"] else 0.0
        models = []
        for name, m in sorted(st["models"].items(), key=lambda kv: -kv[1].get("input", 0)):
            mm = dict(m)
            mm["model"] = name
            mm["hit_rate"] = round(float(mm["cached"]) / float(mm["input"]), 4) if mm["input"] else 0.0
            mm["max_hit"] = round(float(mm.get("max_hit") or 0.0), 4)
            models.append(mm)
        recent = list(st["recent"])[-80:]
    target = float(conf().get("cache_target_hit", 0.80) or 0.80)
    ceiling = max([m["max_hit"] for m in models] or [0.0])
    if t["requests"] < 3:
        verdict = ("样本不足（当前 %d 次请求），先跑几轮再看实测上限。" % t["requests"])
    elif ceiling < target:
        verdict = ("当前模型实测缓存上限 %.1f%%，低于目标 %.0f%%；这是上游/模型记账上限，"
                   "网关无法把单个请求的命中率抬到上限以上。需要 80%%+ 时请改用缓存口径更好的模型"
                   "（本机 Magpie 的 deepseek-v4.1-flash 实测 98%%+）。" % (ceiling * 100, target * 100))
    else:
        verdict = "实测上限 %.1f%% 已覆盖目标 %.0f%%。" % (ceiling * 100, target * 100)
    return {"updated": int(time.time()), "target": target, "ceiling_observed": round(ceiling, 4),
            "verdict": verdict, "totals": dict(t, hit_rate=round(total_hit, 4)),
            "models": models, "recent": recent}


def _cache_stats_html(snap):
    rows = []
    for m in snap["models"]:
        rows.append("<tr><td>%s</td><td>%d</td><td>%d</td><td>%.1f%%</td><td>%.1f%%</td></tr>" % (
            m["model"], m["requests"], m["input"], m["hit_rate"] * 100, m["max_hit"] * 100))
    recent = []
    for r in reversed(snap["recent"][-40:]):
        recent.append("<tr><td>%s</td><td>%s</td><td>%d</td><td>%d</td><td>%d</td><td>%.1f%%</td></tr>" % (
            time.strftime("%H:%M:%S", time.localtime(r["ts"])), r["model"], r["input"],
            r["cached"], r["output"], r["hit"] * 100))
    t = snap["totals"]
    return ("<!doctype html><meta charset='utf-8'><title>xcapi-gateway cache stats</title>"
            "<style>body{font:14px/1.5 system-ui;margin:24px;color:#222}"
            "table{border-collapse:collapse;margin:12px 0}td,th{border:1px solid #ddd;padding:6px 10px;text-align:right}"
            "th{background:#f5f5f5}td:first-child,th:first-child{text-align:left}"
            ".warn{background:#fff4e5;border-left:4px solid #f0a020;padding:10px;margin:12px 0}</style>"
            "<h2>xcapi-gateway 缓存统计</h2>"
            "<p>请求 %d · 输入 %d · 缓存读 %d · 命中 <b>%.1f%%</b> · 目标 %.0f%%</p>"
            "<div class='warn'>%s</div>"
            "<h3>按模型</h3><table><tr><th>模型</th><th>请求</th><th>输入</th><th>命中率</th><th>实测上限</th></tr>%s</table>"
            "<h3>最近请求</h3><table><tr><th>时间</th><th>模型</th><th>输入</th><th>缓存读</th><th>输出</th><th>命中</th></tr>%s</table>"
            % (t["requests"], t["input"], t["cached"], t["hit_rate"] * 100, snap["target"] * 100,
               snap["verdict"], "".join(rows), "".join(recent)))


class _CacheMeter:
    """从 SSE 流或非流式 JSON 响应里提取 usage；不缓存整段大响应。"""

    def __init__(self):
        self.buf = b""
        self.usage = None

    def feed(self, data):
        try:
            self.buf += data
        except Exception:
            return
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            self._line(line)
        if len(self.buf) > 2_000_000:
            self.buf = self.buf[-4096:]

    def _extract_usage(self, ev):
        if not isinstance(ev, dict):
            return
        if ev.get("type") == "response.completed":
            u = (ev.get("response") or {}).get("usage")
            if isinstance(u, dict):
                self.usage = u
                return
        if isinstance(ev.get("usage"), dict):
            self.usage = ev["usage"]
            return
        resp = ev.get("response")
        if isinstance(resp, dict) and isinstance(resp.get("usage"), dict):
            self.usage = resp["usage"]

    def _line(self, line):
        line = line.strip()
        if not line:
            return
        if line.startswith(b"data:"):
            s = line[5:].strip()
            if not s or s == b"[DONE]":
                return
        elif line.startswith(b"{"):
            # 兼容非流式 JSON 响应（如 stream=false 或 /v1/responses 整包 JSON）
            s = line
        else:
            return
        try:
            ev = json.loads(s.decode("utf-8", "replace"))
        except Exception:
            return
        self._extract_usage(ev)

    def feed_json(self, data):
        """直接解析完整非流式 JSON 响应体（兼容单行与多行缩进格式）。"""
        if not data:
            return
        try:
            ev = json.loads(data.decode("utf-8", "replace"))
        except Exception:
            return
        self._extract_usage(ev)

    def finish(self):
        """冲刷缓冲区末尾未以换行符结束的最后一行或完整非流式 JSON。"""
        if not self.buf:
            return
        rem = self.buf.strip()
        self.buf = b""
        if not rem:
            return
        self._line(rem)

    def values(self):
        self.finish()
        u = self.usage or {}
        inp = u.get("input_tokens") or u.get("prompt_tokens") or 0
        details = u.get("input_tokens_details") or u.get("prompt_tokens_details") or {}
        cached = (details or {}).get("cached_tokens") or 0
        out = u.get("output_tokens") or u.get("completion_tokens") or 0
        return int(inp or 0), int(cached or 0), int(out or 0)


def up_conn(c, timeout=900):
    """按配置建到上游的连接（默认 https；自测时可指向本地 http 桩）。"""
    host = str(c.get("up_host") or UP_HOST)
    port = int(c.get("up_port") or UP_PORT)
    if str(c.get("up_scheme") or "https").lower() == "http":
        return http.client.HTTPConnection(host, port, timeout=timeout)
    return http.client.HTTPSConnection(host, port, timeout=timeout,
                                       context=ssl.create_default_context())


def _read_deadline(response, deadline, limit=8 * 1024 * 1024):
    """Read a small auxiliary response without resetting its wall-clock budget."""
    read = getattr(response, "read1", None) or response.read
    sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
    result = bytearray()
    while getattr(response, "length", None) != 0:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Auxiliary response budget exhausted")
        if sock is not None:
            sock.settimeout(remaining)
        chunk = read(min(65536, limit + 1 - len(result)))
        if time.monotonic() >= deadline:
            raise TimeoutError("Auxiliary response budget exhausted")
        if not chunk:
            break
        result.extend(chunk)
        if len(result) > limit:
            raise ValueError("Auxiliary response exceeds inspection limit")
    return bytes(result)


def _abort_connection(conn, sock=None):
    """Interrupt I/O; the request thread retains ownership of close/state changes."""
    sock = sock if sock is not None else getattr(conn, "sock", None)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class _DeadlineGuard:
    """Own one pre-output timer, including sockets detached by getresponse()."""

    def __init__(self, conn, deadline):
        self.conn = conn
        self.deadline = deadline
        self._sock = getattr(conn, "sock", None)
        self._lock = threading.Lock()
        self._active = True
        self._expired = False
        self._timer = threading.Timer(max(0.0, deadline - time.monotonic()), self._expire)
        self._timer.daemon = True
        self._timer.start()

    def _expire_locked(self):
        if self._active:
            self._expired = True
            _abort_connection(self.conn, self._sock)

    def _expire(self):
        with self._lock:
            self._expire_locked()

    def _check_locked(self):
        if self._expired or time.monotonic() >= self.deadline:
            self._expire_locked()
            raise TimeoutError("Pre-output request budget exhausted")

    def track(self, response=None):
        # Capture before getresponse() can detach conn.sock on Connection: close.
        # Also capture the response socket in case its transport was replaced.
        sock = (getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
                if response is not None else getattr(self.conn, "sock", None))
        with self._lock:
            if sock is not None:
                self._sock = sock
            self._check_locked()

    def finish(self):
        # Cancellation and the callback share the lock: a callback already
        # waiting here cannot shut down a socket after ownership passes to relay.
        with self._lock:
            self._check_locked()
            self._active = False
            self._timer.cancel()

    def cancel(self):
        with self._lock:
            self._active = False
            self._timer.cancel()


# ---------------------------------------------------------------- 计数与裁剪

def is_unit(item):
    """上游算作「一轮」的条目：assistant 消息，以及各类工具调用。"""
    if not isinstance(item, dict):
        return False
    t = item.get("type")
    if t == "message":
        return item.get("role") == "assistant"
    if isinstance(t, str) and t.endswith("_call"):
        return True
    return False


def count_units(items):
    return sum(1 for it in items if is_unit(it))


def is_user_msg(item):
    return (isinstance(item, dict) and item.get("type") == "message"
            and item.get("role") == "user")


NOTE_TMPL = ("\n\n[本地代理提示 · 非用户输入] 为规避上游 100 轮会话上限，"
             "本次请求省略了中间 %d 轮对话，已保留最初任务与最近 %d 轮。"
             "若缺少早期细节，请直接向用户索取，不要臆测。")


def _is_call(item):
    return (isinstance(item, dict) and isinstance(item.get("type"), str)
            and item["type"].endswith("_call"))


def trim_items(items, limit, keep_first_turn=True):
    """返回 (新 items, 丢弃条目数, 丢弃轮数, 保留轮数)。

    三级策略：
      A 保留【首轮任务】+【最近若干完整轮】——正常情况
      B 首轮太长装不下时，只保留【最近若干完整轮】
      C 单轮内工具调用过多时，保留首条 user 消息 + 尾部若干调用组
    切点只落在 user 消息或 *_call 条目之前，因此不会产生孤立 output。
    """
    total = count_units(items)
    if total <= limit:
        return items, 0, 0, 0

    user_idx = [i for i, it in enumerate(items) if is_user_msg(it)]

    def finish(head, start):
        kept = head + items[start:]
        dropped = len(items) - len(kept)
        kept_users = sum(1 for it in kept if is_user_msg(it))
        dropped_turns = max(0, len(user_idx) - kept_users)
        return kept, dropped, dropped_turns, kept_users

    # A：首轮 + 最近若干完整轮
    if keep_first_turn and len(user_idx) >= 2:
        head = items[:user_idx[1]]
        hu = count_units(head)
        for i in user_idx[1:]:  # 从最老的切点往后，第一个装得下 = 保留最多
            if hu + count_units(items[i:]) <= limit:
                return finish(head, i)

    # B：丢弃首轮，只保留最近若干完整轮（保留最前面的 developer/system 前缀）
    prefix = items[:user_idx[0]] if user_idx else []
    prefix_units = count_units(prefix)
    if len(user_idx) >= 1:
        for i in user_idx:
            u = prefix_units + count_units(items[i:])
            if 0 < u <= limit and count_units(items[i:]) > 0:
                return finish(prefix, i)

    # C：单轮过大，保留首条 user 消息 + 尾部调用组
    head = items[:user_idx[0] + 1] if user_idx else []
    hu = count_units(head)
    floor = user_idx[0] if user_idx else -1
    for i, it in enumerate(items):
        if i > floor and _is_call(it) and hu + count_units(items[i:]) <= limit:
            return finish(head, i)

    return items, 0, 0, 0


FLAT_HEAD = ("【以下为此前对话的完整原文记录，由本地代理折叠为文本以规避上游轮数上限。"
             "内容未删减，按时间顺序排列；工具调用以文字形式还原。】")


def _content_text(item):
    """无损提取 item 中的可读正文；对图片/文件等多模态分段保留清晰占位，绝不静默丢弃。"""
    c = item.get("content")
    if isinstance(c, str):
        return c
    parts = []
    if isinstance(c, list):
        for p in c:
            if isinstance(p, dict):
                picked = False
                for k in ("text", "output", "content", "refusal"):
                    v = p.get(k)
                    if isinstance(v, str) and v:
                        parts.append(v)
                        picked = True
                        break
                if not picked:
                    pt = str(p.get("type") or "")
                    if pt in ("input_image", "image_url", "output_image", "input_file", "file"):
                        meta = (p.get("filename") or p.get("file_id")
                                or (p.get("image_url") if isinstance(p.get("image_url"), str) else "")
                                or "")
                        if isinstance(meta, str) and meta.startswith("data:"):
                            meta = meta[:40] + "..."
                        parts.append(("[非文本内容: %s %s]" % (pt, meta)).strip())
                    else:
                        try:
                            s = json.dumps(p, ensure_ascii=False)
                        except Exception:
                            s = str(p)
                        if s and s != "{}":
                            parts.append(s)
            elif isinstance(p, str) and p:
                parts.append(p)
    if not parts:
        # 兼容 Codex `tool_search_output` 的 `tools` 字段及常见结果键，避免折叠后变空输出
        for k in ("output", "tools", "result", "results", "arguments", "input", "action", "command", "summary"):
            v = item.get(k)
            if isinstance(v, str) and v:
                parts.append(v)
                break
            if isinstance(v, (dict, list)) and v:
                if k == "summary" and isinstance(v, list):
                    st = [x.get("text") for x in v if isinstance(x, dict) and isinstance(x.get("text"), str)]
                    if st:
                        parts.append("\n".join(st))
                        break
                try:
                    parts.append(json.dumps(v, ensure_ascii=False))
                except Exception:
                    parts.append(str(v))
                break
    return "\n".join(x for x in parts if x)


def _clip(s, limit):
    if limit <= 0 or len(s) <= limit:
        return s
    head = int(limit * 0.6)
    tail = limit - head
    return "%s\n…[此处省略 %d 字符]…\n%s" % (s[:head], len(s) - limit, s[-tail:])


def _render(item, max_output_chars):
    """把一个 item 无损渲染成纯文本；仅跳过不可读的纯加密 reasoning 密文。"""
    if not isinstance(item, dict):
        return ""
    t = item.get("type")
    if t == "message":
        role = item.get("role")
        label = {"user": "用户", "assistant": "助手", "system": "系统",
                 "developer": "系统"}.get(role, str(role))
        txt = _clip(_content_text(item), max_output_chars)
        return ("%s：%s" % (label, txt)) if txt else ""
    if isinstance(t, str) and t.endswith("_output"):
        cid = item.get("call_id") or item.get("id") or ""
        head = ("工具返回(%s)" % cid) if cid else "工具返回"
        txt = _clip(_content_text(item), max_output_chars)
        return "%s：%s" % (head, txt if txt else "（空输出）")
    if isinstance(t, str) and t.endswith("_call"):
        name = item.get("name") or t
        cid = item.get("call_id") or item.get("id") or ""
        args = None
        for k in ("arguments", "input", "action", "command"):
            if item.get(k) is not None:
                args = item.get(k)
                break
        if args is None:
            extra = {k: v for k, v in item.items() if k not in ("type", "id", "call_id", "name", "status")}
            args = extra if extra else ""
        if not isinstance(args, str):
            try:
                args = json.dumps(args, ensure_ascii=False)
            except Exception:
                args = str(args)
        tag = ("%s(%s)" % (name, cid)) if cid else str(name)
        return "助手调用工具 %s，参数：%s" % (tag, _clip(args, max_output_chars))
    if t == "reasoning":
        # 仅保留可读 summary；encrypted_content 为不可读密文，转为纯文本毫无意义
        summ = item.get("summary")
        if isinstance(summ, list):
            st = [x.get("text") for x in summ if isinstance(x, dict) and isinstance(x.get("text"), str) and x.get("text")]
            if st:
                return "助手思考摘要：%s" % _clip("\n".join(st), max_output_chars)
        return ""
    # 兜底：任何其他未知非空结构条目一律文本化保留，杜绝静默丢弃
    txt = _content_text(item)
    if txt:
        return "[%s] %s" % (t or "item", _clip(txt, max_output_chars))
    try:
        raw = json.dumps(item, ensure_ascii=False)
    except Exception:
        raw = str(item)
    return ("[%s] %s" % (t or "item", _clip(raw, max_output_chars))) if raw and raw != "{}" else ""


def estimate_tokens(s):
    """粗估 token：CJK 字符约 1 token/字，其余约 3.5 字符/token。只用于护栏判断。"""
    if not s:
        return 0
    cjk = 0
    for ch in s:
        o = ord(ch)
        if 0x2E80 <= o <= 0x9FFF or 0xF900 <= o <= 0xFAFF or 0xFF00 <= o <= 0xFFEF:
            cjk += 1
    return int(cjk + (len(s) - cjk) / 3.5)


def flatten_items(old, max_output_chars, budget_tokens):
    """把一段 items 原样渲染成文本；只有估算 token 超预算时才截掉最老部分并明确标注。"""
    lines = []
    for it in old:
        r = _render(it, max_output_chars)
        if r:
            lines.append(r)
    if not lines:
        return ""
    text = FLAT_HEAD + "\n\n" + "\n\n".join(lines)
    if budget_tokens <= 0 or estimate_tokens(text) <= budget_tokens:
        return text
    keep = []
    used = 0
    for ln in reversed(lines):
        t = estimate_tokens(ln) + 1
        if used + t > budget_tokens - 400:
            break
        keep.append(ln)
        used += t
    keep.reverse()
    omitted = len(text) - sum(len(x) + 2 for x in keep)
    return (FLAT_HEAD + "\n\n【更早的约 %d 字符（≈%d token）因超出上下文预算已省略】\n\n"
            % (max(0, omitted), max(0, estimate_tokens(text) - used)) + "\n\n".join(keep))


SUMMARY_PROMPT = (
    "你是对话记录压缩器。把下面这段历史对话压缩成高密度要点，供后续继续工作使用。\n\n"
    "必须保留：\n"
    "- 用户的原始目标、所有硬约束与偏好（关键句尽量照抄原文）\n"
    "- 已做出的决定，以及做出该决定的原因\n"
    "- 涉及的文件绝对路径、行号、函数/类名、命令、错误信息原文\n"
    "- 关键数值、阈值、配置项\n"
    "- 尚未完成的事项与待确认的问题\n\n"
    "可以丢弃：客套话、重复表述、已被后续推翻且不影响结论的中间尝试。\n\n"
    "禁止编造；原文没写的内容不要补充。用中文、条目式，目标 %d token 以内。\n\n"
    "对话记录：\n%s"
)

SUMMARY_CACHE = os.path.join(HERE, "summary_cache.json")
_cache_lock = threading.Lock()
_cache = None


def _cache_get(k):
    global _cache
    with _cache_lock:
        if _cache is None:
            try:
                with open(SUMMARY_CACHE, "r", encoding="utf-8") as f:
                    _cache = json.load(f)
            except Exception:
                _cache = {}
        return _cache.get(k)


def _cache_put(k, summary):
    global _cache
    with _cache_lock:
        if _cache is None:
            _cache = {}
        _cache[k] = {"summary": summary, "ts": int(time.time())}
        if len(_cache) > 400:                      # 只保留最近的 300 条，防止无限增长
            items = sorted(_cache.items(), key=lambda kv: kv[1].get("ts", 0))
            _cache = dict(items[-300:])
        try:
            tmp = SUMMARY_CACHE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(_cache, f, ensure_ascii=False)
            os.replace(tmp, SUMMARY_CACHE)
        except Exception as e:
            log("!! summary cache write err %r" % (e,))


def _sse_text(raw):
    """从 SSE 流里取最终文本（delta 优先，再退回 done / completed.output）。"""
    txt = []
    done_txt = []
    done = None
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        d = line[5:].strip()
        if not d or d == "[DONE]":
            continue
        try:
            ev = json.loads(d)
        except Exception:
            continue
        t = ev.get("type")
        if t == "response.output_text.delta":
            txt.append(ev.get("delta") or "")
        elif t == "response.output_text.done":
            if isinstance(ev.get("text"), str):
                done_txt.append(ev["text"])
        elif t == "response.completed":
            done = ev.get("response")
    s = "".join(txt).strip() or "".join(done_txt).strip()
    if s:
        return s
    if isinstance(done, dict):
        parts = []
        for it in done.get("output") or []:
            if isinstance(it, dict) and it.get("type") == "message":
                for cc in it.get("content") or []:
                    if isinstance(cc, dict) and isinstance(cc.get("text"), str):
                        parts.append(cc["text"])
        return "".join(parts).strip()
    return ""


def summarize_text(text, target_tokens, model, auth, deadline=None, user_agent=None):
    """同步调用上游，把一段文本压成摘要；失败重试一次，仍失败返回 None。"""
    if not auth or not text:
        return None
    prompt = SUMMARY_PROMPT % (target_tokens, text)
    payload = {
        "model": model,
        "instructions": "你是精确的对话压缩器，只输出摘要正文，不要寒暄或额外解释。",
        "input": [{"type": "message", "role": "user",
                   "content": [{"type": "input_text", "text": prompt}]}],
        "stream": True,
        "store": False,
        "max_output_tokens": int(target_tokens * 1.6) + 256,
    }
    _c0 = conf()
    hdrs = {"Authorization": auth, "Content-Type": "application/json",
            "User-Agent": user_agent or ua(_c0), "Accept": "text/event-stream"}
    for attempt in (1, 2):
        deadline = deadline or (time.monotonic() + 30.0)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        conn = None
        deadline_guard = None
        try:
            _c = conf()
            _uh = str(_c.get("up_host") or UP_HOST)
            _up = int(_c.get("up_port") or UP_PORT)
            if str(_c.get("up_scheme") or "https").lower() == "http":
                conn = http.client.HTTPConnection(_uh, _up, timeout=remaining)
            else:
                conn = http.client.HTTPSConnection(_uh, _up, timeout=remaining,
                                                   context=ssl.create_default_context())
            deadline_guard = _DeadlineGuard(conn, deadline)
            conn.request("POST", "/v1/responses",
                          body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                          headers=hdrs)
            deadline_guard.track()
            r = conn.getresponse()
            deadline_guard.track(r)
            raw = _read_deadline(r, deadline)
            deadline_guard.finish()
            conn.close()
            if r.status == 200:
                s = _sse_text(raw)
                if s:
                    return s
                log("!! summarize empty text (attempt %d)" % attempt)
            else:
                log("!! summarize http %d: %s"
                    % (r.status, raw[:200].decode("utf-8", "replace")))
        except Exception as e:
            log("!! summarize err (attempt %d) %r" % (attempt, e))
        finally:
            if deadline_guard is not None:
                deadline_guard.cancel()
            if conn is not None:
                conn.close()
        if attempt == 1:
            time.sleep(min(1.5, max(0, deadline - time.monotonic())))
    return None


def split_turns(items):
    """按 user 消息切轮次（工具调用归到所属轮次）。"""
    turns, cur = [], []
    for it in items:
        if is_user_msg(it) and cur:
            turns.append(cur)
            cur = [it]
        else:
            cur.append(it)
    if cur:
        turns.append(cur)
    return turns


def summarize_region(old, max_output_chars, budget, c, auth, model, user_agent=None):
    """超预算时：老轮次压成摘要（带缓存），较新轮次原样保留；失败返回 None。"""
    if budget <= 500 or not auth:
        return None
    deadline = min(c.get("_deadline") or float("inf"),
                   time.monotonic() + max(0, float(c.get("summary_budget_ms", 30000))) / 1000.0)
    win_tokens = int(c.get("summary_window_tokens", 60000))
    keep_ratio = float(c.get("summary_keep_ratio", 0.45))
    ratio = float(c.get("summary_ratio", 0.06))
    cap = int(c.get("summary_max_tokens", 3000))
    turns = split_turns(old)
    if not turns:
        return None
    windows, cur, cur_tok = [], [], 0
    for t in turns:
        t_tok = estimate_tokens("\n\n".join(x for x in (_render(it, max_output_chars) for it in t) if x)) + 8
        if cur and cur_tok + t_tok > win_tokens:
            windows.append((cur, cur_tok))
            cur, cur_tok = [], 0
        cur.extend(t)
        cur_tok += t_tok
    if cur:
        windows.append((cur, cur_tok))
    keep_from, used = len(windows), 0
    for i in range(len(windows) - 1, -1, -1):
        if used + windows[i][1] > budget * keep_ratio:
            break
        used += windows[i][1]
        keep_from = i
    to_sum, kept = windows[:keep_from], windows[keep_from:]
    if not to_sum:
        return None
    # 逐窗口取摘要（命中缓存直接用；未命中的并行请求，最多 3 路）
    todo, slots = [], []
    for w_items, w_tok in to_sum:
        wtext = "\n\n".join(x for x in (_render(it, max_output_chars) for it in w_items) if x)
        if not wtext:
            slots.append("")
            continue
        key = hashlib.sha1(wtext.encode("utf-8", "replace")).hexdigest()
        hit = _cache_get(key)
        if hit and hit.get("summary"):
            slots.append(hit["summary"])
            continue
        target = max(600, min(cap, int(w_tok * ratio)))
        slots.append(None)
        todo.append((len(slots) - 1, wtext, w_tok, target, key))

    def _job(item):
        idx, wtext, w_tok, target, key = item
        s = summarize_text(wtext, target, model, auth, deadline=deadline, user_agent=user_agent)
        if s:
            _cache_put(key, s)
            log("SUMMARIZE window ~%d tok -> %d chars" % (w_tok, len(s)))
        return idx, s, w_tok

    if todo:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(todo))) as ex:
            for idx, s, w_tok in ex.map(_job, todo):
                if not s:
                    log("SUMMARIZE-FAIL window ~%d tok -> fallback truncate" % w_tok)
                    return None
                slots[idx] = s
    parts = [s for s in slots if s]
    body = "\n\n".join(parts).strip()
    if not body:
        return None
    tail = "\n\n".join(x for x in (_render(it, max_output_chars) for it in
                                   [it for w, _ in kept for it in w]) if x)
    out = (FLAT_HEAD + "\n\n【更早对话的压缩摘要（本地代理自动生成；原文已压缩，"
           "精确细节可向用户确认）】\n\n" + body)
    if tail:
        out += "\n\n【以下为原文保留部分】\n\n" + tail
    if estimate_tokens(out) > budget:
        return None
    return out


# -------------------------------------------------------- 高水位惰性冻结与纯追加不可变块
FOLD_STATE_PATH = os.path.join(HERE, "fold_state.json")
FOLD_RENDER_VER = 1
_FOLD_MAX_SESSIONS = 40
_FOLD_MAX_TOTAL_BYTES = 8 * 1024 * 1024
_fold_lock = threading.Lock()
_fold_state = None
_fold_state_path_loaded = None


def _fold_state_reset():
    """清空内存中的冻结块缓存（供单元测试隔离状态使用）。"""
    global _fold_state, _fold_state_path_loaded
    with _fold_lock:
        _fold_state = None
        _fold_state_path_loaded = None


def _fold_state_load_locked():
    global _fold_state, _fold_state_path_loaded
    if _fold_state is not None and _fold_state_path_loaded == FOLD_STATE_PATH:
        return _fold_state
    data = {}
    if FOLD_STATE_PATH:
        try:
            with open(FOLD_STATE_PATH, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = loaded
        except Exception:
            data = {}
    _fold_state = data
    _fold_state_path_loaded = FOLD_STATE_PATH
    return _fold_state


def _fold_state_save_locked():
    global _fold_state
    if not FOLD_STATE_PATH or not isinstance(_fold_state, dict):
        return
    if len(_fold_state) > _FOLD_MAX_SESSIONS:
        ordered = sorted(_fold_state.items(), key=lambda kv: (kv[1] or {}).get("ts", 0))
        _fold_state = dict(ordered[-_FOLD_MAX_SESSIONS:])
    # 防止长期运行导致 fold_state.json 膨胀：超过 8 MB 时按时间戳淘汰最老会话
    try:
        payload = json.dumps(_fold_state, ensure_ascii=False, separators=(",", ":"))
        if len(payload.encode("utf-8")) > _FOLD_MAX_TOTAL_BYTES and len(_fold_state) > 1:
            ordered = sorted(_fold_state.items(), key=lambda kv: (kv[1] or {}).get("ts", 0))
            while len(ordered) > 1:
                ordered.pop(0)
                _fold_state = dict(ordered)
                payload = json.dumps(_fold_state, ensure_ascii=False, separators=(",", ":"))
                if len(payload.encode("utf-8")) <= _FOLD_MAX_TOTAL_BYTES:
                    break
        tmp = FOLD_STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp, FOLD_STATE_PATH)
    except Exception as e:
        log("!! fold state write err %r" % (e,))


def _fold_state_get(key):
    with _fold_lock:
        st = _fold_state_load_locked()
        entry = st.get(key)
        if not isinstance(entry, dict):
            return None
        return json.loads(json.dumps(entry, ensure_ascii=False))


def _fold_state_put(key, entry):
    with _fold_lock:
        st = _fold_state_load_locked()
        entry = dict(entry)
        entry["ts"] = int(time.time())
        st[key] = entry
        _fold_state_save_locked()


def _fold_state_clear(key):
    if not key:
        return
    with _fold_lock:
        st = _fold_state_load_locked()
        if key in st:
            del st[key]
            _fold_state_save_locked()


def _items_hash(seq):
    """计算消息序列的规范 SHA-1 指纹，用于严格校验历史前缀未发生分叉或篡改。"""
    raw = json.dumps(seq, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8", "replace")
    return hashlib.sha1(raw).hexdigest()


def _is_system_reminder(item):
    """识别 DSH 注入的 `<system-reminder>` 伪 user 消息，避免其充当优先切点。"""
    if not is_user_msg(item):
        return False
    txt = _content_text(item).lstrip()
    return txt.startswith("<system-reminder>")


def _split_prefix_body(items):
    """拆分开头连续的 system/developer 前缀与主体对话条目。"""
    cut = 0
    for it in items:
        if (isinstance(it, dict) and it.get("type") == "message"
                and it.get("role") in ("system", "developer")):
            cut += 1
        else:
            break
    return items[:cut], items[cut:]


def _safe_cut_points(body_items):
    """返回所有绝对安全的闭合切点索引集合（O(n) 两遍扫描）。

    约束：
      1. 绝不在 `*_output` 条目之前切开（防止孤立 output）；
      2. 绝不在并行工具调用的 `*_call` 与对应 `*_output` 全部闭合前切开；
      3. 绝不劈开 `reasoning` 与紧随其后的同拍输出（`*_call` / `assistant` / 连续 `reasoning`）；
      4. 自包含调用（如 web_search_call，无对应 *_output）不会锁死后续切点。
    """
    present_outputs = set()
    for it in body_items:
        if isinstance(it, dict) and isinstance(it.get("type"), str) and it["type"].endswith("_output"):
            cid = it.get("call_id") or it.get("id")
            if cid:
                present_outputs.add(cid)

    pending = set()
    cuts = []
    for i, it in enumerate(body_items):
        t = it.get("type") if isinstance(it, dict) else None
        is_out = isinstance(t, str) and t.endswith("_output")
        prev_is_reasoning = (
            i > 0 and isinstance(body_items[i - 1], dict)
            and body_items[i - 1].get("type") == "reasoning"
        )
        if i > 0 and not pending and not is_out and not (prev_is_reasoning and not is_user_msg(it)):
            cuts.append(i)
        if isinstance(t, str) and t.endswith("_call"):
            cid = it.get("call_id") or it.get("id")
            if cid and cid in present_outputs:
                pending.add(cid)
        elif is_out:
            cid = it.get("call_id") or it.get("id")
            if cid:
                pending.discard(cid)
    return cuts


def _safe_chat_cut_points(rest):
    """Chat Completions 的安全闭合切点：绝不拆开 assistant.tool_calls 与对应 tool 响应。"""
    present_tools = set()
    for m in rest:
        if isinstance(m, dict) and m.get("role") == "tool" and m.get("tool_call_id"):
            present_tools.add(m["tool_call_id"])

    pending = set()
    cuts = []
    for i, m in enumerate(rest):
        role = m.get("role") if isinstance(m, dict) else None
        if i > 0 and not pending and role != "tool":
            cuts.append(i)
        if role == "assistant" and isinstance(m.get("tool_calls"), list):
            for tc in m["tool_calls"]:
                if isinstance(tc, dict) and tc.get("id") and tc["id"] in present_tools:
                    pending.add(tc["id"])
        elif role == "tool" and m.get("tool_call_id"):
            pending.discard(m["tool_call_id"])
    return cuts


def _resolve_fold_target(c, model=None):
    """决定折叠块落地形态：'input'（不可变 user 块）或 'instructions'。"""
    t = str(c.get("fold_target") or "").strip().lower()
    if t in ("input", "instructions"):
        return t
    if not bool(c.get("sticky_fold", True)):
        return "instructions" if bool(c.get("flatten_into_instructions", True)) else "input"
    m = str(model or "").lower()
    if "gpt-6.1" in m:
        return "instructions"
    return "input"


def _validate_frozen_chunks(entry, prefix_hash, target, body_items, extra_key=None, extra_val=None):
    """逐块校验持久化冻结链与当前原始历史的 SHA-1 指纹，遇到失配立刻截断该块及之后。"""
    if not isinstance(entry, dict):
        return []
    if (entry.get("ver") != FOLD_RENDER_VER
            or entry.get("target") != target
            or entry.get("prefix_hash") != prefix_hash):
        return []
    if extra_key is not None and entry.get(extra_key) != extra_val:
        return []
    chunks = entry.get("chunks")
    if not isinstance(chunks, list) or not chunks:
        return []
    valid = []
    cursor = 0
    for ch in chunks:
        if not isinstance(ch, dict):
            break
        s_idx = ch.get("start_idx")
        e_idx = ch.get("end_idx")
        rendered = ch.get("rendered")
        b_hash = ch.get("block_hash")
        if (s_idx != cursor or not isinstance(e_idx, int)
                or e_idx <= cursor or e_idx > len(body_items)
                or not isinstance(rendered, str) or not rendered
                or not isinstance(b_hash, str)):
            break
        if _items_hash(body_items[cursor:e_idx]) != b_hash:
            break
        valid.append(ch)
        cursor = e_idx
    return valid


def _render_frozen_chunk(seg, chunk_idx, prev_turn_end, moc, target):
    """把新增冻结区间 seg 无损渲染为单个不可变文本块，返回 (rendered, turn_start, turn_end)。"""
    turns = split_turns(seg)
    turn_start = prev_turn_end + 1
    parts = []
    cur_turn = prev_turn_end
    for turn in turns:
        rendered_items = [p for p in (_render(it, moc) for it in turn) if p]
        if not rendered_items:
            continue
        cur_turn += 1
        parts.append("【历史第 %d 轮】\n\n%s" % (cur_turn, "\n\n".join(rendered_items)))
    if not parts:
        # 极端情况：区间内仅含空消息或纯密文，仍写明占位保证块非空且计数可追踪
        cur_turn = max(cur_turn, prev_turn_end + 1)
        parts.append("【历史第 %d 轮】\n\n（本段记录不含可见文本内容，共 %d 条原始记录）" % (cur_turn, len(seg)))
    turn_end = cur_turn
    span = ("第 %d 轮" % turn_start) if turn_start == turn_end else ("第 %d–%d 轮" % (turn_start, turn_end))
    if target == "input":
        if chunk_idx == 0:
            header = "%s\n\n【历史冻结块 #1 · %s】" % (FLAT_HEAD, span)
        else:
            header = "【历史冻结块 #%d · %s（接续上文，内容未删减）】" % (chunk_idx + 1, span)
    else:
        header = "【历史冻结块 #%d · %s】" % (chunk_idx + 1, span)
    return header + "\n\n" + "\n\n".join(parts), turn_start, turn_end


def _pick_sticky_cut(body_items, frozen_end, prefix_units, limit, c):
    """在 frozen_end 之后挑选最优安全切点，尽量保留完整近期轮次并腾出大段满缓存空间。"""
    avail = max(1, limit - prefix_units)
    sticky_tail = max(4, int(c.get("sticky_tail_units", 20)))
    target_tail = min(sticky_tail, max(4, avail // 2))
    # 若最后一个真实用户轮次适中（<= soft_tail），宁可保留整轮语义也不拦腰切开
    soft_tail = min(avail, max(target_tail, avail - 15))

    safe_cuts = [i for i in _safe_cut_points(body_items) if i > frozen_end]
    real_user_cuts = [i for i in safe_cuts if is_user_msg(body_items[i]) and not _is_system_reminder(body_items[i])]
    any_user_cuts = [i for i in safe_cuts if is_user_msg(body_items[i])]

    # 预计算后缀单元数，O(n) 完成所有候选点评估
    n = len(body_items)
    suffix_units = [0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix_units[i] = suffix_units[i + 1] + (1 if is_unit(body_items[i]) else 0)

    def choose(cands, max_tail):
        for idx in cands:
            rem = prefix_units + suffix_units[idx]
            seg_u = suffix_units[frozen_end] - suffix_units[idx]
            if rem <= max_tail and seg_u > 0:
                return idx
        return None

    for cands, cap in (
        (real_user_cuts, target_tail),
        (real_user_cuts, soft_tail),
        (any_user_cuts, target_tail),
        (any_user_cuts, soft_tail),
        (safe_cuts, target_tail),
        (safe_cuts, avail),
    ):
        picked = choose(cands, cap)
        if picked is not None:
            return picked

    # 极端兜底：全量无损冻结剩余全部 body_items（尾部留 0 单元），确保绝不触发有损丢弃
    if frozen_end < n and prefix_units <= limit and suffix_units[frozen_end] > 0:
        return n
    return None


def _sticky_fold_responses(items, limit, c, session=None, model=None, instructions="", budget_scale=1.0):
    """高水位惰性冻结 + 纯追加不可变块（Responses API 主引擎）。

    返回 dict:
      {"target": "input"|"instructions", "new_items": list, "history": str|None,
       "folded_items": int, "kept_turns": int, "chunk_count": int,
       "action": "reuse"|"init"|"append"}
    无法安全满足或超上下文预算时返回 None（由外层退回带摘要/预算保护路径）。
    """
    prefix, body_items = _split_prefix_body(items)
    if not body_items:
        return None
    prefix_u = count_units(prefix)
    if prefix_u > limit:
        return None

    target = _resolve_fold_target(c, model)
    moc = int(c.get("max_output_chars", 100000))
    prefix_hash = _items_hash(prefix)
    state_key = ("resp:" + str(session)[:128]) if session else ("resp:root:" + _items_hash(body_items[:1])[:24])

    entry = _fold_state_get(state_key)
    valid_chunks = _validate_frozen_chunks(
        entry, prefix_hash, target, body_items, extra_key="moc", extra_val=moc)
    frozen_end = valid_chunks[-1]["end_idx"] if valid_chunks else 0
    prev_turn_end = valid_chunks[-1]["turn_end"] if valid_chunks else 0
    tail_units_now = prefix_u + count_units(body_items[frozen_end:])

    action = "reuse"
    if not valid_chunks or tail_units_now > limit:
        new_end = _pick_sticky_cut(body_items, frozen_end, prefix_u, limit, c)
        if new_end is None or new_end <= frozen_end:
            return None
        seg = body_items[frozen_end:new_end]
        rendered, t_start, t_end = _render_frozen_chunk(seg, len(valid_chunks), prev_turn_end, moc, target)
        new_chunk = {
            "start_idx": frozen_end,
            "end_idx": new_end,
            "block_hash": _items_hash(seg),
            "turn_start": t_start,
            "turn_end": t_end,
            "item_count": len(seg),
            "unit_count": count_units(seg),
            "rendered": rendered,
        }
        action = "append" if valid_chunks else "init"
        valid_chunks.append(new_chunk)
        frozen_end = new_end
        _fold_state_put(state_key, {
            "ver": FOLD_RENDER_VER,
            "target": target,
            "moc": moc,
            "prefix_hash": prefix_hash,
            "chunks": valid_chunks,
        })

    tail = body_items[frozen_end:]
    if target == "input":
        frozen_msgs = [
            {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": ch["rendered"]}]}
            for ch in valid_chunks
        ]
        new_items = prefix + frozen_msgs + tail
        history = None
    else:
        new_items = prefix + tail
        history = "\n\n".join(ch["rendered"] for ch in valid_chunks)

    if count_units(new_items) > limit:
        return None

    # 上下文 token 预算护栏：正常 900k 预算内 100% 无损放行；
    # 仅在真超窗或上游已返回 400 context_length 触发 budget_scale < 1.0 重试时让位给摘要/预算路径
    if budget_scale < 1.0:
        log("STICKY-SCALE budget_scale=%.2f -> fallback summarize/flatten" % budget_scale)
        return None
    max_tok = int(c.get("max_prompt_tokens", 900000))
    reserve_tok = int(c.get("reserve_output_tokens", 40000))
    budget = max(0, max_tok - reserve_tok)
    if budget > 0:
        est_tok = estimate_tokens(instructions or "")
        if history:
            est_tok += estimate_tokens(history)
        est_tok += estimate_tokens(json.dumps(new_items, ensure_ascii=False))
        if est_tok > budget:
            log("STICKY-OVERFLOW est ~%d tok > budget %d -> fallback summarize/flatten" % (est_tok, budget))
            return None

    kept_turns = sum(1 for it in tail if is_user_msg(it))
    return {
        "target": target,
        "new_items": new_items,
        "history": history,
        "folded_items": frozen_end,
        "kept_turns": kept_turns,
        "chunk_count": len(valid_chunks),
        "action": action,
    }


def fold_history_instructions(items, limit, c, session=None, model=None):
    """把最老轮次原文搬进 `instructions`，input 只保留最近若干轮。

    返回 (new_items, history_text, folded_items, kept_turns) 或 None。
    开启 `sticky_fold`（默认）时走高水位惰性冻结 + 纯追加不可变块；
    显式关闭 `sticky_fold` 时兼容旧版按 `instr_fold_block` 分批逻辑。
    """
    if bool(c.get("sticky_fold", True)):
        c_ins = dict(c, fold_target="instructions")
        got = _sticky_fold_responses(items, limit, c_ins, session=session, model=model)
        if not got or not got.get("history"):
            return None
        return got["new_items"], got["history"], got["folded_items"], got["kept_turns"]

    user_idx = [i for i, it in enumerate(items) if is_user_msg(it)]
    if len(user_idx) < 2:
        return None
    prefix = items[:user_idx[0]]
    block = max(1, int(c.get("instr_fold_block", 5)))
    # 旧版兼容：从“尽量多折、只留 1 轮”开始，按 block 递减，直到尾部能装进 unit_limit
    fold_n = ((len(user_idx) - 1) // block) * block
    while fold_n >= block:
        start = user_idx[fold_n]
        new_items = prefix + items[start:]
        if count_units(new_items) <= limit:
            break
        fold_n -= block
    else:
        return None
    old = items[len(prefix):start]
    if not old:
        return None
    moc = int(c.get("max_output_chars", 100000))
    parts = []
    for idx, turn in enumerate(split_turns(old)):
        body_txt = "\n\n".join(p for p in (_render(it, moc) for it in turn) if p)
        if not body_txt:
            continue
        parts.append("【历史第 %d 轮】\n\n%s" % (idx + 1, body_txt))
    if not parts:
        return None
    history = "\n\n".join(parts)
    kept_turns = len(user_idx) - fold_n
    return new_items, history, len(old), kept_turns


def flatten_shrink(items, limit, c, auth=None, model=None, user_agent=None):
    """无损路径：旧轮次折叠成 1 条 user 消息，最近 tail_units 保持结构化。

    返回 (新 items, 折叠条目数, 结构化保留轮数) 或 None（无法安全折叠）。
    """
    tail_units = int(c.get("tail_units", 40))
    user_idx = [i for i, it in enumerate(items) if is_user_msg(it)]
    prefix = items[:user_idx[0]] if user_idx else []   # developer/system 前缀，原样保留
    # 优先在安全闭合的 user 边界切（轮次边界最干净）；单轮超长时退化为安全闭合点，绝不拆开并行 call/output
    body_offset = len(prefix)
    body_safe = [body_offset + i for i in _safe_cut_points(items[body_offset:])]
    safe_set = set(body_safe)
    cands = [i for i in user_idx if i in safe_set and count_units(items[i:]) <= tail_units]
    if cands:
        start = cands[0]
    else:
        start = None
        for i in body_safe:
            if count_units(items[i:]) <= tail_units:
                start = i
                break
        if start is None or start >= len(items):
            return None
    old = items[len(prefix):start]
    if not old or not any(_render(it, 0) for it in old):
        return None
    # 预算：模型上下文 - 保留的结构化尾部 - 输出预留
    keep_json = json.dumps(prefix + items[start:], ensure_ascii=False)
    budget = (int(c.get("max_prompt_tokens", 900000))
              - estimate_tokens(keep_json)
              - int(c.get("reserve_output_tokens", 40000)))
    moc = int(c.get("max_output_chars", 100000))
    text = flatten_items(old, moc, 0)
    if not text:
        return None
    overflowed = False
    if budget <= 0 or estimate_tokens(text) > budget:
        overflowed = True
        eff_budget = max(600, budget)
        text2 = None
        if str(c.get("overflow_mode", "summarize")).lower() == "summarize":
            text2 = summarize_region(old, moc, eff_budget, c, auth, model or "gpt-6.1-sol",
                                     user_agent=user_agent)
        if text2:
            log("OVERFLOW summarized: ~%d tok -> ~%d tok (budget %d)"
                % (estimate_tokens(text), estimate_tokens(text2), eff_budget))
            text = text2
        else:
            text = flatten_items(old, moc, eff_budget)
            log("OVERFLOW truncated: ~%d tok (budget %d)"
                % (estimate_tokens(text), eff_budget))
    kept_turns = sum(1 for it in items[start:] if is_user_msg(it))

    # 关键：仅在未触发超窗压缩时走按轮拆 user 消息；若已触发摘要/截断，必须返回压缩后的 text，
    # 绝不能重新遍历原始未压缩的 old 导致超窗压缩失效。
    if not overflowed and bool(c.get("flatten_split_messages", True)):
        msgs = []
        for idx, turn in enumerate(split_turns(old)):
            parts = [p for p in (_render(it, moc) for it in turn) if p]
            body_txt = "\n\n".join(parts) if parts else "（本轮无文本内容）"
            head = FLAT_HEAD if idx == 0 else "【继续】"
            txt = "%s\n\n【历史第 %d 轮】\n\n%s" % (head, idx + 1, body_txt)
            msgs.append({"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": txt}]})
        new = prefix + msgs + items[start:]
        if msgs and count_units(new) <= limit:
            return new, len(old), kept_turns

    flat = {"type": "message", "role": "user",
            "content": [{"type": "input_text", "text": text}]}
    new = prefix + [flat] + items[start:]
    if count_units(new) > limit:
        return None
    return new, len(old), kept_turns


def _msg_text(m):
    """把一条 chat 消息渲染成纯文本（含 tool_calls / tool 结果），用于无损折叠。"""
    c = m.get("content")
    if isinstance(c, str):
        txt = c
    elif isinstance(c, list):
        parts = []
        for p in c:
            if isinstance(p, dict):
                picked = False
                for k in ("text", "content", "refusal"):
                    v = p.get(k)
                    if isinstance(v, str) and v:
                        parts.append(v)
                        picked = True
                        break
                if not picked:
                    pt = str(p.get("type") or "")
                    if pt in ("image_url", "input_image", "file", "input_file"):
                        iu = p.get("image_url")
                        url = iu.get("url", "") if isinstance(iu, dict) else (iu if isinstance(iu, str) else "")
                        if url.startswith("data:"):
                            url = url[:40] + "..."
                        parts.append(("[非文本内容: %s %s]" % (pt, url)).strip())
                    else:
                        try:
                            s = json.dumps(p, ensure_ascii=False)
                        except Exception:
                            s = str(p)
                        if s and s != "{}":
                            parts.append(s)
            elif isinstance(p, str) and p:
                parts.append(p)
        txt = "\n".join(parts)
    else:
        txt = ""
    tc = m.get("tool_calls")
    if tc:
        try:
            txt += "\n[tool_calls] " + json.dumps(tc, ensure_ascii=False)
        except Exception:
            pass
    if m.get("role") == "tool" and m.get("tool_call_id"):
        txt = "[tool %s] %s" % (m.get("tool_call_id"), txt)
    return txt


def merge_chat_messages(msgs):
    """合并相邻同角色消息（无损：内容原样拼接）。"""
    out = []
    for m in msgs:
        if (out and isinstance(m, dict) and isinstance(out[-1], dict)
                and m.get("role") == out[-1].get("role")
                and m.get("role") in ("user", "assistant", "system")
                and set(m) <= {"role", "content"}
                and set(out[-1]) <= {"role", "content"}
                and isinstance(m.get("content"), str) and isinstance(out[-1].get("content"), str)):
            merged = dict(out[-1])
            merged["content"] = out[-1]["content"] + "\n\n" + m["content"]
            out[-1] = merged
        else:
            out.append(m)
    return out


def _render_chat_chunk(seg, chunk_idx):
    """把一段 Chat Completions 消息无损渲染为不可变文本块。"""
    lines = []
    for m in seg:
        txt = _msg_text(m)
        if txt:
            lines.append("[%s] %s" % (m.get("role") or "?", txt))
        else:
            lines.append("[%s] （空内容）" % (m.get("role") or "?"))
    if chunk_idx == 0:
        header = ("【以下是此前对话的完整原文记录，由本地网关折叠成不可变历史块以规避上游轮数上限。"
                  "内容未删减，仅供回忆上下文。】\n\n【历史冻结块 #1】")
    else:
        header = "【历史冻结块 #%d（接续上文，内容未删减）】" % (chunk_idx + 1)
    return header + "\n\n" + "\n\n".join(lines)


def _pick_chat_sticky_cut(rest, frozen_end, head_len, next_chunk_count, limit, c):
    """在 Chat Completions 历史中挑选不拆散 tool_calls/tool 配对的安全切点。"""
    avail = max(1, limit - head_len - next_chunk_count)
    sticky_tail = max(2, int(c.get("sticky_tail_units", 20)))
    target_tail = min(sticky_tail, max(2, avail // 2))
    soft_tail = min(avail, max(target_tail, avail - 12))

    safe_cuts = [i for i in _safe_chat_cut_points(rest) if i > frozen_end]
    user_cuts = [i for i in safe_cuts if isinstance(rest[i], dict) and rest[i].get("role") == "user"]
    n = len(rest)

    def choose(cands, max_tail):
        for idx in cands:
            if (n - idx) <= max_tail:
                return idx
        return None

    for cands, cap in (
        (user_cuts, target_tail),
        (user_cuts, soft_tail),
        (safe_cuts, target_tail),
        (safe_cuts, avail),
    ):
        picked = choose(cands, cap)
        if picked is not None:
            return picked
    if frozen_end < n and (head_len + next_chunk_count) <= limit:
        return n
    return None


def rewrite_chat(body, c, session=None):
    """chat/completions：合并相邻同角色消息；超限时采用高水位惰性冻结 + 纯追加不可变块。

    折叠只做「搬位置」，内容 100% 无损，绝不切断 tool_calls / tool 配对，
    且在未再次越过 chat_unit_limit 前严格逐字节复用已冻结块以保护上游前缀缓存。
    """
    try:
        obj = json.loads(body.decode("utf-8"))
    except Exception:
        return body, None
    if not isinstance(obj, dict) or not c.get("chat_enabled", True):
        return body, None
    msgs = obj.get("messages")
    if not isinstance(msgs, list) or not msgs:
        return body, None
    limit = int(c.get("chat_unit_limit") or 90)
    before = len(msgs)
    merged = merge_chat_messages(msgs)

    # 开头连续 system 消息作为不可变前缀
    head_len = 0
    while head_len < len(merged) and isinstance(merged[head_len], dict) and merged[head_len].get("role") == "system":
        head_len += 1
    head = merged[:head_len]
    rest = merged[head_len:]

    stable_sess = obj.get("prompt_cache_key") or session
    state_key = (("chat:" + str(stable_sess)[:128]) if stable_sess
                 else ("chat:root:" + _items_hash(rest[:1])[:24] if rest else ""))

    fold_tag = None
    if len(merged) <= limit:
        if state_key:
            _fold_state_clear(state_key)
    elif bool(c.get("sticky_fold", True)) and rest:
        head_hash = _items_hash(head)
        entry = _fold_state_get(state_key) if state_key else None
        valid_chunks = _validate_frozen_chunks(entry, head_hash, "chat", rest)
        frozen_end = valid_chunks[-1]["end_idx"] if valid_chunks else 0
        # 块数过多（超过 limit//3）时安全归并为单块，避免冻结块本身占满消息条数配额
        if len(valid_chunks) >= max(4, limit // 3):
            valid_chunks = []
            frozen_end = 0
        cur_total = head_len + len(valid_chunks) + (len(rest) - frozen_end)
        action = "reuse"
        if not valid_chunks or cur_total > limit:
            new_end = _pick_chat_sticky_cut(rest, frozen_end, head_len, len(valid_chunks) + 1, limit, c)
            if new_end is not None and new_end > frozen_end:
                seg = rest[frozen_end:new_end]
                rendered = _render_chat_chunk(seg, len(valid_chunks))
                new_chunk = {
                    "start_idx": frozen_end,
                    "end_idx": new_end,
                    "block_hash": _items_hash(seg),
                    "turn_start": len(valid_chunks) + 1,
                    "turn_end": len(valid_chunks) + 1,
                    "item_count": len(seg),
                    "rendered": rendered,
                }
                action = "append" if valid_chunks else "init"
                valid_chunks.append(new_chunk)
                frozen_end = new_end
                if state_key:
                    _fold_state_put(state_key, {
                        "ver": FOLD_RENDER_VER,
                        "target": "chat",
                        "prefix_hash": head_hash,
                        "chunks": valid_chunks,
                    })
        if valid_chunks:
            frozen_sys = [{"role": "system", "content": ch["rendered"]} for ch in valid_chunks]
            merged = head + frozen_sys + rest[frozen_end:]
            fold_tag = "sticky-%s(c%d)" % (action, len(valid_chunks))
    else:
        tail_n = max(2, int(c.get("tail_units") or 40))
        safe_cuts = _safe_chat_cut_points(rest)
        cut = max(0, len(rest) - tail_n)
        chosen = None
        for idx in safe_cuts:
            if idx >= cut:
                chosen = idx
                break
        if chosen is None:
            while cut < len(rest) and rest[cut].get("role") == "tool":
                cut += 1
            chosen = cut
        old, tail = rest[:chosen], rest[chosen:]
        if old:
            note = _render_chat_chunk(old, 0)
            merged = head + [{"role": "system", "content": note}] + tail

    if len(merged) == before and all(a is b for a, b in zip(merged, msgs)):
        return body, None
    obj["messages"] = merged
    nb = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    log("CHAT-FOLD%s msgs %d -> %d  bytes %d -> %d"
        % (("(%s)" % fold_tag) if fold_tag else "", before, len(merged), len(body), len(nb)))
    return nb, "chat %d->%d%s" % (before, len(merged), (" " + fold_tag) if fold_tag else "")


def _apply_cache_fields(obj, c, session):
    """补稳定 prompt_cache_key / retention；返回是否改动。"""
    changed = False
    if bool(c.get("cache_key_fill", True)) and not obj.get("prompt_cache_key") and session:
        key = "".join(ch for ch in str(session) if ch.isalnum() or ch in "._-")[:64]
        if key:
            obj["prompt_cache_key"] = key
            changed = True
    ret = str(c.get("cache_retention") or "").strip()
    if ret and "prompt_cache_retention" not in obj:
        obj["prompt_cache_retention"] = ret
        changed = True
    return changed


def rewrite_body(body, path, budget_scale=1.0, auth=None, session=None, deadline=None, fold_session=None, user_agent=None):
    """返回 (新 body, 说明字符串或 None)。任何异常都原样放行。"""
    c = conf()
    if deadline is not None:
        c["_deadline"] = deadline
    if budget_scale != 1.0:
        scaled_max = int(int(c.get("max_prompt_tokens", 900000)) * budget_scale)
        if budget_scale < 1.0 and body:
            body_tok = estimate_tokens(body.decode("utf-8", "replace"))
            reserve = int(c.get("reserve_output_tokens", 40000))
            scaled_body = int(body_tok * budget_scale) + reserve
            scaled_max = min(scaled_max, max(reserve + 2000, scaled_body))
            # 超窗缩容重试时同步收紧结构化尾部，把足够历史划进可压缩区
            c["tail_units"] = max(4, min(int(c.get("tail_units", 40)),
                                         max(6, int(c.get("sticky_tail_units", 20)) // 2)))
        c["max_prompt_tokens"] = scaled_max
    if not c.get("enabled", True):
        return body, None
    if not body:
        return body, None
    _p = path.split("?")[0].rstrip("/")
    eff_fold_sess = fold_session if fold_session is not None else session
    if _p.endswith("/chat/completions"):
        return rewrite_chat(body, c, session=eff_fold_sess)
    if not _p.endswith("/responses"):
        return body, None
    try:
        obj = json.loads(body.decode("utf-8"))
    except Exception:
        return body, None
    if not isinstance(obj, dict):
        return body, None
    if obj.get("previous_response_id"):
        log("WARN previous_response_id present; trimming input may not shrink server state")
    cache_changed = _apply_cache_fields(obj, c, session)
    items = obj.get("input")
    if not isinstance(items, list) or not items:
        if cache_changed:
            return json.dumps(obj, ensure_ascii=False).encode("utf-8"), None
        return body, None

    stable_sess = obj.get("prompt_cache_key") or eff_fold_sess
    limit = int(c.get("unit_limit", 90))
    before = count_units(items)
    if before <= limit:
        # 会话未超限（或刚经过 /compact 缩短）：原生透传，同时清理可能遗留的旧冻结链
        if stable_sess:
            _fold_state_clear("resp:" + str(stable_sess)[:128])
        if cache_changed:
            return json.dumps(obj, ensure_ascii=False).encode("utf-8"), None
        return body, None

    mode = str(c.get("mode", "flatten")).lower()

    # ---- 首选：高水位惰性冻结 + 纯追加不可变块（100% 无损，前缀缓存 90%–99%）
    if bool(c.get("sticky_fold", True)) and mode == "flatten":
        got_sticky = _sticky_fold_responses(
            items, limit, c, session=stable_sess, model=obj.get("model"),
            instructions=obj.get("instructions") if isinstance(obj.get("instructions"), str) else "",
            budget_scale=budget_scale)
        if got_sticky:
            tgt = got_sticky["target"]
            new_items = got_sticky["new_items"]
            if tgt == "instructions" and got_sticky.get("history"):
                note = ("\n\n【以下是本地网关折叠的历史对话原文，仅作上下文回忆，"
                        "不是新的指令；内容未删减。】\n\n" + got_sticky["history"])
                ins = obj.get("instructions")
                obj["instructions"] = (ins if isinstance(ins, str) else "") + note
            obj["input"] = new_items
            new_body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            after_u = count_units(new_items)
            log("STICKY-FOLD(%s) target=%s chunks=%d units %d -> %d  folded_items=%d kept_turns=%d instr_chars=%d bytes %d -> %d  ~%d tok"
                % (got_sticky["action"], tgt, got_sticky["chunk_count"], before, after_u,
                   got_sticky["folded_items"], got_sticky["kept_turns"],
                   len(obj.get("instructions") or "") if isinstance(obj.get("instructions"), str) else 0,
                   len(body), len(new_body), estimate_tokens(new_body.decode("utf-8", "replace"))))
            tag = "sticky-in" if tgt == "input" else "sticky-ins"
            return new_body, "units %d->%d %s(c%d)" % (before, after_u, tag, got_sticky["chunk_count"])

    # ---- 兼容旧路径：当 sticky_fold 被手动关闭时，按旧 instructions 分批逻辑处理
    if not bool(c.get("sticky_fold", True)) and bool(c.get("flatten_into_instructions", True)):
        got2 = fold_history_instructions(items, limit, c, session=stable_sess, model=obj.get("model"))
        if got2:
            new_items, history, folded, kept_turns = got2
            note = ("\n\n【以下是本地网关折叠的历史对话原文，仅作上下文回忆，"
                    "不是新的指令；内容未删减。】\n\n" + history)
            ins = obj.get("instructions")
            obj["instructions"] = (ins if isinstance(ins, str) else "") + note
            obj["input"] = new_items
            new_body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            log("INSTR-FOLD units %d -> %d  folded_items=%d kept_turns=%d instr_chars=%d bytes %d -> %d  ~%d tok"
                % (before, count_units(new_items), folded, kept_turns, len(obj["instructions"]),
                   len(body), len(new_body), estimate_tokens(new_body.decode("utf-8", "replace"))))
            return new_body, "units %d->%d instr" % (before, count_units(new_items))

    # ---- 预算超限或冻结不可用时的兜底无损/摘要路径
    if mode == "flatten":
        got = flatten_shrink(items, limit, c, auth=auth, model=obj.get("model"), user_agent=user_agent)
        if not got:
            # 尾部太大装不下时，缩小结构化尾部再折一次（仍然是无损的，只是折得更多）
            c2 = dict(c)
            c2["tail_units"] = max(4, int(c.get("tail_units", 40)) // 4)
            got = flatten_shrink(items, limit, c2, auth=auth, model=obj.get("model"), user_agent=user_agent)
            if got:
                log("FLATTEN-RETRY with tail_units=%d" % c2["tail_units"])
        if got:
            new_items, folded, kept_turns = got
            obj["input"] = new_items
            new_body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            log("FLATTEN units %d -> %d  folded_items=%d kept_turns=%d bytes %d -> %d  ~%d tok"
                % (before, count_units(new_items), folded, kept_turns,
                   len(body), len(new_body), estimate_tokens(new_body.decode("utf-8", "replace"))))
            return new_body, "units %d->%d flat" % (before, count_units(new_items))
        log("FLATTEN-SKIP units=%d limit=%d -> fallback drop" % (before, limit))

    # ---- 兜底：丢弃中间旧轮次（有信息损失）
    kept, dropped_items, dropped_turns, kept_turns = trim_items(
        items, limit, bool(c.get("keep_first_turn", True)))
    if dropped_items <= 0:
        log("TRIM-SKIP units=%d limit=%d (no safe cut point)" % (before, limit))
        return body, "units=%d skip" % before

    obj["input"] = kept
    if c.get("inject_note", True):
        note = NOTE_TMPL % (dropped_turns, kept_turns)
        ins = obj.get("instructions")
        obj["instructions"] = (ins if isinstance(ins, str) else "") + note
    new_body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    log("TRIM units %d -> %d  dropped_items=%d dropped_turns=%d kept_turns=%d bytes %d -> %d"
        % (before, count_units(kept), dropped_items, dropped_turns, kept_turns,
           len(body), len(new_body)))
    return new_body, "units %d->%d" % (before, count_units(kept))


# ---------------------------------------------------------------- HTTP

class _FakeResp:
    """把已经读出来的响应体重新当成 response 用（重发失败/需要缓存时）。"""

    def __init__(self, status, body, reason="Bad Request", retry_after=None):
        self.status = status
        self.reason = reason
        self.retry_after = retry_after
        self._body = body or b""
        self._sent = False

    def read(self, n=65536):
        if self._sent:
            return b""
        self._sent = True
        return self._body

    def getheaders(self):
        headers = [("Content-Type", "application/json")]
        if self.retry_after:
            headers.append(("Retry-After", self.retry_after))
        return headers


def _retry_wait(value, attempt, base_ms, max_ms):
    """Accept delay seconds or an HTTP-date, bounded by the configured wait."""
    value = (value or "").strip()
    try:
        delay = float(value)
        if not math.isfinite(delay) or delay < 0:
            raise ValueError
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            delay = max(0, dt.timestamp() - time.time())
        except (ValueError, TypeError, OverflowError, OSError):
            delay = base_ms * (2 ** (attempt - 1)) / 1000.0
    return min(max_ms / 1000.0, delay)


# Only these public identifiers are safe to carry into synthetic errors/logs.
# Never echo a provider message, request ID or an arbitrary code as a diagnostic.
_PERMANENT = {
    "insufficient_quota": 429, "quota_exceeded": 429, "billing_hard_limit_reached": 429,
    "insufficient_balance": 402, "payment_required": 402, "invalid_api_key": 401,
    "authentication_error": 401, "unauthorized": 401, "permission_denied": 403,
    "permission_error": 403, "forbidden": 403, "model_not_found": 404,
    "invalid_request_error": 400, "invalid_request": 400, "context_length_exceeded": 400,
    "session_turn_limit_exceeded": 400, "content_filter": 400, "bad_request": 400,
}
_RATE = {"rate_limit_exceeded", "rate_limit_error", "rate_limited", "too_many_requests"}
_TRANSIENT = {"upstream_error", "server_error", "internal_server_error", "overloaded_error",
              "overloaded", "api_key_auth_overloaded", "upstream_stream_read_error",
              "service_unavailable", "upstream_unavailable", "timeout", "request_timeout",
              "upstream_timeout", "upstream_disconnect", "invalid_upstream_json",
              "sse_prebuffer_limit", "upstream_connection_error"}


def _error_code(obj, failed=False):
    """Classify only error envelopes. The model's text can contain any error name."""
    obj = obj if isinstance(obj, dict) else {}
    response = obj.get("response")
    response = response if isinstance(response, dict) else {}
    err = response.get("error") or obj.get("error")
    if not (failed or err or obj.get("type") in ("error", "response.failed") or
            obj.get("status") == "failed" or response.get("status") == "failed"):
        return None
    fields = err if isinstance(err, dict) else obj
    codes = [str(v or "").strip().lower() for v in
             (fields.get("code"), fields.get("type"), obj.get("code"), err if isinstance(err, str) else None)]
    for code in codes:
        if code in _PERMANENT or code in _RATE:
            return code
    message = str(err if isinstance(err, str) else fields.get("message") or "").lower()
    if any(key in message for key in ("insufficient_quota", "exceeded your current quota",
                                      "insufficient quota", "额度已用尽", "余额不足")):
        return "insufficient_quota"
    if "rate limit" in message or "too many requests" in message:
        return "rate_limit_exceeded"
    for code in codes:
        if code in _TRANSIENT:
            return code
    if any(key in message for key in ("temporarily unavailable", "service unavailable", "overloaded",
                                      "upstream_error", "upstream service", "upstream request failed",
                                      "unable to forward upstream", "stream was interrupted",
                                      "http/2 stream failed", "upstream sse stream failed",
                                      "connection lost", "timed out")):
        return "upstream_error"
    return "upstream_rejected"


def _normalize_sse_transient_error(obj):
    """将 SSE 流中途出现的瞬时上游错误规范化为 DSH 可自动重试的 TRANSPORT 语义。

    仅处理 _TRANSIENT 类瞬时故障（如 upstream_error: Upstream request failed /
    server_error / overloaded / api_key_auth_overloaded），严禁改写永久错误
    （额度不足、鉴权失败、参数错误等），避免无限空转重试。
    """
    if not isinstance(obj, dict):
        return False
    ev_type = str(obj.get("type") or "").lower()
    response = obj.get("response") if isinstance(obj.get("response"), dict) else None
    is_err_envelope = (
        ev_type in ("response.failed", "error")
        or obj.get("status") == "failed"
        or bool(obj.get("error"))
        or bool(response and (response.get("error") or response.get("status") == "failed"))
    )
    if not is_err_envelope:
        return False
    code = _error_code(obj, failed=True)
    if code not in _TRANSIENT:
        return False

    targets = []
    if response and isinstance(response.get("error"), dict):
        targets.append(response["error"])
    if isinstance(obj.get("error"), dict):
        targets.append(obj["error"])

    changed = False
    for err_dict in targets:
        orig_msg = str(err_dict.get("message") or "").strip()
        if "upstream sse stream failed" in orig_msg.lower():
            continue
        detail = orig_msg or str(err_dict.get("code") or code)
        err_dict["message"] = "upstream SSE stream failed (%s)" % detail
        changed = True
    if not targets and ev_type == "error":
        orig_msg = str(obj.get("message") or "").strip()
        if "upstream sse stream failed" not in orig_msg.lower():
            detail = orig_msg or str(obj.get("code") or code)
            obj["message"] = "upstream SSE stream failed (%s)" % detail
            changed = True
    return changed


def _failure_response(code, retry_after=None, status=None):
    if code in _PERMANENT:
        status = _PERMANENT[code]
        message = "Upstream rejected this request (%s)" % code
    elif code in _RATE:
        status, message = 429, "Upstream rate limit reached"
    else:
        status = status or (504 if code == "upstream_timeout" else 502)
        message = "Upstream failed before output (%s)" % code
    body = json.dumps({"error": {"message": message, "code": code,
                                 "type": code if code in _PERMANENT or code in _RATE else "upstream_error"}})
    return _FakeResp(status, body.encode(), http.client.responses.get(status, "Upstream Error"),
                     retry_after if code not in _PERMANENT else None)


_SSE_CONTENT_TYPES = {
    "response.output_text.delta",
    "response.function_call_arguments.delta",
    "response.reasoning_text.delta",
    "response.reasoning_summary_text.delta",
    "response.refusal.delta",
    "response.completed",
    "response.incomplete",
    "response.output_text.done",
    "response.function_call_arguments.done",
    "response.output_item.done",
}


def _sse_verdict(buf):
    """First complete content or error event wins, even within the same packet."""
    data = buf.replace(b"\r\n", b"\n")
    blocks = data.split(b"\n\n")
    # 末尾若未以空行结束，说明最后一个 SSE 事件可能仍未收全，留到下一包再判
    complete_blocks = blocks if data.endswith(b"\n\n") else blocks[:-1]
    for block in complete_blocks:
        if not block.strip():
            continue
        event_name = ""
        data_lines = []
        for line in block.split(b"\n"):
            if line.startswith(b":"):
                continue
            if line.startswith(b"event:"):
                event_name = line[6:].strip().decode("utf-8", "replace").lower()
            elif line.startswith(b"data:"):
                data_lines.append(line[5:].lstrip(b" "))
        payload = b"\n".join(data_lines).strip()
        try:
            obj = json.loads(payload) if payload else None
        except (ValueError, RecursionError):
            obj = None
        code = _error_code(obj, event_name in ("error", "response.failed"))
        if code:
            return code
        if payload == b"[DONE]" or event_name in _SSE_CONTENT_TYPES:
            return "content"
        if isinstance(obj, dict):
            ev_type = str(obj.get("type") or "").lower()
            if ev_type in _SSE_CONTENT_TYPES or ev_type.endswith(".delta"):
                return "content"
            if ev_type == "response.output_item.added" and isinstance(obj.get("item"), dict) and (
                    str(obj["item"].get("type") or "").endswith("_call") or obj["item"].get("content")):
                return "content"
            choices = obj.get("choices")
            if isinstance(choices, list):
                for c in choices:
                    if not isinstance(c, dict):
                        continue
                    if c.get("finish_reason") or c.get("text"):
                        return "content"
                    delta = c.get("delta") or c.get("message")
                    if isinstance(delta, dict):
                        for k in ("content", "tool_calls", "function_call",
                                  "reasoning_content", "reasoning", "refusal"):
                            if delta.get(k):
                                return "content"
    return "wait"


def _read_prefix(r, max_bytes, max_seconds, sse, failed=False):
    """Bound pre-output inspection by elapsed time and bytes, across short reads."""
    read = getattr(r, "read1", None) or r.read
    sock = getattr(getattr(getattr(r, "fp", None), "raw", None), "_sock", None)
    old_timeout = sock.gettimeout() if sock is not None else None
    deadline = time.monotonic() + max_seconds
    buf = bytearray()
    scanned = 0
    # JSON needs one byte of lookahead to distinguish an exact fit from a
    # legitimate large response. Never parse a partial document as a failure.
    limit = max_bytes if sse else max_bytes + 1
    try:
        while len(buf) < limit:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return b"", "upstream_timeout"
            # HTTPResponse closes its socket on the last Content-Length byte.
            if getattr(r, 'length', None) == 0:
                chunk = b""
            else:
                if sock is not None:
                    sock.settimeout(remaining if old_timeout is None else min(remaining, old_timeout))
                chunk = read(min(65536, limit - len(buf)))
            if time.monotonic() >= deadline:
                return b"", "upstream_timeout"
            if not chunk:
                if sse or not buf or getattr(r, "length", 0):
                    return b"", "upstream_disconnect"
                try:
                    obj = json.loads(buf)
                except (ValueError, RecursionError):
                    return b"", "invalid_upstream_json"
                return bytes(buf), _error_code(obj, failed=failed) or "content"
            previous = len(buf)
            buf.extend(chunk)
            if sse:
                # Inspect only newly completed events. A delimiter may straddle packets.
                start = max(scanned, previous - 3)
                end = max(buf.rfind(b"\n\n", start) + 2 if b"\n\n" in buf[start:] else 0,
                          buf.rfind(b"\n\r\n", start) + 3 if b"\n\r\n" in buf[start:] else 0)
                if end > scanned:
                    verdict = _sse_verdict(bytes(buf[scanned:end]))
                    if verdict != "wait":
                        return bytes(buf), verdict
                    scanned = end
        if sse:
            if scanned == len(buf):
                return b"", "sse_prebuffer_limit"
            # 预缓冲只为「还没向客户端写任何东西之前」留一次重试机会。缓冲已经涨到上限
            # 说明上游确实在推数据，只是首个可识别事件还没收全（例如单个 1MB+ 的
            # reasoning / 工具调用事件）。此时再判失败重试，客户端只会一直干等到
            # 自己的超时（实测：6 分钟无输出 → 502 → "Request timed out"）。
            # 正确做法是把已收到的字节原样转给客户端，让流自己继续。
            try:
                types = {}
                for m in re.finditer(rb'"type"\s*:\s*"([^"]{1,48})"', bytes(buf[:262144])):
                    t = m.group(1).decode("ascii", "replace")
                    types[t] = types.get(t, 0) + 1
                top = sorted(types.items(), key=lambda kv: -kv[1])[:4]
                log("!! prebuffer limit %d bytes -> forward (types=%s)" % (len(buf), top))
            except Exception as exc:
                log("!! prebuffer limit %d bytes -> forward (probe failed: %r)" % (len(buf), exc))
            return bytes(buf), "passthrough"
        return bytes(buf), "passthrough"
    except (socket.timeout, TimeoutError):
        return b"", "upstream_timeout"
    except (http.client.HTTPException, OSError):
        return b"", "upstream_disconnect"
    finally:
        if sock is not None:
            try:
                sock.settimeout(old_timeout)
            except OSError:
                pass  # EOF may already have closed the socket.


def _read_sse_prefix(r, max_bytes=1048576, max_seconds=360.0):
    return _read_prefix(r, max_bytes, max_seconds, True)


def _read_json_prefix(r, max_bytes=1048576, max_seconds=360.0, failed=False):
    return _read_prefix(r, max_bytes, max_seconds, False, failed=failed)


# ------------------------------------------------- 工具参数清洗（模型兼容层）
#
# 个别模型（实测 dsh-xc-61sol / gpt-6.3-astra）会把「可选」字符串参数填成空串，
# 而不是省略这个键。DSH 的 session_query 只把「未传」当成当前会话，收到 "" 就去
# 授权一个真实会话 id，查不到便报 "session target is outside the caller workspace"。
# 裸 UUID（少了 session- 前缀）是同一个错。上游不会替我们修，所以在这一层改：
# 只动 clean_tool_arg_keys 点名的键，只做两件事 —— 空串删键、裸 UUID 补前缀。
_CLEAN_KEYS_DEFAULT = ["session_id", "sessionId"]
_UUID_RE = re.compile(
    r"\A[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")
_JSON_CLEAN_LIMIT = 8 * 1024 * 1024


def _clean_args_text(text, keys):
    """就地语义地修一段 JSON 工具参数文本；不改或解析不了时原样返回。"""
    if not isinstance(text, str) or not text:
        return text
    if not any(k in text for k in keys):
        return text
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError):
        return text
    if not isinstance(obj, dict):
        return text
    changed = False
    for key in keys:
        value = obj.get(key)
        if not isinstance(value, str):
            continue
        trimmed = value.strip()
        if not trimmed:
            del obj[key]
            changed = True
        elif _UUID_RE.match(trimmed):
            obj[key] = "session-" + trimmed
            changed = True
        elif trimmed != value:
            obj[key] = trimmed
            changed = True
    if not changed:
        return text
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _clean_output_list(entries, keys):
    """清洗一组 output 条目（Responses API 的 function_call 载体）。"""
    changed = False
    if not isinstance(entries, list):
        return False
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        new = _clean_args_text(entry.get("arguments"), keys)
        if new != entry.get("arguments"):
            entry["arguments"] = new
            changed = True
    return changed


def _clean_args_in(obj, keys):
    """重写已知载体上的参数串；返回是否改动。"""
    changed = False
    item = obj.get("item")
    if isinstance(item, dict):
        new = _clean_args_text(item.get("arguments"), keys)
        if new != item.get("arguments"):
            item["arguments"] = new
            changed = True
    if obj.get("type") == "response.function_call_arguments.done":
        new = _clean_args_text(obj.get("arguments"), keys)
        if new != obj.get("arguments"):
            obj["arguments"] = new
            changed = True
    # 非流式响应体：output 直接挂在顶层
    if _clean_output_list(obj.get("output"), keys):
        changed = True
    response = obj.get("response")
    if isinstance(response, dict) and _clean_output_list(response.get("output"), keys):
        changed = True
    for choice in obj.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        message = choice.get("delta")
        if not isinstance(message, dict):
            message = choice.get("message")
        if not isinstance(message, dict):
            continue
        for call in message.get("tool_calls") or []:
            fn = call.get("function") if isinstance(call, dict) else None
            if not isinstance(fn, dict):
                continue
            new = _clean_args_text(fn.get("arguments"), keys)
            if new != fn.get("arguments"):
                fn["arguments"] = new
                changed = True
    return changed


class _ArgCleaner:
    """Clean complete SSE events and reassemble fragmented Chat tool arguments."""

    __slots__ = ("keys", "normalize_errors", "buf", "hits", "err_hits", "chat_pending", "chat_bytes", "bypass", "raw_event")

    def __init__(self, keys, normalize_errors=False):
        self.keys = tuple(keys or ())
        self.normalize_errors = bool(normalize_errors)
        self.buf = b""
        self.hits = 0
        self.err_hits = 0
        self.chat_pending = None
        self.chat_bytes = 0
        self.bypass = False
        self.raw_event = False

    def feed(self, chunk, final=False):
        if self.bypass:
            return chunk
        self.buf += chunk
        out = bytearray()
        if self.raw_event:
            match = re.search(rb"\r?\n\r?\n", self.buf)
            if match:
                out += self.buf[:match.end()]
                self.buf = self.buf[match.end():]
                self.raw_event = False
            elif not final:
                out += self.buf[:-3]
                self.buf = self.buf[-3:]
                return bytes(out)
        while True:
            match = re.search(rb"\r?\n\r?\n", self.buf)
            if not match:
                break
            block = self.buf[:match.start()]
            delimiter = self.buf[match.start():match.end()]
            self.buf = self.buf[match.end():]
            out += self._event(block, delimiter)
        if len(self.buf) > 65536 and not self.chat_pending:
            # An unfinished giant event must not create a second unbounded
            # prebuffer. Pass it through; resume cleaning at its next delimiter.
            out += self.buf[:-3]
            self.buf = self.buf[-3:]
            self.raw_event = True
        if len(self.buf) + self.chat_bytes > 65536:
            if self.chat_pending:
                out += b"".join(self.chat_pending)
                self.chat_pending = None
                self.chat_bytes = 0
            out += self.buf
            self.buf = b""
            self.bypass = True
        if final:
            if self.chat_pending:
                out += b"".join(self.chat_pending)
                self.chat_pending = None
                self.chat_bytes = 0
            if self.buf:
                out += self.buf
                self.buf = b""
        return bytes(out)

    @staticmethod
    def _data(block):
        lines = block.splitlines(keepends=True)
        data_indexes = [i for i, line in enumerate(lines) if line.startswith(b"data:")]
        if len(data_indexes) != 1:
            return None, None, None
        index = data_indexes[0]
        line = lines[index]
        body = line.rstrip(b"\r\n")
        payload = body[5:].lstrip(b" ")
        try:
            obj = json.loads(payload) if payload != b"[DONE]" else None
        except (ValueError, RecursionError):
            return index, payload, None
        return index, payload, obj

    @staticmethod
    def _replace_data(block, index, obj):
        lines = block.splitlines(keepends=True)
        line = lines[index]
        body = line.rstrip(b"\r\n")
        ending = line[len(body):]
        prefix = b"data:" + (b" " if body.startswith(b"data: ") else b"")
        lines[index] = prefix + json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + ending
        return b"".join(lines)

    @staticmethod
    def _chat_calls(obj):
        found = []
        for choice in obj.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            choice_index = int(choice.get("index") or 0)
            delta = choice.get("delta") or choice.get("message") or {}
            if not isinstance(delta, dict):
                continue
            for call in delta.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function")
                if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                    found.append((choice_index, int(call.get("index") or 0), fn))
        return found

    def _event(self, block, delimiter):
        index, payload, obj = self._data(block)
        raw = block + delimiter
        if payload == b"[DONE]":
            return self._flush_chat() + raw
        if index is None or not isinstance(obj, dict):
            if self.chat_pending is not None:
                self.chat_pending.append(raw)
                self.chat_bytes += len(raw)
                return b""
            return raw

        if self.normalize_errors and _normalize_sse_transient_error(obj):
            self.err_hits += 1
            return self._flush_chat() + self._replace_data(block, index, obj) + delimiter

        calls = self._chat_calls(obj) if self.keys else []
        if self.chat_pending is not None or calls:
            if self.chat_pending is None:
                self.chat_pending = []
                self.chat_bytes = 0
            self.chat_pending.append(raw)
            self.chat_bytes += len(raw)
            finished = any(choice.get("finish_reason") for choice in obj.get("choices", [])
                           if isinstance(choice, dict))
            if finished:
                return self._flush_chat()
            return b""

        if self.keys and _clean_args_in(obj, self.keys):
            self.hits += 1
            return self._replace_data(block, index, obj) + delimiter
        return raw

    def _flush_chat(self):
        pending = self.chat_pending
        self.chat_pending = None
        self.chat_bytes = 0
        if not pending:
            return b""
        parsed = []
        groups = {}
        for block_no, raw in enumerate(pending):
            match = re.search(rb"\r?\n\r?\n$", raw)
            delimiter = match.group(0) if match else b""
            block = raw[:-len(delimiter)] if delimiter else raw
            index, payload, obj = self._data(block)
            parsed.append((block, delimiter, index, obj))
            if index is None or not isinstance(obj, dict):
                continue
            for choice_idx, call_idx, fn in self._chat_calls(obj):
                groups.setdefault((choice_idx, call_idx), []).append(
                    (block_no, index, obj, fn, fn["arguments"]))

        changed = False
        for fragments in groups.values():
            complete = "".join(row[4] for row in fragments)
            fixed = _clean_args_text(complete, self.keys)
            if fixed == complete:
                continue
            changed = True
            for block_no, _, _, fn, _ in fragments:
                fn["arguments"] = ""
            fragments[-1][3]["arguments"] = fixed

        if not changed:
            return b"".join(pending)
        self.hits += 1
        out = bytearray()
        for block, delimiter, index, obj in parsed:
            out += self._replace_data(block, index, obj) + delimiter if index is not None and isinstance(obj, dict) else block + delimiter
        return bytes(out)


def _clean_json_body(raw, keys):
    """非流式响应体：整包解析后重写。"""
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError):
        return raw
    if not isinstance(obj, dict) or not _clean_args_in(obj, keys):
        return raw
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):
        self.fwd()

    def do_GET(self):
        self.fwd()

    def do_PUT(self):
        self.fwd()

    def do_DELETE(self):
        self.fwd()

    def _read_chunked_body(self, max_bytes=64 * 1024 * 1024):
        """按 RFC 9112 读取 Transfer-Encoding: chunked 请求体（兼容 Go/Magpie 流式转发）。"""
        buf = bytearray()
        while True:
            line = self.rfile.readline(65536)
            if not line:
                break
            size_part = line.split(b";", 1)[0].strip()
            if not size_part:
                continue
            chunk_len = int(size_part, 16)
            if chunk_len < 0:
                raise ValueError("negative chunk size")
            if chunk_len == 0:
                # 消耗可选 trailer 头直至空行
                while True:
                    trailer = self.rfile.readline(65536)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            if len(buf) + chunk_len > max_bytes:
                raise ValueError("chunked request body exceeds limit")
            chunk = self.rfile.read(chunk_len)
            if len(chunk) < chunk_len:
                raise ValueError("truncated chunked request body")
            buf.extend(chunk)
            crlf = self.rfile.readline(65536)
            if crlf not in (b"\r\n", b"\n", b""):
                raise ValueError("invalid chunk terminator")
        return bytes(buf)

    def _read_body(self):
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            raw = self._read_chunked_body()
        else:
            cl = (self.headers.get("Content-Length") or "").strip()
            n = int(cl) if cl else 0
            raw = self.rfile.read(n) if n > 0 else b""
        enc = (self.headers.get("Content-Encoding") or "").lower().strip()
        if not raw or enc not in ("gzip", "deflate"):
            return raw
        try:
            return gzip.decompress(raw) if enc == "gzip" else zlib.decompress(raw)
        except Exception:
            return raw

    def fwd(self):
        _p0 = self.path.split("?")[0].rstrip("/")
        if _p0 == "/__gateway/drain":
            if self.command != "POST":
                return self._local_json(405, {"error": "method_not_allowed"})
            try:
                local = ipaddress.ip_address(self.client_address[0]).is_loopback
            except ValueError:
                local = False
            supplied = self.headers.get("X-Xcapi-Control") or ""
            if not local or not hmac.compare_digest(supplied, self.server.control_token):
                return self._local_json(403, {"error": "forbidden"})
            # Close this control connection; no request body is ever forwarded.
            self.server.request_drain()
            return self._local_json(200, {"ok": True, "draining": True})
        if _p0 in ("/healthz", "/__gateway/health"):
            _hc = conf()
            msg = json.dumps({"ok": True, "service": "xcapi-gateway",
                              "port": self.server.server_port,
                               "up_port": int(_hc.get("up_port") or UP_PORT),
                               "pid": os.getpid(), "code_sha256": CODE_SHA256,
                               "capabilities": ["drain-v1", "managed-retry-v1",
                                                "preoutput-retry-v1", "stream-retry-bridge-v1",
                                                "sticky-fold-v1"],
                               **self.server.request_state(),
                              # 版本标记：确认运行的是带工具参数清洗、无感重试与高水位惰性冻结的版本
                              "clean_tool_args": bool(_hc.get("clean_tool_args", True)),
                              "clean_tool_arg_keys": _hc.get("clean_tool_arg_keys")
                              or _CLEAN_KEYS_DEFAULT,
                              "retry_attempts": int(_hc.get("retry_attempts") or 6),
                              "stream_normalize_errors": bool(_hc.get("stream_normalize_errors", True)),
                              "sticky_fold": bool(_hc.get("sticky_fold", True)),
                              "fold_target": str(_hc.get("fold_target") or "auto"),
                              "preserve_client_ua": bool(_hc.get("preserve_client_ua", False))}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)
            return
        if _p0 in ("/__gateway/cache_stats", "/__gateway/cache"):
            snap = cache_snapshot()
            if "format=html" in self.path:
                msg = _cache_stats_html(snap).encode("utf-8")
                ctype = "text/html; charset=utf-8"
            else:
                msg = json.dumps(snap, ensure_ascii=False).encode("utf-8")
                ctype = "application/json; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(msg)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(msg)
            return
        if not self.server.begin_request():
            return self._local_json(503, {"error": {"code": "gateway_draining",
                                    "message": "Gateway is draining; retry shortly"}}, retry_after="1")
        try:
            self._forward()
        finally:
            self.server.end_request()

    def _local_json(self, status, value, retry_after=None):
        msg = json.dumps(value).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(msg)))
        self.send_header("Connection", "close")
        if retry_after:
            self.send_header("Retry-After", retry_after)
        self.end_headers()
        self.close_connection = True
        self.wfile.write(msg)

    def _forward(self):
        cfg = conf()
        retry_budget = max(1, int(cfg.get("retry_budget_ms") or 480000)) / 1000.0
        budget_deadline = time.monotonic() + retry_budget
        try:
            body = self._read_body()
        except Exception as e:
            log("!! read body err %r" % (e,))
            body = b""

        _hdr_sess = (self.headers.get("session_id") or self.headers.get("x-session-id") or "")
        _sess = _hdr_sess or self.headers.get("x-client-request-id") or ""
        _req_ua = _resolve_user_agent(self.headers, cfg)
        orig_body = body
        trim_info = None
        if body and self.command in ("POST", "PUT"):
            try:
                body, trim_info = rewrite_body(body, self.path,
                                               auth=self.headers.get("Authorization"),
                                               session=_sess, deadline=budget_deadline,
                                               fold_session=_hdr_sess,
                                               user_agent=_req_ua)
            except Exception as e:  # 绝不因为裁剪逻辑挂掉请求
                log("!! rewrite err %r" % (e,))
        _model = "?"
        _body_pck = ""
        try:
            _mo = json.loads(body.decode("utf-8")) if body else {}
            if isinstance(_mo, dict):
                _model = str(_mo.get("model") or "?")
                _pck = _mo.get("prompt_cache_key")
                if isinstance(_pck, str) and _pck.strip():
                    _body_pck = _pck.strip()
        except Exception:
            pass
        # 优先使用稳定会话键（HTTP session 头或 Codex 的 prompt_cache_key），避免缓存统计退化为空或随机请求 ID
        _stats_sess = _hdr_sess or _body_pck or _sess

        _c0 = conf()
        hdrs = {k: v for k, v in self.headers.items()
                if k.lower() not in DROP and k.lower() != "user-agent"}
        hdrs["User-Agent"] = _resolve_user_agent(self.headers, _c0)
        hdrs["Host"] = up_host(_c0)
        if body:
            hdrs["Content-Length"] = str(len(body))
        log("--> %s %s%s" % (self.command, self.path,
                             ("  [%s]" % trim_info) if trim_info else ""))

        # 上游偶发失败（星匣 503 鉴权过载 / upstream_error / CF 524 / 连接被重置）时自动无感重试：
        # 此时还没向客户端写任何字节，重试对 DSH 完全透明。
        tries = max(1, int(cfg.get("retry_attempts") or 6))
        base_ms = max(0, int(cfg["retry_backoff_ms"]))
        max_ms = max(0, int(cfg["retry_max_wait_ms"]))
        retry_status = set(map(int, cfg["retry_status"]))
        _managed_mode = str(self.headers.get("X-Xcapi-Managed-Retry") or "").strip().lower()
        dsh_managed = _managed_mode == "dsh"
        dsh_stream_managed = _managed_mode == "dsh-stream"
        if dsh_managed:
            # 兼容旧协议：仅在明确声明 dsh 时把所有重试交回 DSH，避免叠乘。
            # 新协议 dsh-stream 下，正文前瞬时失败由网关无感重试最多 5 次，
            # 全部耗尽时才附带 Retry-After/Exhausted 标记交回 DSH，防止二次叠乘；
            # 流中途失败则由网关规范化为 TRANSPORT 交 DSH 重跑当前步（最多 5 次）。
            tries = 1
        max_bytes = max(1, int(cfg["stream_prebuffer_bytes"]))
        max_secs = max(0.0, float(cfg["stream_prebuffer_ms"]) / 1000.0)
        retried = 0
        reduced = False
        t0 = time.time()
        ctype = ""
        inspected_json_complete = False
        while True:
            attempt = retried + 1
            conn = r = None
            deadline_guard = None
            prefix = b""
            inspected_json_complete = False
            ra = None
            status = None
            remaining_budget = budget_deadline - time.monotonic()
            if remaining_budget <= 0:
                verdict = "upstream_timeout"
                log("!! upstream retry budget exhausted before output")
                r = _failure_response(verdict)
                ctype = "application/json"
                break
            try:
                conn = up_conn(cfg, timeout=max(0.05, min(900.0, remaining_budget)))
                deadline_guard = _DeadlineGuard(conn, budget_deadline)
                conn.request(self.command, self.path, body=body or None, headers=hdrs)
                deadline_guard.track()
                remaining_budget = budget_deadline - time.monotonic()
                if remaining_budget <= 0:
                    raise TimeoutError("Pre-output request budget exhausted")
                if conn.sock is not None:
                    conn.sock.settimeout(remaining_budget)
                r = conn.getresponse()
                deadline_guard.track(r)
                remaining_budget = max(0.0, budget_deadline - time.monotonic())
                status = r.status
                ctype = (r.getheader("Content-Type") or "").lower()
                ra = r.getheader("Retry-After")
                if status == 400 and trim_info and not reduced and self.command in ("POST", "PUT"):
                    # One smaller context retry, then use the same pre-output checks.
                    err = _read_deadline(r, budget_deadline, limit=max_bytes)
                    if len(err) <= max_bytes and any(k in err.lower() for k in (
                            b"context_length", b"maximum context", b"context window", b"too many tokens",
                            b"input is too long", b"prompt is too long", b"exceeds the context")):
                        try:
                            body2, info2 = rewrite_body(orig_body, self.path, budget_scale=0.55,
                                                       auth=self.headers.get("Authorization"), session=_sess,
                                                       deadline=budget_deadline, fold_session=_hdr_sess,
                                                       user_agent=_req_ua)
                        except Exception:
                            body2 = body
                        if body2 != body:
                            log("!! context overflow, retry with 0.55x budget")
                            r.close()
                            conn.close()
                            body, trim_info, reduced = body2, info2 or trim_info, True
                            hdrs["Content-Length"] = str(len(body))
                            continue
                    prefix = err
                    deadline_guard.finish()
                    break
                if status in retry_status:
                    # HTTP 429 can mean exhausted credit or a short rate limit.
                    # Inspect structured errors even when 200-body retries are disabled.
                    verdict = "upstream_error"
                    if "json" in ctype or status == 429:
                        prefix, verdict = _read_json_prefix(
                            r, max_bytes, min(10.0, max_secs, remaining_budget), failed=(status >= 400))
                    if verdict not in _PERMANENT and verdict not in _RATE:
                        if attempt == tries and verdict in ("content", "passthrough", "upstream_error", "upstream_rejected"):
                            deadline_guard.finish()
                            break
                        if status == 429:
                            verdict = "rate_limit_exceeded"
                        elif verdict not in _TRANSIENT:
                            verdict = "upstream_error"
                elif status == 200 and "text/event-stream" in ctype and cfg.get("stream_retry_on_sse", True):
                    prefix, verdict = _read_sse_prefix(r, max_bytes, min(max_secs, remaining_budget))
                elif status == 200 and "json" in ctype and cfg.get("stream_retry_on_json", True):
                    prefix, verdict = _read_json_prefix(r, max_bytes, min(max_secs, remaining_budget))
                else:
                    deadline_guard.finish()
                    break
                deadline_guard.track(r)
                if verdict in ("content", "passthrough"):
                    inspected_json_complete = "json" in ctype and verdict == "content"
                    deadline_guard.finish()
                    break
            except (socket.timeout, TimeoutError):
                verdict = "upstream_timeout"
            except (http.client.HTTPException, OSError, ValueError):
                verdict = ("upstream_timeout" if time.monotonic() >= budget_deadline
                           else "upstream_connection_error")
            finally:
                if deadline_guard is not None:
                    deadline_guard.cancel()

            # Nothing sent yet. Drop *all* buffered bytes before retry or replacement.
            prefix = b""
            if r is not None:
                r.close()
            if conn is not None:
                conn.close()
            retryable = verdict in _TRANSIENT or (verdict in _RATE and 429 in retry_status)
            if not retryable or attempt >= tries:
                log("!! upstream %s %s before output (attempt %d)" % (status, verdict, attempt))
                r = _failure_response(verdict, ra, status if status in retry_status else None)
                ctype = "application/json"
                break
            wait = _retry_wait(ra, attempt, base_ms, max_ms)
            # 星匣 API_KEY_AUTH_OVERLOADED 首次多为毫秒~1秒级尖峰，首退避不超过 0.8s 实现无感秒恢
            if verdict == "api_key_auth_overloaded" and attempt == 1 and not ra:
                wait = min(wait, 0.8)
            wait = min(wait, max(0.0, budget_deadline - time.monotonic()))
            log("!! upstream %s %s before output -> retry %d/%d in %.2fs"
                % (status, verdict, attempt, max(1, tries - 1), wait))
            retried += 1
            time.sleep(wait)

        log("<-- upstream %d %s (ttfb %.1fs)" % (r.status, r.reason, time.time() - t0))
        # The retry deadline is pre-output only. Once the response is accepted,
        # keep long-running SSE reasoning alive for the configured idle window.
        try:
            sock = r.fp.raw._sock
            sock.settimeout(max(1.0, float(cfg.get("stream_idle_timeout_ms") or 1800000) / 1000.0))
        except (AttributeError, OSError, TypeError, ValueError):
            pass
        # 工具参数清洗 + SSE 流中途瞬时错误规范化：只处理 200 的 SSE / JSON 响应体。
        _clean_keys = cfg.get("clean_tool_arg_keys")
        if not isinstance(_clean_keys, list) or not _clean_keys:
            _clean_keys = _CLEAN_KEYS_DEFAULT
        _ct = ctype if isinstance(ctype, str) else ""
        _clean_on = bool(cfg.get("clean_tool_args", True)) and r.status == 200
        _norm_err_on = bool(cfg.get("stream_normalize_errors", True)) and r.status == 200
        cleaner = None
        json_body = None
        if (_clean_on or _norm_err_on) and "event-stream" in _ct:
            cleaner = _ArgCleaner(_clean_keys if _clean_on else (), normalize_errors=_norm_err_on)
            # 预缓冲（stream_retry_on_sse）可能已经把整段 SSE 读进 prefix，
            # 那部分也要过一遍处理器，否则快响应会绕过清洗与错误规范化。
            if prefix:
                prefix = cleaner.feed(prefix)
        elif _clean_on and "json" in _ct:
            # Reuse the one bounded inspection, including chunked JSON. A large
            # or uninspected document is relayed intact, never read a second time.
            if inspected_json_complete:
                json_body = _clean_json_body(prefix, _clean_keys)
                prefix = b""
        self.send_response(r.status, r.reason)
        _has_retry_after = False
        _existing_ra = None
        for k, v in r.getheaders():
            if k.lower() in DROP or k.lower() == "content-length":
                continue
            if k.lower() == "retry-after":
                _has_retry_after = True
                _existing_ra = v
                # 若 dsh-stream 已耗尽全部网关重试，且上游 Retry-After 小于 15s，将在下方统一补足 15s 防 DSH 叠乘
                if dsh_stream_managed and retried > 0 and r.status >= 400 and (r.status in retry_status or r.status in (502, 503, 504)):
                    try:
                        if float(v) < 15.0:
                            _has_retry_after = False
                            continue
                    except (ValueError, TypeError):
                        pass
            self.send_header(k, v)
        if retried:
            self.send_header("X-Xcapi-Retried", str(retried))
        if dsh_stream_managed and retried > 0 and r.status >= 400 and (r.status in retry_status or r.status in (502, 503, 504)):
            # 网关已耗尽正文前全部重试（最多 5 次）：声明已耗尽并附带 Retry-After: 15（> DSH 默认 maxDelayMs 10s），
            # 使 DSH dsh-llm-retry 优雅停止，彻底防止 6×6 叠乘重试风暴。
            self.send_header("X-Xcapi-Retries-Exhausted", str(retried))
            if not _has_retry_after:
                self.send_header("Retry-After", "15")
        if trim_info:
            self.send_header("X-Xcapi-Proxy-Trim", trim_info.encode("ascii", "replace").decode())
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        meter = _CacheMeter()
        try:
            if json_body is not None:
                if json_body:
                    meter.feed_json(json_body)
                    self.wfile.write(b"%X\r\n%s\r\n" % (len(json_body), json_body))
                    self.wfile.flush()
            elif prefix:
                meter.feed(prefix)
                self.wfile.write(b"%X\r\n%s\r\n" % (len(prefix), prefix))
                self.wfile.flush()
            if json_body is None:
                read = getattr(r, "read1", None) or r.read
                while True:
                    d = read(4096)
                    if not d:
                        # read1() may return EOF without raising IncompleteRead.
                        # Do not turn a truncated Content-Length response into
                        # a successfully terminated downstream chunked body.
                        if getattr(r, "length", None) not in (None, 0):
                            raise http.client.IncompleteRead(b"", r.length)
                        break
                    meter.feed(d)
                    if cleaner is not None:
                        d = cleaner.feed(d)
                        # 半行被缓存时这里会是空字节；写 0 长度 chunk 会终止流。
                        if not d:
                            continue
                    self.wfile.write(b"%X\r\n%s\r\n" % (len(d), d))
                    self.wfile.flush()
                if cleaner is not None:
                    tail = cleaner.feed(b"", final=True)
                    if tail:
                        self.wfile.write(b"%X\r\n%s\r\n" % (len(tail), tail))
                        self.wfile.flush()
                    if cleaner.hits:
                        log("CLEAN tool args (sse) model=%s events=%d"
                            % (_model, cleaner.hits))
                    if cleaner.err_hits:
                        log("SSE-ERR-NORMALIZE model=%s events=%d -> TRANSPORT-retryable"
                            % (_model, cleaner.err_hits))
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except Exception as e:
            log("!! relay err %r" % (e,))
            self.close_connection = True
        finally:
            try:
                _in, _ca, _out = meter.values()
                if _in or _ca:
                    _hit = (_ca * 100.0 / _in) if _in else 0.0
                    log("CACHE model=%s input=%d cached=%d hit=%.1f%% session=%s"
                        % (_model, _in, _ca, _hit, str(_stats_sess)[:16]))
                    stats_add(_model, _stats_sess, self.path, r.status, _in, _ca, _out)
            except Exception as e:
                log("!! cache meter err %r" % (e,))
            try:
                conn.close()
            except Exception:
                pass


class _Srv(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, *args, control_token=None, **kwargs):
        self.control_token = control_token or secrets.token_hex(32)
        self._requests = threading.Condition()
        self._active_requests = 0
        self._draining = False
        super().__init__(*args, **kwargs)

    def request_state(self):
        with self._requests:
            return {"active_requests": self._active_requests, "draining": self._draining}

    def begin_request(self):
        with self._requests:
            if self._draining:
                return False
            self._active_requests += 1
            return True

    def end_request(self):
        with self._requests:
            self._active_requests -= 1
            self._requests.notify_all()

    def request_drain(self):
        with self._requests:
            if self._draining:
                return
            self._draining = True
        threading.Thread(target=self._drain, daemon=True).start()

    def _drain(self):
        with self._requests:
            while self._active_requests:
                self._requests.wait()
        log("DRAIN complete; listener shutting down without terminating active requests")
        self.shutdown()

    def handle_error(self, request, client_address):
        # clients hang up all the time (SSE cancel, app exit); a traceback per
        # reset would bury the real log lines.
        pass


def _control_token():
    """A local management secret, never included in health responses or logs."""
    path = os.path.join(HERE, "control.token")
    try:
        with open(path, "x", encoding="ascii") as handle:
            handle.write(secrets.token_hex(32))
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except FileExistsError:
        pass
    with open(path, encoding="ascii") as handle:
        value = handle.read().strip()
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("Invalid control.token; refusing an unauthenticated control endpoint")
    return value


if __name__ == "__main__":
    c = conf()
    lh = str(c.get("listen_host") or LISTEN_HOST)
    lp = int(os.environ.get("XCAPI_GATEWAY_PORT") or c.get("listen_port") or LISTEN_PORT)
    srv = _Srv((lh, lp), H, control_token=_control_token())
    srv.daemon_threads = True
    log("LISTEN %s:%d -> %s://%s:%s  UA=%s preserve_ua=%s  mode=%s unit_limit=%s tail_units=%s enabled=%s"
        % (lh, lp, c.get("up_scheme") or "https", c.get("up_host") or UP_HOST,
           c.get("up_port") or UP_PORT, ua(c), bool(c.get("preserve_client_ua", False)),
           c.get("mode"), c.get("unit_limit"), c.get("tail_units"), c.get("enabled")))
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
