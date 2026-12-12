#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Keep provider base URLs pointed at the local Magpie bridge.

DSH and Magpie occasionally rewrite their config files with the original
127.0.0.1:3425 base URL (for example after a reconnect).  This small watcher
repairs those files every few seconds so requests never bypass the gateway.
"""
import argparse
import glob
import os
import sys
import time

DEFAULT_FILES = [
    os.path.join(os.path.expanduser("~"), ".dsh", "settings.yaml"),
    os.path.join(os.path.expanduser("~"), ".dsh", "profiles", "*", "cordis.patch.yml"),
    os.path.join(os.path.expanduser("~"), ".codex", "config.toml"),
]


def expand_files(patterns):
    out = []
    for pattern in patterns:
        matches = glob.glob(os.path.expandvars(os.path.expanduser(pattern)))
        if matches:
            out.extend(matches)
        elif os.path.isfile(os.path.expandvars(os.path.expanduser(pattern))):
            out.append(os.path.expandvars(os.path.expanduser(pattern)))
    return sorted(set(out))


def repair(path, old, new):
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        return 0
    count = text.count(old)
    if count == 0:
        return 0
    text = text.replace(old, new)
    try:
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
    except OSError:
        return 0
    return count


def log(path, message):
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
    except OSError:
        pass


def acquire_single_instance(lock_path):
    """Return an open handle holding an exclusive lock, or None if another watcher runs."""
    try:
        handle = open(lock_path, "a+", encoding="utf-8")
        if os.path.getsize(lock_path) == 0:
            handle.write(" ")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except (OSError, IOError, ImportError):
        try:
            handle.close()
        except Exception:
            pass
        return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--from", dest="old", default="http://127.0.0.1:3425")
    parser.add_argument("--to", dest="new", default="http://127.0.0.1:3457")
    parser.add_argument("--files", nargs="*", default=DEFAULT_FILES)
    parser.add_argument("--interval", type=float, default=3.0)
    parser.add_argument("--log", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "config_watch.log"))
    args = parser.parse_args()

    lock = acquire_single_instance(os.path.join(os.path.dirname(os.path.abspath(args.log)), "config_watch.lock"))
    if lock is None:
        return
    log(args.log, "watcher start pid=%d %s -> %s" % (os.getpid(), args.old, args.new))
    while True:
        for path in expand_files(args.files):
            count = repair(path, args.old, args.new)
            if count:
                log(args.log, "repaired %s (%d)" % (path, count))
        time.sleep(max(0.5, args.interval))


if __name__ == "__main__":
    main()
