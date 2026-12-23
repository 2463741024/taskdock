"""Upgrade reviewed 2.1.10 plugins on a cold, externally backed-up TaskDock volume."""
import argparse
import hashlib
import io
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import zipfile
from contextlib import closing, contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from module_runtime import (FRAMEWORK_VERSION, HASH, MAX_ARCHIVE, MAX_CATALOG_BYTES, MAX_UNPACKED, NAME, VERSION, Hub, ModuleError,
                            check_dependency_versions, check_framework, decode_catalog,
                            local_package, manifest, package_entries, package_manifest, read_limited,
                            read_package_entry, version_tuple)


RELEASE = "2.1.10"
BASELINE = f"audit-{RELEASE}-before.json"
MAX_WAL_COPY = 128 * 1024 * 1024
TARGETS = {
    "miyoushe-account": "1.1.2",
    "genshin-redeem": "1.1.1",
    "automation-workspace": "1.3.2",
    "ai-checkin": "1.4.1",
    "genshin-events": "1.0.5",
    "game-updates": "1.0.1",
    "genshin-notes": "1.0.2",
    "feed-subscriptions": "1.0.2",
}
CONFIG = {
    "modules.sqlite3": {
        "dock_config": "SELECT key,value FROM dock_config WHERE key IN "
                       "('settings','dependencies','initialized','sources_initialized') ORDER BY key",
        "dock_sources": "SELECT id,value FROM dock_sources ORDER BY id",
        "dock_origins": "SELECT id,source FROM dock_origins ORDER BY id",
    },
    "data/automation-workspace/miyoushe.sqlite3": {
        "settings": "SELECT key,value FROM settings WHERE key IN ('schedule','sign_jitter_minutes') ORDER BY key",
    },
    "data/ai-checkin/credit/creditdock.db": {
        "settings": "SELECT key,value_json FROM settings WHERE key IN ('scheduler','smtp') ORDER BY key",
    },
    "data/game-updates/state.sqlite3": {
        "config": "SELECT key,value FROM config WHERE key IN ('lead_hours','settings') ORDER BY key",
    },
    "data/genshin-events/state.sqlite3": {
        "kv": "SELECT key,value FROM kv WHERE key='settings'",
    },
    "data/genshin-notes/state.sqlite3": {"settings": "SELECT * FROM settings ORDER BY id"},
    "data/feed-subscriptions/state.sqlite3": {
        "settings": "SELECT * FROM settings ORDER BY id",
        "feed": "SELECT id,name,url,words,enabled,minutes FROM feed ORDER BY id",
    },
    "data/mail-delivery/state.sqlite3": {"settings": "SELECT * FROM settings ORDER BY key"},
    "data/skland-sign/state.sqlite3": {"config": "SELECT * FROM config WHERE id=1"},
    "data/webpage-monitor/state.sqlite3": {
        "monitor": "SELECT id,config FROM monitor ORDER BY id",
    },
}


def require(condition, message):
    if not condition:
        raise ModuleError(message)


def contained(root, path):
    require(path.is_relative_to(root) and path.resolve() == path,
            f"Unexpected path or link below {root}: {path.name}")
    return path


def regular_status(path, *, optional=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if optional:
            return None
        raise
    require(stat.S_ISREG(info.st_mode), f"Unexpected SQLite file type: {path.name}")
    return info


def sidecar_size(path, suffix):
    info = regular_status(path.with_name(path.name + suffix), optional=True)
    return info.st_size if info else 0


def cold_wal_size(path):
    require(not sidecar_size(path, "-journal"),
            f"Nonempty SQLite rollback journal requires recovery: {path.name}")
    return sidecar_size(path, "-wal")


def file_version(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def copy_cold_file(path, target, info):
    expected = file_version(info)
    message = f"SQLite file changed during cold verification: {path.name}"
    with path.open("rb") as source, target.open("xb") as destination:
        require(file_version(os.fstat(source.fileno())) == expected, message)
        remaining = info.st_size
        while remaining:
            chunk = source.read(min(1024 * 1024, remaining))
            require(chunk, message)
            destination.write(chunk)
            remaining -= len(chunk)
        require(not source.read(1) and file_version(os.fstat(source.fileno())) == expected, message)


@contextmanager
def sqlite_reader(path, *, immutable=False):
    uri = path.as_uri() + "?mode=ro" + ("&immutable=1" if immutable else "")
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        yield db


@contextmanager
def readonly(path, *, cold=True, recover_journal=False):
    database = regular_status(path)
    if not cold:
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar_size(path, suffix)
        with sqlite_reader(path) as db:
            yield db
        return

    journal = path.with_name(path.name + "-journal")
    journal_info = regular_status(journal, optional=True)
    if recover_journal and journal_info and journal_info.st_size:
        wal = path.with_name(path.name + "-wal")
        wal_info = regular_status(wal, optional=True)
        require(not wal_info or not wal_info.st_size,
                f"SQLite has both WAL and rollback journal: {path.name}")
        required = database.st_size + journal_info.st_size
        require(required <= MAX_WAL_COPY, f"SQLite rollback copy exceeds offline verification limit: {path.name}")
        with tempfile.TemporaryDirectory(prefix="taskdock-journal-") as directory:
            require(shutil.disk_usage(directory).free >= required * 2,
                    f"Insufficient temporary space to recover SQLite: {path.name}")
            copy = Path(directory).resolve() / path.name
            copy_cold_file(path, copy, database)
            copy_cold_file(journal, copy.with_name(journal.name), journal_info)
            require(file_version(regular_status(path)) == file_version(database)
                    and file_version(regular_status(journal)) == file_version(journal_info)
                    and not sidecar_size(path, "-wal"),
                    f"SQLite database changed during cold verification: {path.name}")
            with closing(sqlite3.connect(copy)) as db:
                db.execute("SELECT count(*) FROM sqlite_schema").fetchone()
                db.execute("PRAGMA query_only=ON")
                yield db
        return

    wal_size = cold_wal_size(path)
    if not wal_size:
        with sqlite_reader(path, immutable=True) as db:
            yield db
        return

    # A stopped worker can leave valid committed frames in the WAL. Read a private copy so SQLite
    # can reconstruct its shared-memory index without modifying the backed-up volume.
    wal = path.with_name(path.name + "-wal")
    wal_info = regular_status(wal)
    require(wal_info.st_size == wal_size, f"SQLite WAL changed before cold verification: {wal.name}")
    required = database.st_size + wal_size
    require(required <= MAX_WAL_COPY, f"SQLite WAL copy exceeds offline verification limit: {path.name}")
    with tempfile.TemporaryDirectory(prefix="taskdock-wal-") as directory:
        require(shutil.disk_usage(directory).free >= required * 2,
                f"Insufficient temporary space to verify SQLite WAL: {path.name}")
        copy = Path(directory).resolve() / path.name
        copy_cold_file(path, copy, database)
        copy_cold_file(wal, copy.with_name(wal.name), wal_info)
        require(file_version(regular_status(path)) == file_version(database)
                and file_version(regular_status(wal)) == file_version(wal_info)
                and not sidecar_size(path, "-journal"),
                f"SQLite database changed during cold verification: {path.name}")
        with sqlite_reader(copy) as db:
            yield db


def module_db(data):
    return contained(data, data / "modules.sqlite3")


def directory_entries(directory):
    pending = [directory]
    while pending:
        for path in pending.pop().iterdir():
            if path.is_symlink() or path.is_junction():
                yield path, "link"
            elif path.is_dir():
                pending.append(path)
                yield path, "directory"
            elif path.is_file():
                yield path, "file"
            else:
                raise ModuleError(f"Unexpected non-regular file below {directory.name}")


def snapshot(data, *, cold=True):
    with readonly(module_db(data), cold=cold) as db:
        return plugin_state(db)


def plugin_state(db):
    return {name: {"version": json.loads(raw)["version"], "enabled": bool(running), "sha256": digest}
            for name, raw, digest, running in db.execute("SELECT id,manifest,digest,running FROM modules")}


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def digest_json(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def business_hashes(data):
    directory = contained(data, data / "data")
    if not directory.exists():
        return digest_json(None)
    files = {}
    for path, kind in directory_entries(directory):
        key = path.relative_to(directory).as_posix()
        if kind == "link":
            files[key] = "link:" + digest_json(str(path.readlink()))
        else:
            files[key] = digest(path) if kind == "file" else "directory"
    return digest_json(files)


def config_hashes(data, *, cold=True):
    result = {}
    for name in (".initialized", "lan-password.hash", "catalog.key", "catalog.token"):
        file = contained(data, data / name)
        if file.is_file():
            result[name] = digest(file)
    for name, queries in CONFIG.items():
        file = contained(data, data / name)
        if not file.is_file():
            continue
        with readonly(file, cold=cold) as db:
            tables = {table for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table, query in queries.items():
                if table in tables:
                    result[f"{name}:{table}"] = digest_json(db.execute(query).fetchall())
    return result


def verify_databases(data, *, cold=True):
    directory = contained(data, data / "data")
    files = [module_db(data)]
    if directory.exists():
        files.extend(path for path, kind in directory_entries(directory)
                     if kind == "file" and path.suffix in (".sqlite3", ".db"))
    for file in files:
        with readonly(contained(data, file), cold=cold) as db:
            require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
                    f"SQLite integrity check failed: {file.relative_to(data).as_posix()}")
    return len(files)


def release_plan(data, catalog, installed, *, cold, targets=TARGETS):
    choices = {}
    for name, version in targets.items():
        old = installed.get(name)
        if not old or version_tuple(old["version"]) > version_tuple(version):
            continue
        meta = catalog.get((name, version))
        require(meta and not meta.get("retired") and not meta.get("runtime"), f"Unexpected release: {name}")
        check_framework(meta)
        if old["version"] == version:
            require(old["sha256"] == meta["sha256"], f"Installed release has a different digest: {name}")
        choices[name] = meta
    pending = dict(choices)
    ordered = {}
    while pending:
        ready = next((name for name, meta in pending.items() if not set(meta["requires"]) & pending.keys()), None)
        require(ready is not None, "Release contains a dependency cycle")
        ordered[ready] = pending.pop(ready)

    with readonly(module_db(data), cold=cold) as db:
        current = {name: json.loads(raw) for name, raw in db.execute("SELECT id,manifest FROM modules")}
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if cold and "dock_update_recovery" in tables:
            require(not db.execute("SELECT 1 FROM dock_update_recovery LIMIT 1").fetchone(),
                    "An interrupted plugin update requires recovery before upgrading")
        if cold and "dock_pending" in tables:
            for name, value in db.execute("SELECT id,value FROM dock_pending"):
                if name in choices:
                    request = json.loads(value)
                    require(not request.get("manual") or request.get("sha256") == choices[name]["sha256"],
                            f"Conflicting queued manual update: {name}")
        merged = current | choices
        for name, meta in merged.items():
            if name in choices or installed[name]["enabled"] or set(meta["requires"]) & choices.keys():
                check_framework(meta)
                require(set(meta["requires"]) <= merged.keys(), f"Missing dependency: {name}")
                check_dependency_versions(meta, merged)
                if installed[name]["enabled"]:
                    require(all(installed[dep]["enabled"] for dep in meta["requires"]),
                            f"Enabled plugin has a stopped dependency: {name}")

        completed, visiting = set(), set()

        def check_graph(name):
            if name in completed:
                return
            require(name not in visiting, f"Installed dependency cycle: {name}")
            visiting.add(name)
            for dep in merged[name]["requires"]:
                require(dep in merged, f"Missing dependency: {name}")
                check_graph(dep)
            visiting.remove(name)
            completed.add(name)

        for name in merged:
            if name in choices or installed[name]["enabled"]:
                check_graph(name)
    return ordered


def release_selection(plan):
    return {name: {"version": meta["version"], "sha256": meta["sha256"]} for name, meta in plan.items()}


def expected_state(saved):
    return {name: old | saved["targets"].get(name, {}) for name, old in saved["installed"].items()}


def package_location(data, name, version, sha256):
    require(NAME.fullmatch(name) and VERSION.fullmatch(version) and HASH.fullmatch(sha256),
            "Invalid installed module metadata")
    return contained(data, data / "packages" / name / f"{version}-{sha256[:16]}")


def package_contents(folder):
    require(folder.is_dir(), f"Installed package directory missing: {folder.parent.name}")
    result = {}
    for path, kind in directory_entries(folder):
        relative = path.relative_to(folder)
        require(kind != "link", f"Unexpected symlink in installed package: {folder.parent.name}")
        if kind == "file" and not (path.suffix == ".pyc" and "__pycache__" in relative.parts):
            result[relative.as_posix()] = digest(path)
    return result


def selected_package_hashes(data, installed):
    return {name: digest_json(package_contents(package_location(data, name, meta["version"], meta["sha256"])))
            for name, meta in installed.items()}


def reviewed_package(catalog, meta):
    path = contained(catalog, local_package(catalog, meta))
    require(path.is_file(), f"Reviewed archive missing: {meta['id']}")
    raw = read_limited(path, MAX_ARCHIVE)
    require(hashlib.sha256(raw).hexdigest() == meta["sha256"], f"Invalid archive digest: {meta['id']}")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        members = package_entries(archive)
        require(manifest(package_manifest(archive)) == manifest(meta),
                f"Archive manifest differs from the reviewed release: {meta['id']}")
        expected = {}
        remaining = MAX_UNPACKED
        for part in members:
            require(part.filename not in expected, f"Duplicate archive members: {meta['id']}")
            digest = hashlib.sha256()
            remaining -= read_package_entry(archive, part, digest.update, remaining)
            expected[part.filename] = digest.hexdigest()
    return raw, expected


def verified_package(data, catalog, meta, *, stage):
    raw, expected = reviewed_package(catalog, meta)
    folder = package_location(data, meta["id"], meta["version"], meta["sha256"])
    if stage and not folder.exists():
        folder.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder.parent) as directory:
            staged = Path(directory) / "package"
            Hub.extract(staged, raw, manifest(meta))
            staged.rename(folder)
    require(package_contents(folder) == expected, f"Installed package files differ: {meta['id']}")
    return len(expected)


def capture(data, catalog, entries, *, release=RELEASE, targets=TARGETS):
    installed = snapshot(data)
    plan = release_plan(data, entries, installed, cold=True, targets=targets)
    for meta in plan.values():
        reviewed_package(catalog, meta)
    verify_databases(data)
    return {"framework": release, "installed": installed, "targets": release_selection(plan),
            "config": config_hashes(data), "business": business_hashes(data),
            "installed_packages": selected_package_hashes(data, installed)}


def verify_state(data, catalog, plan, saved, *, before_start):
    require(snapshot(data, cold=before_start) == expected_state(saved),
            "Installed plugins or enabled flags differ from expected")
    config = config_hashes(data, cold=before_start)
    changed = sorted(key for key, value in saved["config"].items() if config.get(key) != value)
    require(not changed, "Existing configuration changed: " + ", ".join(changed))
    require(selected_package_hashes(data, saved["installed"]) == saved["installed_packages"],
            "Existing installed package files changed")
    if before_start:
        require(config == saved["config"], "Unexpected configuration change before startup")
        require(business_hashes(data) == saved["business"], "Business data changed before startup")
    count = verify_databases(data, cold=before_start)
    files = sum(verified_package(data, catalog, meta, stage=False) for meta in plan.values())
    print(f"PLUGIN_STATE_VERIFIED {len(saved['installed'])}; SQLITE_VERIFIED {count}; PACKAGE_FILES_VERIFIED {files}")


def apply(data, catalog, entries, saved, *, targets=TARGETS):
    framework = module_db(data)
    require(not cold_wal_size(framework), "Framework database WAL requires recovery before upgrading")
    sidecar_size(framework, "-shm")
    require(snapshot(data) == saved["installed"], "Plugin state changed since the cold snapshot")
    require(config_hashes(data) == saved["config"], "Configuration changed since the cold snapshot")
    require(business_hashes(data) == saved["business"], "Business data changed since the cold snapshot")
    require(selected_package_hashes(data, saved["installed"]) == saved["installed_packages"],
            "Installed package files changed since the cold snapshot")
    plan = release_plan(data, entries, saved["installed"], cold=True, targets=targets)
    require(release_selection(plan) == saved["targets"], "Release changed since the cold snapshot")
    for name, meta in plan.items():
        verified_package(data, catalog, meta, stage=True)
        if meta["version"] != saved["installed"][name]["version"]:
            print(f"STAGED {name} {meta['version']}")
    # Commit only the selected versions as one operation; do not load or start a plugin.
    with closing(sqlite3.connect(framework.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        require(plugin_state(db) == saved["installed"], "Plugin selection changed while staging packages")
        for name, meta in plan.items():
            if saved["installed"][name]["sha256"] == meta["sha256"]:
                continue
            value = manifest(meta)
            if "description" in meta:
                value["description"] = meta["description"]
            serialized = json.dumps(value)
            db.execute("UPDATE modules SET manifest=?,digest=? WHERE id=?", (serialized, meta["sha256"], name))
            db.execute("INSERT OR REPLACE INTO cached_versions VALUES (?, ?, ?, ?)",
                       (name, meta["version"], meta["sha256"], serialized))
        require(plugin_state(db) == expected_state(saved), "Unexpected version or enabled state before commit")
    verify_state(data, catalog, plan, saved, before_start=True)
    print("OFFLINE_UPGRADE_VERIFIED; no plugins started")


def main(*, release=RELEASE, targets=TARGETS, baseline_name=BASELINE):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("snapshot", "apply", "verify"),
                        help="snapshot/apply require a stopped service; verify may use SQLite lock files")
    parser.add_argument("--data", type=Path, required=True, help="absolute path to the selected data volume")
    parser.add_argument("--catalog", type=Path, required=True, help="absolute path to the reviewed catalog")
    parser.add_argument("--backup", type=Path, required=True, help="absolute path to the separate backup directory")
    args = parser.parse_args()
    try:
        require(FRAMEWORK_VERSION == release, "Run with the reviewed framework release")
        named = (args.data, args.catalog, args.backup)
        require(all(path.is_absolute() and path.is_dir() for path in named),
                "Specify three existing absolute directories")
        data, catalog, backup = roots = tuple(path.resolve() for path in named)
        require(not any(path.is_relative_to(other) for i, path in enumerate(roots)
                        for j, other in enumerate(roots) if i != j),
                "The data, catalog, and backup directories must be separate")
        require(module_db(data).is_file(), "Selected data volume is not initialized")
        baseline = contained(backup, backup / baseline_name)
        catalog_file = contained(catalog, catalog / "catalog.json")
        require(catalog_file.is_file(), "Reviewed catalog file missing")
        entries = decode_catalog(read_limited(catalog_file, MAX_CATALOG_BYTES))
        if args.action == "snapshot":
            saved = capture(data, catalog, entries, release=release, targets=targets)
            with baseline.open("x", encoding="utf-8") as file:
                json.dump(saved, file, sort_keys=True)
            print("COLD_SNAPSHOT_SAVED; no configuration content logged")
            return
        require(baseline.is_file(), "Cold snapshot not found")
        saved = json.loads(read_limited(baseline, MAX_CATALOG_BYTES))
        require(saved["framework"] == release, "Snapshot release mismatch")
        if args.action == "apply":
            apply(data, catalog, entries, saved, targets=targets)
        else:
            plan = release_plan(data, entries, saved["installed"], cold=False, targets=targets)
            require(release_selection(plan) == saved["targets"], "Release changed since the cold snapshot")
            verify_state(data, catalog, plan, saved, before_start=False)
    except ModuleError as exc:
        parser.exit(1, f"{exc}\n")
    except (KeyError, OSError, RuntimeError, TypeError, ValueError, sqlite3.Error, zipfile.BadZipFile) as exc:
        parser.exit(1, f"Upgrade validation failed ({type(exc).__name__})\n")


if __name__ == "__main__":
    main()
