"""Isolated, loopback-only tests. XCAPI_TEST_GATEWAY can select a source directory."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SOURCE = Path(os.environ.get("XCAPI_TEST_GATEWAY", Path(__file__).resolve().parents[1] / "gateway"))

# A cooperative stop in the test copy lets the real supervisor reap its own
# gateway in finally, including on Windows. The deadline also covers a lost test.
SUPERVISOR = """
import run, time, types, pathlib
deadline = time.monotonic() + 40
def sleep(seconds):
    if pathlib.Path('stop').exists() or time.monotonic() > deadline:
        raise SystemExit
    time.sleep(seconds)
run.time = types.SimpleNamespace(sleep=sleep, strftime=time.strftime)
run.main()
"""


class Listener(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps(self.server.answer).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class BridgeMigration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ("gateway.py", "config_watch.py", "run.py", "lifecycle.py"):
            shutil.copyfile(SOURCE / name, self.root / name)
        spec = importlib.util.spec_from_file_location("isolated_watch", self.root / "config_watch.py")
        self.watch = importlib.util.module_from_spec(spec)
        homes = dict.fromkeys(("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA"), temp.name)
        with patch.dict(os.environ, homes), patch.object(sys, "path", list(sys.path)), \
                patch.dict(sys.modules, {"magpie_discover": None}):
            spec.loader.exec_module(self.watch)
        self.procs = []

        def launch(command, **kwargs):
            self.assertEqual(command, [sys.executable, str(self.root / "run.py")])
            self.assertEqual(Path(kwargs["cwd"]), self.root)
            kwargs["env"].update(homes, XCAPI_GATEWAY_PORT=str(self.upstream))
            proc = subprocess.Popen([sys.executable, "-B", "-S", "-c", SUPERVISOR], **kwargs)
            self.procs.append(proc)
            return proc

        self.watch.subprocess = SimpleNamespace(Popen=launch, DEVNULL=subprocess.DEVNULL)
        self.upstream = self.listener().server_port
        self.watch.discover_magpie = lambda: {"port": self.upstream, "host": "127.0.0.1"}
        self.config = str(self.root / "gateway_config.json")
        self.state = str(self.root / "bridge_state.json")
        self.log = str(self.root / "watch.log")
        self.client = self.root / "client.txt"
        self.args = SimpleNamespace(state=self.state, files=[str(self.client)], old=None, new=None)
        self.addCleanup(self.stop)

    def stop(self):
        marker = self.root / "stop"
        marker.touch()
        for proc in self.procs:
            self.assertEqual(proc.wait(timeout=10), 0)
        self.procs.clear()
        marker.unlink()

    def listener(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Listener)
        server.answer = {"ok": True}
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return server

    def prepare(self, port, **extra):
        self.watch.write_json(self.config, dict(listen_port=port, up_port=self.upstream,
                                               up_host="127.0.0.1", up_scheme="http", unit_limit=71))
        self.watch.write_json(self.state, dict(bridge_port=port, magpie_port=self.upstream, **extra))
        self.client.write_text("http://127.0.0.1:%d/v1" % port, encoding="utf-8")

    def once(self):
        self.watch.run_once(self.args, self.log)
        return self.watch.read_json(self.state)

    def check_ready(self):
        state = self.once()
        config = self.watch.read_json(self.config)
        port = state["bridge_port"]
        self.assertTrue(state["bridge_ready"], state)
        self.assertEqual(config["listen_port"], port)
        self.assertEqual(config["unit_limit"], 71)
        self.assertEqual(config["up_port"], self.upstream)
        self.assertTrue(self.watch.gateway_health(port, config))
        self.assertIn("http://127.0.0.1:%d/v1" % port, self.client.read_text())
        return port

    def test_collision_live_reload_and_relaunch(self):
        foreign = self.listener()
        self.prepare(foreign.server_port)
        first = self.check_ready()
        self.assertNotEqual(first, foreign.server_port)
        self.assertTrue(self.watch.port_busy(foreign.server_port))
        self.assertEqual(len(self.procs), 1)
        # Discovery reports Magpie on the previous bridge address.
        self.upstream = first
        second = self.check_ready()
        self.assertNotEqual(first, second)
        self.assertFalse(self.watch.port_busy(first))
        self.assertEqual(len(self.procs), 1)
        self.assertIsNone(self.procs[0].poll())
        # A new Magpie address alone must not cause a bridge restart.
        self.upstream = self.listener().server_port
        self.assertEqual(self.check_ready(), second)
        self.stop()
        self.assertFalse(self.watch.port_busy(second))
        self.assertNotEqual(self.check_ready(), second)
        self.assertEqual(len(self.procs), 1)

    def test_failed_health_keeps_client_until_recovery(self):
        foreign = self.listener()
        port = foreign.server_port
        foreign.answer.update(service="xcapi-gateway", port=port, up_port=port)
        self.prepare(port, auto_start=False, fixed_upstream=True)
        self.watch.discover_magpie = lambda: self.fail("fixed upstream must bypass discovery")
        original = self.client.read_bytes()
        state = self.once()
        self.assertFalse(state["bridge_ready"])
        self.assertNotEqual(state["bridge_port"], port)
        self.assertEqual(original, self.client.read_bytes())
        self.assertFalse(Path(str(self.client) + ".bak-gw").exists())
        self.assertEqual(self.procs, [])
        self.watch.write_json(self.state, dict(state, auto_start=True))
        self.assertEqual(self.check_ready(), state["bridge_port"])

    def test_newer_state_wins_during_startup(self):
        self.prepare(self.upstream)
        original = self.client.read_bytes()
        new_state = dict(self.watch.read_json(self.state), auto_start=False)

        def update_during_launch(*args):
            self.watch.write_json(self.state, new_state)

        with patch.object(self.watch, "ensure_supervisor", update_during_launch), \
                patch.object(self.watch, "gateway_health", side_effect=[False, True]):
            self.assertEqual(self.once(), new_state)
        self.assertEqual(original, self.client.read_bytes())

    def test_main_port_protected_and_public_route_health_gated(self):
        main = self.listener()
        port = main.server_port
        path = str(self.root / "main.json")
        self.watch.write_json(path, dict(listen_port=port, up_port=self.upstream))
        self.prepare(self.upstream, main_port=port, main_config=path,
                     known_bridge_ports=[port], known_magpie_ports=[port])
        with self.client.open("a", encoding="utf-8") as f:
            f.write("\nhttp://localhost:%d/v1\nhttps://api.xingchiapi.com/v1" % port)
        self.check_ready()
        self.assertIn("http://localhost:%d/v1" % port, self.client.read_text())
        self.assertIn("https://api.xingchiapi.com/v1", self.client.read_text())
        main.answer.update(service="xcapi-gateway", port=port, up_port=self.upstream)
        self.check_ready()
        self.assertTrue(self.client.read_text().endswith("http://127.0.0.1:%d/v1" % port))


if __name__ == "__main__":
    unittest.main()
