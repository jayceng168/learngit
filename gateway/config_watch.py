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
import http.client
import json
import os
import socket
import subprocess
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
CONTROL_NAME = "config_watch.control.json"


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
    tmp = path + ".%d.tmp" % os.getpid()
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


def remember(ports, *new):
    """Keep recent addresses, including a newly migrated low-numbered port."""
    recent = []
    for value in [*ports, *new]:
        if str(value).isdigit() and 0 < int(value) < 65536:
            port = int(value)
            if port in recent:
                recent.remove(port)
            recent.append(port)
    return recent[-10:]


def free_port(excluded=()):
    excluded = {int(p) for p in excluded if str(p).isdigit() and int(p) > 0}
    for _ in range(40):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        if port not in excluded:
            return port
    raise OSError("could not allocate an unused loopback port")


def port_busy(port):
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.25):
            return True
    except OSError:
        return False


def gateway_health(port, config, timeout=0.8):
    """Verify the real bridge identity and the configured upstream port."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        expected = int(config.get("up_port") or 443)
        conn.request("GET", "/healthz")
        with conn.getresponse() as response:
            if response.status != 200:
                return False
            body = json.loads(response.read(4096).decode("utf-8"))
        return (isinstance(body, dict) and body.get("ok") is True
                and body.get("service") == "xcapi-gateway"
                and body.get("port") == port and body.get("up_port") == expected)
    except (OSError, ValueError, TypeError, OverflowError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def main_gateway_healthy(state, timeout=0.8):
    try:
        port = int(state.get("main_port") or 0)
    except (ValueError, TypeError):
        return False
    if port <= 0:
        return False
    path = os.path.expandvars(os.path.expanduser(str(state.get("main_config") or "")))
    config = read_json(path) if path else None
    return bool(config and str(config.get("listen_port") or port) == str(port)
                and gateway_health(port, config, timeout))


def _bridge_status(state_path, previous, state, status, reason=""):
    if read_json(state_path) != previous:
        # Another writer changed the target while we were waiting.
        state["bridge_ready"] = False
        return
    state["bridge_status"] = status
    state["bridge_ready"] = status == "healthy"
    if reason:
        state["bridge_status_reason"] = str(reason)[:240]
    else:
        state.pop("bridge_status_reason", None)
    if previous != state:
        save_state(state_path, state)


def ensure_supervisor(config_path, log_path):
    """An existing supervisor reloads the config. Relaunch only if its lock is free."""
    folder = os.path.dirname(config_path)
    if os.path.exists(os.path.join(folder, "supervisor_stop.json")):
        return  # lifecycle owns this persistent stop barrier
    runner = os.path.join(folder, "run.py")
    if not os.path.isfile(runner):
        return
    probe = acquire_single_instance(os.path.join(folder, "supervisor.lock"))
    if probe is None:
        return
    probe.close()  # run.py takes the same lock to arbitrate simultaneous launches
    env = dict(os.environ, XCAPI_GATEWAY_CONFIG=config_path)
    env.pop("XCAPI_GATEWAY_PORT", None)
    try:
        child = subprocess.Popen([sys.executable, runner], cwd=folder, env=env,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        log(log_path, "started bridge supervisor pid=%d" % child.pid)
    except OSError as exc:
        log(log_path, "cannot start bridge supervisor: %s" % exc)


def state_sync(state_path, log_path):
    """Discover, allocate, and health-gate the bridge before route rewrites."""
    state_path = os.path.abspath(state_path)
    previous = read_json(state_path)
    if previous is None and os.path.exists(state_path):
        return {}  # preserve settings if an installer is mid-write
    state = load_state(state_path)
    config_path = os.path.join(os.path.dirname(state_path), CONFIG_NAME)
    config = read_json(config_path)
    if not config:
        _bridge_status(state_path, previous, state, "unavailable", "gateway_config.json missing or invalid")
        return state

    if state.get("fixed_upstream"):
        found = {"port": config.get("up_port"), "host": config.get("up_host"),
                 "scheme": config.get("up_scheme"), "upstream": state.get("upstream")}
    else:
        found = discover_magpie()
    if not found or not 0 < int(found.get("port") or 0) < 65536:
        _bridge_status(state_path, previous, state, "unavailable", "Magpie upstream discovery unavailable")
        return state

    magpie_port = int(found["port"])
    old_magpie_port = int(state.get("magpie_port") or 0)
    old_bridge_port = int(state.get("bridge_port") or config.get("listen_port") or 0)
    host = str(found.get("host") or "127.0.0.1")
    scheme = str(found.get("scheme") or "http")
    requested_port = int(config.get("listen_port") or old_bridge_port or 0)
    main_port = int(state.get("main_port") or 0)
    # The upstream is hot-reloaded. A lost listener needs a new port to
    # trigger a restart even if the supervised child is still running.
    usable = 0 < requested_port < 65536 and requested_port not in (magpie_port, main_port)
    healthy = usable and gateway_health(requested_port, config)
    was_ready = state.get("bridge_ready") and requested_port == old_bridge_port
    retry = int(state.get("bridge_failures") or 0) >= 3
    if not usable or (not healthy and (was_ready or retry or port_busy(requested_port))):
        bridge_port = free_port((magpie_port, main_port, requested_port))
        log(log_path, "bridge port %d unavailable or collides with Magpie; selected %d" %
            (requested_port, bridge_port))
    else:
        bridge_port = requested_port

    updated = dict(config, listen_port=bridge_port, listen_host="127.0.0.1",
                   up_host=host, up_scheme=scheme, up_port=magpie_port)
    if previous != read_json(state_path) or config != read_json(config_path):
        return {}
    if updated != config:
        write_json(config_path, updated)
        healthy = False
    state.update({
        "bridge_port": bridge_port,
        "magpie_port": magpie_port,
        "magpie_host": host,
        "magpie_scheme": scheme,
        "upstream": found.get("upstream") or "%s://%s:%d" % (scheme, host, magpie_port),
        "known_magpie_ports": remember(state["known_magpie_ports"], old_magpie_port, magpie_port),
        "known_bridge_ports": remember(state["known_bridge_ports"], old_bridge_port, bridge_port),
    })
    if old_bridge_port and old_bridge_port != bridge_port and not state.get("pending_route_bridge_port"):
        # Keep just the active transition across a failed health check. Global
        # historical ports are not evidence that an arbitrary file is ours.
        state["pending_route_bridge_port"] = old_bridge_port
    if not healthy:
        healthy = gateway_health(bridge_port, updated, timeout=0.3)
    if not healthy and state.get("auto_start") is not False:
        ensure_supervisor(config_path, log_path)
        deadline = time.monotonic() + 3.0
        while not healthy and time.monotonic() < deadline:
            time.sleep(0.1)
            healthy = gateway_health(bridge_port, updated, timeout=0.3)
    if updated != read_json(config_path):
        return {}
    if healthy:
        state.pop("bridge_failures", None)
        _bridge_status(state_path, previous, state, "healthy")
    else:
        if state.get("auto_start") is not False:
            state["bridge_failures"] = (1 if requested_port != bridge_port else
                                        int(state.get("bridge_failures") or 0) + 1)
        _bridge_status(state_path, previous, state, "starting", "awaiting healthy gateway /healthz")
    return state


def _sha256(raw):
    import hashlib
    return hashlib.sha256(raw).hexdigest()


def _atomic_bytes(path, raw):
    tmp = path + ".%d.tmp" % os.getpid()
    try:
        with open(tmp, "wb") as handle:
            handle.write(raw)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _route_conflict(path, reason, expected="", actual=""):
    return {"path": os.path.normcase(os.path.abspath(path)),
            "reason": reason, "expected_sha256": expected,
            "actual_sha256": actual,
            "detected": time.strftime("%Y-%m-%dT%H:%M:%S")}


def repair(path, replacements, conflicts=None, ownership=None, written=None):
    import re
    from pathlib import Path

    target = Path(path)
    try:
        raw = target.read_bytes()
    except OSError:
        return 0
    before = _sha256(raw)
    backup = Path(str(target) + '.bak-gw')
    record = Path(str(backup) + '.sha256')
    initial = None
    try:
        expected = (ownership or {}).get("sha256")
        if expected and expected != before:
            if conflicts is not None:
                conflicts.append(_route_conflict(str(target), "external-edit", expected, before))
            return 0
        if backup.exists():
            initial = _sha256(backup.read_bytes())
            previous = record.read_bytes().strip().lower() if record.exists() else b''
            fields = previous.decode("ascii", "ignore").split()
            if fields != [initial, before] and (record.exists() or before != initial):
                if conflicts is not None:
                    expected = fields[1] if len(fields) == 2 and fields[0] == initial else initial
                    conflicts.append(_route_conflict(str(target), "ownership-mismatch", expected, before))
                return 0
        elif record.exists() or ownership:
            if conflicts is not None:
                conflicts.append(_route_conflict(str(target), "backup-missing", "", before))
            return 0
    except OSError:
        return 0
    try:
        text = raw.decode("utf-8")  # retain BOM and exact line endings
    except UnicodeDecodeError:
        return 0
    original = text
    count = 0
    destinations = set()
    for old, new in replacements:
        if old and old != new and old in text:
            # An old port 345 must not match 3456 or an unrelated hostname.
            # '@' is not a safe boundary: in URL authority syntax it may start
            # userinfo, e.g. http://127.0.0.1:345@other-host/.
            text, hits = re.subn(re.escape(old) + r'(?![\w.:@%\[\]-])', lambda _: new, text)
            count += hits
            if hits:
                destinations.add(new)
    if text == original:
        return 0

    try:
        if initial is None:
            # This is the first route write. Create the immutable baseline only
            # if no other writer has created one in the meantime.
            try:
                with backup.open('xb') as handle:
                    handle.write(raw)
                initial = before
            except FileExistsError:
                if conflicts is not None:
                    conflicts.append(_route_conflict(str(target), "backup-created-concurrently", "", before))
                return 0

        # Preserve the first backup forever and refuse to replace a file that
        # changed after the snapshot used to compute the route rewrite.
        if target.read_bytes() != raw:
            if conflicts is not None:
                conflicts.append(_route_conflict(str(target), "concurrent-edit", before,
                                                 _sha256(target.read_bytes())))
            return 0
        updated = text.encode('utf-8')
        _atomic_bytes(str(target), updated)
        _atomic_bytes(str(record), (initial + ' ' + _sha256(updated)).encode('ascii'))
    except (OSError, UnicodeError, ValueError):
        return 0
    if written is not None:
        written.update(destinations)
    return count


def build_replacements(state, old=None, new=None, ownership=None, previous=None, main_ready=True):
    if old and new:
        return [(old, new)]
    bridge_port = int(state.get("bridge_port") or 0)
    if not bridge_port:
        return []
    main_port = int(state.get("main_port") or 0)
    magpie_ports = []
    if state.get("magpie_port"):
        magpie_ports.append(int(state["magpie_port"]))
    # Never apply the global port history to arbitrary files. Only a route
    # recorded for this exact, unmodified file may follow a past bridge.
    for value in ((ownership or {}).get("bridge_port"),
                  state.get("pending_route_bridge_port"),
                  (previous or {}).get("bridge_port"),
                  (previous or {}).get("magpie_port")):
        if str(value).isdigit() and 0 < int(value) < 65536:
            magpie_ports.append(int(value))
    pairs = []
    for port in sorted(set(magpie_ports)):
        if port in (bridge_port, main_port, (ownership or {}).get("main_port"),
                    (previous or {}).get("main_port")):
            continue
        pairs.append(("http://127.0.0.1:%d" % port, "http://127.0.0.1:%d" % bridge_port))
        pairs.append(("http://localhost:%d" % port, "http://127.0.0.1:%d" % bridge_port))
    # Direct xingchiapi users go to the main gateway, not through Magpie.  This
    # catches configs that point straight at the public API and therefore would
    # otherwise bypass the folding gateway entirely.
    if main_port and main_ready:
        target = "http://127.0.0.1:%d" % main_port
        pairs.append(("https://api.xingchiapi.com", target))
        pairs.append(("http://api.xingchiapi.com", target))
        owned_main = (ownership or {}).get("main_port")
        if str(owned_main).isdigit() and int(owned_main) not in (0, main_port, bridge_port):
            pairs.append(("http://127.0.0.1:%d" % int(owned_main), target))
            pairs.append(("http://localhost:%d" % int(owned_main), target))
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
    if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(args.state)), "supervisor_stop.json")):
        return 0
    previous = read_json(args.state) or {}
    state = state_sync(args.state, log_path)
    if not state.get("bridge_ready"):
        return 0
    main_ready = bool(state.get("main_port") and main_gateway_healthy(state))
    total = 0
    route_conflicts = []
    existing_conflicts = state.get("route_conflicts") or []
    blocked = {os.path.normcase(os.path.abspath(str(item.get("path") or "")))
               for item in existing_conflicts if isinstance(item, dict)}
    ownerships = state.get("route_ownership") or {}
    if not isinstance(ownerships, dict):
        ownerships = {}
    claimed = {}
    for path in expand_files(args.files):
        normalized = os.path.normcase(os.path.abspath(path))
        if normalized in blocked:
            continue
        ownership = ownerships.get(normalized)
        if not isinstance(ownership, dict):
            ownership = None
        replacements = build_replacements(state, args.old, args.new, ownership, previous, main_ready)
        written = set()
        count = repair(path, replacements, route_conflicts, ownership, written)
        if count:
            log(log_path, "repaired %s (%d)" % (path, count))
            total += count
            try:
                from pathlib import Path
                digest = _sha256(Path(path).read_bytes())
                receipt = Path(path + '.bak-gw.sha256').read_text(encoding='ascii').split()
                if len(receipt) == 2 and receipt[1] == digest:
                    owner = dict(ownership or {}, sha256=digest)
                    if "http://127.0.0.1:%d" % state["bridge_port"] in written:
                        owner["bridge_port"] = state["bridge_port"]
                    if main_ready and "http://127.0.0.1:%d" % state["main_port"] in written:
                        owner["main_port"] = state["main_port"]
                    claimed[normalized] = owner
            except (OSError, UnicodeError):
                pass
    if route_conflicts or claimed or state.get("pending_route_bridge_port"):
        # Merge into the latest state rather than saving the stale snapshot
        # returned by state_sync; a concurrent installer update must win.
        latest = read_json(args.state)
        if isinstance(latest, dict):
            merged = dict(latest)
            existing = merged.get("route_conflicts") or []
            if not isinstance(existing, list):
                existing = []
            known = {os.path.normcase(os.path.abspath(str(item.get("path") or "")))
                     for item in existing if isinstance(item, dict)}
            added = [item for item in route_conflicts if item["path"] not in known]
            if added:
                merged["route_conflicts"] = existing + added
                for item in added:
                    log(log_path, "route conflict; stopped rewriting %s (%s)" %
                        (item["path"], item["reason"]))
            if claimed:
                owners = merged.get("route_ownership") or {}
                merged["route_ownership"] = dict(owners if isinstance(owners, dict) else {}, **claimed)
            if (latest.get("bridge_port") == state.get("bridge_port") and
                    latest.get("pending_route_bridge_port") == state.get("pending_route_bridge_port")):
                merged.pop("pending_route_bridge_port", None)
            if merged != latest and read_json(args.state) == latest:
                save_state(args.state, merged)
    return total


def _watcher_state(state_path, **updates):
    current = read_json(state_path)
    if not isinstance(current, dict):
        return
    updated = dict(current)
    updated.update(updates)
    if updated != current and read_json(state_path) == current:
        save_state(state_path, updated)


def consume_control(control_path, state_path, pid=None):
    """Consume a versioned stop/reload request without touching gateway processes."""
    request = read_json(control_path)
    if not isinstance(request, dict) or request.get("command") not in ("stop", "reload"):
        return None
    target_pid = request.get("pid")
    if target_pid is not None:
        try:
            if int(target_pid) != int(pid if pid is not None else os.getpid()):
                return None
        except (TypeError, ValueError):
            return None
    if read_json(control_path) != request:
        return None
    try:
        os.unlink(control_path)
    except OSError:
        return None
    command = request["command"]
    _watcher_state(state_path, watcher_pid=os.getpid(), watcher_control_version=1,
                   watcher_control_ack=str(request.get("request_id") or "")[:120],
                   watcher_status="stopping" if command == "stop" else "reloading")
    return command


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--from", dest="old", default=None,
                        help="legacy override: exact old URL")
    parser.add_argument("--to", dest="new", default=None,
                        help="legacy override: exact new URL")
    parser.add_argument("--files", nargs="*", default=default_files())
    parser.add_argument("--interval", type=float, default=3.0)
    parser.add_argument("--state", default=os.path.join(HERE, STATE_NAME))
    parser.add_argument("--control", default=None,
                        help="optional stop/reload JSON control file")
    parser.add_argument("--log", default=os.path.join(HERE, "config_watch.log"))
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()

    if args.once:
        run_once(args, args.log)
        return
    lock = acquire_single_instance(os.path.join(os.path.dirname(os.path.abspath(args.log)), "config_watch.lock"))
    if lock is None:
        return
    control_path = args.control or os.path.join(os.path.dirname(os.path.abspath(args.state)), CONTROL_NAME)
    _watcher_state(args.state, watcher_pid=os.getpid(), watcher_control_version=1,
                   watcher_status="running")
    log(args.log, "watcher start pid=%d state=%s" % (os.getpid(), args.state))
    while True:
        try:
            command = consume_control(control_path, args.state)
            if command == "stop":
                _watcher_state(args.state, watcher_pid=os.getpid(), watcher_status="stopped")
                log(args.log, "watcher stopped by control request")
                lock.close()
                return
            if command == "reload":
                log(args.log, "watcher reloading by control request")
                lock.close()
                try:
                    os.execv(sys.executable, [sys.executable, os.path.abspath(__file__)] + sys.argv[1:])
                except OSError as exc:
                    lock = acquire_single_instance(os.path.join(os.path.dirname(os.path.abspath(args.log)), "config_watch.lock"))
                    if lock is None:
                        return
                    _watcher_state(args.state, watcher_status="running")
                    log(args.log, "watcher reload failed: %s" % exc)
            run_once(args, args.log)
            _watcher_state(args.state, watcher_pid=os.getpid(), watcher_control_version=1,
                           watcher_status="running")
        except Exception as exc:  # never let one bad file kill the watcher
            log(args.log, "watcher error: %r" % (exc,))
        time.sleep(max(0.5, args.interval))


if __name__ == "__main__":
    main()
