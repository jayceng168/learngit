# -*- coding: utf-8 -*-
"""Offline regression tests for xcapi-gateway transparent retry paths.

Covers:
  1. HTTP 200 SSE response.failed before any content -> full request retry.
  2. HTTP 200 SSE failure after content started -> must NOT retry (no duplicate output).
  3. HTTP 200 JSON error body before output -> full request retry.
  4. Normal HTTP 200 SSE -> prefix forwarded byte-for-byte, no extra request.
  5. HTTP 503 -> retry remains working.
  6. A retry sequence that never succeeds -> final 502 instead of a fake 200.
"""
import http.client
import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GW = ROOT / "gateway" / "gateway.py"
UP_PORT = 35111
GW_PORT = 35112
counts = {}

SSE_CREATED = (
    b"event: response.created\n"
    b'data: {"type":"response.created","response":{"id":"resp_x","status":"in_progress","output":[]}}\n\n'
    b"event: response.in_progress\n"
    b'data: {"type":"response.in_progress","response":{"id":"resp_x","status":"in_progress","output":[]}}\n\n'
)
SSE_FAILED = (
    b"event: response.failed\n"
    b'data: {"type":"response.failed","response":{"id":"resp_x","status":"failed","error":'
    b'{"code":"upstream_error","message":"Upstream service temporarily unavailable"}}}\n\n'
)


def sse_success(text="HELLO FROM RETRY"):
    return (
        SSE_CREATED
        + b"event: response.output_text.delta\n"
        + ('data: {"type":"response.output_text.delta","delta":"%s"}\n\n' % text).encode()
        + b"event: response.completed\n"
        + b'data: {"type":"response.completed","response":{"id":"resp_ok","status":"completed","output":[]}}\n\n'
    )


class FakeUpstream(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, status, ctype, body):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def do_POST(self):
        case = self.headers.get("X-Test-Case") or ""
        n = counts.get(case, 0) + 1
        counts[case] = n
        if case == "sse-fail-before":
            body = SSE_CREATED + SSE_FAILED if n == 1 else sse_success()
            return self._send(200, "text/event-stream", body)
        if case == "sse-fail-after":
            return self._send(200, "text/event-stream",
                              SSE_CREATED + b'event: response.output_text.delta\n'
                              b'data: {"type":"response.output_text.delta","delta":"PARTIAL"}\n\n'
                              + SSE_FAILED)
        if case == "sse-always-fail":
            return self._send(200, "text/event-stream", SSE_CREATED + SSE_FAILED)
        if case == "json-fail":
            if n == 1:
                body = json.dumps({"error": {"type": "upstream_error",
                                             "message": "Upstream service temporarily unavailable"}}).encode()
                return self._send(200, "application/json; charset=utf-8", body)
            body = json.dumps({"id": "resp_ok", "object": "response", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "JSON OK"}]}]}).encode()
            return self._send(200, "application/json; charset=utf-8", body)
        if case == "sse-ok":
            return self._send(200, "text/event-stream", sse_success("PLAIN OK"))
        if case == "http503":
            if n == 1:
                return self._send(503, "text/plain", b"busy")
            return self._send(200, "text/event-stream", sse_success("AFTER 503"))
        return self._send(500, "text/plain", b"unknown case")


def wait_port(port, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        s = socket.socket()
        s.settimeout(0.2)
        try:
            s.connect(("127.0.0.1", port))
            return True
        except Exception:
            time.sleep(0.1)
        finally:
            try:
                s.close()
            except Exception:
                pass
    return False


def request(case, stream=True):
    body = json.dumps({"model": "test-model", "input": "hi", "stream": stream}).encode()
    conn = http.client.HTTPConnection("127.0.0.1", GW_PORT, timeout=30)
    conn.request("POST", "/v1/responses", body=body,
                 headers={"Content-Type": "application/json", "Content-Length": str(len(body)),
                          "X-Test-Case": case})
    resp = conn.getresponse()
    data = resp.read()
    headers = dict((k.lower(), v) for k, v in resp.getheaders())
    conn.close()
    return resp.status, headers, data.decode("utf-8", "replace")


def main():
    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", UP_PORT), FakeUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    tmp = Path(tempfile.mkdtemp(prefix="xcapi-retry-all-"))
    cfg = tmp / "gateway_config.json"
    cfg.write_text(json.dumps({
        "listen_host": "127.0.0.1", "listen_port": GW_PORT,
        "up_host": "127.0.0.1", "up_port": UP_PORT, "up_scheme": "http",
        "retry_attempts": 3, "retry_backoff_ms": 50, "retry_max_wait_ms": 1000,
        "retry_status": [429, 500, 502, 503, 504, 520, 521, 522, 523, 524],
        "stream_retry_on_sse": True, "stream_retry_on_json": True,
        "stream_prebuffer_ms": 5000, "stream_prebuffer_bytes": 1048576, "enabled": True,
    }), encoding="utf-8")
    env = os.environ.copy()
    env["XCAPI_GATEWAY_CONFIG"] = str(cfg)
    proc = subprocess.Popen([sys.executable, str(GW)], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        if not wait_port(GW_PORT):
            raise RuntimeError("gateway did not listen")
        failures = []

        status, headers, text = request("sse-fail-before")
        print("sse-fail-before", status, headers.get("x-xcapi-retried"), "count", counts["sse-fail-before"])
        if not (status == 200 and "HELLO FROM RETRY" in text and "response.failed" not in text
                and counts["sse-fail-before"] == 2 and headers.get("x-xcapi-retried") == "1"):
            failures.append("sse-fail-before")

        status, headers, text = request("sse-fail-after")
        print("sse-fail-after", status, headers.get("x-xcapi-retried"), "count", counts["sse-fail-after"])
        if not (status == 200 and "PARTIAL" in text and "response.failed" in text
                and counts["sse-fail-after"] == 1 and not headers.get("x-xcapi-retried")):
            failures.append("sse-fail-after")

        status, headers, text = request("json-fail", stream=False)
        print("json-fail", status, headers.get("x-xcapi-retried"), "count", counts["json-fail"])
        if not (status == 200 and "JSON OK" in text and counts["json-fail"] == 2
                and headers.get("x-xcapi-retried") == "1"):
            failures.append("json-fail")

        status, headers, text = request("sse-ok")
        print("sse-ok", status, headers.get("x-xcapi-retried"), "count", counts["sse-ok"])
        if not (status == 200 and "PLAIN OK" in text and counts["sse-ok"] == 1
                and not headers.get("x-xcapi-retried")):
            failures.append("sse-ok")

        status, headers, text = request("http503")
        print("http503", status, headers.get("x-xcapi-retried"), "count", counts["http503"])
        if not (status == 200 and "AFTER 503" in text and counts["http503"] == 2
                and headers.get("x-xcapi-retried") == "1"):
            failures.append("http503")

        status, headers, text = request("sse-always-fail")
        print("sse-always-fail", status, headers.get("x-xcapi-retried"), "count", counts["sse-always-fail"])
        if not (status == 502 and "upstream_error" in text and counts["sse-always-fail"] == 3):
            failures.append("sse-always-fail")

        if failures:
            raise SystemExit("FAIL: " + ", ".join(failures))
        print("PASS: all retry paths behave correctly")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
        upstream.shutdown()


if __name__ == "__main__":
    main()
