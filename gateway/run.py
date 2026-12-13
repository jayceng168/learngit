#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Supervise our own gateway child. The bridge watcher owns port allocation."""
import json
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
GW = os.path.join(HERE, "gateway.py")
LOG = os.path.join(HERE, "gateway.log")
CONF = os.path.abspath(os.environ.get("XCAPI_GATEWAY_CONFIG") or os.path.join(HERE, "gateway_config.json"))
LOCK = os.path.join(HERE, "supervisor.lock")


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
    handle = open(LOCK, "a+b")
    try:
        if os.path.getsize(LOCK) == 0:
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


def port_busy(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.25)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def stop_child(child):
    if child is not None and child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def main():
    lock = acquire_lock()
    if lock is None:
        return
    log("supervisor start (pid %d)" % os.getpid())
    child = None
    try:
        while True:
            port = listen_port()
            if port is None:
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
                while child.poll() is None:
                    time.sleep(0.3)
                    next_port = listen_port()
                    if next_port and next_port != port:
                        log("listen port changed %d -> %d; reloading owned child" % (port, next_port))
                        stop_child(child)
                        break
                else:
                    log("gateway.py exited rc=%s; restart in 2s" % child.returncode)
                    time.sleep(2)
            except OSError as exc:
                log("supervisor error: %r; retry in 2s" % (exc,))
                stop_child(child)
                time.sleep(2)
    finally:
        stop_child(child)
        lock.close()


if __name__ == "__main__":
    main()
