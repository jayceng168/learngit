"""All lifecycle tests use temporary installations and OS-selected ports."""
import concurrent.futures
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from unittest.mock import patch

SOURCE = Path(os.environ.get("XCAPI_TEST_GATEWAY", Path(__file__).resolve().parents[1] / "gateway"))
spec = importlib.util.spec_from_file_location("tested_lifecycle", SOURCE / "lifecycle.py")
life = importlib.util.module_from_spec(spec)
spec.loader.exec_module(life)

GATEWAY = r'''
import hashlib, json, os, pathlib, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
root = pathlib.Path(__file__).resolve().parent
cfg = json.loads(pathlib.Path(os.environ['XCAPI_GATEWAY_CONFIG']).read_text())
port = int(os.environ['XCAPI_GATEWAY_PORT'])
token = 'isolated-test-token'
(root / 'control.token').write_text(token)
code_hash = hashlib.sha256(pathlib.Path(__file__).read_bytes()).hexdigest()
active = 0
draining = False
lock = threading.Lock()
class Handler(BaseHTTPRequestHandler):
    def send_json(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        global active
        if self.path == '/healthz':
            self.send_json(200, dict(ok=True, service=cfg.get('service', 'xcapi-gateway'), pid=os.getpid(),
                code_sha256=code_hash, active_requests=active, draining=draining,
                capabilities=[] if cfg.get('legacy') else ['drain-v1']))
        elif self.path == '/hold':
            with lock:
                if draining:
                    self.send_json(503, dict(error='draining'))
                    return
                active += 1
            try:
                while not (root / 'release').exists() and not (root / 'exit').exists():
                    time.sleep(.02)
                self.send_json(200, dict(complete=True))
            finally:
                with lock: active -= 1
        else: self.send_json(404, {})
    def do_POST(self):
        global draining
        if self.headers.get('X-Xcapi-Control') != token:
            self.send_json(403, {})
            return
        if cfg.get('legacy'):
            self.send_json(404, {})
            return
        draining = True
        self.send_json(200, dict(ok=True, draining=True))
    def log_message(self, *args): pass
server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
server.timeout = .05
while not (root / 'exit').exists() and not (draining and active == 0):
    server.handle_request()
server.server_close()
'''


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def until(check, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(.03)
    raise AssertionError("condition did not become true")


class Lifecycle(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ("run.py", "lifecycle.py"):
            shutil.copyfile(SOURCE / name, self.root / name)
        (self.root / "gateway.py").write_text(GATEWAY, encoding="utf-8")
        self.port = free_port()
        self.config = dict(listen_port=self.port, unit_limit=83, up_scheme="http", up_host="127.0.0.1", up_port=9)
        life.write_json(self.root / "gateway_config.json", self.config)
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        self.addCleanup(self.pool.shutdown)
        self.procs = []
        popen = subprocess.Popen

        def tracked_launch(*args, **kwargs):
            proc = popen(*args, **kwargs)
            command = args[0] if args else kwargs.get("args", [])
            if command and os.path.normcase(str(command[0])) == os.path.normcase(sys.executable):
                self.procs.append(proc)
            return proc

        patcher = patch.object(life.subprocess, "Popen", side_effect=tracked_launch)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.cleanup_processes)

    def cleanup_processes(self):
        # Even failure cleanup is cooperative. The fake gateway has a bounded
        # local test-only exit marker; no shared PID or port is ever touched.
        (self.root / "exit").touch()
        (self.root / "release").touch()
        life.write_json(self.root / life.STOP_FILE, dict(action="stop"))
        until(lambda: not life.supervisor_running(self.root), timeout=12)
        for proc in self.procs:
            self.assertEqual(proc.wait(timeout=12), 0)

    def start(self):
        started = life.start(self.root, 8)
        self.assertTrue(started["success"], started)
        self.assertEqual(started["health"]["code_sha256"], life.code_hash(self.root / "gateway.py"))
        return started["health"]["pid"]

    def hold(self):
        def request():
            with urllib.request.urlopen("http://127.0.0.1:%d/hold" % self.port, timeout=12) as response:
                return json.loads(response.read())
        future = self.pool.submit(request)
        until(lambda: (life.health(self.port) or {}).get("active_requests") == 1)
        return future

    def standalone(self, **extra):
        """A real listener without any supervisor or lock file, like legacy installs."""
        life.write_json(self.root / "gateway_config.json", dict(self.config, **extra))
        env = dict(os.environ, XCAPI_GATEWAY_CONFIG=str(self.root / "gateway_config.json"),
                   XCAPI_GATEWAY_PORT=str(self.port))
        proc = subprocess.Popen([sys.executable, "-B", str(self.root / "gateway.py")],
                                cwd=str(self.root), env=env)
        until(lambda: life.port_busy(self.port))
        self.assertFalse((self.root / "supervisor.lock").exists())
        return proc

    def directory_bytes(self):
        return {str(path.relative_to(self.root)): path.read_bytes()
                for path in self.root.rglob("*") if path.is_file()}

    def test_standalone_legacy_preflight_preserves_entire_directory_and_barrier(self):
        proc = self.standalone(legacy=True)
        for existing_barrier in (False, True):
            with self.subTest(existing_barrier=existing_barrier):
                if existing_barrier:
                    (self.root / life.STOP_FILE).write_bytes(b'{"action":"existing-user-stop","sentinel":71}')
                before = self.directory_bytes()
                stopped = life.stop(self.root, .1)
                self.assertEqual(stopped["status"], "needs-manual", stopped)
                self.assertEqual(self.directory_bytes(), before)
                self.assertEqual(life.health(self.port)["pid"], proc.pid)
                self.assertFalse(life.health(self.port)["draining"])

    def test_standalone_unknown_listener_preflight_leaves_directory_unchanged(self):
        proc = self.standalone(service="foreign-service")
        before = self.directory_bytes()
        stopped = life.stop(self.root, .1)
        self.assertEqual(stopped["status"], "needs-manual", stopped)
        self.assertEqual(self.directory_bytes(), before)
        self.assertIsNone(proc.poll())
        self.assertTrue(life.port_busy(self.port))

    def test_standalone_missing_empty_or_wrong_token_never_changes_barrier(self):
        proc = self.standalone()
        token_path = self.root / "control.token"
        barrier = self.root / life.STOP_FILE
        for token in (None, "", "incorrect"):
            for existing_barrier in (False, True):
                with self.subTest(token=token, existing_barrier=existing_barrier):
                    if token is None:
                        token_path.unlink(missing_ok=True)
                    else:
                        token_path.write_text(token, encoding="utf-8")
                    if existing_barrier:
                        barrier.write_bytes(b'{"action":"existing-user-stop","sentinel":83}')
                    else:
                        barrier.unlink(missing_ok=True)
                    before = self.directory_bytes()
                    stopped = life.stop(self.root, .1)
                    self.assertEqual(stopped["status"], "needs-manual", stopped)
                    self.assertEqual(self.directory_bytes(), before)
                    current = life.health(self.port)
                    self.assertEqual(current["pid"], proc.pid)
                    self.assertFalse(current["draining"])

    def test_standalone_authenticated_drain_sets_barrier_and_preserves_request(self):
        proc = self.standalone()
        held = self.hold()
        stopped = life.stop(self.root, .2)
        self.assertEqual(stopped["status"], "pending", stopped)
        self.assertTrue((self.root / life.STOP_FILE).is_file())
        self.assertTrue(life.health(self.port)["draining"])
        self.assertEqual(life.health(self.port)["pid"], proc.pid)
        (self.root / "release").touch()
        self.assertEqual(held.result(timeout=3), dict(complete=True))
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertTrue(life.stop(self.root, 3)["success"])

    def test_stop_waits_for_active_request_and_blocks_resurrection(self):
        pid = self.start()
        held = self.hold()
        stopped = life.stop(self.root, .35)
        self.assertEqual(stopped["status"], "pending", stopped)
        current = life.health(self.port)
        self.assertEqual(current["pid"], pid)
        self.assertTrue(current["draining"])
        self.assertEqual(life.start(self.root, .1)["status"], "pending")
        (self.root / "release").touch()
        self.assertEqual(held.result(timeout=3), dict(complete=True))
        self.assertTrue(life.stop(self.root, 5)["success"])
        self.assertFalse(life.port_busy(self.port))
        self.assertNotEqual(self.start(), pid)

    def test_gateway_code_change_preserves_request_then_restarts(self):
        pid = self.start()
        held = self.hold()
        with (self.root / "gateway.py").open("a", encoding="utf-8") as handle:
            handle.write("\n# updated gateway code\n")
        until(lambda: (life.health(self.port) or {}).get("draining"))
        self.assertEqual(life.health(self.port)["pid"], pid)
        (self.root / "release").touch()
        self.assertEqual(held.result(timeout=3), dict(complete=True))
        current = until(lambda: (lambda h: h if h and h["pid"] != pid else None)(life.health(self.port)))
        self.assertEqual(current["code_sha256"], life.code_hash(self.root / "gateway.py"))

    def test_port_change_waits_for_request(self):
        pid = self.start()
        held = self.hold()
        target = free_port()
        life.write_json(self.root / "gateway_config.json", dict(self.config, listen_port=target))
        until(lambda: (life.health(self.port) or {}).get("draining"))
        self.assertFalse(life.port_busy(target))
        (self.root / "release").touch()
        self.assertEqual(held.result(timeout=3), dict(complete=True))
        current = until(lambda: life.health(target))
        self.assertNotEqual(current["pid"], pid)
        self.assertFalse(life.port_busy(self.port))

    def test_supervisor_code_update_drains_and_exits_without_hot_upgrade(self):
        self.start()
        held = self.hold()
        with (self.root / "run.py").open("a", encoding="utf-8") as handle:
            handle.write("\n# updated supervisor code\n")
        until(lambda: (life.health(self.port) or {}).get("draining"))
        (self.root / "release").touch()
        self.assertEqual(held.result(timeout=3), dict(complete=True))
        until(lambda: not life.supervisor_running(self.root))
        self.assertFalse(life.port_busy(self.port))
        self.start()

    def test_legacy_gateway_remains_alive_when_stop_is_pending(self):
        life.write_json(self.root / "gateway_config.json", dict(self.config, legacy=True))
        pid = self.start()
        stopped = life.stop(self.root, .4)
        self.assertEqual(stopped["status"], "pending", stopped)
        self.assertEqual(life.health(self.port)["pid"], pid)
        self.assertFalse(life.health(self.port)["draining"])

    def test_unknown_supervisor_is_not_signalled_or_overwritten(self):
        with patch.object(life, "supervisor_running", return_value=True), \
                patch.object(life, "safe_state", return_value=None), \
                patch.object(life, "request_drain") as drain:
            stopped = life.stop(self.root, .1)
        self.assertEqual(stopped["status"], "needs-manual")
        drain.assert_not_called()
        self.assertFalse((self.root / life.STOP_FILE).exists())

    def test_empty_destination_never_probes_the_shared_default_port(self):
        empty = self.root / "new-install"
        with patch.object(life, "port_busy", side_effect=AssertionError("must not probe any shared port")), \
                patch.object(life, "request_drain") as drain:
            stopped = life.stop(empty, .1)
        self.assertTrue(stopped["success"], stopped)
        drain.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows installation scripts")
    def test_install_and_manage_report_legacy_pending_without_overwriting(self):
        before = {name: (self.root / name).read_bytes() for name in ("gateway.py", "run.py", "gateway_config.json")}
        handle = life.acquire_lock(self.root)
        self.assertIsNotNone(handle)
        try:
            install = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", str(SOURCE / "install.ps1"), "-Dsh", "-Dest", str(self.root)],
                capture_output=True, timeout=15)
            self.assertEqual(install.returncode, 2, install.stdout.decode(errors="replace") + install.stderr.decode(errors="replace"))
            self.assertIn(b"needs-manual", install.stdout)
            manage = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", str(SOURCE / "manage.ps1"), "stop", "-Dest", str(self.root)],
                capture_output=True, timeout=15)
            self.assertEqual(manage.returncode, 2, manage.stdout.decode(errors="replace") + manage.stderr.decode(errors="replace"))
            self.assertIn(b"needs-manual", manage.stdout)
        finally:
            handle.close()
        for name, data in before.items():
            self.assertEqual((self.root / name).read_bytes(), data, name)

    def test_legacy_watcher_is_never_replaced_automatically(self):
        with patch.object(life, "watcher_running", return_value=True):
            stopped = life.stop_watcher(self.root, .1)
        self.assertEqual(stopped["status"], "needs-manual")
        self.assertFalse((self.root / "config_watch.control.json").exists())

    def test_watcher_stop_waits_for_process_exit_after_ack(self):
        watcher = self.root / "fake_watcher.py"
        watcher.write_text('''
import lifecycle as life, os, pathlib, time
root = pathlib.Path(__file__).resolve().parent
lock = life.acquire_lock(root, 'config_watch.lock')
life.write_json(root / 'bridge_state.json', dict(watcher_pid=os.getpid(), watcher_control_version=1))
while not (root / 'exit').exists():
    control = life.read_json(root / 'config_watch.control.json')
    if control.get('pid') == os.getpid() and control.get('command') == 'stop':
        life.write_json(root / 'bridge_state.json', dict(watcher_pid=os.getpid(), watcher_control_version=1,
            watcher_control_ack=control['request_id'], watcher_status='stopped'))
        lock.close()
        time.sleep(.25)
        break
    time.sleep(.02)
''', encoding="utf-8")
        proc = subprocess.Popen([sys.executable, "-B", str(watcher)], cwd=str(self.root))
        until(lambda: life.watcher_running(self.root))
        until(lambda: life.read_json(self.root / "bridge_state.json").get("watcher_pid") == proc.pid)
        stopped = life.stop_watcher(self.root, 4)
        self.assertTrue(stopped["success"], stopped)
        self.assertFalse(life.process_alive(proc.pid))
        self.assertEqual(proc.wait(timeout=2), 0)

    def test_drain_requires_matching_child_and_token(self):
        pid = self.start()
        accepted, _ = life.request_drain(self.root, self.port, pid + 1)
        self.assertFalse(accepted)
        (self.root / "control.token").write_text("incorrect", encoding="utf-8")
        accepted, _ = life.request_drain(self.root, self.port, pid)
        self.assertFalse(accepted)
        self.assertFalse(life.health(self.port)["draining"])


if __name__ == "__main__":
    unittest.main()
