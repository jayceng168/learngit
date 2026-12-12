#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Find Magpie's real local gateway address at runtime.

Nothing here assumes a fixed port.  Magpie publishes its current listener in
``~/.config/magpie/gateway.json``; when that file is missing or stale, the live
TCP listener of the Magpie process is used as a fallback.
"""
import argparse
import csv
import json
import os
import re
import socket
import subprocess
import sys
from urllib.parse import urlparse

HOME = os.path.expanduser("~")
GATEWAY_JSON = os.path.join(HOME, ".config", "magpie", "gateway.json")
MAGPIE_PROCESS_NAMES = {"magpie.exe", "magpie-bun.exe"}


def _clean_host(host):
    if not host or host in ("0.0.0.0", "::", "[::]"):
        return "127.0.0.1"
    return host


def parse_addr(value):
    """Parse ``127.0.0.1:3425`` or a full http(s) URL into its parts."""
    if not value:
        return None
    text = str(value).strip()
    if "://" not in text:
        text = "http://" + text
    try:
        parsed = urlparse(text)
        if not parsed.hostname or not parsed.port:
            return None
        return {
            "scheme": parsed.scheme or "http",
            "host": _clean_host(parsed.hostname),
            "port": int(parsed.port),
        }
    except (TypeError, ValueError):
        return None


def from_gateway_json():
    try:
        with open(GATEWAY_JSON, "r", encoding="utf-8-sig") as handle:
            doc = json.load(handle)
    except (OSError, ValueError):
        return None
    found = parse_addr((doc or {}).get("addr"))
    if not found:
        return None
    # gateway.json is written by Magpie itself, but it can survive a crash.
    # When tasklist works, require the recorded pid to be a live Magpie process.
    recorded_pid = (doc or {}).get("pid")
    live_pids = _magpie_pids() if recorded_pid else set()
    if recorded_pid and live_pids and int(recorded_pid) not in live_pids:
        return None
    # A live process can still have a stale address in gateway.json after a
    # port change.  Only trust the file when that port is actually being
    # listened on by a Magpie process; otherwise let from_listener() probe.
    if live_pids:
        listeners = _listeners()
        if listeners:
            port = int(found["port"])
            owners = {pid for (_host, p), pid in listeners.items() if p == port}
            if not (owners & live_pids):
                return None
    return found


def _magpie_pids():
    """Return PIDs of the desktop Magpie process and its helper, if present."""
    pids = set()
    try:
        output = subprocess.check_output(
            ["tasklist", "/FO", "CSV", "/NH"],
            text=True, errors="ignore", creationflags=0x08000000,
        )
        for row in csv.reader(output.splitlines()):
            if len(row) >= 2 and row[0].strip().lower() in MAGPIE_PROCESS_NAMES:
                if row[1].strip().isdigit():
                    pids.add(int(row[1]))
    except (OSError, subprocess.SubprocessError):
        pass
    return pids


def _listeners():
    """Map ``(host, port) -> pid`` for listening TCP sockets."""
    result = {}
    try:
        output = subprocess.check_output(
            ["netstat", "-ano", "-p", "tcp"],
            text=True, errors="ignore", creationflags=0x08000000,
        )
    except (OSError, subprocess.SubprocessError):
        return result
    for raw in output.splitlines():
        line = raw.strip()
        if "LISTENING" not in line.upper():
            continue
        parts = re.split(r"\s+", line)
        if len(parts) < 5:
            continue
        local, pid_text = parts[1], parts[-1]
        if not pid_text.isdigit():
            continue
        host, _, port_text = local.rpartition(":")
        if not port_text.isdigit():
            continue
        result[(_clean_host(host), int(port_text))] = int(pid_text)
    return result


def from_listener():
    """Fallback: inspect live listeners owned by Magpie processes."""
    pids = _magpie_pids()
    if not pids:
        return None
    candidates = [
        (host, port) for (host, port), pid in _listeners().items()
        if pid in pids
    ]
    if not candidates:
        return None
    # Prefer loopback addresses; Magpie normally listens on 127.0.0.1.
    candidates.sort(key=lambda item: (item[0] != "127.0.0.1", item[1]))
    host, port = candidates[0]
    return {"scheme": "http", "host": host, "port": port}


def discover():
    found = from_gateway_json()
    source = "gateway.json"
    if not found:
        found = from_listener()
        source = "listener"
    if not found:
        return None
    found["source"] = source
    found["upstream"] = "%s://%s:%d" % (found["scheme"], found["host"], found["port"])
    return found


def free_port(preferred=0):
    """Return a free loopback TCP port, preferring ``preferred`` when usable."""
    if preferred:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", int(preferred)))
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            return int(preferred)
        except OSError:
            pass
        finally:
            sock.close()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true", help="print discovery result as JSON")
    parser.add_argument("--free-port", type=int, default=None, help="print a free loopback port")
    args = parser.parse_args()
    if args.free_port is not None:
        print(free_port(args.free_port))
        return
    found = discover()
    if args.json:
        print(json.dumps(found or {}, ensure_ascii=False))
        return
    if not found:
        sys.stderr.write("Magpie gateway not found (no gateway.json, no live listener)\n")
        raise SystemExit(1)
    print(found["upstream"])


if __name__ == "__main__":
    main()
