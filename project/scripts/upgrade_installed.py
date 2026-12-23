"""Prepare local plugin upgrades; apply only while the main container is stopped."""
import argparse
import json
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from module_runtime import Hub, ModuleError, check_framework, version_tuple


def check_update_state(db, candidates=None):
    tables = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE name IN ('dock_update_recovery', 'dock_pending')")}
    if ("dock_update_recovery" in tables
            and db.execute("SELECT 1 FROM dock_update_recovery LIMIT 1").fetchone()):
        raise ModuleError("存在未恢复的在线更新。请先用原版本在独立副本正常启动并核对恢复结果，再停机重试")
    if candidates is None or "dock_pending" not in tables:
        return
    for name, raw in db.execute("SELECT id, value FROM dock_pending ORDER BY id"):
        if name not in candidates:
            continue
        try:
            pending = json.loads(raw)
            if not isinstance(pending, dict):
                raise ValueError()
        except ValueError:
            raise ModuleError(f"插件 {name} 的待更新记录无效，请先处理该记录") from None
        if (pending.get("manual") and not pending.get("paused")
                and pending.get("sha256") != candidates[name]["sha256"]):
            raise ModuleError(f"插件 {name} 存在待执行的手动更新，请先取消该候选再离线升级")


def upgrade(hub, apply=False):
    saved = hub.installed()
    candidates = {}
    for meta in hub.local.values():
        previous = saved.get(meta["id"])
        if (previous and not meta.get("retired")
                and version_tuple(meta["version"]) > version_tuple(previous["version"])):
            check_framework(meta)
            if meta["id"] not in candidates or version_tuple(meta["version"]) > version_tuple(candidates[meta["id"]]["version"]):
                candidates[meta["id"]] = meta
    with closing(hub.db()) as db:
        check_update_state(db, candidates)
    ordered = []
    pending = dict(candidates)
    while pending:
        ready = [name for name, meta in pending.items() if not any(dep in pending for dep in meta["requires"])]
        if not ready:
            raise ModuleError("升级清单存在循环依赖")
        for name in ready:
            ordered.append(pending.pop(name))
    try:
        for meta in ordered:
            print(meta["id"], meta["version"], "apply" if apply else "prepare", flush=True)
            def perform(meta=meta):
                if apply:
                    hub.install("local", meta["id"], meta["version"], meta["sha256"])
                else:
                    hub.stage_package(meta, "local")
                return {"ok": True}
            hub.installations.submit(meta["id"], meta["version"], perform)
            # Drain log batches without printing private plugin configuration.
            seen = set()
            while True:
                job = hub.installations.snapshot()
                for entry in job["logs"]:
                    key = (entry["at"], entry["text"])
                    if key not in seen:
                        print(entry["text"], flush=True)
                        seen.add(key)
                if job["state"] not in ("running", "cancelling"):
                    if job["state"] != "succeeded":
                        raise ModuleError(job.get("error", job["phase"]))
                    break
                time.sleep(0.5)
    finally:
        if apply:
            with closing(hub.db()) as db, db:
                db.executemany("UPDATE modules SET running=? WHERE id=?",
                               [(int(meta["running"]), name) for name, meta in saved.items()])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", default="/data")
    parser.add_argument("--catalog", default="/catalog")
    parser.add_argument("--apply", action="store_true", help="Requires the main container to be stopped")
    args = parser.parse_args()
    database = Path(args.data).resolve() / "modules.sqlite3"
    if database.is_file():
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            check_update_state(db)
    hub = Hub(args.data, args.catalog)
    try:
        upgrade(hub, args.apply)
    finally:
        hub.close()
