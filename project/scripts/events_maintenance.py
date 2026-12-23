"""Offline maintenance for the reviewed event notification release."""
import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, "/app")
from module_runtime import FRAMEWORK_VERSION, Hub, decode_catalog, local_package, package_path

TARGETS = {"mail-delivery": "1.2.0", "genshin-events": "1.0.0"}


def snapshot(data):
    with closing(sqlite3.connect((data / "modules.sqlite3").resolve().as_uri() + "?mode=ro",
                                uri=True)) as db:
        return {name: dict(version=json.loads(meta)["version"], enabled=bool(enabled), sha256=digest)
                for name, meta, digest, enabled in db.execute(
                    "SELECT id,manifest,digest,running FROM modules")}


def verify(before, after):
    assert set(after) == set(before) | {"genshin-events"}, "Unexpected plugin set"
    for name, item in after.items():
        assert item["version"] == TARGETS.get(name, before[name]["version"] if name in before else ""), name
        assert item["enabled"] == (before[name]["enabled"] if name in before else True), name
        if name not in TARGETS:
            assert item["sha256"] == before[name]["sha256"], name


def merge(release, catalog):
    current = json.loads((catalog / "catalog.json").read_text(encoding="utf-8"))
    entries = decode_catalog((release / "catalog.json").read_bytes())
    assert {(row["id"], row["version"]) for row in entries.values()} == set(TARGETS.items())
    original = {(row["id"], row["version"]): row for row in current["modules"]}
    for key, item in entries.items():
        assert key not in original or original[key] == item, "Catalog version conflict"
        source = local_package(release, item)
        assert hashlib.sha256(source.read_bytes()).hexdigest() == item["sha256"]
        destination = catalog / package_path(item)
        assert not destination.exists() or destination.read_bytes() == source.read_bytes()
        destination.parent.mkdir(parents=True, exist_ok=True)
        if not destination.exists():
            shutil.copy2(source, destination)
        if key not in original:
            current["modules"].append(item)
    output = json.dumps(current, ensure_ascii=False, indent=2) + "\n"
    decode_catalog(output)
    temporary = catalog / "catalog.events-staged.json"
    temporary.write_text(output, encoding="utf-8")
    temporary.replace(catalog / "catalog.json")
    print("CATALOG_MERGED", len(entries))


def apply(data, catalog, before):
    assert FRAMEWORK_VERSION == "2.1.3"
    assert "genshin-events" not in before, "Event plugin already installed"
    assert before["mail-delivery"]["version"] == "1.1.1"
    hub = Hub(data, catalog)
    try:
        assert snapshot(data) == before, "Plugin state changed after backup"
        for name, version in TARGETS.items():
            hub.install("local", name, version)
        # Do not start business code during offline migration.
        with closing(hub.db()) as db, db:
            db.executemany("UPDATE modules SET running=? WHERE id=?",
                           [(item["enabled"], name) for name, item in before.items()])
            db.execute("UPDATE modules SET running=1 WHERE id='genshin-events'")
        verify(before, snapshot(data))
        assert not (data / "data/genshin-events/state.sqlite3").exists()
        print("OFFLINE_INSTALL_VERIFIED", len(snapshot(data)))
    finally:
        hub.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("inspect", "merge", "apply", "verify"))
    parser.add_argument("--data", type=Path, default=Path("/data"))
    parser.add_argument("--catalog", type=Path, default=Path("/catalog"))
    parser.add_argument("--release", type=Path, default=Path("/maintenance/release"))
    parser.add_argument("--before", type=Path, default=Path("/backup/plugins-before.json"))
    args = parser.parse_args()
    if args.action == "inspect":
        print(json.dumps(snapshot(args.data), sort_keys=True))
    elif args.action == "merge":
        merge(args.release, args.catalog)
    elif args.action == "apply":
        apply(args.data, args.catalog, json.loads(args.before.read_text()))
    else:
        verify(json.loads(args.before.read_text()), snapshot(args.data))
        for path in (args.data / "data").rglob("*"):
            if path.is_file() and path.suffix in (".sqlite3", ".db"):
                with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                    assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], path.name
        db_path = args.data / "data/genshin-events/state.sqlite3"
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT value FROM kv WHERE key='settings'").fetchone()
            assert not (json.loads(row[0]) if row else {}).get("email", False)
            assert not db.execute("SELECT 1 FROM notice WHERE state IN ('sent','sending','uncertain')").fetchone()
            sources = {key: json.loads(value) for key, value in db.execute(
                "SELECT key,value FROM kv WHERE key LIKE 'source:%'")}
            print("EVENT_SOURCES", json.dumps(sources, ensure_ascii=False))
            print("EVENT_COUNT", db.execute("SELECT count(*) FROM event").fetchone()[0])
        print("PLUGIN_DATA_VERIFIED", len(snapshot(args.data)), "EMAIL_DISABLED")


if __name__ == "__main__":
    main()
