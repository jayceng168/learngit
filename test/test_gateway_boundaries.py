"""Loopback-only regression tests. No live API, fixed ports or user configs."""
import http.client
import http.server
import io
import json
import os
import sys
import threading
import unittest
from email.utils import formatdate
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.environ.get('XCAPI_TEST_GATEWAY', str(Path(__file__).resolve().parents[1] / 'gateway')))
import gateway as gw

JSON = 'application/json'
SSE = 'text/event-stream'
OK = (200, JSON, b'{"id":"ok"}')
QUOTA = b'{"error":{"code":"insufficient_quota","message":"private diagnostic"}}'
FAILED = b'event: response.failed\r\ndata: {"type":"response.failed","response":' + QUOTA + b'}\r\n\r\n'
HEARTBEAT = b': ping\n\n'
RATE = b'{"error":{"type":"rate_limit_error"}}'


class Stub(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers['Content-Length']))
        step = self.server.sequence[min(self.server.calls, len(self.server.sequence) - 1)]
        self.server.calls += 1
        status, mime, body, *extra = step
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Connection', 'close')
        self.send_header('Content-Length', str(len(body) + (1 if extra == ['short'] else 0)))
        if extra and extra[0] not in ('short', 'stall'):
            self.send_header('Retry-After', extra[0])
        self.end_headers()
        if extra == ['stall']:
            self.server.release.wait(3)
            return
        self.wfile.write(body)


class Boundaries(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Stub)
        cls.stub.release = threading.Event()
        cls.proxy = gw._Srv(('127.0.0.1', 0), gw.H)
        cls.cfg = dict(gw.DEFAULTS, enabled=False, retry_attempts=3, retry_backoff_ms=0,
                       retry_max_wait_ms=10, stream_prebuffer_ms=300, stream_prebuffer_bytes=256,
                       up_host='127.0.0.1', up_port=cls.stub.server_port, up_scheme='http')
        for mock in [patch.object(gw, 'conf', return_value=cls.cfg), patch.object(gw, 'log')]:
            mock.start()
            cls.addClassCleanup(mock.stop)
        for srv in [cls.stub, cls.proxy]:
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            cls.addClassCleanup(srv.server_close)
            cls.addClassCleanup(srv.shutdown)
        cls.addClassCleanup(cls.stub.release.set)

    def send(self, sequence, expected, calls, extra_headers=None):
        self.stub.calls = 0
        self.stub.sequence = sequence
        conn = http.client.HTTPConnection('127.0.0.1', self.proxy.server_port, timeout=5)
        try:
            headers = {'Content-Type': 'application/json'}
            headers.update(extra_headers or {})
            conn.request('POST', '/v1/responses', b'{"model":"offline"}', headers)
            resp = conn.getresponse()
            data = resp.read()
            self.assertEqual((resp.status, self.stub.calls), (expected, calls), data[:500])
            self.assertEqual(int(resp.getheader('X-Xcapi-Retried', '0')), calls - 1)
            if expected != 200:
                self.assertNotIn(b'private diagnostic', data)
            self.assertNotIn('private diagnostic', str(gw.log.call_args_list))
            return data, resp
        finally:
            conn.close()

    def test_quota_once(self):
        for step in [(200, SSE, HEARTBEAT + FAILED), (200, JSON, QUOTA), (429, JSON, QUOTA)]:
            with self.subTest(step=step):
                data, _ = self.send([step, OK], 429, 1)
                self.assertEqual(json.loads(data)['error']['code'], 'insufficient_quota')

    def test_dsh_managed_retry_is_not_multiplied_by_gateway(self):
        data, response = self.send([(503, JSON, b'{"error":"busy"}'), OK], 503, 1,
                                   {'X-Xcapi-Managed-Retry': 'dsh'})
        self.assertEqual(data, b'{"error":"busy"}')
        self.assertIsNone(response.getheader('X-Xcapi-Retried'))

    def test_permanent_and_unknown(self):
        for code, status in [('invalid_api_key', 401), ('permission_denied', 403), ('invalid_request_error', 400), ('unknown-private-value', 502)]:
            data, _ = self.send([(200, JSON, json.dumps({'error': {'code': code}}).encode()), OK], status, 1)
            self.assertEqual(json.loads(data)['error']['code'], code if status != 502 else 'upstream_rejected')

    def test_rate_limit_recovers_or_propagates(self):
        for status in [200, 429]:
            self.assertEqual(self.send([(status, JSON, RATE), OK], 200, 2)[0], OK[2])
        data, resp = self.send([(200, SSE, b'data: ' + RATE + b'\n\n', '2')], 429, 3)
        self.assertEqual(json.loads(data)['error']['code'], 'rate_limit_error')
        self.assertEqual(resp.getheader('Retry-After'), '2')

    def test_content_wins_in_packet(self):
        for line in [b'{"choices":[{"delta":{"content":"upstream_error"}}]}',
                     b'{"choices":[{"delta":{"tool_calls":[{"index":0}]}}]}',
                     b'{"type":"response.output_text.delta","delta":"hi"}', b'[DONE]']:
            body = b'data: ' + line + b'\n\n' + FAILED
            self.assertEqual(self.send([(200, SSE, body)], 200, 1)[0], body)

    def test_prefix_failures(self):
        for step, code in [((200, JSON, b'{"broken":'), 'invalid_upstream_json'),
                           ((200, JSON, b'{}', 'short'), 'upstream_disconnect'),
                           ((200, JSON, b''), 'upstream_disconnect'),
                           ((200, SSE, HEARTBEAT), 'upstream_disconnect')]:
            with self.subTest(code=code):
                self.assertEqual(self.send([step, OK], 200, 2)[0], OK[2])
                data, _ = self.send([step], 502, 3)
                self.assertEqual(json.loads(data)['error']['code'], code)

    def test_json_timeout(self):
        self.assertEqual(self.send([(200, JSON, b'{}', 'stall'), OK], 200, 2)[0], OK[2])

    def test_large_json_and_exact_fit(self):
        for size in (256, 257, 78000):
            body = b'{"text":"' + b'a' * (size - 11) + b'"}'
            self.assertEqual(self.send([(200, JSON, body)], 200, 1)[0], body)

    def test_short_reads(self):
        class Bytes(io.BytesIO):
            def read1(self, n):
                return self.read(1)
        self.assertEqual(gw._read_sse_prefix(Bytes(HEARTBEAT + FAILED))[1], 'insufficient_quota')
        self.assertEqual(gw._sse_verdict(FAILED[:-1]), 'wait')
        self.assertEqual(gw._sse_verdict(b'event: response.created\ndata: {"type":"response.created"}\n\n'), 'wait')
        self.assertEqual(gw._read_json_prefix(Bytes(OK[2])), (OK[2], 'content'))
        self.assertEqual(gw._read_sse_prefix(Bytes(HEARTBEAT + FAILED), len(HEARTBEAT))[1], 'sse_prebuffer_limit')

    def test_sse_prebuffer_cap_without_real_content_retries(self):
        body = HEARTBEAT * 32
        self.assertEqual(self.send([(200, SSE, body), OK], 200, 2)[0], OK[2])
        data, _ = self.send([(200, SSE, body)], 502, 3)
        self.assertEqual(json.loads(data)['error']['code'], 'sse_prebuffer_limit')

    def test_incomplete_large_sse_event_at_cap_forwards_intact(self):
        self.stub.calls = 0
        body = b'data: {"type":"response.output_text.delta","delta":"' + b'a' * 2000 + b'"}\n\n'
        self.stub.sequence = [(200, SSE, body)]
        conn = http.client.HTTPConnection('127.0.0.1', self.proxy.server_port, timeout=5)
        try:
            conn.request('POST', '/v1/responses', b'{"model":"offline"}')
            resp = conn.getresponse()
            self.assertEqual((resp.status, resp.read(), self.stub.calls), (200, body, 1))
        finally:
            conn.close()

    def test_fragmented_chat_tool_arguments(self):
        cleaner = gw._ArgCleaner(['session_id', 'sessionId'])
        first = (b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,'
                 b'"id":"call_1","function":{"name":"session_query","arguments":"{\\"sess"}}]}}]}\n\n')
        second = (b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,'
                  b'"function":{"arguments":"ion_id\\":\\"\\",\\"query\\":\\"x\\"}"}}]}}]}\n\n')
        finish = b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n'
        self.assertEqual(cleaner.feed(first), b'')
        self.assertEqual(cleaner.feed(second), b'')
        output = cleaner.feed(finish)
        events = [json.loads(line[6:]) for line in output.splitlines() if line.startswith(b'data: {')]
        arguments = [choice['delta']['tool_calls'][0]['function']['arguments']
                     for event in events for choice in event.get('choices', [])
                     if choice.get('delta', {}).get('tool_calls')]
        self.assertEqual(arguments, ['', '{"query":"x"}'])

    def test_large_prefetched_response_event_is_cleaned_once(self):
        arguments = json.dumps({'session_id': '', 'query': 'x' * 2000}, separators=(',', ':'))
        event = ('event: response.output_item.done\ndata: ' + json.dumps({
            'type': 'response.output_item.done', 'item': {
                'type': 'function_call', 'name': 'session_query', 'arguments': arguments,
                'padding': 'y' * 2000}}, separators=(',', ':')) + '\n\n').encode()
        self.assertGreater(len(event), self.cfg['stream_prebuffer_bytes'])
        self.stub.calls = 0
        self.stub.sequence = [(200, SSE, event)]
        conn = http.client.HTTPConnection('127.0.0.1', self.proxy.server_port, timeout=5)
        try:
            conn.request('POST', '/v1/responses', b'{"model":"offline"}')
            resp = conn.getresponse()
            data = resp.read()
            self.assertEqual((resp.status, self.stub.calls), (200, 1))
            cleaned = json.loads(next(line[6:] for line in data.splitlines()
                                      if line.startswith(b'data: {')))
            self.assertNotIn('session_id', json.loads(cleaned['item']['arguments']))
            self.assertEqual(len(cleaned['item']['padding']), 2000)
        finally:
            conn.close()

    def test_retry_after(self):
        with patch.object(gw.time, 'time', return_value=1700000000):
            for raw, expected in [('2.5', 2.5), (formatdate(1700000007, usegmt=True), 7),
                                  (formatdate(1699999999, usegmt=True), 0), ('bad', 3), ('nan', 3), ('900', 30)]:
                self.assertEqual(gw._retry_wait(raw, 2, 1500, 30000), expected)
        with patch.object(gw, '_retry_wait', wraps=gw._retry_wait) as compute:
            value = formatdate(1700000007, usegmt=True)
            self.send([(503, 'text/plain', b'busy', value), OK], 200, 2)
            self.assertEqual(compute.call_args.args[0], value)

    def test_auth_overloaded_503_seamless_retry_and_exhaustion_cap(self):
        """星匣 503 API_KEY_AUTH_OVERLOADED 在 dsh-stream 下由网关无感重试最多 5 次；耗尽防 DSH 叠乘。"""
        overloaded = (503, JSON, b'{"code":"API_KEY_AUTH_OVERLOADED","message":"API key authentication is temporarily unavailable"}')
        cfg6 = dict(self.cfg, retry_attempts=6, retry_backoff_ms=0, retry_max_wait_ms=10)
        with patch.object(gw, 'conf', return_value=cfg6):
            # 1) 前 2 次 503 鉴权过载，第 3 次成功 -> 客户端完全无感直收 200 OK
            data, resp = self.send([overloaded, overloaded, OK], 200, 3,
                                   {'X-Xcapi-Managed-Retry': 'dsh-stream'})
            self.assertEqual(data, OK[2])
            self.assertEqual(resp.getheader('X-Xcapi-Retried'), '2')
            self.assertIsNone(resp.getheader('X-Xcapi-Retries-Exhausted'))

            # 2) 连续 6 次全部 503（1 首发 + 5 重试）耗尽 -> 返回 503 且带 Exhausted=5 与 Retry-After=15 防止 DSH 叠乘
            data2, resp2 = self.send([overloaded], 503, 6,
                                     {'X-Xcapi-Managed-Retry': 'dsh-stream'})
            self.assertEqual(resp2.getheader('X-Xcapi-Retried'), '5')
            self.assertEqual(resp2.getheader('X-Xcapi-Retries-Exhausted'), '5')
            self.assertEqual(resp2.getheader('Retry-After'), '15')
            self.assertEqual(json.loads(data2)['error']['code'], 'api_key_auth_overloaded')

            # 3) 正文前 200 SSE response.failed (upstream_error) 在 dsh-stream 下同样由网关无感重试最多 5 次
            pre_fail = (200, SSE, b'event: response.failed\ndata: {"type":"response.failed","response":{"status":"failed","error":{"code":"upstream_error","message":"Upstream request failed"}}}\n\n')
            ok_sse = (200, SSE, b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"ok"}\n\n')
            data3, resp3 = self.send([pre_fail, pre_fail, ok_sse], 200, 3,
                                     {'X-Xcapi-Managed-Retry': 'dsh-stream'})
            self.assertIn(b'"delta":"ok"', data3)
            self.assertEqual(resp3.getheader('X-Xcapi-Retried'), '2')
            _, resp4 = self.send([pre_fail], 502, 6, {'X-Xcapi-Managed-Retry': 'dsh-stream'})
            self.assertEqual(resp4.getheader('X-Xcapi-Retried'), '5')
            self.assertEqual(resp4.getheader('X-Xcapi-Retries-Exhausted'), '5')
            self.assertEqual(resp4.getheader('Retry-After'), '15')

    def test_midstream_transient_sse_error_normalized_for_dsh_auto_retry(self):
        """流中途出现 upstream_error: Upstream request failed 规范化为 DSH TRANSPORT 可重试语义；永久错误绝不改写。"""
        delta = b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"hello"}\n\n'
        mid_fail = (b'event: response.failed\ndata: {"type":"response.failed","response":{"status":"failed",'
                    b'"error":{"code":"upstream_error","message":"Upstream request failed"}}}\n\n')
        perm_fail = (b'event: response.failed\ndata: {"type":"response.failed","response":{"status":"failed",'
                     b'"error":{"code":"insufficient_quota","message":"quota exceeded"}}}\n\n')

        # 1) 端到端 HTTP SSE 代理：先吐正文 delta，中途断流发 upstream_error -> 规范化包含 upstream SSE stream failed
        data, resp = self.send([(200, SSE, delta + mid_fail)], 200, 1,
                               {'X-Xcapi-Managed-Retry': 'dsh-stream'})
        self.assertIn(b'upstream SSE stream failed (Upstream request failed)', data)
        self.assertIn(b'"delta":"hello"', data)

        # 2) 永久错误（额度用尽）绝不改写为可重试流错误
        data_perm, _ = self.send([(200, SSE, delta + perm_fail)], 200, 1,
                                 {'X-Xcapi-Managed-Retry': 'dsh-stream'})
        self.assertNotIn(b'upstream SSE stream failed', data_perm)
        self.assertIn(b'insufficient_quota', data_perm)

        # 3) TCP 拆包边界 + Chat Completions 工具流暂存期中途报错同样能精准规范化
        cleaner = gw._ArgCleaner(('session_id',), normalize_errors=True)
        half = len(mid_fail) // 2
        out = cleaner.feed(delta) + cleaner.feed(mid_fail[:half]) + cleaner.feed(mid_fail[half:]) + cleaner.feed(b'', final=True)
        self.assertIn(b'upstream SSE stream failed (Upstream request failed)', out)
        self.assertEqual(cleaner.err_hits, 1)

        chat_cleaner = gw._ArgCleaner(('session_id',), normalize_errors=True)
        c1 = b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"name":"f","arguments":"{\\"a\\":"}}]}}]}\n\n'
        c_err = b'data: {"error":{"type":"upstream_error","message":"Upstream request failed"}}\n\n'
        chat_out = chat_cleaner.feed(c1) + chat_cleaner.feed(c_err) + chat_cleaner.feed(b'', final=True)
        self.assertIn(b'upstream SSE stream failed (Upstream request failed)', chat_out)
        self.assertEqual(chat_cleaner.err_hits, 1)

        # 4) 顶层 event: error 格式同样规范化并精确匹配 DSH classifyPiAiError 正则
        top_err = b'event: error\ndata: {"type":"error","code":"upstream_error","message":"Upstream request failed"}\n\n'
        data_top, _ = self.send([(200, SSE, delta + top_err)], 200, 1,
                                {'X-Xcapi-Managed-Retry': 'dsh-stream'})
        self.assertRegex(data_top.decode('utf-8'), r'(?i)upstream.?sse.?stream.?failed')


if __name__ == '__main__':
    unittest.main(verbosity=2)
