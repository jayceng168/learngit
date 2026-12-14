"""Request-level transport regressions. Only loopback stubs and temporary files."""
import http.client
import http.server
import json
import os
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.environ.get('XCAPI_TEST_GATEWAY', str(Path(__file__).resolve().parents[1] / 'gateway')))
import gateway as gw


class Upstream(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get('Content-Length') or 0))
        self.server.calls += 1
        if self.path == '/slow-header-bytes':
            try:
                self.connection.sendall(b'HTTP/1.1 200 OK\r\nX-Slow: ')
                for _ in range(40):
                    self.connection.sendall(b'x')
                    time.sleep(.025)
                self.connection.sendall(b'\r\nContent-Length: 2\r\n\r\n{}')
            except OSError:
                pass
            return
        if self.path == '/slow-headers':
            self.server.release.wait(2)
            return
        if self.path == '/hold':
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Transfer-Encoding', 'chunked')
            self.end_headers()
            first = b'data: {"type":"response.output_text.delta","delta":"START"}\n\n'
            self.wfile.write(b'%X\r\n%s\r\n' % (len(first), first))
            self.wfile.flush()
            self.server.started.set()
            self.server.release.wait(3)
            tail = b'data: {"type":"response.completed","response":{"output":[]}}\n\n'
            self.wfile.write(b'%X\r\n%s\r\n0\r\n\r\n' % (len(tail), tail))
            self.wfile.flush()
            return
        if self.path == '/huge-json':
            body = b'{"padding":"' + b'x' * (9 * 1024 * 1024) + b'","tail":"KEPT"}'
        else:
            body = json.dumps({'output': [{'type': 'function_call', 'arguments': '{"session_id":"","query":"ok"}'}]}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        if self.path == '/chunked-json':
            self.send_header('Transfer-Encoding', 'chunked')
            self.end_headers()
            self.wfile.write(b'%X\r\n%s\r\n0\r\n\r\n' % (len(body), body))
        else:
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)


class Transport(unittest.TestCase):
    def setUp(self):
        self.up = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        self.up.release = threading.Event()
        self.up.started = threading.Event()
        self.up.calls = 0
        self.proxy = gw._Srv(('127.0.0.1', 0), gw.H)
        self.cfg = dict(gw.DEFAULTS, enabled=False, retry_budget_ms=150,
                        stream_prebuffer_ms=1000, retry_backoff_ms=0,
                        retry_attempts=3, stream_prebuffer_bytes=2048,
                        up_scheme='http', up_host='127.0.0.1', up_port=self.up.server_port)
        self.mocks = [patch.object(gw, 'conf', return_value=self.cfg), patch.object(gw, 'log')]
        for mock in self.mocks:
            mock.start()
        self.threads = []
        for server in (self.up, self.proxy):
            worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
            worker.start()
            self.threads.append(worker)

    def tearDown(self):
        self.up.release.set()
        for server in (self.proxy, self.up):
            server.shutdown()
            server.server_close()
        for worker in self.threads:
            worker.join(2)
        for mock in self.mocks:
            mock.stop()

    def request(self, path, method='POST', headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.proxy.server_port, timeout=3)
        conn.request(method, path, b'{}' if method == 'POST' else None, headers or {})
        return conn, conn.getresponse()

    def test_authenticated_drain_waits_for_active_stream(self):
        self.cfg['retry_budget_ms'] = 2000
        conn, response = self.request('/hold')
        self.assertTrue(self.up.started.wait(1))
        deny_conn, deny = self.request('/__gateway/drain')
        self.assertEqual(deny.status, 403)
        deny.read()
        deny_conn.close()
        control_conn, control = self.request('/__gateway/drain', headers={'X-Xcapi-Control': self.proxy.control_token})
        self.assertEqual(control.status, 200)
        control.read()
        control_conn.close()
        self.assertEqual(self.proxy.request_state(), {'active_requests': 1, 'draining': True})
        rejected_conn, rejected = self.request('/new-request')
        self.assertEqual(rejected.status, 503)
        self.assertEqual(rejected.getheader('Retry-After'), '1')
        rejected.read()
        rejected_conn.close()
        self.assertTrue(self.threads[1].is_alive(), 'drain stopped a live request')
        self.up.release.set()
        body = response.read()
        conn.close()
        self.assertIn(b'START', body)
        self.assertIn(b'response.completed', body)
        self.threads[1].join(1)
        self.assertFalse(self.threads[1].is_alive())
        self.assertEqual(self.up.calls, 1)

    def test_one_preoutput_budget_includes_header_wait(self):
        start = time.monotonic()
        conn, response = self.request('/slow-headers')
        self.assertEqual(response.status, 504)
        response.read()
        conn.close()
        self.assertLess(time.monotonic() - start, .8)
        self.assertEqual(self.up.calls, 1)

    def test_preoutput_budget_stops_slow_trickling_headers(self):
        start = time.monotonic()
        conn, response = self.request('/slow-header-bytes')
        self.assertEqual(response.status, 504)
        response.read()
        conn.close()
        self.assertLess(time.monotonic() - start, .8)
        self.assertEqual(self.up.calls, 1)

    def test_large_json_tail_is_not_truncated(self):
        self.cfg['retry_budget_ms'] = 2000
        conn, response = self.request('/huge-json')
        raw = response.read()
        conn.close()
        self.assertEqual(response.status, 200)
        doc = json.loads(raw)
        self.assertEqual(len(doc['padding']), 9 * 1024 * 1024)
        self.assertEqual(doc['tail'], 'KEPT')

    def test_chunked_json_uses_inspection_once(self):
        conn, response = self.request('/chunked-json')
        doc = json.loads(response.read())
        conn.close()
        self.assertEqual(json.loads(doc['output'][0]['arguments']), {'query': 'ok'})

    def test_giant_sse_cleaner_forwards_before_delimiter_and_resumes(self):
        cleaner = gw._ArgCleaner(['session_id'])
        large = b'data: {"type":"response.output_text.delta","delta":"' + b'x' * 70000
        emitted = cleaner.feed(large)
        self.assertGreater(len(emitted), 65536)
        self.assertLessEqual(len(cleaner.buf), 3)
        suffix = b'"}\n\n'
        done = b'data: {"type":"response.function_call_arguments.done","arguments":"{\\"session_id\\":\\"\\"}"}\n\n'
        final = cleaner.feed(suffix + done, final=True)
        self.assertTrue((emitted + final).startswith(large + suffix))
        self.assertIn(b'"arguments":"{}"', final)


if __name__ == '__main__':
    unittest.main(verbosity=2)
