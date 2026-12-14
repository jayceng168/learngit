#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Supervise our own gateway child. The bridge watcher owns port allocation."""
import json
import os
import signal
import subprocess
import sys
import time
import lifecycle

HERE = os.path.dirname(os.path.abspath(__file__))
GW = os.path.join(HERE, "gateway.py")
LOG = os.path.join(HERE, "gateway.log")
CONF = os.path.abspath(os.environ.get("XCAPI_GATEWAY_CONFIG") or os.path.join(HERE, "gateway_config.json"))
LOCK = os.path.join(HERE, "supervisor.lock")
STOP = os.path.join(HERE, lifecycle.STOP_FILE)
STATE = os.path.join(HERE, lifecycle.STATE_FILE)
SHUTDOWN = False


def listen_port():
    """Do not restart on a transiently incomplete config or a stale env override."""
    try:
        with open(CONF, encoding="utf-8-sig") as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            return None
        port = int(cfg.get("listen_port") or os.environ.get("XCAPI_GATEWAY_PORT", "3455"))
        return port if 0 < port < 65536 else None
    except (OSError, TypeError, ValueError):
        return None


def log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("[supervisor %s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    except OSError:
        pass


def acquire_lock():
    """Serialize watcher/Startup/plugin launches even before the child binds."""
    return lifecycle.acquire_lock(HERE)


def port_busy(port):
    return lifecycle.port_busy(port)


def stop_child(child, port, timeout=10):
    """Cooperate even during supervisor shutdown; an old child is left alive."""
    if child is not None and child.poll() is None:
        accepted, detail = lifecycle.request_drain(HERE, port, child.pid)
        if not accepted:
            log("shutdown pending/needs-manual: %s; child left alive" % detail)
            return False
        try:
            child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            log("shutdown pending: child is still draining; child left alive")
            return False
    return True


def request_shutdown(*_):
    global SHUTDOWN
    SHUTDOWN = True


def main():
    lock = acquire_lock()
    if lock is None:
        return
    log("supervisor start (pid %d)" % os.getpid())
    child = None
    port = None
    run_hash = lifecycle.code_hash(__file__)
    lifecycle_hash = lifecycle.code_hash(lifecycle.__file__)

    def state(status, detail=""):
        lifecycle.write_json(STATE, dict(protocol=lifecycle.PROTOCOL, pid=os.getpid(),
            gateway_pid=child.pid if child else None, port=port, run_sha256=run_hash,
            status=status, detail=detail, updated_at=lifecycle.time.time()))

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, request_shutdown)
        while True:
            if SHUTDOWN or os.path.exists(STOP):
                return
            port = listen_port()
            if port is None:
                state("waiting-config")
                time.sleep(0.5)
                continue
            if port_busy(port):
                log("port %d already in use; supervisor exits" % port)
                return
            # gateway.py gives the environment priority. Pin it to this launch's
            # exact config snapshot, not an inherited port from the previous run.
            env = dict(os.environ, XCAPI_GATEWAY_CONFIG=CONF, XCAPI_GATEWAY_PORT=str(port))
            try:
                with open(LOG, "a", encoding="utf-8") as f:
                    child = subprocess.Popen([sys.executable, GW], cwd=HERE, env=env, stdout=f, stderr=f)
                log("gateway.py started pid=%d port=%d" % (child.pid, port))
                gateway_hash = lifecycle.code_hash(GW)
                drain_requested = False
                exit_supervisor = False
                detail = ""
                while child.poll() is None:
                    state("draining" if drain_requested else ("needs-manual" if detail else "running"), detail)
                    time.sleep(0.3)
                    next_port = listen_port()
                    exit_supervisor = SHUTDOWN or os.path.exists(STOP) or \
                        lifecycle.code_hash(__file__) != run_hash or \
                        lifecycle.code_hash(lifecycle.__file__) != lifecycle_hash
                    changed = (next_port and next_port != port) or lifecycle.code_hash(GW) != gateway_hash
                    if (exit_supervisor or changed) and not drain_requested:
                        accepted, detail = lifecycle.request_drain(HERE, port, child.pid)
                        if accepted:
                            drain_requested = True
                            log("cooperative reload/shutdown: %s" % detail)
                        else:
                            state("needs-manual", detail)
                            log("reload pending/needs-manual: %s" % detail)
                            time.sleep(2)
                log("gateway.py exited rc=%s" % child.returncode)
                child = None
                if exit_supervisor:
                    return
                if not drain_requested:
                    time.sleep(2)
            except OSError as exc:
                log("supervisor error: %r; retry in 2s" % (exc,))
                if child is not None and child.poll() is None:
                    # Preserve ownership and await the cooperative child rather
                    # than spawning another copy after an observation failure.
                    if not stop_child(child, port):
                        return
                    child = None
                time.sleep(2)
    finally:
        stop_child(child, port)
        try:
            if lifecycle.read_json(STATE).get("pid") == os.getpid():
                os.unlink(STATE)
        except OSError:
            pass
        lock.close()


if __name__ == "__main__":
    main()
