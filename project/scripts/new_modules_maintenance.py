"""Offline install and verification for the reviewed independent plugins."""
import argparse
import hashlib
import importlib.util
import json
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, "/app")
from module_runtime import FRAMEWORK_VERSION, Hub, decode_catalog, local_package, package_path
from events_maintenance import snapshot

TARGETS = {"skland-account": "1.0.1", "skland-sign": "1.0.0", "webpage-monitor": "1.0.0"}


def verify(before, after):
    assert set(after) == set(before) | set(TARGETS), "Unexpected plugin set"
    for name, item in before.items():
        assert after[name] == item, "Existing plugin changed: " + name
    for name, version in TARGETS.items():
        assert after[name]["version"] == version and after[name]["enabled"], name


def business_files(data, names):
    return {file.relative_to(data).as_posix(): hashlib.sha256(file.read_bytes()).hexdigest()
            for name in names for file in (data / "data" / name).rglob("*") if file.is_file()}


def merge(release, catalog):
    current = json.loads((catalog / "catalog.json").read_text(encoding="utf-8"))
    rows = decode_catalog((release / "catalog.json").read_bytes())
    assert set(rows) == set(TARGETS.items())
    original = {(row["id"], row["version"]): row for row in current["modules"]}
    for key, item in rows.items():
        assert key not in original or original[key] == item, "Catalog conflict"
        source, destination = local_package(release, item), catalog / package_path(item)
        assert hashlib.sha256(source.read_bytes()).hexdigest() == item["sha256"]
        assert not destination.exists() or destination.read_bytes() == source.read_bytes()
        destination.parent.mkdir(parents=True, exist_ok=True)
        if not destination.exists():
            shutil.copy2(source, destination)
        if key not in original:
            current["modules"].append(item)
    output = json.dumps(current, ensure_ascii=False, indent=2) + "\n"
    decode_catalog(output)
    temporary = catalog / "catalog.new-modules-staged.json"
    temporary.write_text(output, encoding="utf-8")
    temporary.replace(catalog / "catalog.json")
    print("CATALOG_MERGED", len(rows))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("inspect", "merge", "apply", "verify", "probe"))
    parser.add_argument("--data", type=Path, default=Path("/data"))
    parser.add_argument("--catalog", type=Path, default=Path("/catalog"))
    parser.add_argument("--release", type=Path, default=Path("/maintenance/release"))
    parser.add_argument("--backup", type=Path, default=Path("/backup"))
    args = parser.parse_args()
    if args.action == "probe":
        spec = importlib.util.spec_from_file_location("public_fetch", "/maintenance/modules_src/webpage-monitor/fetch.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        try:
            body, kind = module.Fetcher().fetch("https://example.com/")
            assert module.extract(body, kind, "text", "")
            print("PUBLIC_FETCH_VERIFIED", len(body.encode()), "bytes; no content retained")
        except ValueError as exc:
            print("PUBLIC_FETCH_BLOCKED", str(exc))
        return
    if args.action == "merge":
        merge(args.release, args.catalog)
        return
    if args.action == "inspect":
        before = snapshot(args.data)
        (args.backup / "plugins-before.json").write_text(json.dumps(before), encoding="utf-8")
        (args.backup / "business-before.json").write_text(
            json.dumps(business_files(args.data, before)), encoding="utf-8")
        print("SNAPSHOT", len(before), "existing plugins")
        return
    before = json.loads((args.backup / "plugins-before.json").read_text())
    if args.action == "apply":
        assert FRAMEWORK_VERSION == "2.1.3"
        assert not set(before) & set(TARGETS), "New plugins already installed"
        assert snapshot(args.data) == before, "State changed since backup"
        hub = Hub(args.data, args.catalog)
        try:
            for name, version in TARGETS.items():
                hub.install("local", name, version)
            # Record startup intent without executing any business plugin offline.
            with closing(hub.db()) as db, db:
                db.executemany("UPDATE modules SET running=1 WHERE id=?", [(name,) for name in TARGETS])
            verify(before, snapshot(args.data))
            assert business_files(args.data, before) == json.loads(
                (args.backup / "business-before.json").read_text()), "Existing business files changed"
            print("OFFLINE_INSTALL_VERIFIED; EXISTING_BUSINESS_DATA_UNCHANGED")
        finally:
            hub.close()
        return
    verify(before, snapshot(args.data))
    for file in (args.data / "data").rglob("*"):
        if file.is_file() and file.suffix in (".sqlite3", ".db"):
            with closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], file.name
    with closing(sqlite3.connect(args.data / "data/skland-account/state.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM account").fetchone()[0] == 0
    with closing(sqlite3.connect(args.data / "data/skland-sign/state.sqlite3")) as db:
        row = db.execute("SELECT value FROM config WHERE id=1").fetchone()
        settings = json.loads(row[0]) if row else {}
        assert not settings.get("auto", False) and not settings.get("email", False)
        assert db.execute("SELECT count(*) FROM result").fetchone()[0] == 0
    with closing(sqlite3.connect(args.data / "data/webpage-monitor/state.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM monitor").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM history").fetchone()[0] == 0
    print("PLUGIN_STATE_AND_DATABASES_VERIFIED", len(snapshot(args.data)), "NO_NEW_TASKS_OR_MAIL")


if __name__ == "__main__":
    main()
