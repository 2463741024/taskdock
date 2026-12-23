"""Offline upgrade for the reviewed 2.1.6 batch; never execute business plugins."""
import argparse
import hashlib
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from module_runtime import FRAMEWORK_VERSION, Hub, decode_catalog

TARGETS = {"automation-workspace": "1.2.4", "miyoushe-sign": "1.2.0",
           "ai-checkin": "1.2.0", "skland-sign": "1.1.2", "mail-delivery": "1.3.2"}
CONFIG_QUERIES = {
    "automation-workspace/miyoushe.sqlite3": "SELECT key,value FROM settings WHERE key='schedule' ORDER BY key",
    "mail-delivery/state.sqlite3": "SELECT key,value FROM settings ORDER BY key",
    "skland-sign/state.sqlite3": "SELECT id,value FROM config WHERE id=1",
    "ai-checkin/credit/creditdock.db": "SELECT key,value_json FROM settings ORDER BY key",
}


def snapshot(data):
    with closing(sqlite3.connect((data / "modules.sqlite3").resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return {name: dict(version=json.loads(meta)["version"], enabled=bool(enabled), sha256=digest)
                for name, meta, digest, enabled in db.execute("SELECT id,manifest,digest,running FROM modules")}


def config_hashes(data):
    values = {}
    for relative, query in CONFIG_QUERIES.items():
        file = data / "data" / relative
        if file.is_file():
            with closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                rows = db.execute(query).fetchall()
            values[relative] = hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    return values


def verify(before, after, catalog, targets=None):
    targets = TARGETS if targets is None else targets
    assert set(after) == set(before), "Installed plugin set changed"
    for name, old in before.items():
        version = targets.get(name, old["version"])
        expected = catalog.get((name, version))
        assert after[name]["version"] == version, "Unexpected version: " + name
        assert after[name]["enabled"] == old["enabled"], "Enabled flag changed: " + name
        assert after[name]["sha256"] == (expected["sha256"] if name in targets else old["sha256"]), name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("snapshot", "apply", "verify"))
    parser.add_argument("--data", type=Path, default=Path("/data"))
    parser.add_argument("--catalog", type=Path, default=Path("/catalog"))
    parser.add_argument("--backup", type=Path, default=Path("/backup"))
    args = parser.parse_args()
    assert FRAMEWORK_VERSION == "2.1.6"
    if args.action == "snapshot":
        (args.backup / "plugins-before.json").write_text(json.dumps(snapshot(args.data)), encoding="utf-8")
        (args.backup / "config-hashes.json").write_text(json.dumps(config_hashes(args.data)), encoding="utf-8")
        print("SNAPSHOT_SAVED; configuration content not logged")
        return
    catalog = decode_catalog((args.catalog / "catalog.json").read_bytes())
    if args.action == "apply":
        before = json.loads(os.environ["TASKDOCK_BEFORE"])
        assert set(TARGETS) <= set(before), "Expected installed plugins missing"
        assert snapshot(args.data) == before, "State changed since backup"
        hub = Hub(args.data, args.catalog)
        try:
            assert not hub.active
            for name, version in TARGETS.items():
                hub.install("local", name, version, catalog[(name, version)]["sha256"])
            with closing(hub.db()) as db, db:
                db.executemany("UPDATE modules SET running=? WHERE id=?",
                               [(int(meta["enabled"]), name) for name, meta in before.items()])
            verify(before, snapshot(args.data), catalog)
            print("OFFLINE_UPGRADE_VERIFIED", len(TARGETS), "plugins; none started")
        finally:
            hub.close()
        return
    before = json.loads((args.backup / "plugins-before.json").read_text())
    verify(before, snapshot(args.data), catalog)
    configs = json.loads((args.backup / "config-hashes.json").read_text())
    actual = config_hashes(args.data)
    assert all(actual.get(key) == value for key, value in configs.items()), "Existing configuration changed"
    for file in [args.data / "modules.sqlite3", *(args.data / "data").rglob("*")]:
        if file.is_file() and file.suffix in (".sqlite3", ".db"):
            with closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], file.name
    print("PLUGIN_STATE_CONFIG_AND_DATABASES_VERIFIED", len(before))


if __name__ == "__main__":
    main()
