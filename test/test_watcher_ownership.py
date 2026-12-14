"""Ownership/route tests: temporary files and mocked health, no shared services."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SOURCE = Path(os.environ.get("XCAPI_TEST_GATEWAY", Path(__file__).resolve().parents[1] / "gateway"))


class WatcherOwnership(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        spec = importlib.util.spec_from_file_location("ownership_watch", SOURCE / "config_watch.py")
        self.watch = importlib.util.module_from_spec(spec)
        with patch.object(sys, "path", list(sys.path)), patch.dict(sys.modules, {"magpie_discover": None}):
            spec.loader.exec_module(self.watch)
        self.state_path = str(self.root / "bridge_state.json")
        self.log_path = str(self.root / "watch.log")
        self.args = SimpleNamespace(state=self.state_path, files=[str(self.root / "*.txt")], old=None, new=None)
        self.state = {"bridge_ready": True, "bridge_port": 42001, "magpie_port": 41001,
                      "main_port": 43001, "known_bridge_ports": [42000], "known_magpie_ports": [41000]}
        self.write_state(self.state)

        def sync(*_):
            state = self.watch.read_json(self.state_path)
            state.update(self.state)
            self.watch.write_json(self.state_path, state)
            return state

        self.sync = patch.object(self.watch, "state_sync", side_effect=sync)
        self.sync.start()
        self.addCleanup(self.sync.stop)
        self.health = patch.object(self.watch, "main_gateway_healthy", return_value=True)
        self.health.start()
        self.addCleanup(self.health.stop)

    def write_state(self, state):
        self.watch.write_json(self.state_path, state)

    def once(self):
        return self.watch.run_once(self.args, self.log_path)

    def client(self, name="client.txt", data=b'url=http://127.0.0.1:41001/v1\r\n'):
        path = self.root / name
        path.write_bytes(data)
        return path

    def key(self, path):
        return os.path.normcase(os.path.abspath(str(path)))

    def test_external_native_restore_twice_stays_native_other_files_continue(self):
        path = self.client()
        original = path.read_bytes()
        self.assertEqual(self.once(), 1)
        backup = Path(str(path) + ".bak-gw")
        receipt = Path(str(backup) + ".sha256")
        first_receipt = receipt.read_bytes()
        self.assertEqual(backup.read_bytes(), original)
        self.assertIn(b":42001/v1", path.read_bytes())
        for _ in range(2):
            path.write_bytes(original)  # Magpie's periodic native URL restore
            self.assertEqual(self.once(), 0)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(backup.read_bytes(), original)
            self.assertEqual(receipt.read_bytes(), first_receipt)
        state = self.watch.read_json(self.state_path)
        self.assertEqual(len(state["route_conflicts"]), 1)
        self.assertEqual(state["route_conflicts"][0]["path"], self.key(path))
        other = self.client("other.txt")
        self.assertEqual(self.once(), 1)
        self.assertIn(b":42001/v1", other.read_bytes())
        self.assertEqual(path.read_bytes(), original)

    def test_user_edit_detected_even_without_rewrite_candidate(self):
        path = self.client()
        self.once()
        edited = path.read_bytes() + b"user_setting=true\r\n"
        path.write_bytes(edited)
        self.assertEqual(self.once(), 0)
        self.assertEqual(path.read_bytes(), edited)
        self.assertEqual(len(self.watch.read_json(self.state_path)["route_conflicts"]), 1)
        self.state.update(bridge_port=42002, magpie_port=41002)
        self.assertEqual(self.once(), 0)
        self.assertEqual(path.read_bytes(), edited)

    def test_owned_migration_uses_file_receipt_not_global_history(self):
        path = self.client()
        original = path.read_bytes()
        self.once()
        unrelated = self.client("unrelated.txt", b"http://localhost:42000/v1 http://127.0.0.1:41000/v1")
        untouched = unrelated.read_bytes()
        # Installer has already switched state to the new endpoint before this pass.
        state = self.watch.read_json(self.state_path)
        state.update(bridge_port=42002, magpie_port=41002)
        self.write_state(state)
        self.state.update(bridge_port=42002, magpie_port=41002)
        self.assertEqual(self.once(), 1)
        self.assertIn(b":42002/v1", path.read_bytes())
        self.assertEqual(unrelated.read_bytes(), untouched)
        self.assertFalse(Path(str(unrelated) + ".bak-gw").exists())
        self.assertEqual(Path(str(path) + ".bak-gw").read_bytes(), original)
        owner = self.watch.read_json(self.state_path)["route_ownership"][self.key(path)]
        self.assertEqual(owner["bridge_port"], 42002)
        self.assertEqual(owner["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())

    def test_unhealthy_bridge_never_writes_or_claims(self):
        path = self.client()
        original = path.read_bytes()
        self.state["bridge_ready"] = False
        self.assertEqual(self.once(), 0)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(Path(str(path) + ".bak-gw").exists())
        self.assertNotIn("route_ownership", self.watch.read_json(self.state_path))

    def test_strict_url_authority_boundaries_and_bom_newlines(self):
        excluded = ["http://127.0.0.1:410010/v1", "http://127.0.0.1:41001@evil.example/v1",
                    "http://127.0.0.1:41001.example/v1", "http://127.0.0.1:41001-a/v1",
                    "http://127.0.0.1:41001:99/v1", "http://127.0.0.1:41001%40evil.example/v1",
                    "https://api.xingchiapi.com@evil.example/v1", "https://api.xingchiapi.com.evil/v1",
                    "https://api.xingchiapi.com:443/v1"]
        valid = ["http://127.0.0.1:41001/v1", "http://localhost:41001?key=x",
                 "https://api.xingchiapi.com/v1", "https://api.xingchiapi.com?key=x"]
        original = ("\ufeff" + "\r\n".join(excluded + valid) + "\r\n").encode("utf-8")
        path = self.client(data=original)
        self.assertEqual(self.once(), len(valid))
        updated = path.read_bytes().decode("utf-8")
        for url in excluded:
            self.assertIn(url, updated)
        self.assertIn("http://localhost:41001?key=x".replace("http://localhost:41001", "http://127.0.0.1:42001"), updated)
        self.assertTrue(path.read_bytes().startswith(b"\xef\xbb\xbf"))
        self.assertEqual(path.read_bytes().count(b"\r\n"), len(excluded + valid))

    def test_main_route_is_separate_and_health_gated(self):
        self.state["known_bridge_ports"] = [43001]
        self.state["known_magpie_ports"] = [43001]
        path = self.client(data=b"http://localhost:43001/v1 https://api.xingchiapi.com/v1")
        original = path.read_bytes()
        with patch.object(self.watch, "main_gateway_healthy", return_value=False):
            self.assertEqual(self.once(), 0)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.once(), 1)
        self.assertEqual(path.read_bytes(), b"http://localhost:43001/v1 http://127.0.0.1:43001/v1")
        # An old main port must not become a Magpie route after port migration.
        state = self.watch.read_json(self.state_path)
        state.update(main_port=43002, magpie_port=43001)
        self.write_state(state)
        self.state.update(main_port=43002, magpie_port=43001)
        self.assertEqual(self.once(), 2)
        self.assertNotIn(b":42001", path.read_bytes())

    def test_legacy_receipt_restored_baseline_remains_external_edit(self):
        path = self.client()
        original = path.read_bytes()
        self.once()
        # No new ownership state, as with a pre-upgrade installation.
        state = self.watch.read_json(self.state_path)
        state.pop("route_ownership", None)
        self.write_state(state)
        path.write_bytes(original)
        self.assertEqual(self.once(), 0)
        self.assertEqual(path.read_bytes(), original)
        self.assertIn("route_conflicts", self.watch.read_json(self.state_path))

    def test_backup_and_receipt_tampering_never_certifies_changes(self):
        path = self.client()
        self.once()
        receipt = Path(str(path) + ".bak-gw.sha256")
        receipt.write_bytes(b"modified")
        self.state.update(bridge_port=42002)
        current = path.read_bytes()
        self.assertEqual(self.once(), 0)
        self.assertEqual(path.read_bytes(), current)
        self.assertEqual(receipt.read_bytes(), b"modified")

    def test_supervisor_stop_barrier_prevents_state_sync_or_launch(self):
        self.client()
        barrier = self.root / "supervisor_stop.json"
        barrier.write_text("{}")
        with patch.object(self.watch, "state_sync", side_effect=AssertionError("must remain stopped")), \
                patch.object(self.watch.subprocess, "Popen", side_effect=AssertionError("must not launch")):
            self.assertEqual(self.once(), 0)
            self.watch.ensure_supervisor(str(self.root / "gateway_config.json"), self.log_path)
        self.assertTrue(barrier.exists())

    def test_stop_reload_control_ack_and_pid_target(self):
        control = str(self.root / "config_watch.control.json")
        for command in ("stop", "reload"):
            self.watch.write_json(control, {"command": command, "pid": 1234, "request_id": command})
            self.assertIsNone(self.watch.consume_control(control, self.state_path, pid=1235))
            self.assertTrue(Path(control).exists())
            self.assertEqual(self.watch.consume_control(control, self.state_path, pid=1234), command)
            self.assertFalse(Path(control).exists())
            state = self.watch.read_json(self.state_path)
            self.assertEqual(state["watcher_control_version"], 1)
            self.assertEqual(state["watcher_control_ack"], command)
            self.assertEqual(state["watcher_status"], "stopping" if command == "stop" else "reloading")
        self.watch.write_json(control, {"command": "kill", "pid": 1234})
        self.assertIsNone(self.watch.consume_control(control, self.state_path, pid=1234))
        self.assertTrue(Path(control).exists())

    def test_stop_control_exits_loop_and_releases_its_lock(self):
        control = str(self.root / "config_watch.control.json")
        self.watch.write_json(control, {"command": "stop", "pid": os.getpid(), "request_id": "loop-stop"})
        argv = [str(SOURCE / "config_watch.py"), "--state", self.state_path, "--log", self.log_path]
        with patch.object(sys, "argv", argv), \
                patch.object(self.watch, "run_once", side_effect=AssertionError("stop before route sync")):
            self.watch.main()
        state = self.watch.read_json(self.state_path)
        self.assertEqual(state["watcher_status"], "stopped")
        self.assertEqual(state["watcher_control_ack"], "loop-stop")
        lock = self.watch.acquire_single_instance(str(self.root / "config_watch.lock"))
        self.assertIsNotNone(lock)
        lock.close()

    def test_reload_releases_lock_before_exec_and_keeps_original_arguments(self):
        control = str(self.root / "config_watch.control.json")
        self.watch.write_json(control, {"command": "reload", "pid": os.getpid(), "request_id": "loop-reload"})
        argv = [str(SOURCE / "config_watch.py"), "--state", self.state_path, "--log", self.log_path]

        def exec_replacement(executable, command):
            lock = self.watch.acquire_single_instance(str(self.root / "config_watch.lock"))
            self.assertIsNotNone(lock, "replacement process must be able to take the watcher lock")
            lock.close()
            self.assertEqual(executable, sys.executable)
            self.assertEqual(command, [sys.executable, str(SOURCE / "config_watch.py")] + argv[1:])
            raise SystemExit(0)  # never replace this test runner

        with patch.object(sys, "argv", argv), patch.object(self.watch.os, "execv", side_effect=exec_replacement), \
                patch.object(self.watch, "run_once", side_effect=AssertionError("reload before route sync")):
            with self.assertRaises(SystemExit):
                self.watch.main()
        state = self.watch.read_json(self.state_path)
        self.assertEqual(state["watcher_status"], "reloading")
        self.assertEqual(state["watcher_control_ack"], "loop-reload")

    def test_invalid_utf8_external_edit_is_recorded_before_decode(self):
        path = self.client()
        self.once()
        path.write_bytes(b"\xff\xfeexternal-editor")
        self.assertEqual(self.once(), 0)
        self.assertEqual(path.read_bytes(), b"\xff\xfeexternal-editor")
        self.assertEqual(len(self.watch.read_json(self.state_path)["route_conflicts"]), 1)


if __name__ == "__main__":
    unittest.main()
