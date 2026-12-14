"""Absolute deadline regressions using only socket pairs and in-memory handlers."""
import http.client
import io
import os
from email.message import Message
from pathlib import Path
import socket
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, os.environ.get('XCAPI_TEST_GATEWAY', str(Path(__file__).resolve().parents[1] / 'gateway')))
import gateway as gw


class Deadline(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(gw.DEFAULTS, enabled=False, cache_stats=False,
                        retry_attempts=1, retry_budget_ms=100,
                        retry_backoff_ms=0, stream_prebuffer_ms=1000,
                        clean_tool_args=False, up_scheme='http')
        for mock in (patch.object(gw, 'conf', return_value=self.cfg), patch.object(gw, 'log')):
            mock.start()
            self.addCleanup(mock.stop)

    def pair(self, serve):
        client, peer = socket.socketpair()
        client.settimeout(.5)
        peer.settimeout(1)
        conn = http.client.HTTPConnection('offline.invalid')
        conn.sock = client
        stopped = threading.Event()

        def run():
            try:
                peer.recv(65536)
                serve(peer, stopped)
            except (OSError, TimeoutError):
                pass

        worker = threading.Thread(target=run, daemon=True)
        worker.start()

        def cleanup():
            stopped.set()
            peer.close()
            conn.close()
            worker.join(1)
            self.assertFalse(worker.is_alive(), 'socket-pair worker did not stop')

        self.addCleanup(cleanup)
        return conn

    def forward(self, conn):
        handler = object.__new__(gw.H)
        handler.command = 'POST'
        handler.path = '/v1/responses'
        handler.headers = Message()
        handler.headers['Content-Length'] = '2'
        handler.rfile = io.BytesIO(b'{}')
        handler.wfile = io.BytesIO()
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        with patch.object(gw, 'up_conn', return_value=conn):
            handler._forward()
        return handler

    def test_main_budget_interrupts_detached_chunked_socket(self):
        detached = []

        def serve(peer, stopped):
            peer.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n'
                         b'Connection: close\r\nTransfer-Encoding: chunked\r\n\r\n')
            # Every byte arrives within the idle timeout, but completing the
            # chunk-size line would take over a second without an absolute timer.
            for byte in b'000000000000000000000000000000000000000000000000000000000000003A\r\n':
                peer.sendall(bytes([byte]))
                if stopped.wait(.02):
                    return

        conn = self.pair(serve)
        original = conn.getresponse

        def response():
            result = original()
            detached.append(conn.sock is None)
            return result

        conn.getresponse = response
        start = time.monotonic()
        handler = self.forward(conn)
        self.assertLess(time.monotonic() - start, .6)
        self.assertEqual(detached, [True])
        self.assertEqual(handler.send_response.call_args.args[0], 504)
        self.assertIn(b'upstream_timeout', handler.wfile.getvalue())

    def test_accepted_stream_survives_preoutput_deadline(self):
        def serve(peer, stopped):
            peer.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n'
                         b'Connection: close\r\nTransfer-Encoding: chunked\r\n\r\n')
            first = b'data: {"type":"response.output_text.delta","delta":"START"}\n\n'
            peer.sendall(b'%X\r\n%s\r\n' % (len(first), first))
            if stopped.wait(.2):
                return
            tail = b'data: {"type":"response.completed","response":{"output":[]}}\n\n'
            peer.sendall(b'%X\r\n%s\r\n0\r\n\r\n' % (len(tail), tail))

        conn = self.pair(serve)
        handler = self.forward(conn)
        self.assertEqual(handler.send_response.call_args.args[0], 200)
        body = handler.wfile.getvalue()
        self.assertIn(b'START', body)
        self.assertIn(b'response.completed', body)
        self.assertTrue(body.endswith(b'0\r\n\r\n'))

    def test_summary_budget_interrupts_slow_headers(self):
        def serve(peer, stopped):
            peer.sendall(b'HTTP/1.1 200 OK\r\nX-Slow: ')
            for _ in range(100):
                peer.sendall(b'x')
                if stopped.wait(.02):
                    return

        conn = self.pair(serve)
        start = time.monotonic()
        with patch.object(gw.http.client, 'HTTPConnection', return_value=conn) as create:
            result = gw.summarize_text('history', 600, 'offline', 'Bearer dummy',
                                       deadline=start + .1)
        self.assertIsNone(result)
        self.assertEqual(create.call_count, 1)
        self.assertLess(time.monotonic() - start, .6)

    def test_summary_budget_interrupts_detached_chunked_socket(self):
        def serve(peer, stopped):
            peer.sendall(b'HTTP/1.1 200 OK\r\nConnection: close\r\n'
                         b'Transfer-Encoding: chunked\r\n\r\n')
            for byte in b'0000000000000000000000000000000000000000000000000000000000000002\r\n':
                peer.sendall(bytes([byte]))
                if stopped.wait(.02):
                    return

        conn = self.pair(serve)
        start = time.monotonic()
        with patch.object(gw.http.client, 'HTTPConnection', return_value=conn):
            result = gw.summarize_text('history', 600, 'offline', 'Bearer dummy',
                                       deadline=start + .1)
        self.assertIsNone(result)
        self.assertLess(time.monotonic() - start, .6)

    def test_late_timer_callback_cannot_close_accepted_relay(self):
        class DeferredTimer:
            def __init__(self, delay, callback):
                self.callback = callback

            def start(self):
                pass

            def cancel(self):
                pass

        conn = Mock()
        sock = conn.sock
        with patch.object(gw.threading, 'Timer', DeferredTimer):
            guard = gw._DeadlineGuard(conn, time.monotonic() + 1)
            guard.track()
            guard.finish()
            # Simulate Timer.cancel() losing its race with a callback that has
            # already started and is about to acquire the ownership lock.
            guard._timer.callback()
            guard.cancel()
        sock.shutdown.assert_not_called()
        conn.close.assert_not_called()

    def test_expired_timer_never_transfers_socket_to_relay(self):
        conn = Mock()
        guard = gw._DeadlineGuard(conn, time.monotonic() + 1)
        try:
            guard._expire()
            with self.assertRaises(TimeoutError):
                guard.finish()
            conn.sock.shutdown.assert_called()
            # Only the request thread may mutate HTTPConnection's state.
            conn.close.assert_not_called()
        finally:
            guard.cancel()

    def test_post_read_deadline_rejects_late_complete_body(self):
        class LateBody(io.BytesIO):
            def read1(self, count):
                time.sleep(.03)
                return self.read(count)

        body = b'data: {"type":"response.output_text.delta","delta":"late"}\n\n'
        self.assertEqual(gw._read_sse_prefix(LateBody(body), 4096, .01),
                         (b'', 'upstream_timeout'))
        with self.assertRaises(TimeoutError):
            gw._read_deadline(LateBody(b'{}'), time.monotonic() + .01)


if __name__ == '__main__':
    unittest.main(verbosity=2)
