#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Keep every local client pointed at the live Magpie bridge.

The bridge is no longer tied to one Magpie port.  On each pass we ask
``magpie_discover`` where Magpie is listening now (gateway.json, then the
process's live listener), update the bridge's upstream config, and rewrite any
client that still points at the old Magpie address.

The bridge's own port is stored in ``bridge_state.json`` (chosen from a free
loopback port at first install), so neither side is hard-coded.
"""
import argparse
import glob
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
try:
    import magpie_discover
except ImportError:  # pragma: no cover - only for an unusually broken install
    magpie_discover = None

HOME = os.path.expanduser("~")
APPDATA = os.environ.get("APPDATA") or os.path.join(HOME, "AppData", "Roaming")
STATE_NAME = "bridge_state.json"
CONFIG_NAME = "gateway_config.json"


def default_files():
    return [
        os.path.join(HOME, ".dsh", "settings.yaml"),
        os.path.join(HOME, ".dsh", "cordis.patch.yml"),
        os.path.join(HOME, ".dsh", "profiles", "*", "cordis.patch.yml"),
        os.path.join(HOME, ".codex", "config.toml"),
        os.path.join(HOME, ".claude", "settings.json"),
        os.path.join(HOME, ".gemini", "antigravity-cli", "settings.json"),
        os.path.join(HOME, ".antigravity", "settings.json"),
        os.path.join(HOME, ".config", "opencode", "opencode.json"),
        os.path.join(APPDATA, "Code", "User", "settings.json"),
        os.path.join(HOME, ".qoder-cn", "settings.json"),
        os.path.join(HOME, ".workbuddy", "models.json"),
        os.path.join(HOME, ".workbuddy-ai", "models.json"),
        os.path.join(HOME, ".codebuddy", "models.json"),
        os.path.join(HOME, ".cache", "magpie", "models", "*.json"),
    ]


def expand_files(patterns):
    out = []
    for pattern in patterns:
        expanded = os.path.expandvars(os.path.expanduser(pattern))
        matches = glob.glob(expanded)
        if matches:
            out.extend(matches)
        elif os.path.isfile(expanded):
            out.append(expanded)
    return sorted(set(out))


def read_json(path):
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def write_json(path, value):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def log(path, message):
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
    except OSError:
        pass


def discover_magpie():
    if magpie_discover is not None:
        try:
            return magpie_discover.discover()
        except Exception:
            pass
    # Minimal fallback if the helper module was not copied by an old install.
    path = os.path.join(HOME, ".config", "magpie", "gateway.json")
    doc = read_json(path) or {}
    addr = str(doc.get("addr") or "")
    try:
        host, port = addr.rsplit(":", 1)
        return {"host": host or "127.0.0.1", "port": int(port), "scheme": "http",
                "source": "gateway.json", "upstream": "http://%s:%d" % (host or "127.0.0.1", int(port))}
    except (ValueError, TypeError):
        return None


def load_state(state_path):
    state = read_json(state_path) or {}
    if not state:
        cfg = read_json(os.path.join(os.path.dirname(os.path.abspath(state_path)), CONFIG_NAME)) or {}
        state = {
            "bridge_port": int(cfg.get("listen_port") or 0),
            "magpie_port": 0,
            "known_magpie_ports": [],
            "known_bridge_ports": [],
        }
    if not isinstance(state.get("known_magpie_ports"), list):
        state["known_magpie_ports"] = []
    if not isinstance(state.get("known_bridge_ports"), list):
        state["known_bridge_ports"] = []
    if not state.get("main_port") and state.get("main_config"):
        main_cfg = read_json(os.path.expandvars(os.path.expanduser(str(state["main_config"])))) or {}
        if main_cfg.get("listen_port"):
            state["main_port"] = int(main_cfg["listen_port"])
    return state


def save_state(state_path, state):
    state["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    write_json(state_path, state)


def sync_gateway_config(state_path, state):
    """Point gateway_config.json at the discovered Magpie listener."""
    if not state.get("magpie_port") or not state.get("bridge_port"):
        return False
    path = os.path.join(os.path.dirname(os.path.abspath(state_path)), CONFIG_NAME)
    doc = read_json(path)
    if doc is None:
        return False
    doc["listen_port"] = int(state["bridge_port"])
    doc["up_scheme"] = str(state.get("magpie_scheme") or "http")
    doc["up_host"] = str(state.get("magpie_host") or "127.0.0.1")
    doc["up_port"] = int(state["magpie_port"])
    write_json(path, doc)
    return True


def state_sync(state_path, log_path):
    state = load_state(state_path)
    changed = False
    found = discover_magpie()
    if found and int(found.get("port") or 0) > 0:
        new_port = int(found["port"])
        old_port = int(state.get("magpie_port") or 0)
        if new_port != old_port:
            if old_port:
                known = [int(p) for p in state.get("known_magpie_ports", []) if str(p).isdigit()]
                known.append(old_port)
                state["known_magpie_ports"] = sorted(set(known))[-10:]
                log(log_path, "magpie port changed %d -> %d (%s)" % (old_port, new_port, found.get("source", "?")))
            state["magpie_port"] = new_port
            state["magpie_host"] = found.get("host") or "127.0.0.1"
            state["magpie_scheme"] = found.get("scheme") or "http"
            state["upstream"] = found.get("upstream") or state.get("upstream") or ""
            changed = True
    # Magpie can take the port our bridge was using (for example after a
    # restart).  Never let the bridge proxy to itself; move it to a new free
    # port and remember the old one so client URLs are rewritten.
    if state.get("bridge_port") and state.get("magpie_port"):
        try:
            bridge_port = int(state["bridge_port"])
            magpie_port = int(state["magpie_port"])
        except (TypeError, ValueError):
            bridge_port = magpie_port = 0
        if bridge_port and bridge_port == magpie_port and magpie_discover is not None:
            new_bridge = magpie_discover.free_port(0)
            if new_bridge and new_bridge != bridge_port:
                known = [int(p) for p in state.get("known_bridge_ports", []) if str(p).isdigit()]
                known.append(bridge_port)
                state["known_bridge_ports"] = sorted(set(known))[-10:]
                state["bridge_port"] = new_bridge
                log(log_path, "bridge port %d taken by Magpie; moved bridge to %d" % (bridge_port, new_bridge))
                changed = True
    if not state.get("bridge_port"):
        preferred = int((read_json(os.path.join(os.path.dirname(os.path.abspath(state_path)), CONFIG_NAME)) or {}).get("listen_port") or 0)
        if magpie_discover is not None:
            state["bridge_port"] = magpie_discover.free_port(preferred)
        else:
            state["bridge_port"] = preferred
        changed = True
    elif int(state["bridge_port"]) not in [int(p) for p in state.get("known_bridge_ports", []) if str(p).isdigit()]:
        state.setdefault("known_bridge_ports", []).append(int(state["bridge_port"]))
        changed = True
    if changed:
        save_state(state_path, state)
        sync_gateway_config(state_path, state)
    return state


def repair(path, replacements):
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError):
        return 0
    original = text
    count = 0
    for old, new in replacements:
        if old and old != new and old in text:
            count += text.count(old)
            text = text.replace(old, new)
    if text == original:
        return 0
    try:
        backup = path + ".bak-gw"
        if not os.path.exists(backup):
            with open(backup, "w", encoding="utf-8", newline="") as handle:
                handle.write(original)
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
    except OSError:
        return 0
    return count


def build_replacements(state, old=None, new=None):
    if old and new:
        return [(old, new)]
    bridge_port = int(state.get("bridge_port") or 0)
    if not bridge_port:
        return []
    magpie_ports = []
    if state.get("magpie_port"):
        magpie_ports.append(int(state["magpie_port"]))
    for value in state.get("known_magpie_ports", []):
        try:
            magpie_ports.append(int(value))
        except (TypeError, ValueError):
            pass
    pairs = []
    for port in sorted(set(magpie_ports)):
        if port == bridge_port:
            continue
        pairs.append(("http://127.0.0.1:%d" % port, "http://127.0.0.1:%d" % bridge_port))
        pairs.append(("http://localhost:%d" % port, "http://127.0.0.1:%d" % bridge_port))
    for value in state.get("known_bridge_ports", []):
        try:
            port = int(value)
        except (TypeError, ValueError):
            continue
        if port != bridge_port:
            pairs.append(("http://127.0.0.1:%d" % port, "http://127.0.0.1:%d" % bridge_port))
    # Direct xingchiapi users go to the main gateway, not through Magpie.  This
    # catches configs that point straight at the public API and therefore would
    # otherwise bypass the folding gateway entirely.
    try:
        main_port = int(state.get("main_port") or 0)
    except (TypeError, ValueError):
        main_port = 0
    if main_port:
        target = "http://127.0.0.1:%d" % main_port
        pairs.append(("https://api.xingchiapi.com", target))
        pairs.append(("http://api.xingchiapi.com", target))
    # Deduplicate while preserving order.
    seen = set()
    unique = []
    for pair in pairs:
        if pair not in seen:
            seen.add(pair)
            unique.append(pair)
    return unique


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


def run_once(args, log_path):
    state = state_sync(args.state, log_path)
    replacements = build_replacements(state, args.old, args.new)
    if not replacements:
        log(log_path, "no bridge address yet; discovery waiting for Magpie")
        return 0
    total = 0
    for path in expand_files(args.files):
        count = repair(path, replacements)
        if count:
            log(log_path, "repaired %s (%d)" % (path, count))
            total += count
    return total


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--from", dest="old", default=None,
                        help="legacy override: exact old URL")
    parser.add_argument("--to", dest="new", default=None,
                        help="legacy override: exact new URL")
    parser.add_argument("--files", nargs="*", default=default_files())
    parser.add_argument("--interval", type=float, default=3.0)
    parser.add_argument("--state", default=os.path.join(HERE, STATE_NAME))
    parser.add_argument("--log", default=os.path.join(HERE, "config_watch.log"))
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()

    if args.once:
        run_once(args, args.log)
        return
    lock = acquire_single_instance(os.path.join(os.path.dirname(os.path.abspath(args.log)), "config_watch.lock"))
    if lock is None:
        return
    log(args.log, "watcher start pid=%d state=%s" % (os.getpid(), args.state))
    while True:
        try:
            run_once(args, args.log)
        except Exception as exc:  # never let one bad file kill the watcher
            log(args.log, "watcher error: %r" % (exc,))
        time.sleep(max(0.5, args.interval))


if __name__ == "__main__":
    main()
