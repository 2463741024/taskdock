"""Offline upgrade of the reviewed retry plugins without starting business jobs."""
import argparse
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from module_runtime import FRAMEWORK_VERSION, Hub, decode_catalog
from unified_maintenance import config_hashes, snapshot, verify

TARGETS = {
    "miyoushe-account": "1.1.1",
    "skland-account": "1.0.3",
    "miyoushe-sign": "1.3.0",
    "skland-sign": "1.2.0",
    "ai-checkin": "1.3.0",
    "automation-workspace": "1.2.7",
}


def main(targets=TARGETS):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("snapshot", "apply", "verify"))
    parser.add_argument("--data", type=Path, default=Path("/data"))
    parser.add_argument("--catalog", type=Path, default=Path("/catalog"))
    parser.add_argument("--backup", type=Path, default=Path("/backup"))
    args = parser.parse_args()
    assert FRAMEWORK_VERSION == "2.1.7"
    if args.action == "snapshot":
        (args.backup / "plugins-before.json").write_text(json.dumps(snapshot(args.data)), encoding="utf-8")
        (args.backup / "config-hashes.json").write_text(json.dumps(config_hashes(args.data)), encoding="utf-8")
        print("SNAPSHOT_SAVED; configuration content not logged")
        return
    catalog = decode_catalog((args.catalog / "catalog.json").read_bytes())
    before = json.loads(os.environ["TASKDOCK_BEFORE"]) if args.action == "apply" else json.loads(
        (args.backup / "plugins-before.json").read_text())
    if args.action == "apply":
        assert set(targets) <= set(before)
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
            print("OFFLINE_UPGRADE_VERIFIED; no plugins started")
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
    print("PLUGIN_STATE_CONFIG_AND_DATABASES_VERIFIED", len(before))


if __name__ == "__main__":
    main()
