"""Exercise the packaged 2.2.0 handoff and 2.1.18 rollback on synthetic Windows state."""
import hashlib
import argparse
import json
import shutil
import sqlite3
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path

from module_runtime import package_path
from scripts.build_offline_2_2_0 import BASELINE, TARGETS
from tests import PROJECT, WORKSPACE
from tests.check_offline_2_1_17 import RELEASES, command


INSTANCE = """
import json, sys
from pathlib import Path
from app import create_app
from module_runtime import FRAMEWORK_VERSION

state, catalog, phase, versions = sys.argv[1:]
versions = json.loads(versions)
app = create_app(state, catalog, local_maintenance=True, bootstrap=False, background=False)
hub = app.extensions["taskdock"]
try:
    if phase == "seed":
        dependencies = ("miyoushe-account", "skland-account")
        order = [*dependencies, *(name for name in versions if name not in dependencies)]
        for name in order:
            version = versions[name]
            hub.install("local", name, version)
        hub.change("automation-workspace", "start")
        store = hub.active["automation-workspace"].exports["store"]
        store.save_settings({**store.settings(), "auto_sign": False, "auto_redeem": False, "scan_at": "11:15"})
        for name in order:
            if name != "automation-workspace":
                hub.change(name, "start")
                if name == "genshin-events":
                    events = hub.active[name].wsgi.extensions["genshin_events"]
                    events.store.save_settings({**events.store.settings(), "auto_sync": False})
    assert {name: entry["version"] for name, entry in hub.installed().items()} == versions
    assert set(hub.active) == set(versions)
    store = hub.active["automation-workspace"].exports["store"]
    settings = store.settings()
    assert settings["scan_at"] == "11:15" and not settings["auto_sign"] and not settings["auto_redeem"]
    if FRAMEWORK_VERSION == "2.3.5":
        assert settings["sign_timezone"] == settings["scan_timezone"] == settings["timezone"]
    for name in ("ai-checkin", "miyoushe-sign", "genshin-redeem"):
        assert bool(hub.active[name].exports.get("schedule_autonomous_v1")) == (FRAMEWORK_VERSION != "2.1.18")
    if phase == "upgrade":
        hub.change("automation-workspace", "stop")
        assert set(hub.active) == set(versions) - {"automation-workspace"}
        hub.change("automation-workspace", "start")
    assert app.test_client().get("/health").json == {"ok": True, "degraded": False}
    print(FRAMEWORK_VERSION)
finally:
    hub.close()
"""


def main(patch_release=False, ui_release=False, policy_source=False, workbench_source=False,
         decoupled_source=False):
    source_upgrade = policy_source or workbench_source or decoupled_source
    previous, current = ("2.2.0", "2.2.1") if patch_release else ("2.1.18", "2.2.0")
    old_versions = BASELINE | {"miyoushe-account": "1.1.2", "skland-account": "1.0.3"}
    new_versions = old_versions | TARGETS
    if patch_release:
        old_versions = new_versions
        new_versions = old_versions | {"ai-checkin": "1.4.7", "skland-sign": "1.3.3"}
    if ui_release or source_upgrade:
        previous, current = "2.2.1", "2.3.0"
        old_versions = new_versions | {"ai-checkin": "1.4.7", "skland-sign": "1.3.3", "mail-delivery": "1.3.9"}
        new_versions = old_versions | {"automation-workspace": "1.4.4", "mail-delivery": "1.3.10"}
    if source_upgrade:
        previous, current = "2.3.0", "2.3.4" if workbench_source else "2.3.1"
        old_versions = new_versions | {"game-updates": "1.0.6"}
        new_versions = old_versions | {"automation-workspace": "1.4.5", "mail-delivery": "1.3.11",
                                      "game-updates": "1.0.7", "genshin-events": "1.0.11"}
    if workbench_source:
        new_versions |= {"automation-workspace": "1.4.8", "miyoushe-sign": "1.3.5"}
    if decoupled_source:
        current = "2.3.5"
        new_versions |= {"automation-workspace": "1.4.9", "miyoushe-sign": "1.3.6",
                         "genshin-redeem": "1.1.8", "mail-delivery": "1.3.12"}
    # The workspace's archive and current Python imports remain separate.
    with tempfile.TemporaryDirectory(prefix=f"offline-{current}-", dir=WORKSPACE / "build") as directory:
        root = Path(directory)
        old, new = root / "old", root / "new"
        for version, destination in ((previous, old), (current, new)):
            if source_upgrade and version == current:
                new = PROJECT
                continue
            with tarfile.open(RELEASES / f"taskdock-upgrade-{version}.tar.gz") as archive:
                archive.extractall(destination, filter="data")
        current_catalog = PROJECT / "catalog"
        source_rows = json.loads((current_catalog / "catalog.json").read_text(encoding="utf-8"))["modules"]
        rows = [row for row in source_rows if old_versions.get(row["id"]) == row["version"]]
        assert len(rows) == len(old_versions)
        catalog = root / "catalog"
        for row in rows:
            relative = package_path(row)
            destination = catalog / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(current_catalog / relative, destination)
            assert hashlib.sha256(destination.read_bytes()).hexdigest() == row["sha256"]
        (catalog / "catalog.json").write_text(json.dumps({"modules": rows}), encoding="utf-8")
        original, upgraded = root / "original", root / "upgraded"
        assert command(old, "-c", INSTANCE, original, catalog, "seed", json.dumps(old_versions)).strip() == previous
        fixture = Path("data", "miyoushe-sign", "fixture.sqlite")
        with closing(sqlite3.connect(original / fixture)) as db, db:
            db.execute("CREATE TABLE fixture(value TEXT)")
            db.execute("INSERT INTO fixture VALUES ('preserved')")
        shutil.copytree(original, upgraded)
        upgrade_catalog = new / "catalog"
        for apply in ([], ["--apply"]):
            command(new, "scripts/upgrade_installed.py", "--data", upgraded, "--catalog", upgrade_catalog, *apply)
        assert command(new, "-c", INSTANCE, upgraded, upgrade_catalog, "upgrade",
                       json.dumps(new_versions)).strip() == current
        if ui_release or source_upgrade:
            backup_test = """
import sys
from scripts.backup_volume import export_volume, restore_volume

source, backup, destination = sys.argv[1:]
password = b'fixture-only-passphrase'
count = export_volume(source, backup, password)
assert count >= 4
assert restore_volume(backup, password) == count
assert restore_volume(backup, password, destination) == count
"""
            restored = root / "restored"
            command(new, "-c", backup_test, upgraded, root / "fixture.tdb", restored)
            assert command(new, "-c", INSTANCE, restored, upgrade_catalog, "upgrade",
                           json.dumps(new_versions)).strip() == current
        assert command(old, "-c", INSTANCE, original, catalog, "rollback", json.dumps(old_versions)).strip() == previous
        assert (upgraded / fixture).read_bytes() == (original / fixture).read_bytes()
        for state in (original, upgraded):
            for filename in state.rglob("*.sqlite3"):
                with closing(sqlite3.connect(filename)) as db:
                    assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
        print(f"OFFLINE_UPGRADE_ROLLBACK_OK framework={previous}/{current}/{previous} "
              f"plugins={len(new_versions)} autonomous=3")
        if ui_release or source_upgrade:
            print("ENCRYPTED_VOLUME_RESTORE_OK")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--patch-release", action="store_true")
    mode.add_argument("--ui-release", action="store_true")
    mode.add_argument("--policy-source", action="store_true")
    mode.add_argument("--workbench-source", action="store_true")
    mode.add_argument("--decoupled-source", action="store_true")
    args = parser.parse_args()
    main(args.patch_release, args.ui_release, args.policy_source, args.workbench_source, args.decoupled_source)
