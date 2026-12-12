#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Supervisor: keep gateway.py alive.

- If the listen port is already busy, exit (avoid double-start races).
- If gateway.py exits, restart after 2s.
Everything is appended to gateway.log (utf-8).
"""
import json
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
GW = os.path.join(HERE, "gateway.py")
LOG = os.path.join(HERE, "gateway.log")
CONF = os.environ.get("XCAPI_GATEWAY_CONFIG") or os.path.join(HERE, "gateway_config.json")


def listen_port():
    try:
        with open(CONF, encoding="utf-8-sig") as f:
            return int((json.load(f) or {}).get("listen_port") or 3455)
    except Exception:
        return int(os.environ.get("XCAPI_GATEWAY_PORT", "3455"))


PORT = listen_port()


def log(msg):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write("[supervisor %s] %s\n" % (time.strftime("%H:%M:%S"), msg))


def port_busy():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        return s.connect_ex(("127.0.0.1", PORT)) == 0
    finally:
        s.close()


def main():
    if port_busy():
        log("port %d already in use; supervisor exits" % PORT)
        return
    log("supervisor start (pid %d, port %d)" % (os.getpid(), PORT))
    while True:
        try:
            if port_busy():
                log("port %d taken by another process; supervisor exits" % PORT)
                return
            with open(LOG, "a", encoding="utf-8") as f:
                p = subprocess.Popen([sys.executable, GW], stdout=f, stderr=f)
            log("gateway.py started pid=%d" % p.pid)
            rc = p.wait()
            log("gateway.py exited rc=%s; restart in 2s" % rc)
        except Exception as e:
            log("supervisor error: %r; restart in 2s" % (e,))
        time.sleep(2)


if __name__ == "__main__":
    main()
