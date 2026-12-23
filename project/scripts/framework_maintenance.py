"""Upgrade only the reviewed installed plugins, without starting business code."""
import argparse
import hashlib
import json
import os
import sqlite3
import sys
import zipfile
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from module_runtime import FRAMEWORK_VERSION, Hub, decode_catalog, package_path
from scripts.unified_maintenance import config_hashes as plugin_config_hashes, snapshot, verify

TARGETS = {
    "automation-workspace": "1.3.1",
    "ai-checkin": "1.4.0",
    "skland-sign": "1.3.1",
    "mail-delivery": "1.3.3",
    "genshin-events": "1.0.4",
    "webpage-monitor": "1.1.2",
}


def config_hashes(data):
    values = plugin_config_hashes(data)
    for name in ("lan-password.hash", "catalog.key", "catalog.token"):
        file = data / name
        if file.is_file():
            values[name] = hashlib.sha256(file.read_bytes()).hexdigest()
    with closing(sqlite3.connect((data / "modules.sqlite3").resolve().as_uri() + "?mode=ro",
                                 uri=True)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, query in {
            "dock_config": "SELECT key,value FROM dock_config WHERE key IN ('settings','dependencies') ORDER BY key",
            "dock_sources": "SELECT id,value FROM dock_sources ORDER BY id",
            "dock_origins": "SELECT id,source FROM dock_origins ORDER BY id",
        }.items():
            if table in tables:
                values[table] = hashlib.sha256(json.dumps(db.execute(query).fetchall()).encode()).hexdigest()
    return values


def verify_files(data, catalog_root, catalog, targets):
    count = 0
    for name, version in targets.items():
        meta = catalog[(name, version)]
        folder = data / "packages" / name / f"{version}-{meta['sha256'][:16]}"
        with zipfile.ZipFile(catalog_root / package_path(meta)) as archive:
            for member in archive.namelist():
                assert (folder / member).read_bytes() == archive.read(member), name + "/" + member
                count += 1
    print("INSTALLED_FILES_VERIFIED", count)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("snapshot", "apply", "verify"))
    parser.add_argument("--data", type=Path, default=Path("/data"))
    parser.add_argument("--catalog", type=Path, default=Path("/catalog"))
    parser.add_argument("--backup", type=Path, default=Path("/backup"))
    args = parser.parse_args()
    assert FRAMEWORK_VERSION == "2.1.8"
    if args.action == "snapshot":
        (args.backup / "plugins-before.json").write_text(json.dumps(snapshot(args.data)), encoding="utf-8")
        (args.backup / "config-hashes.json").write_text(json.dumps(config_hashes(args.data)), encoding="utf-8")
        print("SNAPSHOT_SAVED; configuration content not logged")
        return
    before = (json.loads(os.environ["TASKDOCK_BEFORE"]) if args.action == "apply"
              else json.loads((args.backup / "plugins-before.json").read_text()))
    # New optional modules are published but not silently installed or enabled.
    targets = {name: version for name, version in TARGETS.items() if name in before}
    catalog = decode_catalog((args.catalog / "catalog.json").read_bytes())
    if args.action == "apply":
        assert snapshot(args.data) == before, "State changed since backup"
        hub = Hub(args.data, args.catalog)
        try:
            assert not hub.active
            for name, version in targets.items():
                hub.install("local", name, version, catalog[(name, version)]["sha256"])
            with closing(hub.db()) as db, db:
                db.executemany("UPDATE modules SET running=? WHERE id=?",
                               [(int(meta["enabled"]), name) for name, meta in before.items()])
            verify(before, snapshot(args.data), catalog, targets)
            verify_files(args.data, args.catalog, catalog, targets)
            print("OFFLINE_FRAMEWORK_UPGRADE_VERIFIED; no plugins started")
        finally:
            hub.close()
        return
    verify(before, snapshot(args.data), catalog, targets)
    configs = json.loads((args.backup / "config-hashes.json").read_text())
    actual = config_hashes(args.data)
    assert all(actual.get(key) == value for key, value in configs.items()), "Existing configuration changed"
    for file in [args.data / "modules.sqlite3", *(args.data / "data").rglob("*")]:
        if file.is_file() and file.suffix in (".sqlite3", ".db"):
            with closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], file.name
    verify_files(args.data, args.catalog, catalog, targets)
    print("PLUGIN_STATE_CONFIG_AND_DATABASES_VERIFIED", len(before))


if __name__ == "__main__":
    main()
