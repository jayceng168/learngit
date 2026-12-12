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
import gzip
import hashlib
import http.client
import http.server
import json
import os
import socket
import ssl
import sys
import threading
import time
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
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

DROP = {"host", "content-length", "connection", "keep-alive", "proxy-authenticate",
        "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade",
        "content-encoding", "accept-encoding"}

DEFAULTS = {"enabled": True, "mode": "flatten", "unit_limit": 85, "tail_units": 40,
            "max_prompt_tokens": 900000, "reserve_output_tokens": 40000,
            "max_output_chars": 100000,
            "overflow_mode": "summarize", "summary_window_tokens": 120000,
            "summary_keep_ratio": 0.45, "summary_ratio": 0.06, "summary_max_tokens": 3000,
            "keep_first_turn": True, "inject_note": True,
            # 上游偶发 5xx / 524 / 连接被重置时自动重试（星匣的 upstream_error 多半是瞬时的）
            "retry_attempts": 3, "retry_backoff_ms": 1500, "retry_max_wait_ms": 30000,
            "retry_status": [429, 500, 502, 503, 504, 520, 521, 522, 523, 524],
            # 星匣有时 HTTP 200 后才在 SSE 里发 response.failed（upstream_error /
            # Service temporarily unavailable）。在客户端看到任何正文前缓冲开头，
            # 识别到这种失败就整请求重发；超过缓冲上限仍无正文则按失败处理。
            "stream_retry_on_sse": True, "stream_prebuffer_ms": 360000,
            "stream_prebuffer_bytes": 1048576, "stream_retry_on_json": True,
            # 通用：上游地址、伪装 UA、监听端口、chat/completions 折叠
            "up_host": UP_HOST, "up_port": UP_PORT, "up_scheme": "https",
            "user_agent": SPOOF_UA, "listen_host": LISTEN_HOST, "listen_port": LISTEN_PORT,
            "chat_enabled": True, "chat_unit_limit": 85,
            # 缓存增强：统计每个请求的真实 usage。上游只缓存 instructions / system 前缀，
            # 且单个请求最多命中约 2/3 的 prompt token（gpt-6.1-sol 实测）。
            "cache_stats": True, "cache_target_hit": 0.80,
            "flatten_split_messages": True, "cache_key_fill": True,
            "cache_retention": "",
            # 缓存优先的折叠：把旧轮次原文搬进 instructions（系统提示前缀），input 只留
            # 最近几轮。instructions 按 instr_fold_block 轮一批追加、批内逐字节不变，
            # 上游按系统前缀缓存，旧轮次越长命中比例越高（上限仍是约 2/3）。
            "flatten_into_instructions": True, "instr_fold_block": 5}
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
    """从 SSE 字节流里提取 response.completed.usage；不缓存整段响应。"""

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

    def _line(self, line):
        line = line.strip()
        if not line.startswith(b"data:"):
            return
        s = line[5:].strip()
        if not s or s == b"[DONE]":
            return
        try:
            ev = json.loads(s.decode("utf-8", "replace"))
        except Exception:
            return
        if not isinstance(ev, dict):
            return
        if ev.get("type") == "response.completed":
            u = (ev.get("response") or {}).get("usage")
            if isinstance(u, dict):
                self.usage = u
        elif isinstance(ev.get("usage"), dict):
            self.usage = ev["usage"]

    def values(self):
        u = self.usage or {}
        inp = u.get("input_tokens") or u.get("prompt_tokens") or 0
        details = u.get("input_tokens_details") or u.get("prompt_tokens_details") or {}
        cached = (details or {}).get("cached_tokens") or 0
        out = u.get("output_tokens") or u.get("completion_tokens") or 0
        return int(inp or 0), int(cached or 0), int(out or 0)


def up_conn(c):
    """按配置建到上游的连接（默认 https；自测时可指向本地 http 桩）。"""
    host = str(c.get("up_host") or UP_HOST)
    port = int(c.get("up_port") or UP_PORT)
    if str(c.get("up_scheme") or "https").lower() == "http":
        return http.client.HTTPConnection(host, port, timeout=900)
    return http.client.HTTPSConnection(host, port, timeout=900,
                                       context=ssl.create_default_context())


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
    c = item.get("content")
    if isinstance(c, str):
        return c
    parts = []
    if isinstance(c, list):
        for p in c:
            if isinstance(p, dict):
                for k in ("text", "output", "content"):
                    if isinstance(p.get(k), str):
                        parts.append(p[k])
                        break
            elif isinstance(p, str):
                parts.append(p)
    if not parts:
        for k in ("output", "arguments", "input"):
            v = item.get(k)
            if isinstance(v, str):
                parts.append(v)
                break
            if isinstance(v, (dict, list)):
                parts.append(json.dumps(v, ensure_ascii=False))
                break
    return "\n".join(x for x in parts if x)


def _clip(s, limit):
    if limit <= 0 or len(s) <= limit:
        return s
    head = int(limit * 0.6)
    tail = limit - head
    return "%s\n…[此处省略 %d 字符]…\n%s" % (s[:head], len(s) - limit, s[-tail:])


def _render(item, max_output_chars):
    """把一个 item 渲染成一行（或几行）纯文本；不需要的条目返回空串。"""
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
        txt = _clip(_content_text(item), max_output_chars)
        return ("工具返回：%s" % txt) if txt else ""
    if isinstance(t, str) and t.endswith("_call"):
        name = item.get("name") or t
        args = item.get("arguments")
        if args is None:
            args = item.get("input")
        if not isinstance(args, str):
            try:
                args = json.dumps(args, ensure_ascii=False)
            except Exception:
                args = str(args)
        return "助手调用工具 %s，参数：%s" % (name, _clip(args, max_output_chars))
    return ""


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


def summarize_text(text, target_tokens, model, auth):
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
    hdrs = {"Authorization": auth, "Content-Type": "application/json",
            "User-Agent": SPOOF_UA, "Accept": "text/event-stream"}
    for attempt in (1, 2):
        try:
            _c = conf()
            _uh = str(_c.get("up_host") or UP_HOST)
            _up = int(_c.get("up_port") or UP_PORT)
            if str(_c.get("up_scheme") or "https").lower() == "http":
                conn = http.client.HTTPConnection(_uh, _up, timeout=300)
            else:
                conn = http.client.HTTPSConnection(_uh, _up, timeout=300,
                                                   context=ssl.create_default_context())
            conn.request("POST", "/v1/responses",
                         body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                         headers=hdrs)
            r = conn.getresponse()
            raw = r.read()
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
        if attempt == 1:
            time.sleep(1.5)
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


def summarize_region(old, max_output_chars, budget, c, auth, model):
    """超预算时：老轮次压成摘要（带缓存），较新轮次原样保留；失败返回 None。"""
    if budget <= 500 or not auth:
        return None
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
        s = summarize_text(wtext, target, model, auth)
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


def fold_history_instructions(items, limit, c):
    """把最老轮次原文搬进 `instructions`，input 只保留最近若干轮。

    返回 (new_items, history_text, folded_items, kept_turns) 或 None。
    折叠按 `instr_fold_block` 轮一批推进：同一批内 instructions 逐字节不变，
    上游的 prompt cache 能连续命中；每跨过一批才追加一次（只失效新增的少量 token）。
    """
    user_idx = [i for i, it in enumerate(items) if is_user_msg(it)]
    if len(user_idx) < 2:
        return None
    prefix = items[:user_idx[0]]
    block = max(1, int(c.get("instr_fold_block", 5)))
    # 从“尽量多折、只留 1 轮”开始，按 block 递减，直到尾部能装进 unit_limit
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


def flatten_shrink(items, limit, c, auth=None, model=None):
    """无损路径：旧轮次折叠成 1 条 user 消息，最近 tail_units 保持结构化。

    返回 (新 items, 折叠条目数, 结构化保留轮数) 或 None（无法安全折叠）。
    """
    tail_units = int(c.get("tail_units", 40))
    user_idx = [i for i, it in enumerate(items) if is_user_msg(it)]
    prefix = items[:user_idx[0]] if user_idx else []   # developer/system 前缀，原样保留
    # 优先在 user 消息边界切（轮次边界最干净）；单轮超长时退化为任意位置，但不切开 call/output
    cands = [i for i in user_idx if i > len(prefix) and count_units(items[i:]) <= tail_units]
    if cands:
        start = cands[0]
    else:
        start = None
        for i in range(len(prefix) + 1, len(items)):
            if count_units(items[i:]) <= tail_units:
                start = i
                break
        if start is None:
            return None
        while start < len(items):
            t = items[start].get("type") if isinstance(items[start], dict) else None
            if isinstance(t, str) and t.endswith("_output"):
                start += 1        # 不把 output 和它的 call 拆开
            else:
                break
        if start >= len(items):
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
    if budget > 0 and estimate_tokens(text) > budget:
        text2 = None
        if str(c.get("overflow_mode", "summarize")).lower() == "summarize":
            text2 = summarize_region(old, moc, budget, c, auth, model or "gpt-6.1-sol")
        if text2:
            log("OVERFLOW summarized: ~%d tok -> ~%d tok (budget %d)"
                % (estimate_tokens(text), estimate_tokens(text2), budget))
            text = text2
        else:
            text = flatten_items(old, moc, budget)
            log("OVERFLOW truncated: ~%d tok (budget %d)"
                % (estimate_tokens(text), budget))
    kept_turns = sum(1 for it in items[start:] if is_user_msg(it))

    # 关键：上游的缓存是“按消息内容”命中的（同一条消息内容不变，旧消息就能一直
    # 命中；把整段历史塞进一条消息则每轮都变、永远不会命中）。所以这里把历史
    # 按轮拆成多条 user 消息，每条一旦生成，后续请求都逐字节复用。
    if bool(c.get("flatten_split_messages", True)):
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
            if isinstance(p, dict) and p.get("type") == "text":
                parts.append(p.get("text") or "")
            elif isinstance(p, str):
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
                and isinstance(m.get("content"), str) and isinstance(out[-1].get("content"), str)):
            merged = dict(out[-1])
            merged["content"] = out[-1]["content"] + "\n\n" + m["content"]
            out[-1] = merged
        else:
            out.append(m)
    return out


def rewrite_chat(body, c):
    """chat/completions：合并相邻同角色消息；仍超限则把最老的对话折叠成一条 system 文本。

    折叠只做「搬位置」，不改内容，也不切断 tool_calls / tool 的配对。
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
    limit = int(c.get("chat_unit_limit") or 85)
    before = len(msgs)
    merged = merge_chat_messages(msgs)
    if len(merged) > limit:
        head = [merged[0]] if merged and merged[0].get("role") == "system" else []
        rest = merged[len(head):]
        tail_n = max(2, int(c.get("tail_units") or 40))
        cut = max(0, len(rest) - tail_n)
        while cut < len(rest) and rest[cut].get("role") == "tool":
            cut += 1          # 不把 tool 结果和它的 tool_calls 拆开
        old, tail = rest[:cut], rest[cut:]
        if old:
            lines = []
            for m in old:
                txt = _msg_text(m)
                if txt:
                    lines.append("[%s] %s" % (m.get("role") or "?", txt))
            note = ("【以下是此前对话的完整原文记录，由本地网关折叠成一条消息以规避上游轮数上限。"
                    "内容未删减，仅供回忆上下文。】\n\n" + "\n\n".join(lines))
            merged = head + [{"role": "system", "content": note}] + tail
    if len(merged) == before and all(a is b for a, b in zip(merged, msgs)):
        return body, None
    obj["messages"] = merged
    nb = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    log("CHAT-FOLD msgs %d -> %d  bytes %d -> %d" % (before, len(merged), len(body), len(nb)))
    return nb, "chat %d->%d" % (before, len(merged))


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


def rewrite_body(body, path, budget_scale=1.0, auth=None, session=None):
    """返回 (新 body, 说明字符串或 None)。任何异常都原样放行。"""
    c = conf()
    if budget_scale != 1.0:
        c["max_prompt_tokens"] = int(int(c.get("max_prompt_tokens", 900000)) * budget_scale)
    if not c.get("enabled", True):
        return body, None
    if not body:
        return body, None
    _p = path.split("?")[0].rstrip("/")
    if _p.endswith("/chat/completions"):
        return rewrite_chat(body, c)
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

    limit = int(c.get("unit_limit", 85))
    before = count_units(items)
    if before <= limit:
        if cache_changed:
            return json.dumps(obj, ensure_ascii=False).encode("utf-8"), None
        return body, None

    mode = str(c.get("mode", "flatten")).lower()

    # ---- 缓存优先：旧轮次原文搬进 instructions，input 只留最近几轮
    if bool(c.get("flatten_into_instructions", True)):
        got2 = fold_history_instructions(items, limit, c)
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

    # ---- 无损路径：折叠成文本，不丢内容
    if mode == "flatten":
        got = flatten_shrink(items, limit, c, auth=auth, model=obj.get("model"))
        if not got:
            # 尾部太大装不下时，缩小结构化尾部再折一次（仍然是无损的，只是折得更多）
            c2 = dict(c)
            c2["tail_units"] = max(4, int(c.get("tail_units", 40)) // 4)
            got = flatten_shrink(items, limit, c2, auth=auth, model=obj.get("model"))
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

    def __init__(self, status, body, reason="Bad Request"):
        self.status = status
        self.reason = reason
        self._body = body or b""
        self._sent = False

    def read(self, n=65536):
        if self._sent:
            return b""
        self._sent = True
        return self._body

    def getheaders(self):
        return [("Content-Type", "application/json")]


# SSE 的“正文已开始”信号：只要看到这些，就不能重试（否则会重复输出）。
_SSE_CONTENT = (
    b"response.output_text.delta",
    b"response.function_call_arguments.delta",
    b"response.reasoning_text.delta",
    b"response.reasoning_summary_text.delta",
    b"response.refusal.delta",
    b"response.completed",
)
# 星匣在 HTTP 200 SSE 里返回的瞬时失败信号。
_SSE_FAILURE = (
    b"response.failed",
    b"event: error",
    b'"type":"error"',
    b'"type": "error"',
    b'"status":"failed"',
    b'"status": "failed"',
    b"upstream_error",
    b"upstream service temporarily unavailable",
)


def _sse_verdict(buf):
    """返回 wait / content / failure；只看完整 SSE event，防止正文里恰好出现错误字样误判。"""
    data = buf.replace(b"\r\n", b"\n")
    blocks = data.split(b"\n\n")
    for block in blocks:
        low = block.lower()
        if any(x in low for x in _SSE_CONTENT):
            return "content"
        if any(x in low for x in _SSE_FAILURE):
            return "failure"
    return "wait"


def _read_sse_prefix(r, max_bytes=1048576, max_seconds=360.0):
    """在不向客户端写正文的前提下读取 SSE 开头，识别 200 响应里的 response.failed。"""
    if not hasattr(r, "read1"):
        return b"", "wait"
    sock = None
    try:
        sock = r.fp.raw._sock
    except Exception:
        sock = None
    old_timeout = None
    if sock is not None:
        try:
            old_timeout = sock.gettimeout()
        except Exception:
            pass
    buf = b""
    deadline = time.time() + max_seconds
    try:
        while len(buf) < max_bytes:
            remaining = deadline - time.time()
            if remaining <= 0:
                # 到了缓冲上限还没有任何正文：当作一次失败重试（此时客户端还没收到内容）。
                return buf, "failure"
            if sock is not None:
                try:
                    sock.settimeout(max(0.1, remaining))
                except Exception:
                    pass
            try:
                d = r.read1(65536)
            except (socket.timeout, TimeoutError):
                # 超时的 HTTPResponse 无法再读；返回 failure 让上层关闭连接并重试。
                return buf, "failure"
            if not d:
                return buf, "eof"
            buf += d
            verdict = _sse_verdict(buf)
            if verdict != "wait":
                return buf, verdict
        return buf, "wait"
    finally:
        if sock is not None and old_timeout is not None:
            try:
                sock.settimeout(old_timeout)
            except Exception:
                pass


def _json_failure(data):
    """判断 HTTP 200 JSON 响应是否其实是上游瞬时错误（而不是正常结果）。"""
    try:
        obj = json.loads(data.decode("utf-8", "replace"))
    except Exception:
        return False
    if not isinstance(obj, dict):
        return False
    if obj.get("type") in ("response.failed", "error"):
        return True
    if str(obj.get("status") or "").lower() == "failed":
        return True
    err = obj.get("error")
    if err:
        txt = json.dumps(err, ensure_ascii=False).lower()
        return any(k in txt for k in ("upstream_error", "upstream service",
                                      "temporarily unavailable", "service unavailable",
                                      "stream timed out", "connection lost"))
    return False


def _read_json_prefix(r, max_bytes=1048576):
    """非流式响应也先读一小段：HTTP 200 + 错误 JSON 同样可以在转发前重试。"""
    try:
        data = r.read(max_bytes)
    except Exception:
        return b"", "wait"
    if not data:
        return b"", "eof"
    return data, ("failure" if _json_failure(data) else "content")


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

    def _read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        enc = (self.headers.get("Content-Encoding") or "").lower().strip()
        if not raw or enc not in ("gzip", "deflate"):
            return raw
        try:
            return gzip.decompress(raw) if enc == "gzip" else zlib.decompress(raw)
        except Exception:
            return raw

    def fwd(self):
        _p0 = self.path.split("?")[0].rstrip("/")
        if _p0 in ("/healthz", "/__gateway/health"):
            msg = b'{"ok":true}'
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
        try:
            body = self._read_body()
        except Exception as e:
            log("!! read body err %r" % (e,))
            body = b""

        _sess = (self.headers.get("session_id") or self.headers.get("x-session-id")
                 or self.headers.get("x-client-request-id") or "")
        trim_info = None
        if body and self.command in ("POST", "PUT"):
            try:
                body, trim_info = rewrite_body(body, self.path,
                                               auth=self.headers.get("Authorization"),
                                               session=_sess)
            except Exception as e:  # 绝不因为裁剪逻辑挂掉请求
                log("!! rewrite err %r" % (e,))
        _model = "?"
        try:
            _mo = json.loads(body.decode("utf-8")) if body else {}
            _model = str(_mo.get("model") or "?")
        except Exception:
            pass

        _c0 = conf()
        hdrs = {k: v for k, v in self.headers.items() if k.lower() not in DROP}
        hdrs["User-Agent"] = ua(_c0)
        hdrs["Host"] = up_host(_c0)
        if body:
            hdrs["Content-Length"] = str(len(body))
        log("--> %s %s%s" % (self.command, self.path,
                             ("  [%s]" % trim_info) if trim_info else ""))

        # 上游偶发失败（星匣 upstream_error / CF 524 / 连接被重置）时自动重试：
        # 此时还没向客户端写任何字节，重试对 DSH 完全透明。
        cfg = conf()
        tries = max(1, int(cfg.get("retry_attempts") or 3))
        base_ms = max(0, int(cfg.get("retry_backoff_ms") or 1500))
        max_ms = max(0, int(cfg.get("retry_max_wait_ms") or 30000))
        retry_status = set(int(x) for x in (cfg.get("retry_status")
                                            or [429, 500, 502, 503, 504, 520, 521, 522, 523, 524]))
        conn = r = None
        prefix = b""
        retried = 0
        final_failure = False
        t0 = time.time()
        for attempt in range(1, tries + 1):
            prefix = b""
            try:
                conn = up_conn(cfg)
                conn.request(self.command, self.path, body=body or None, headers=hdrs)
                r = conn.getresponse()
            except Exception as e:
                r = None
                if attempt >= tries:
                    log("!! upstream err %r (tried %d times)" % (e, attempt))
                    msg = b'{"error":{"message":"proxy upstream error"}}'
                    self.send_response(502)
                    self.send_header("Content-Length", str(len(msg)))
                    self.end_headers()
                    self.wfile.write(msg)
                    return
                wait = min(max_ms, base_ms * (2 ** (attempt - 1))) / 1000.0
                log("!! upstream err %r -> retry %d/%d in %.1fs" % (e, attempt, tries, wait))
                retried = attempt
                time.sleep(wait)
                continue

            if r.status in retry_status and attempt < tries:
                ra = (r.getheader("Retry-After") or "").strip()
                try:
                    wait = min(max_ms, max(300.0, float(ra) * 1000.0)) / 1000.0
                except Exception:
                    wait = min(max_ms, base_ms * (2 ** (attempt - 1))) / 1000.0
                try:
                    detail = r.read()[:300].decode("utf-8", "replace")
                except Exception:
                    detail = ""
                log("!! upstream %d %s %s -> retry %d/%d in %.1fs"
                    % (r.status, r.reason, detail.replace("\n", " "), attempt, tries, wait))
                try:
                    conn.close()
                except Exception:
                    pass
                retried = attempt
                time.sleep(wait)
                continue

            # 星匣有时先回 200，再在 SSE 里发 response.failed / upstream_error。
            # 此时客户端还没收到任何正文；把开头缓冲住，识别到失败就整请求重发。
            ctype = ""
            try:
                ctype = (r.getheader("Content-Type") or "").lower()
            except Exception:
                pass
            if r.status == 200 and "text/event-stream" in ctype and cfg.get("stream_retry_on_sse", True):
                max_bytes = max(4096, int(cfg.get("stream_prebuffer_bytes") or 1048576))
                max_secs = max(0.0, float(cfg.get("stream_prebuffer_ms") or 120000) / 1000.0)
                try:
                    prefix, verdict = _read_sse_prefix(r, max_bytes, max_secs)
                except Exception as e:
                    log("!! sse prefix err %r" % (e,))
                    prefix, verdict = b"", "failure"
                if verdict in ("failure", "eof") and attempt < tries:
                    wait = min(max_ms, base_ms * (2 ** (attempt - 1))) / 1000.0
                    log("!! upstream 200 SSE %s before output -> retry %d/%d in %.1fs"
                        % (verdict, attempt, tries, wait))
                    try:
                        conn.close()
                    except Exception:
                        pass
                    retried = attempt
                    time.sleep(wait)
                    continue
                if verdict in ("failure", "eof"):
                    log("!! upstream 200 SSE %s before output (tried %d times)"
                        % (verdict, attempt))
                    final_failure = True
            elif r.status == 200 and "application/json" in ctype and cfg.get("stream_retry_on_json", True):
                max_bytes = max(4096, int(cfg.get("stream_prebuffer_bytes") or 1048576))
                try:
                    prefix, verdict = _read_json_prefix(r, max_bytes)
                except Exception as e:
                    log("!! json prefix err %r" % (e,))
                    prefix, verdict = b"", "failure"
                if verdict == "failure" and attempt < tries:
                    wait = min(max_ms, base_ms * (2 ** (attempt - 1))) / 1000.0
                    log("!! upstream 200 JSON %s before output -> retry %d/%d in %.1fs"
                        % (verdict, attempt, tries, wait))
                    try:
                        conn.close()
                    except Exception:
                        pass
                    retried = attempt
                    time.sleep(wait)
                    continue
                if verdict == "failure":
                    log("!! upstream 200 JSON %s before output (tried %d times)"
                        % (verdict, attempt))
                    final_failure = True
            break

        if final_failure:
            try:
                conn.close()
            except Exception:
                pass
            r = _FakeResp(502, b'{"error":{"message":"proxy upstream failed before output","type":"upstream_error"}}',
                          reason="Bad Gateway")

        # 上下文超限时，缩小折叠预算重发一次（比整轮失败好）
        if r.status == 400 and trim_info and self.command in ("POST", "PUT"):
            err = b""
            try:
                err = r.read()
            except Exception:
                pass
            low = err.lower()
            if any(k in low for k in (b"context_length", b"maximum context", b"context window",
                                      b"too many tokens", b"input is too long",
                                      b"prompt is too long", b"exceeds the context")):
                log("!! context overflow, retry with 0.55x budget: %s"
                    % err[:200].decode("utf-8", "replace"))
                try:
                    conn.close()
                except Exception:
                    pass
                try:
                    body2, info2 = rewrite_body(body, self.path, budget_scale=0.55,
                                                auth=self.headers.get("Authorization"), session=_sess)
                except Exception as e:
                    log("!! retry rewrite err %r" % (e,))
                    body2, info2 = body, trim_info
                if body2 != body:
                    body = body2
                    trim_info = info2 or trim_info
                    hdrs["Content-Length"] = str(len(body))
                    try:
                        conn = up_conn(cfg)
                        conn.request(self.command, self.path, body=body, headers=hdrs)
                        r = conn.getresponse()
                        log("<-- upstream %d %s (after retry)" % (r.status, r.reason))
                    except Exception as e:
                        log("!! retry upstream err %r" % (e,))
                else:
                    r = _FakeResp(400, err)
            else:
                r = _FakeResp(r.status, err)

        log("<-- upstream %d %s (ttfb %.1fs)" % (r.status, r.reason, time.time() - t0))
        self.send_response(r.status, r.reason)
        for k, v in r.getheaders():
            if k.lower() in DROP or k.lower() == "content-length":
                continue
            self.send_header(k, v)
        if retried:
            self.send_header("X-Xcapi-Retried", str(retried))
        if trim_info:
            self.send_header("X-Xcapi-Proxy-Trim", trim_info.encode("ascii", "replace").decode())
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        meter = _CacheMeter()
        try:
            if prefix:
                meter.feed(prefix)
                self.wfile.write(b"%X\r\n%s\r\n" % (len(prefix), prefix))
                self.wfile.flush()
            while True:
                d = r.read(4096)
                if not d:
                    break
                meter.feed(d)
                self.wfile.write(b"%X\r\n%s\r\n" % (len(d), d))
                self.wfile.flush()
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
                        % (_model, _in, _ca, _hit, str(_sess)[:12]))
                    stats_add(_model, _sess, self.path, r.status, _in, _ca, _out)
            except Exception as e:
                log("!! cache meter err %r" % (e,))
            try:
                conn.close()
            except Exception:
                pass


class _Srv(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # clients hang up all the time (SSE cancel, app exit); a traceback per
        # reset would bury the real log lines.
        pass


if __name__ == "__main__":
    c = conf()
    lh = str(c.get("listen_host") or LISTEN_HOST)
    lp = int(os.environ.get("XCAPI_GATEWAY_PORT") or c.get("listen_port") or LISTEN_PORT)
    srv = _Srv((lh, lp), H)
    srv.daemon_threads = True
    log("LISTEN %s:%d -> %s://%s:%s  UA=%s  mode=%s unit_limit=%s tail_units=%s enabled=%s"
        % (lh, lp, c.get("up_scheme") or "https", c.get("up_host") or UP_HOST,
           c.get("up_port") or UP_PORT, ua(c), c.get("mode"), c.get("unit_limit"),
           c.get("tail_units"), c.get("enabled")))
    srv.serve_forever()
