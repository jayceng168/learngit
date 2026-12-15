# -*- coding: utf-8 -*-
"""官方 Codex + Magpie 后段链路兼容性专项单元测试。

验证覆盖：
  1. `preserve_client_ua` 开关：
     - 开启时原样透传真实客户端 `User-Agent`（含大小写混合/小写 `user-agent` 去重），绝不降级覆写；
     - 关闭（默认）时保持旧版 `user_agent` 行为不变；
     - 空/空白 `User-Agent` 安全回落到默认配置；
     - `/healthz` 正确暴露 `preserve_client_ua` 标志；
     - `summarize_text` 透传 `user_agent` 而非硬编码旧版 `SPOOF_UA`。
  2. Codex 专属 `response_item` 完整兼容：
     - `custom_tool_call` / `custom_tool_call_output`（`apply_patch` 载荷在 `input`/`output`）；
     - `tool_search_call` / `tool_search_output`（载荷在 `arguments`/`tools` 而非 `output`），无损渲染绝不变为空输出；
     - `reasoning` 与紧随其后的 `function_call` / `custom_tool_call` / `tool_search_call` / `assistant` 同拍绑定，
       折叠切点绝不把 `reasoning` 与同拍输出劈开；
     - 110+ 单元真实 Codex 结构经 `STICKY-FOLD` 后 `units <= 90`、0 孤立 output、次轮前缀 100% 逐字节不变。
  3. 传输层与 SSE 兼容：
     - `Transfer-Encoding: chunked`（含 gzip+chunked）请求体完整读取并正确折叠后转发；
     - SSE `response.output_item.added` 识别 `custom_tool_call` / `tool_search_call` 为有效内容首包。
"""
import gzip
import http.client
import http.server
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, os.environ.get("XCAPI_TEST_GATEWAY", str(Path(__file__).resolve().parents[1] / "gateway")))
import gateway as gw


def _msg(role, text):
    ct = "output_text" if role == "assistant" else "input_text"
    return {"type": "message", "role": role, "content": [{"type": ct, "text": text}]}


def _build_codex_rollout_items(num_beats=55):
    """构造贴近官方 Codex 0.177.4 真实结构的长会话，覆盖全部常见 response_item。"""
    items = [
        _msg("developer", "<app-context>Codex desktop context DEV-ROOT</app-context>"),
        _msg("user", "# AGENTS.md instructions AGENTS-MARKER-000"),
        _msg("developer", "<codex_apps_client_time_context>2026-12-15</codex_apps_client_time_context>"),
        _msg("user", "请帮我完成全部排查 TASK-START-001"),
    ]
    markers = ["DEV-ROOT", "AGENTS-MARKER-000", "TASK-START-001"]
    for i in range(1, num_beats + 1):
        items.append({
            "type": "reasoning",
            "id": "rs_%04d" % i,
            "summary": [],
            "encrypted_content": "enc_payload_%04d" % i,
        })
        if i % 7 == 0:
            cid = "call_ts_%04d" % i
            q_mark = "QUERY-MARK-%04d" % i
            t_mark = "MCP-TOOL-MARK-%04d" % i
            items.append({
                "type": "tool_search_call",
                "id": "tsc_%04d" % i,
                "call_id": cid,
                "status": "completed",
                "execution": "client",
                "arguments": {"query": q_mark},
            })
            items.append({
                "type": "tool_search_output",
                "id": "tso_%04d" % i,
                "call_id": cid,
                "status": "completed",
                "execution": "client",
                "tools": [{"type": "namespace", "name": t_mark, "description": "desc " + t_mark}],
            })
            markers.extend([q_mark, t_mark])
        elif i % 5 == 0:
            cid = "call_ct_%04d" % i
            p_mark = "PATCH-FILE-%04d.py" % i
            o_mark = "PATCH-OK-%04d" % i
            items.append({
                "type": "custom_tool_call",
                "id": "ctc_%04d" % i,
                "call_id": cid,
                "status": "completed",
                "name": "apply_patch",
                "input": "*** Begin Patch\n*** Update File: %s\n*** End Patch" % p_mark,
            })
            items.append({
                "type": "custom_tool_call_output",
                "id": "ctco_%04d" % i,
                "call_id": cid,
                "output": o_mark,
            })
            markers.extend([p_mark, o_mark])
        else:
            cid = "call_fn_%04d" % i
            cmd_mark = "CMD-MARK-%04d" % i
            out_mark = "OUT-MARK-%04d" % i
            items.append({
                "type": "function_call",
                "id": "fc_%04d" % i,
                "call_id": cid,
                "status": "completed",
                "name": "exec_command",
                "arguments": json.dumps({"cmd": cmd_mark}),
            })
            items.append({
                "type": "function_call_output",
                "id": "fco_%04d" % i,
                "call_id": cid,
                "output": out_mark,
            })
            markers.extend([cmd_mark, out_mark])

        if i % 4 == 0:
            a_mark = "ASST-MARK-%04d" % i
            items.append({
                "type": "reasoning",
                "id": "rs_asst_%04d" % i,
                "summary": [],
                "encrypted_content": "enc_asst_%04d" % i,
            })
            items.append(_msg("assistant", "阶段完成 " + a_mark))
            markers.append(a_mark)
            if i < num_beats:
                u_mark = "USER-FOLLOWUP-%04d" % i
                items.append(_msg("user", "继续下一步 " + u_mark))
                markers.append(u_mark)
    return items, markers


class CodexCompatUnitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_path = os.path.join(self._tmp.name, "fold_state.json")
        self._p_state = patch.object(gw, "FOLD_STATE_PATH", self.state_path)
        self._p_state.start()
        self.addCleanup(self._p_state.stop)
        gw._fold_state_reset()
        self.addCleanup(gw._fold_state_reset)
        self._p_log = patch.object(gw, "log")
        self._p_log.start()
        self.addCleanup(self._p_log.stop)

    def test_resolve_user_agent_preserve_and_fallback(self):
        """验证 preserve_client_ua 开关在透传、关闭和空值回退下的行为。"""
        real_ua = "codex_cli_rs/0.177.4 (Windows 10.0.26100; x86_64) WindowsTerminal"
        hdrs = {"User-Agent": real_ua}

        cfg_off = dict(gw.DEFAULTS, preserve_client_ua=False, user_agent="legacy/0.50.0")
        self.assertEqual(gw._resolve_user_agent(hdrs, cfg_off), "legacy/0.50.0")

        cfg_on = dict(gw.DEFAULTS, preserve_client_ua=True, user_agent="legacy/0.50.0")
        self.assertEqual(gw._resolve_user_agent(hdrs, cfg_on), real_ua)

        # 空或纯空白 UA 安全回退
        self.assertEqual(gw._resolve_user_agent({"User-Agent": "   "}, cfg_on), "legacy/0.50.0")
        self.assertEqual(gw._resolve_user_agent({}, cfg_on), "legacy/0.50.0")

    def test_tool_search_output_and_custom_tool_call_rendered_losslessly(self):
        """验证 tool_search_output 的 tools 字段与 custom_tool_call 的 input 字段无损渲染。"""
        tso = {
            "type": "tool_search_output",
            "id": "tso_1",
            "call_id": "call_ts_1",
            "status": "completed",
            "execution": "client",
            "tools": [{"type": "namespace", "name": "mcp__demo_tool", "description": "演示工具描述"}],
        }
        rendered_tso = gw._render(tso, 100000)
        self.assertIn("call_ts_1", rendered_tso)
        self.assertIn("mcp__demo_tool", rendered_tso)
        self.assertIn("演示工具描述", rendered_tso)
        self.assertNotIn("（空输出）", rendered_tso)

        ctc = {
            "type": "custom_tool_call",
            "id": "ctc_1",
            "call_id": "call_ct_1",
            "name": "apply_patch",
            "input": "*** Begin Patch\n*** Update File: demo.py\n*** End Patch",
        }
        rendered_ctc = gw._render(ctc, 100000)
        self.assertIn("apply_patch(call_ct_1)", rendered_ctc)
        self.assertIn("demo.py", rendered_ctc)

    def test_safe_cut_points_never_split_reasoning_from_following_output(self):
        """验证安全切点绝不把 reasoning 与紧随其后的 *_call / assistant / 连续 reasoning 劈开。"""
        body = [
            _msg("user", "u1"),
            {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "e1"},
            {"type": "reasoning", "id": "rs_2", "summary": [], "encrypted_content": "e2"},
            {"type": "custom_tool_call", "call_id": "c1", "name": "apply_patch", "input": "patch"},
            {"type": "custom_tool_call_output", "call_id": "c1", "output": "ok"},
            {"type": "reasoning", "id": "rs_3", "summary": [], "encrypted_content": "e3"},
            _msg("assistant", "done"),
            _msg("user", "u2"),
        ]
        cuts = gw._safe_cut_points(body)
        # 允许在 index=1 (rs_1 前)、index=5 (rs_3 前)、index=7 (u2 前) 切
        self.assertIn(1, cuts)
        self.assertIn(5, cuts)
        self.assertIn(7, cuts)
        # 绝不允许切在 rs_1->rs_2 (2)、rs_2->call (3)、call->output (4)、rs_3->assistant (6)
        for forbidden in (2, 3, 4, 6):
            self.assertNotIn(forbidden, cuts, "错误地在禁止位置 %d 切开了 reasoning/call 绑定" % forbidden)

    def test_sticky_fold_on_110_unit_codex_payload_is_lossless_and_prefix_stable(self):
        """验证超 100 单元真实 Codex 结构折叠后 <=90 单元、全标记无损、次轮前缀 100% 字节不变。"""
        cfg = dict(gw.DEFAULTS, unit_limit=90, sticky_fold=True, fold_target="auto", sticky_tail_units=20)
        items1, markers1 = _build_codex_rollout_items(num_beats=85)
        self.assertGreater(gw.count_units(items1), 100)

        req1 = {
            "model": "gpt-6.3-astra",
            "instructions": "CODEX-SYSTEM-PROMPT",
            "prompt_cache_key": "01a2784d-58ab-7741-8f7d-2767d2c7666f",
            "input": items1,
        }
        with patch.object(gw, "conf", return_value=cfg):
            raw1, info1 = gw.rewrite_body(json.dumps(req1, ensure_ascii=False).encode("utf-8"), "/v1/responses")
        out1 = json.loads(raw1.decode("utf-8"))
        self.assertIsNotNone(info1)
        self.assertIn("sticky-in", info1)
        self.assertLessEqual(gw.count_units(out1["input"]), 90)
        self.assertEqual(out1["instructions"], "CODEX-SYSTEM-PROMPT")

        # 确认无孤立 output，且首条非折叠尾部不能是从 reasoning 中间劈出的项
        seen_calls = set()
        for it in out1["input"]:
            t = it.get("type") or ""
            cid = it.get("call_id") or it.get("id")
            if t.endswith("_call") and cid:
                seen_calls.add(cid)
            elif t.endswith("_output") and cid:
                self.assertIn(cid, seen_calls, "出现孤立 *_output: %s" % cid)

        # 确认全部标记（含 tool_search_output.tools 与 custom_tool_call.input）100% 无损保留
        corpus = json.dumps(out1, ensure_ascii=False)
        for mk in markers1:
            self.assertIn(mk, corpus, "Codex 折叠丢失关键标记: %s" % mk)

        # 追加一拍工具调用（仍在 90 单元安全窗口内），验证冻结前缀逐字节 100% 稳定
        items2 = list(items1) + [
            {"type": "reasoning", "id": "rs_next", "summary": [], "encrypted_content": "enc_next"},
            {"type": "custom_tool_call", "call_id": "call_next", "name": "apply_patch", "input": "NEXT-PATCH"},
            {"type": "custom_tool_call_output", "call_id": "call_next", "output": "NEXT-OK"},
        ]
        req2 = dict(req1, input=items2)
        with patch.object(gw, "conf", return_value=cfg):
            raw2, info2 = gw.rewrite_body(json.dumps(req2, ensure_ascii=False).encode("utf-8"), "/v1/responses")
        out2 = json.loads(raw2.decode("utf-8"))
        self.assertLessEqual(gw.count_units(out2["input"]), 90)
        self.assertEqual(out2["input"][:len(out1["input"])], out1["input"],
                         "新增一拍工具调用后，已冻结与尾部既有前缀未保持逐字节一致！")

    def test_sse_verdict_recognizes_custom_and_tool_search_call_added(self):
        """验证 SSE 首包预缓冲可识别 custom_tool_call 与 tool_search_call 的 output_item.added。"""
        for ctype in ("custom_tool_call", "tool_search_call", "local_shell_call"):
            ev = (
                "event: response.output_item.added\n"
                'data: {"type":"response.output_item.added","item":{"type":"%s","id":"x1"}}\n\n' % ctype
            ).encode("utf-8")
            self.assertEqual(gw._sse_verdict(ev), "content", "未能识别 %s 为有效内容首包" % ctype)

    def test_cache_meter_parses_non_streaming_json_and_unterminated_sse(self):
        """验证 _CacheMeter 可准确提取非流式 JSON（含多行缩进）与无尾换行 SSE 末行的 usage。"""
        m_json = gw._CacheMeter()
        m_json.feed_json(json.dumps({
            "id": "resp_json",
            "usage": {"input_tokens": 2000, "input_tokens_details": {"cached_tokens": 1800}, "output_tokens": 42},
        }, indent=2).encode("utf-8"))
        self.assertEqual(m_json.values(), (2000, 1800, 42))

        m_sse = gw._CacheMeter()
        # 故意不带末尾换行符
        m_sse.feed(
            b'data: {"type":"response.completed","response":{"usage":'
            b'{"input_tokens":5000,"input_tokens_details":{"cached_tokens":4750},"output_tokens":99}}}'
        )
        self.assertEqual(m_sse.values(), (5000, 4750, 99))


class CodexCompatLoopbackE2ETests(unittest.TestCase):
    """隔离端口端到端 HTTP 代理测试：验证 UA 透传、大小写去重、chunked+gzip 请求体与折叠透传。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_path = os.path.join(self._tmp.name, "fold_state.json")
        self._p_state = patch.object(gw, "FOLD_STATE_PATH", self.state_path)
        self._p_state.start()
        self.addCleanup(self._p_state.stop)
        gw._fold_state_reset()
        self.addCleanup(gw._fold_state_reset)
        self._p_log = patch.object(gw, "log")
        self._p_log.start()
        self.addCleanup(self._p_log.stop)

    def _start_servers(self, cfg_overrides):
        received = []

        class UpstreamStub(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                ua_list = self.headers.get_all("User-Agent") or []
                received.append({
                    "path": self.path,
                    "ua_list": ua_list,
                    "body": json.loads(raw.decode("utf-8")),
                })
                sse = (
                    b"event: response.output_text.delta\n"
                    b'data: {"type":"response.output_text.delta","delta":"ok"}\n\n'
                    b"event: response.completed\n"
                    b'data: {"type":"response.completed","response":{"id":"r1","usage":{"input_tokens":1000,"input_tokens_details":{"cached_tokens":950},"output_tokens":5}}}\n\n'
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(sse)

        up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), UpstreamStub)
        up_thread = threading.Thread(target=up.serve_forever, daemon=True)
        up_thread.start()
        self.addCleanup(up.server_close)
        self.addCleanup(up.shutdown)

        cfg = dict(
            gw.DEFAULTS,
            up_scheme="http",
            up_host="127.0.0.1",
            up_port=up.server_port,
            retry_attempts=2,
            **cfg_overrides,
        )
        p_conf = patch.object(gw, "conf", return_value=cfg)
        p_conf.start()
        self.addCleanup(p_conf.stop)

        proxy = gw._Srv(("127.0.0.1", 0), gw.H, control_token="a" * 64)
        proxy_thread = threading.Thread(target=proxy.serve_forever, daemon=True)
        proxy_thread.start()
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)

        return proxy.server_port, received

    def test_e2e_preserve_client_ua_and_chunked_gzip_codex_folding(self):
        """模拟 Magpie 发送带真实 Codex 0.177.4 UA（小写键）+ chunked/gzip 110 轮请求经过网关。"""
        port, received = self._start_servers({"preserve_client_ua": True, "unit_limit": 90})

        # 1) 核对 /healthz 暴露 preserve_client_ua=True
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/healthz")
        hr = conn.getresponse()
        health = json.loads(hr.read().decode("utf-8"))
        conn.close()
        self.assertTrue(health.get("preserve_client_ua"))

        # 2) 使用底层 socket 发送小写 `user-agent` + `Transfer-Encoding: chunked` + `Content-Encoding: gzip`
        real_codex_ua = "codex_cli_rs/0.177.4 (Windows 10.0.26100; x86_64) WindowsTerminal"
        items, _ = _build_codex_rollout_items(num_beats=85)
        payload = json.dumps({
            "model": "gpt-6.3-astra",
            "instructions": "CODEX-SYS",
            "prompt_cache_key": "01a2784d-e2e-chunked",
            "input": items,
            "stream": True,
        }, ensure_ascii=False).encode("utf-8")
        gz = gzip.compress(payload)
        mid = len(gz) // 2
        chunked_body = (
            ("%X\r\n" % mid).encode("ascii") + gz[:mid] + b"\r\n"
            + ("%X\r\n" % (len(gz) - mid)).encode("ascii") + gz[mid:] + b"\r\n"
            + b"0\r\n\r\n"
        )
        raw_req = (
            b"POST /v1/responses HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Encoding: gzip\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"user-agent: " + real_codex_ua.encode("ascii") + b"\r\n"
            b"Authorization: Bearer sk-test-only\r\n"
            b"Connection: close\r\n\r\n"
        ) + chunked_body

        with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
            s.sendall(raw_req)
            resp = bytearray()
            while True:
                data = s.recv(4096)
                if not data:
                    break
                resp.extend(data)

        self.assertIn(b"HTTP/1.1 200", bytes(resp))
        self.assertIn(b"X-Xcapi-Proxy-Trim:", bytes(resp))
        self.assertEqual(len(received), 1)
        # 严格只有 1 个 User-Agent 头且逐字等于官方 Codex UA
        self.assertEqual(received[0]["ua_list"], [real_codex_ua])
        self.assertLessEqual(gw.count_units(received[0]["body"]["input"]), 90)

    def test_e2e_preserve_client_ua_disabled_keeps_legacy_ua_single_header(self):
        """验证 preserve_client_ua=False（默认）时依然输出单个配置 UA，无重复头。"""
        port, received = self._start_servers({"preserve_client_ua": False, "user_agent": "legacy_ua/1.0"})
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        body = json.dumps({"model": "gpt-6.3-astra", "input": [_msg("user", "hi")]}).encode("utf-8")
        conn.request("POST", "/v1/responses", body=body, headers={
            "Content-Type": "application/json",
            "user-agent": "codex_cli_rs/0.177.4",
            "Authorization": "Bearer sk-test-only",
        })
        r = conn.getresponse()
        r.read()
        conn.close()
        self.assertEqual(r.status, 200)
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["ua_list"], ["legacy_ua/1.0"])

    def test_summarize_text_forwards_explicit_user_agent(self):
        """验证超窗摘要请求 summarize_text 会透传客户端 UA 而非写死旧版 SPOOF_UA。"""
        port, received = self._start_servers({"preserve_client_ua": True})
        real_ua = "codex_cli_rs/0.177.4 (Windows 10.0.26100; x86_64)"
        # summarize_text 内部读 conf() 的 up_host/up_port，这里直接指向本地 stub（需重写 conf 指向 upstream port）
        # 上面 _start_servers 已经把 gw.conf patch 成指向 upstream stub 了！
        res = gw.summarize_text("一段很长的历史对话", 600, "gpt-6.3-astra", "Bearer sk-test", user_agent=real_ua)
        self.assertEqual(res, "ok")
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["ua_list"], [real_ua])

    def test_e2e_cache_stats_tracks_codex_prompt_cache_key_session(self):
        """验证无 session_id 请求头的 Codex 请求能通过 prompt_cache_key 记入 /__gateway/cache_stats。"""
        stats_path = os.path.join(self._tmp.name, "cache_stats.json")
        with patch.object(gw, "CACHE_STATS_PATH", stats_path):
            gw._stats = None
            gw._stats_dirty = 0
            port, _ = self._start_servers({"preserve_client_ua": True, "cache_stats": True})
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            body = json.dumps({
                "model": "gpt-6.3-astra",
                "prompt_cache_key": "01a2784d-codex-stats",
                "input": [_msg("user", "ping")],
                "stream": True,
            }).encode("utf-8")
            conn.request("POST", "/v1/responses", body=body, headers={
                "Content-Type": "application/json",
                "User-Agent": "Codex Desktop/0.177.4",
                "Authorization": "Bearer sk-test-only",
            })
            r = conn.getresponse()
            r.read()
            self.assertEqual(r.status, 200)

            conn.request("GET", "/__gateway/cache_stats")
            sr = conn.getresponse()
            snap = json.loads(sr.read().decode("utf-8"))
            conn.close()
            self.assertGreaterEqual(snap["totals"]["requests"], 1)
            recent = snap["recent"][-1]
            self.assertEqual(recent["session"], "01a2784d-codex-s")
            self.assertEqual(recent["input"], 1000)
            self.assertEqual(recent["cached"], 950)
            self.assertAlmostEqual(recent["hit"], 0.95, places=3)
            gw._stats = None


if __name__ == "__main__":
    unittest.main()
