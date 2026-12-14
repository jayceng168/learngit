#!/usr/bin/env python3
"""Cooperative, loopback-only gateway control. Never terminates a process.

Exit code 2 means pending/needs-manual; callers must not overwrite an active
installation or declare a restart complete in that case.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

PROTOCOL = "supervisor-v1"
STOP_FILE = "supervisor_stop.json"
STATE_FILE = "supervisor_state.json"


def read_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path, data):
    path = Path(path)
    tmp = path.with_name(path.name + ".%s.tmp" % os.getpid())
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def code_hash(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def acquire_lock(root, name="supervisor.lock"):
    handle = open(Path(root) / name, "a+b")
    try:
        if os.fstat(handle.fileno()).st_size == 0:
            handle.write(b" ")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError:
        handle.close()
        return None


def supervisor_running(root):
    # A probe must not create files in a legacy installation. All managed
    # supervisors create their lock before starting a gateway child.
    if not (Path(root) / "supervisor.lock").exists():
        return False
    handle = acquire_lock(root)
    if handle is None:
        return True
    handle.close()
    return False


def port_busy(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.25)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def health(port):
    try:
        request = urllib.request.Request("http://127.0.0.1:%d/healthz" % port)
        # A local control request must never follow a redirect or use a proxy.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(request, timeout=1) as response:
            result = json.loads(response.read(65536))
        if isinstance(result, dict) and result.get("ok") is True and result.get("service") == "xcapi-gateway":
            return result
    except (OSError, ValueError, urllib.error.URLError):
        pass
    return None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_drain(root, port, expected_pid=None):
    current = health(port)
    if not current:
        return False, "gateway health unavailable or listener is not xcapi-gateway"
    if expected_pid is not None and current.get("pid") != expected_pid:
        return False, "gateway pid does not match the owned child"
    if "drain-v1" not in current.get("capabilities", []):
        return False, "legacy gateway does not support drain-v1; needs-manual"
    try:
        token = (Path(root) / "control.token").read_text(encoding="utf-8").strip()
        if not token:
            return False, "control.token is empty; needs-manual"
        request = urllib.request.Request(
            "http://127.0.0.1:%d/__gateway/drain" % port, data=b"{}", method="POST",
            headers={"X-Xcapi-Control": token, "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(request, timeout=2) as response:
            if response.status not in (200, 202):
                return False, "drain was not accepted"
        return True, "draining"
    except (OSError, ValueError, urllib.error.URLError) as exc:
        return False, "drain unavailable: %s" % exc


def result(status, message, **extra):
    return dict(success=status in ("stopped", "started", "already-running", "idle"),
                status=status, message=message, **extra)


def configured_port(root):
    config = read_json(Path(root) / "gateway_config.json")
    if not config:
        return None
    try:
        port = int(config.get("listen_port", 3455))
        return port if 0 < port < 65536 else None
    except (TypeError, ValueError):
        return None


def safe_state(root):
    state = read_json(Path(root) / STATE_FILE)
    try:
        if state.get("protocol") == PROTOCOL and 0 <= time.time() - state.get("updated_at", 0) < 10:
            return state
    except TypeError:
        pass
    return None


def process_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87  # inaccessible is not proof of exit
        try:
            code = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)  # POSIX signal 0 only probes existence; never terminates.
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def watcher_running(root):
    if not (Path(root) / "config_watch.lock").exists():
        return False
    handle = acquire_lock(root, "config_watch.lock")
    if handle is None:
        return True
    handle.close()
    return False


def stop_watcher(root, timeout=30):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    state = read_json(root / "bridge_state.json")
    pid = state.get("watcher_pid")
    if not watcher_running(root):
        # The watcher releases its lock just before returning from main. Its
        # process can still own the working directory during that short gap.
        if state.get("watcher_control_version") == 1 and state.get("watcher_status") in ("stopping", "stopped"):
            deadline = time.monotonic() + timeout
            while process_alive(pid):
                if time.monotonic() >= deadline:
                    return result("pending", "watcher acknowledged stop but its process has not exited", watcher_pid=pid)
                time.sleep(.1)
        return result("stopped", "no watcher holds the installation lock")
    if state.get("watcher_control_version") != 1 or not isinstance(pid, int) or pid <= 0:
        return result("needs-manual", "legacy/unrecognized watcher is running; cannot safely replace its code")
    request_id = uuid.uuid4().hex
    write_json(root / "config_watch.control.json", dict(command="stop", request_id=request_id, pid=pid))
    deadline = time.monotonic() + timeout
    while watcher_running(root) or process_alive(pid):
        if time.monotonic() >= deadline:
            return result("pending", "watcher stop requested; waiting for its process to exit", watcher_pid=pid)
        time.sleep(.1)
    return result("stopped", "watcher cooperatively exited", watcher_pid=pid)


def stop(root, timeout=30):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    port = configured_port(root)
    state = safe_state(root)
    running = supervisor_running(root)
    if running and state is None:
        return result("needs-manual", "legacy/unrecognized supervisor is running; leave it and its files intact")
    if running:
        port = state.get("port") or port
    owned_pids = [state.get("pid"), state.get("gateway_pid")] if running else []
    if not running and port and port_busy(port):
        current = health(port)
        if current:
            owned_pids.append(current.get("pid"))
        accepted, message = request_drain(root, port)
        if not accepted:
            return result("needs-manual", message, port=port)
    # An independent listener must accept the authenticated drain before we
    # create or replace any stop barrier. Legacy/unknown listeners and bad or
    # missing tokens therefore leave the installation unchanged. For our own
    # supervised child the barrier still precedes the supervisor's drain, so
    # the supervisor cannot restart that child during an update/uninstall.
    write_json(root / STOP_FILE, dict(requested_at=time.time(), action="stop"))
    deadline = time.monotonic() + timeout
    while True:
        if not supervisor_running(root) and (not port or not port_busy(port)) and \
                not any(process_alive(pid) for pid in owned_pids):
            return result("stopped", "gateway drained and supervisor stopped", port=port)
        if time.monotonic() >= deadline:
            latest = read_json(root / STATE_FILE)
            return result("pending", latest.get("detail") or "waiting for active requests to drain; retry later",
                          port=port, state=latest)
        time.sleep(0.1)


def start(root, timeout=10):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    port = configured_port(root)
    if port is None or not (root / "run.py").is_file():
        return result("needs-manual", "gateway configuration or run.py is missing/invalid")
    if supervisor_running(root):
        if (root / STOP_FILE).exists():
            return result("pending", "a stop/drain is still in progress; retry after it completes")
        state = safe_state(root)
        current = health(port)
        if state and current and current.get("pid") == state.get("gateway_pid") and \
                current.get("code_sha256") == code_hash(root / "gateway.py") and \
                state.get("run_sha256") == code_hash(root / "run.py") and not current.get("draining"):
            return result("already-running", "managed gateway is already running", port=port, health=current)
        return result("needs-manual", "existing supervisor has not reached managed readiness")
    if port_busy(port):
        return result("needs-manual", "port is occupied; no process was stopped", port=port)
    try:
        (root / STOP_FILE).unlink()
    except FileNotFoundError:
        pass
    env = dict(os.environ, XCAPI_GATEWAY_CONFIG=str(root / "gateway_config.json"))
    kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    child = subprocess.Popen([sys.executable, str(root / "run.py")], cwd=str(root), env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)
    deadline = time.monotonic() + timeout
    desired = code_hash(root / "gateway.py")
    while True:
        current = health(port)
        state = safe_state(root)
        if current and state and current.get("pid") == state.get("gateway_pid") and \
                current.get("code_sha256") == desired and not current.get("draining"):
            return result("started", "managed gateway is ready", port=port, health=current)
        if child.poll() is not None or time.monotonic() >= deadline:
            return result("pending", "gateway is not ready; inspect gateway.log (no process was killed)", port=port)
        time.sleep(0.1)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "start", "stop", "stop-watcher", "restart", "prepare-update"))
    parser.add_argument("--dest", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--timeout", type=float, default=30)
    args = parser.parse_args(argv)
    root = args.dest.resolve()
    if args.action == "status":
        port = configured_port(root)
        data = result("idle", "lifecycle status", port=port, state=read_json(root / STATE_FILE),
                      health=health(port) if port else None, stop_requested=(root / STOP_FILE).exists())
    elif args.action == "start":
        data = start(root, args.timeout)
    elif args.action == "stop-watcher":
        data = stop_watcher(root, args.timeout)
    else:
        data = stop_watcher(root, args.timeout) if args.action == "prepare-update" else None
        if data is None or data["success"]:
            data = stop(root, args.timeout)
        if args.action == "restart" and data["success"]:
            data = start(root, args.timeout)
    print(json.dumps(data, ensure_ascii=True))
    return 0 if data["success"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
