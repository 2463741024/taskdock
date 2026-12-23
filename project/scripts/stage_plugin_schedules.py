"""Stage these plugin packages and adapt the preceding NAS deployment script."""
import hashlib
import json
import shutil
import sys
import tarfile
from pathlib import Path

from offline_plugin_schedules import TARGETS


ROOT = Path(__file__).resolve().parents[1]


def stage(directory):
    catalog = ROOT / "catalog"
    payload = directory / "payload"
    index = json.loads((catalog / "catalog.json").read_bytes())
    rows = [row for row in index["modules"] if TARGETS.get(row["id"]) == row["version"]]
    assert len(rows) == len(TARGETS)
    for row in rows:
        relative = Path("packages", row["id"], row["version"] + ".zip")
        source = catalog / relative
        assert hashlib.sha256(source.read_bytes()).hexdigest() == row["sha256"]
        destination = payload / "catalog" / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
    (payload / "catalog/catalog.json").write_text(
        json.dumps({"modules": rows}, ensure_ascii=False), encoding="utf-8")
    (payload / "scripts").mkdir()
    for name in ("audit_maintenance.py", "offline_plugin_schedules.py"):
        shutil.copy2(ROOT / "scripts" / name, payload / "scripts" / name)
    archive = directory / "payload.tar.gz"
    with tarfile.open(archive, "w:gz") as result:
        for name in ("catalog", "scripts"):
            result.add(payload / name, arcname=name)
    print(hashlib.sha256(archive.read_bytes()).hexdigest())

    shell = (directory / "deploy_code_metadata.sh").read_text(encoding="utf-8")
    changes = {
        ".taskdock-daily-code-scan.dNAbwxWo/runtime-catalog":
            ".taskdock-code-metadata.1olG64st/runtime-catalog",
        "old_volume=taskdock_taskdock-data-daily-code-scan-20261204":
            "old_volume=taskdock_taskdock-data-code-metadata-20261204",
        "new_volume=taskdock_taskdock-data-code-metadata-20261204":
            "new_volume=taskdock_taskdock-data-plugin-schedules-20261204",
        "code-metadata-isolated": "plugin-schedules-isolated",
        '"$base"/.taskdock-code-metadata.*': '"$base"/.taskdock-plugin-schedules.*',
        "offline_code_metadata.py": "offline_plugin_schedules.py",
        ".taskdock-compose-code-metadata.": ".taskdock-compose-plugin-schedules.",
        '[("genshin-redeem", "1.1.4")]': repr(sorted(TARGETS.items())),
        '[(row["id"], row["version"]) for row in new]':
            'sorted((row["id"], row["version"]) for row in new)',
        '(("miyoushe-account", "1.1.2"), ("genshin-redeem", "1.1.3"))':
            '(("miyoushe-account", "1.1.2"), ("genshin-redeem", "1.1.4"),'
            ' ("miyoushe-sign", "1.3.0"), ("automation-workspace", "1.3.8"))',
        """    with closing(hub.db()) as db, db:
        db.execute("UPDATE modules SET running=1 WHERE id IN ('miyoushe-account', 'genshin-redeem')")""":
            """    hub.change("automation-workspace", "start")
    store = hub.active["automation-workspace"].exports["store"]
    store.save_settings(dict(store.settings(), auto_redeem=False, auto_sign=False,
                             scan_at="18:45", sign_at="09:15", sign_jitter_minutes=61))
    store.claim_daily_scan("2026-12-04")
    hub.change("automation-workspace", "stop")
    with closing(hub.db()) as db, db:
        db.execute("UPDATE modules SET running=1")""",
        '        if [[ $branch == new ]]; then maintain verify "$fixture/new" "$fixture/evidence"; fi':
            '''        if [[ $branch == new ]]; then
            maintain verify "$fixture/new" "$fixture/evidence"
            docker exec -i "$fixture_name" python -B - <<'PY'
import json
import sqlite3
import time
from contextlib import closing

root = "/data/data/"
def migrated(path, query):
    with closing(sqlite3.connect(root + path)) as db:
        for _ in range(20):
            row = db.execute(query).fetchone()
            if row is not None:
                return row
            time.sleep(1)
    raise AssertionError("Schedule migration did not complete: " + path)

with closing(sqlite3.connect(root + "automation-workspace/miyoushe.sqlite3")) as db:
    seed = json.loads(db.execute("SELECT value FROM settings WHERE key IN ('device', 'scheduler_id') "
                                 "ORDER BY key LIMIT 1").fetchone()[0])["id"]
config, last_day = migrated("genshin-redeem/state.sqlite3", "SELECT config, last_day FROM scan_schedule")
assert json.loads(config)["scan_at"] == "18:45" and last_day == "2026-12-04"
config, migrated_seed = migrated("miyoushe-sign/state.sqlite3", "SELECT config, seed FROM sign_schedule")
config = json.loads(config)
assert config["sign_at"] == "09:15" and config["sign_jitter_minutes"] == 61 and migrated_seed == seed
print("SCHEDULE_MIGRATION_VERIFIED")
PY
        fi''',
        "taskdock.release=code-metadata-20261204": "taskdock.release=plugin-schedules-20261204",
        "offline-code-metadata-before.json": "offline-plugin-schedules-before.json",
        '{"genshin-redeem": "1.1.4"}': repr(TARGETS),
    }
    for old, new in changes.items():
        assert shell.count(old) == 1, old
        shell = shell.replace(old, new)
    (directory / "deploy_plugin_schedules.sh").write_text(shell, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    stage(Path(sys.argv[1]))
