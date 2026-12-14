"""Offline regressions for tool-call semantics and truncated relay framing."""
import http.client
import http.server
import json
import os
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, os.environ.get('XCAPI_TEST_GATEWAY', str(Path(__file__).resolve().parents[1] / 'gateway')))
import gateway as gw


class Integrity(unittest.TestCase):
    def test_tool_call_message_cannot_be_merged_away(self):
        messages = [
            {'role': 'assistant', 'content': 'planning'},
            {'role': 'assistant', 'content': '', 'tool_calls': [
                {'id': 'call_1', 'type': 'function', 'function': {'name': 'check', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'call_1', 'content': 'ok'},
        ]
        rewritten, _ = gw.rewrite_chat(json.dumps({'messages': messages}).encode(), gw.DEFAULTS)
        self.assertEqual(json.loads(rewritten)['messages'], messages)

    def test_named_legacy_and_extra_semantics_are_not_merged(self):
        for field in ('name', 'function_call', 'refusal', 'audio'):
            messages = [{'role': 'assistant', 'content': 'a'},
                        {'role': 'assistant', 'content': 'b', field: 'semantic-value'}]
            self.assertEqual(gw.merge_chat_messages(messages), messages)
        plain = [{'role': 'assistant', 'content': 'a'}, {'role': 'assistant', 'content': 'b'}]
        self.assertEqual(gw.merge_chat_messages(plain), [{'role': 'assistant', 'content': 'a\n\nb'}])

    def test_truncated_large_json_and_sse_do_not_look_complete(self):
        class Stub(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length') or 0))
                self.server.calls += 1
                body = (b'{"padding":"' + b'x' * 3000 if self.path == '/json'
                        else b'data: {"type":"response.output_text.delta","delta":"' + b'x' * 3000)
                self.send_response(200)
                self.send_header('Content-Type', 'application/json' if self.path == '/json' else 'text/event-stream')
                self.send_header('Content-Length', str(len(body) + 100))
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
                self.close_connection = True

        with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Stub) as upstream, \
                gw._Srv(('127.0.0.1', 0), gw.H) as proxy:
            upstream.calls = 0
            cfg = dict(gw.DEFAULTS, enabled=False, up_scheme='http', up_host='127.0.0.1',
                       up_port=upstream.server_port, stream_prebuffer_bytes=256)
            with patch.object(gw, 'conf', return_value=cfg), patch.object(gw, 'log'):
                workers = []
                for server in (upstream, proxy):
                    worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
                    worker.start()
                    workers.append(worker)
                try:
                    for path in ('/json', '/sse'):
                        with self.subTest(path=path):
                            conn = http.client.HTTPConnection('127.0.0.1', proxy.server_port, timeout=2)
                            try:
                                conn.request('POST', path, b'{}')
                                response = conn.getresponse()
                                self.assertEqual(response.status, 200)
                                with self.assertRaises(http.client.IncompleteRead):
                                    response.read()
                            finally:
                                conn.close()
                    self.assertEqual(upstream.calls, 2, 'output already committed: never replay')
                finally:
                    proxy.shutdown()
                    upstream.shutdown()
                    for worker in workers:
                        worker.join(2)


if __name__ == '__main__':
    unittest.main(verbosity=2)
