"""Layout-only maintenance: no plugin execution, credentials or business changes."""
import argparse
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


def snapshot():
    with closing(sqlite3.connect("file:/data/modules.sqlite3?mode=ro", uri=True)) as db:
        return {name: {"version": json.loads(meta)["version"], "enabled": enabled, "sha256": digest}
                for name, meta, digest, enabled in db.execute(
                    "SELECT id,manifest,digest,running FROM modules")}


def clean(roots):
    # Works on the NAS host without importing framework dependencies.
    for root in roots:
        root = Path(root).resolve()
        plans = []
        for old in (root / "packages").glob("*.zip"):
            stem, version = old.stem.rsplit("-", 1)
            new = root / "packages" / stem / (version + ".zip")
            if new.is_file():
                if old.read_bytes() != new.read_bytes():
                    raise ValueError("Conflicting layout files: " + old.name)
                plans.append(old)
            else:
                # Retain older, host-only releases rather than deleting history.
                plans.append((old, new))
        for plan in plans:
            if isinstance(plan, tuple):
                old, new = plan
                new.parent.mkdir(parents=True, exist_ok=True)
                old.rename(new)
            else:
                plan.unlink()
        index = json.loads((root / "catalog.json").read_text(encoding="utf-8"))
        for row in index["modules"]:
            path = root / "packages" / row["id"] / (row["version"] + ".zip")
            assert hashlib.sha256(path.read_bytes()).hexdigest() == row["sha256"]
        print("LAYOUT_VERIFIED", root.name, len(index["modules"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("clean", "snapshot", "verify", "health"))
    parser.add_argument("roots", nargs="*")
    args = parser.parse_args()
    if args.action == "clean":
        clean(args.roots)
    elif args.action == "snapshot":
        print(json.dumps(snapshot()))
    elif args.action == "health":
        from urllib.request import urlopen
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from module_runtime import FRAMEWORK_VERSION
        assert FRAMEWORK_VERSION == "2.1.4"
        health = json.load(urlopen("http://127.0.0.1:8080/health", timeout=5))
        assert health["ok"] and not health["degraded"]
        print("FRAMEWORK", FRAMEWORK_VERSION, "HEALTH", json.dumps(health))
    else:
        before = json.loads(Path("/backup/plugins-before.json").read_text())
        assert snapshot() == before, "Plugin versions, hashes or enabled flags changed"
        for file in Path("/data/data").rglob("*"):
            if file.is_file() and file.suffix in (".sqlite3", ".db"):
                with closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                    assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        print("PLUGIN_STATES_AND_DATABASES_VERIFIED", len(before))


if __name__ == "__main__":
    main()
