"""Offline installation of game reminders; preserve every existing plugin and setting."""
import argparse
import hashlib
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from module_runtime import FRAMEWORK_VERSION, REPOSITORY, Hub, decode_catalog
from scripts.framework_maintenance import config_hashes, verify_files
from scripts.unified_maintenance import snapshot

TARGETS = {"game-updates": "1.0.0"}


def existing_config_hashes(data):
    values = config_hashes(data)
    with closing(sqlite3.connect((data / "modules.sqlite3").resolve().as_uri() + "?mode=ro",
                                 uri=True)) as db:
        if "dock_origins" in values:
            # Startup registers the new plugin's origin; every old origin must stay intact.
            rows = db.execute("SELECT id,source FROM dock_origins WHERE id != ? ORDER BY id",
                              ("game-updates",)).fetchall()
            values["dock_origins"] = hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    return values


def verify_state(before, after, catalog):
    assert set(after) == {*before, "game-updates"}, "Unexpected plugin set"
    for name, old in before.items():
        assert after[name] == old, "Existing plugin changed: " + name
    new = after["game-updates"]
    assert new["enabled"] and new["version"] == "1.0.0"
    assert new["sha256"] == catalog[("game-updates", "1.0.0")]["sha256"]


def register_source(data):
    with closing(sqlite3.connect(data / "modules.sqlite3")) as db, db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"dock_sources", "dock_origins"} <= tables:
            return
        source = db.execute("""SELECT id FROM dock_sources
            WHERE json_extract(value,'$.repository')=? AND json_extract(value,'$.branch')='main'
            ORDER BY id""", (REPOSITORY,)).fetchone()
        if source:
            assert db.execute("SELECT 1 FROM modules WHERE id='game-updates'").fetchone()
            db.execute("INSERT OR REPLACE INTO dock_origins VALUES ('game-updates',?)", source)
            print("NEW_PLUGIN_OFFICIAL_UPDATE_SOURCE_REGISTERED")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("snapshot", "apply", "verify", "register-source"))
    parser.add_argument("--data", type=Path, default=Path("/data"))
    parser.add_argument("--catalog", type=Path, default=Path("/catalog"))
    parser.add_argument("--backup", type=Path, default=Path("/backup"))
    args = parser.parse_args()
    assert FRAMEWORK_VERSION == "2.1.9"
    if args.action == "register-source":
        register_source(args.data)
        return
    if args.action == "snapshot":
        before = snapshot(args.data)
        assert "game-updates" not in before, "New plugin already installed; do not overwrite its settings"
        (args.backup / "plugins-before.json").write_text(json.dumps(before), encoding="utf-8")
        (args.backup / "config-hashes.json").write_text(json.dumps(existing_config_hashes(args.data)), encoding="utf-8")
        print("SNAPSHOT_SAVED; no configuration content logged")
        return
    before = (json.loads(os.environ["TASKDOCK_BEFORE"]) if args.action == "apply"
              else json.loads((args.backup / "plugins-before.json").read_text()))
    catalog = decode_catalog((args.catalog / "catalog.json").read_bytes())
    if args.action == "apply":
        assert snapshot(args.data) == before, "Plugin state changed since backup"
        hub = Hub(args.data, args.catalog)
        try:
            assert not hub.active
            entry = catalog[("game-updates", "1.0.0")]
            hub.install("local", "game-updates", "1.0.0", entry["sha256"])
            with closing(hub.db()) as db, db:
                db.execute("UPDATE modules SET running=1 WHERE id='game-updates'")
            register_source(args.data)
            verify_state(before, snapshot(args.data), catalog)
            verify_files(args.data, args.catalog, catalog, TARGETS)
            print("OFFLINE_INSTALL_VERIFIED; no business plugins started")
        finally:
            hub.close()
        return
    verify_state(before, snapshot(args.data), catalog)
    saved = json.loads((args.backup / "config-hashes.json").read_text())
    actual = existing_config_hashes(args.data)
    changed = [key for key, value in saved.items() if actual.get(key) != value]
    assert not changed, "Existing configuration changed: " + ", ".join(changed)
    for file in [args.data / "modules.sqlite3", *(args.data / "data").rglob("*")]:
        if file.is_file() and file.suffix in (".sqlite3", ".db"):
            with closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], file.name
    settings = args.data / "data/game-updates/state.sqlite3"
    if settings.is_file():
        with closing(sqlite3.connect(settings.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT value FROM config WHERE key='settings'").fetchone()
            assert row is None or not any(json.loads(row[0]).values()), "New subscriptions unexpectedly enabled"
    verify_files(args.data, args.catalog, catalog, TARGETS)
    print("EXISTING_STATE_CONFIG_DATABASES_VERIFIED", len(before), "NEW_GAME_AND_MAIL_SWITCHES_OFF")


if __name__ == "__main__":
    main()
