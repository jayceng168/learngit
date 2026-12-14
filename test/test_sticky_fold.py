# -*- coding: utf-8 -*-
"""高水位惰性冻结 + 纯追加不可变块专项回归测试。

验证维度：
  1. 历史数据绝对无损性（180+ 单元全量覆盖 user/assistant/tool/并行调用/图片/特殊工具，0 丢失、0 孤立 output）；
  2. 高水位惰性冻结稳定性（折叠后连续 ~70 单元内逐字节 100% 前缀稳定，即使频繁插入 <system-reminder> 也不重折）；
  3. 跨块纯追加性质（input 不可变 user 块与 instructions 模式均严格满足前缀纯追加、不破坏旧块）；
  4. 自动模型路由（gpt-6.3-astra 走 input 不可变块不撑爆 instructions；gpt-6.1-sol 走 instructions 不可变块）；
  5. 分叉 / 历史修改 / /compact 自愈（逐块 SHA-1 指纹校验，杜绝跨会话污染与旧块误用）；
  6. 重启持久化一致性（清空内存态后从 fold_state.json 重载，输出与重启前逐字节完全一致）；
  7. 并行多工具调用与单轮 110+ 工具调用闭合保护（绝不产生孤立 *_output 导致 400）；
  8. Chat Completions (rewrite_chat) 惰性冻结、纯追加、无损与 tool_calls/tool 闭合保护。
"""
import concurrent.futures
import http.client
import http.server
import json
import os
from pathlib import Path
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


def _call(name, args, call_id):
    return {"type": "function_call", "name": name, "call_id": call_id,
            "arguments": json.dumps(args, ensure_ascii=False)}


def _out(call_id, text):
    return {"type": "function_call_output", "call_id": call_id, "output": text}


def _collect_all_text(obj):
    """提取重写后请求体（instructions + input）中所有文本内容，用于无损性核验。"""
    chunks = []
    if isinstance(obj.get("instructions"), str):
        chunks.append(obj["instructions"])
    for it in obj.get("input") or []:
        chunks.append(json.dumps(it, ensure_ascii=False))
    return "\n".join(chunks)


def _assert_no_orphan_outputs(testcase, items):
    """断言 input 中不存在任何缺少对应 *_call 的孤立 *_output。"""
    seen_calls = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        t = it.get("type") or ""
        cid = it.get("call_id") or it.get("id")
        if t.endswith("_call") and cid:
            seen_calls.add(cid)
        elif t.endswith("_output") and cid:
            testcase.assertIn(cid, seen_calls, "发现孤立的 *_output: %s" % cid)


def _assert_no_orphan_chat_tools(testcase, messages):
    """断言 Chat Completions messages 中不存在孤立 tool 消息。"""
    seen_ids = set()
    for m in messages:
        if not isinstance(m, dict):
            continue
        if m.get("role") == "assistant" and isinstance(m.get("tool_calls"), list):
            for tc in m["tool_calls"]:
                if isinstance(tc, dict) and tc.get("id"):
                    seen_ids.add(tc["id"])
        elif m.get("role") == "tool" and m.get("tool_call_id"):
            testcase.assertIn(m["tool_call_id"], seen_ids,
                              "发现孤立的 tool 消息: %s" % m["tool_call_id"])


class StickyFoldTests(unittest.TestCase):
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

    def _run_rewrite(self, obj, cfg, session="sess-test-1", path="/v1/responses", budget_scale=1.0):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        with patch.object(gw, "conf", return_value=cfg):
            out_bytes, info = gw.rewrite_body(raw, path, budget_scale=budget_scale, session=session)
        return json.loads(out_bytes.decode("utf-8")), info

    def _build_session_items(self, num_turns, with_reminders=True):
        """构造包含唯一可追踪标记、工具调用、工具返回与 <system-reminder> 的真实长会话。"""
        items = [_msg("developer", "DEV-MARKER-ROOT-000")]
        markers = ["DEV-MARKER-ROOT-000"]
        for i in range(1, num_turns + 1):
            u_mark = "USER-TOKEN-%04d" % i
            a_mark = "ASST-TOKEN-%04d" % i
            arg_mark = "ARG-PATH-%04d.py" % i
            out_mark = "OUT-RESULT-%04d" % i
            items.append(_msg("user", "请处理任务 %s" % u_mark))
            if with_reminders and i % 3 == 0:
                rem_mark = "REMINDER-NOTE-%04d" % i
                items.append(_msg("user", "<system-reminder>环境提示 %s</system-reminder>" % rem_mark))
                markers.append(rem_mark)
            items.append(_call("read_file", {"path": arg_mark}, "cid_%04d" % i))
            items.append(_out("cid_%04d" % i, "内容 %s" % out_mark))
            items.append(_msg("assistant", "已完成 %s" % a_mark))
            markers.extend([u_mark, arg_mark, out_mark, a_mark])
        return items, markers

    def test_lossless_and_high_watermark_stability_input_target(self):
        """验证 gpt-6.3-astra 走 input 不可变块：100% 无损、不改 instructions、高水位惰性稳定、跨块纯追加。"""
        cfg = dict(gw.DEFAULTS, unit_limit=90, sticky_fold=True, fold_target="auto", sticky_tail_units=20)
        base_instr = "BASE-SYSTEM-INSTRUCTIONS-FIXED"
        sess = "session-astra-lossless"

        # 逐步从 40 轮（80 单元）增长到 130 轮（260 单元），跨越 3 次冻结周期
        prev_frozen_prefix = None
        append_events = 0
        reuse_events = 0
        max_consecutive_reuse = 0
        cur_consecutive_reuse = 0

        for turns in range(40, 131):
            items, markers = self._build_session_items(turns, with_reminders=True)
            req = {"model": "gpt-6.3-astra", "instructions": base_instr, "input": items}
            out_obj, info = self._run_rewrite(req, cfg, session=sess)

            # 1) 硬约束：绝不超过 unit_limit，绝不产生孤立 output，instructions 逐字节不动
            self.assertLessEqual(gw.count_units(out_obj["input"]), 90)
            self.assertEqual(out_obj["instructions"], base_instr)
            _assert_no_orphan_outputs(self, out_obj["input"])

            # 2) 绝对无损性：每个抽检轮（以及每次折叠边沿）所有原始标记 100% 完整保留
            if turns in (45, 46, 47, 70, 81, 82, 115, 116, 130):
                corpus = _collect_all_text(out_obj)
                for mk in markers:
                    self.assertIn(mk, corpus, "第 %d 轮时丢失历史标记 %s" % (turns, mk))

            if gw.count_units(items) <= 90:
                self.assertIsNone(info)
                continue

            self.assertIsNotNone(info)
            self.assertIn("sticky-in", info)

            # 提取所有不可变冻结块（以 FLAT_HEAD 或 【历史冻结块 开头的 user 消息）
            frozen_msgs = [
                it for it in out_obj["input"]
                if gw.is_user_msg(it) and ("【历史冻结块 #" in gw._content_text(it))
            ]
            self.assertGreaterEqual(len(frozen_msgs), 1)
            frozen_serialized = [json.dumps(m, ensure_ascii=False) for m in frozen_msgs]

            if prev_frozen_prefix is None:
                append_events += 1
                cur_consecutive_reuse = 0
            elif frozen_serialized == prev_frozen_prefix:
                reuse_events += 1
                cur_consecutive_reuse += 1
                max_consecutive_reuse = max(max_consecutive_reuse, cur_consecutive_reuse)
            else:
                # 跨块追加：旧块必须逐字节 100% 保留在前缀位置，严禁重写旧块！
                self.assertGreater(len(frozen_serialized), len(prev_frozen_prefix))
                self.assertEqual(
                    frozen_serialized[:len(prev_frozen_prefix)],
                    prev_frozen_prefix,
                    "第 %d 轮追加新块时篡改了既有不可变冻结块！" % turns,
                )
                append_events += 1
                cur_consecutive_reuse = 0
            prev_frozen_prefix = frozen_serialized

        # 85 次超限请求（turns 46..130）里，应仅触发 3 次左右的块生成，其余 >95% 全为逐字节复用！
        self.assertLessEqual(append_events, 4, "重折次数过多: %d" % append_events)
        self.assertGreaterEqual(reuse_events, 80, "复用次数不足: %d" % reuse_events)
        self.assertGreaterEqual(max_consecutive_reuse, 30, "单周期连续稳定复用轮次太短: %d" % max_consecutive_reuse)

    def test_instructions_target_pure_append_for_gpt61(self):
        """验证 gpt-6.1-sol 自动走 instructions 不可变块，且严格满足新指令以旧指令逐字节为前缀。"""
        cfg = dict(gw.DEFAULTS, unit_limit=50, sticky_fold=True, fold_target="auto", sticky_tail_units=10)
        base_instr = "BASE-61-SOL"
        sess = "session-61-append"

        seen_instrs = []
        for turns in range(26, 75):
            items, markers = self._build_session_items(turns, with_reminders=True)
            req = {"model": "gpt-6.1-sol", "instructions": base_instr, "input": items}
            out_obj, info = self._run_rewrite(req, cfg, session=sess)
            self.assertIn("sticky-ins", info)
            self.assertLessEqual(gw.count_units(out_obj["input"]), 50)
            _assert_no_orphan_outputs(self, out_obj["input"])
            ins = out_obj["instructions"]
            self.assertTrue(ins.startswith(base_instr))
            if seen_instrs:
                # 复用期完全相等；追加期严格满足 new_instr.startswith(old_instr)
                self.assertTrue(ins.startswith(seen_instrs[-1]),
                                "instructions 未保持纯前缀追加（turns=%d）" % turns)
            seen_instrs.append(ins)
            if turns == 74:
                corpus = _collect_all_text(out_obj)
                for mk in markers:
                    self.assertIn(mk, corpus)

        distinct_instrs = len(set(seen_instrs))
        self.assertGreaterEqual(distinct_instrs, 2)
        self.assertLessEqual(distinct_instrs, 4)

    def test_parallel_tool_calls_and_single_giant_turn_never_split_pairs(self):
        """验证单轮 115 次工具调用（含并行多调用与自包含 web_search_call）安全切分且 0 孤立 output。"""
        cfg = dict(gw.DEFAULTS, unit_limit=90, sticky_fold=True, fold_target="input", sticky_tail_units=20)
        items = [_msg("developer", "SYS-GIANT"), _msg("user", "一次性做完所有检查 GIANT-TASK")]
        markers = ["GIANT-TASK"]

        # 1 个自包含 web_search_call + 35 组每组 3 个并行 function_call（共 106 个 *_call）
        items.append({"type": "web_search_call", "id": "ws_1", "action": {"query": "WS-QUERY-ALPHA"}})
        markers.append("WS-QUERY-ALPHA")
        for g in range(35):
            cids = ["p_%02d_a" % g, "p_%02d_b" % g, "p_%02d_c" % g]
            for cid in cids:
                items.append(_call("shell", {"cmd": "CMD-" + cid}, cid))
                markers.append("CMD-" + cid)
            for cid in cids:
                items.append(_out(cid, "RES-" + cid))
                markers.append("RES-" + cid)
        # 再追加一个 local_shell_call（参数在 action 里）与图片消息
        items.append({"type": "local_shell_call", "call_id": "ls_99",
                      "action": {"type": "exec", "command": ["echo", "LOCAL-SHELL-ACT-99"]}})
        items.append({"type": "local_shell_call_output", "call_id": "ls_99", "output": ""})
        items.append({"type": "message", "role": "user", "content": [
            {"type": "input_image", "image_url": "https://example.com/diagram.png"}
        ]})
        markers.extend(["LOCAL-SHELL-ACT-99", "ls_99", "diagram.png"])

        req = {"model": "gpt-6.3-astra", "instructions": "INS", "input": items}
        out_obj, info = self._run_rewrite(req, cfg, session="sess-giant-turn")
        self.assertIn("sticky-in", info)
        self.assertLessEqual(gw.count_units(out_obj["input"]), 90)
        _assert_no_orphan_outputs(self, out_obj["input"])
        corpus = _collect_all_text(out_obj)
        for mk in markers:
            self.assertIn(mk, corpus, "单轮超长折叠丢失标记: %s" % mk)

    def test_fork_edit_and_compact_recovery(self):
        """验证历史被编辑/分叉或执行 /compact 后，SHA-1 逐块校验自动自愈，绝不串历史也不丢新内容。"""
        cfg = dict(gw.DEFAULTS, unit_limit=40, sticky_fold=True, fold_target="input", sticky_tail_units=8)
        sess = "sess-fork-recover"

        items60, _ = self._build_session_items(35, with_reminders=False)  # 70 units -> 触发首次冻结
        out1, _ = self._run_rewrite({"model": "gpt-6.3-astra", "instructions": "I", "input": items60}, cfg, session=sess)
        self.assertIn("USER-TOKEN-0005", _collect_all_text(out1))

        # 篡改早期第 5 轮内容（模拟编辑重发/分叉）
        forked = json.loads(json.dumps(items60))
        for it in forked:
            if gw.is_user_msg(it) and "USER-TOKEN-0005" in gw._content_text(it):
                it["content"][0]["text"] = "分叉后的新问题 FORKED-BRANCH-9999"
        out_fork, _ = self._run_rewrite({"model": "gpt-6.3-astra", "instructions": "I", "input": forked}, cfg, session=sess)
        corpus_fork = _collect_all_text(out_fork)
        self.assertIn("FORKED-BRANCH-9999", corpus_fork)
        self.assertNotIn("USER-TOKEN-0005", corpus_fork)

        # 模拟 /compact 把会话缩短到 <= limit：应原生透传并清理陈旧冻结链
        short_items, _ = self._build_session_items(5, with_reminders=False)
        out_short, info_short = self._run_rewrite(
            {"model": "gpt-6.3-astra", "instructions": "I", "input": short_items}, cfg, session=sess)
        self.assertIsNone(info_short)
        self.assertEqual(out_short["input"], short_items)
        self.assertIsNone(gw._fold_state_get("resp:" + sess))

    def test_persistence_across_restart_byte_identical(self):
        """验证网关重启清空内存态后，从 fold_state.json 重载生成逐字节完全一致的请求体。"""
        cfg = dict(gw.DEFAULTS, unit_limit=40, sticky_fold=True, fold_target="input", sticky_tail_units=10)
        sess = "sess-persist-restart"
        items, _ = self._build_session_items(26, with_reminders=True)  # 52 units
        req = {"model": "gpt-6.3-astra", "instructions": "PERSIST-INS", "input": items}

        out_before, _ = self._run_rewrite(req, cfg, session=sess)
        self.assertTrue(os.path.exists(self.state_path))

        # 模拟进程重启：清空内存缓存
        gw._fold_state_reset()
        out_after, _ = self._run_rewrite(req, cfg, session=sess)
        self.assertEqual(
            json.dumps(out_before, ensure_ascii=False),
            json.dumps(out_after, ensure_ascii=False),
            "重启重载后生成的请求体与重启前不一致，将击穿上游缓存！",
        )

    def test_chat_completions_sticky_append_and_tool_pairing(self):
        """验证 Chat Completions (rewrite_chat) 惰性冻结、纯追加、无损且不拆散并行 tool_calls/tool。"""
        cfg = dict(gw.DEFAULTS, chat_unit_limit=30, sticky_fold=True, sticky_tail_units=8)
        sess = "sess-chat-sticky"

        def build_chat(n_rounds):
            msgs = [{"role": "system", "content": "CHAT-SYS-ROOT"}]
            markers = ["CHAT-SYS-ROOT"]
            for i in range(1, n_rounds + 1):
                msgs.append({"role": "user", "content": "CHAT-U-%03d" % i})
                c1, c2 = "tc_%03d_a" % i, "tc_%03d_b" % i
                msgs.append({
                    "role": "assistant",
                    "content": "CHAT-CALL-%03d" % i,
                    "tool_calls": [
                        {"id": c1, "type": "function", "function": {"name": "f1", "arguments": '{"k":"%s"}' % c1}},
                        {"id": c2, "type": "function", "function": {"name": "f2", "arguments": '{"k":"%s"}' % c2}},
                    ],
                })
                msgs.append({"role": "tool", "tool_call_id": c1, "content": "RES-" + c1})
                msgs.append({"role": "tool", "tool_call_id": c2, "content": "RES-" + c2})
                msgs.append({"role": "assistant", "content": "CHAT-A-%03d" % i})
                markers.extend(["CHAT-U-%03d" % i, c1, c2, "RES-" + c1, "RES-" + c2, "CHAT-A-%03d" % i])
            return msgs, markers

        prev_sys_blocks = None
        reuse_cnt = 0
        append_cnt = 0
        for rounds in range(7, 20):  # 36 -> 96 messages
            msgs, markers = build_chat(rounds)
            out_obj, info = self._run_rewrite(
                {"model": "deepseek-v4.1-flash", "messages": msgs},
                cfg, session=sess, path="/v1/chat/completions")
            out_msgs = out_obj["messages"]
            self.assertLessEqual(len(out_msgs), 30)
            _assert_no_orphan_chat_tools(self, out_msgs)

            # 无损性验证
            dump = json.dumps(out_msgs, ensure_ascii=False)
            for mk in markers:
                self.assertIn(mk, dump, "Chat 折叠丢失标记: %s" % mk)

            # 校验开头的 system 冻结块稳定复用或纯追加
            sys_blocks = [m["content"] for m in out_msgs if m.get("role") == "system"]
            self.assertEqual(sys_blocks[0], "CHAT-SYS-ROOT")
            frozen = sys_blocks[1:]
            self.assertGreaterEqual(len(frozen), 1)
            if prev_sys_blocks is None:
                append_cnt += 1
            elif frozen == prev_sys_blocks:
                reuse_cnt += 1
            else:
                self.assertGreater(len(frozen), len(prev_sys_blocks))
                self.assertEqual(frozen[:len(prev_sys_blocks)], prev_sys_blocks)
                append_cnt += 1
            prev_sys_blocks = frozen

        self.assertGreaterEqual(reuse_cnt, 8)
        self.assertLessEqual(append_cnt, 4)

    def test_budget_scale_retry_falls_back_cleanly(self):
        """验证当上游 400 超窗触发 budget_scale=0.55 重试时，冻结路径主动让位给预算压缩保护。"""
        cfg = dict(gw.DEFAULTS, unit_limit=40, sticky_fold=True, fold_target="input",
                   sticky_tail_units=8, overflow_mode="truncate", max_prompt_tokens=60000,
                   reserve_output_tokens=5000)
        items = [_msg("developer", "DEV")]
        for i in range(1, 26):
            items.append(_msg("user", ("U%d " % i) + ("数据" * 200)))
            items.append(_call("read", {"i": i}, "c%d" % i))
            items.append(_out("c%d" % i, "结果" * 200))
            items.append(_msg("assistant", "完成%d" % i))
        req = {"model": "gpt-6.3-astra", "instructions": "INS", "input": items}

        out_full, info_full = self._run_rewrite(req, cfg, session="sess-scale", budget_scale=1.0)
        self.assertIn("sticky-in", info_full)

        # 模拟 400 context_length 重试：budget_scale=0.55 时应切到预算保护路径并明显缩小体积
        out_shrunk, info_shrunk = self._run_rewrite(req, cfg, session="sess-scale", budget_scale=0.55)
        self.assertIn("flat", info_shrunk)
        self.assertLessEqual(gw.count_units(out_shrunk["input"]), 40)
        full_bytes = len(json.dumps(out_full, ensure_ascii=False).encode("utf-8"))
        shrunk_bytes = len(json.dumps(out_shrunk, ensure_ascii=False).encode("utf-8"))
        self.assertLess(shrunk_bytes, int(full_bytes * 0.85),
                        "budget_scale=0.55 未真正缩小体积：%d -> %d" % (full_bytes, shrunk_bytes))

    def test_prefix_cache_simulation_achieves_high_hit_rate(self):
        """128-token 前缀块仿真：对比长对话（40..130 轮含 reminder）真实前缀缓存命中率 > 92%。"""
        cfg_new = dict(gw.DEFAULTS, unit_limit=90, sticky_fold=True, fold_target="input", sticky_tail_units=20)
        base_instr = "SYSTEM-PROMPT-38K " + ("规范说明" * 400)
        sess = "sess-sim-cache"

        def prompt_stream(obj):
            # 模拟上游把 instructions + input 按顺序线性化做严格前缀 KV Cache 匹配
            return (obj.get("instructions") or "") + "\n<<<INPUT>>>\n" + json.dumps(
                obj.get("input") or [], ensure_ascii=False, separators=(",", ":"))

        def lcp_len(a, b):
            n = min(len(a), len(b))
            # 二分加速求最长公共前缀字节数
            lo, hi = 0, n
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if a[:mid] == b[:mid]:
                    lo = mid
                else:
                    hi = mid - 1
            return lo

        prev_stream = None
        total_chars = 0
        cached_chars = 0
        for turns in range(40, 125):
            items, _ = self._build_session_items(turns, with_reminders=True)
            out_obj, _ = self._run_rewrite(
                {"model": "gpt-6.3-astra", "instructions": base_instr, "input": items},
                cfg_new, session=sess)
            self.assertEqual(out_obj["instructions"], base_instr)
            cur_stream = prompt_stream(out_obj)
            if prev_stream is not None:
                hit_len = lcp_len(prev_stream, cur_stream)
                total_chars += len(cur_stream)
                cached_chars += hit_len
            prev_stream = cur_stream

        avg_hit = cached_chars / float(total_chars)
        self.assertGreaterEqual(avg_hit, 0.92, "模拟平均前缀缓存命中率偏低: %.2f%%" % (avg_hit * 100))

    def test_e2e_loopback_http_health_sticky_and_400_shrink_retry(self):
        """端到端 loopback HTTP 代理测试：/healthz 字段、变动 request-id 不破坏冻结块、400 超窗基于 orig_body 缩窗重试。"""
        received = []

        class Stub(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                received.append(json.loads(raw.decode("utf-8")))
                # 第 3 个请求（触发 400 超窗场景）首发返回 400 context_length_exceeded，重试放行 200
                if self.headers.get("X-Trigger-400") == "1" and len(received) == 3:
                    err = b'{"error":{"code":"context_length_exceeded","message":"maximum context length exceeded"}}'
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(err)
                    return
                ok = b'{"id":"resp_ok","status":"completed"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(ok)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(ok)

        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stub) as upstream, \
                gw._Srv(("127.0.0.1", 0), gw.H) as proxy:
            cfg = dict(gw.DEFAULTS, enabled=True, unit_limit=40, sticky_fold=True,
                       fold_target="auto", sticky_tail_units=8, overflow_mode="truncate",
                       up_scheme="http", up_host="127.0.0.1", up_port=upstream.server_port,
                       retry_attempts=1)
            with patch.object(gw, "conf", return_value=cfg):
                workers = []
                for srv in (upstream, proxy):
                    w = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
                    w.start()
                    workers.append(w)
                try:
                    # 1) 检查 /healthz 新增能力标记
                    conn = http.client.HTTPConnection("127.0.0.1", proxy.server_port, timeout=5)
                    conn.request("GET", "/healthz")
                    hresp = conn.getresponse()
                    hdata = json.loads(hresp.read().decode("utf-8"))
                    conn.close()
                    self.assertEqual(hresp.status, 200)
                    self.assertTrue(hdata["sticky_fold"])
                    self.assertEqual(hdata["fold_target"], "auto")
                    self.assertIn("sticky-fold-v1", hdata["capabilities"])

                    # 2) 连续 2 次请求：x-client-request-id 每轮变，但 prompt_cache_key 稳定 -> 冻结块逐字节一致
                    items25, _ = self._build_session_items(25, with_reminders=True)
                    items26, _ = self._build_session_items(26, with_reminders=True)
                    for idx, its in enumerate((items25, items26), 1):
                        payload = json.dumps({
                            "model": "gpt-6.3-astra",
                            "instructions": "E2E-INS",
                            "prompt_cache_key": "e2e-stable-key",
                            "input": its,
                        }, ensure_ascii=False).encode("utf-8")
                        c = http.client.HTTPConnection("127.0.0.1", proxy.server_port, timeout=5)
                        c.request("POST", "/v1/responses", body=payload, headers={
                            "Content-Type": "application/json",
                            "x-client-request-id": "ephemeral-req-%d" % idx,
                        })
                        r = c.getresponse()
                        r.read()
                        c.close()
                        self.assertEqual(r.status, 200)
                    self.assertEqual(len(received), 2)
                    # 第 1 条冻结块（index 1，紧跟 developer 前缀）在两次请求中必须逐字节相同
                    self.assertEqual(received[0]["input"][1], received[1]["input"][1])

                    # 3) 第 3 次请求：上游首回 400 context_length -> 网关自动基于 orig_body 以 0.55x 压缩重发并成功 200
                    big_items = [_msg("developer", "DEV")]
                    for i in range(1, 28):
                        big_items.append(_msg("user", ("BIG-U%d " % i) + ("内容" * 300)))
                        big_items.append(_call("read", {"i": i}, "bc%d" % i))
                        big_items.append(_out("bc%d" % i, "结果" * 300))
                        big_items.append(_msg("assistant", "完成%d" % i))
                    big_payload = json.dumps({
                        "model": "gpt-6.3-astra",
                        "instructions": "E2E-INS",
                        "prompt_cache_key": "e2e-400-key",
                        "input": big_items,
                    }, ensure_ascii=False).encode("utf-8")
                    c = http.client.HTTPConnection("127.0.0.1", proxy.server_port, timeout=5)
                    c.request("POST", "/v1/responses", body=big_payload, headers={
                        "Content-Type": "application/json",
                        "session_id": "e2e-400-sess",
                        "X-Trigger-400": "1",
                    })
                    r = c.getresponse()
                    r.read()
                    c.close()
                    self.assertEqual(r.status, 200)
                    self.assertEqual(len(received), 4)
                    first_len = len(json.dumps(received[2], ensure_ascii=False))
                    retry_len = len(json.dumps(received[3], ensure_ascii=False))
                    self.assertLess(retry_len, int(first_len * 0.85),
                                    "400 超窗重试未真正缩减请求体积: %d -> %d" % (first_len, retry_len))
                finally:
                    proxy.shutdown()
                    upstream.shutdown()
                    for w in workers:
                        w.join(2)

    def test_concurrent_stress_and_disk_cap_eviction(self):
        """第 3 轮极限压测：12 线程并发读写冻结状态 + fold_state.json 磁盘容量上限自动淘汰。"""
        cfg = dict(gw.DEFAULTS, unit_limit=40, sticky_fold=True, fold_target="input", sticky_tail_units=8)
        items_a, _ = self._build_session_items(26, with_reminders=True)
        items_b, _ = self._build_session_items(34, with_reminders=True)

        def worker(idx):
            sess = "stress-shared" if idx % 3 == 0 else ("stress-s-%d" % (idx % 7))
            its = items_a if idx % 2 == 0 else items_b
            req = {"model": "gpt-6.3-astra", "instructions": "STRESS", "input": its}
            out_obj, info = self._run_rewrite(req, cfg, session=sess)
            self.assertIsNotNone(info)
            self.assertLessEqual(gw.count_units(out_obj["input"]), 40)
            _assert_no_orphan_outputs(self, out_obj["input"])
            return True

        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
            results = list(ex.map(worker, range(48)))
        self.assertEqual(len(results), 48)
        self.assertTrue(all(results))

        # 验证磁盘上限淘汰逻辑：把阈值压低到 4KB，连续写 5 个会话，文件须自动淘汰老会话且保留最新会话
        gw._fold_state_reset()
        with patch.object(gw, "_FOLD_MAX_TOTAL_BYTES", 4096):
            for k in range(5):
                req = {"model": "gpt-6.3-astra", "instructions": "CAP", "input": items_a}
                self._run_rewrite(req, cfg, session="cap-sess-%d" % k)
        with open(self.state_path, "r", encoding="utf-8") as f:
            persisted = json.load(f)
        self.assertIn("resp:cap-sess-4", persisted)
        self.assertLess(len(persisted), 5, "超过容量上限后未淘汰旧会话: %s" % list(persisted.keys()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
