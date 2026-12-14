import json
import os
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(ROOT, "package.json"), encoding="utf-8") as f:
    VERSION = json.load(f)["version"]
OUT = os.path.join(ROOT, "dist", "dsh-xcapi-gateway-%s.zip" % VERSION)
FILES = [
    "index.js",
    "cordis.patch.yml",
    "icon.svg",
    "README.md",
    "CHANGELOG.md",
    "LICENSE",
    "package.json",
]
DIRS = ["locale", "docs", "gateway"]


def add_file(zf, rel):
    src = os.path.join(ROOT, rel)
    if os.path.isfile(src):
        zf.write(src, rel.replace("\\", "/"))
        print(f"  + {rel}")
    else:
        print(f"  ! missing {rel}")


os.makedirs(os.path.dirname(OUT), exist_ok=True)
with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as zf:
    for rel in FILES:
        add_file(zf, rel)
    for d in DIRS:
        for base, dirs, names in os.walk(os.path.join(ROOT, d)):
            dirs[:] = [x for x in dirs if x != "__pycache__"]
            for name in sorted(names):
                if name.endswith((".pyc", ".pyo", ".log", ".bak-gw", ".bak-gw.sha256", ".tmp")):
                    continue
                if name in (
                    "cache_stats.json",
                    "summary_cache.json",
                    "fold_state.json",
                    "bridge_state.json",
                    "control.token",
                    "supervisor.state.json",
                    "supervisor.lock",
                    "stop.request",
                    "watcher.stop",
                    "watcher.pid",
                    "FIRST-UPDATE.md",
                    "LOCAL-REPAIR-NOTES.md",
                ):
                    continue
                full = os.path.join(base, name)
                rel = os.path.relpath(full, ROOT)
                zf.write(full, rel.replace("\\", "/"))
                print(f"  + {rel}")
print(f"built {OUT} ({os.path.getsize(OUT)} bytes)")
