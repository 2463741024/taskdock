import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from dock_manager import DockManager
from module_runtime import Hub, ModuleError, decode_catalog
from scripts import audit_maintenance as maintenance
from test_runtime import WORKING, release


BASE = {
    "miyoushe-account": "1.1.1",
    "genshin-redeem": "1.1.0",
    "automation-workspace": "1.3.1",
    "miyoushe-captcha": "1.1.0",
    "game-updates": "1.0.2",
}


class AuditOfflineUpgrade(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.data = root / "volume"
        self.backup = root / "backup"
        self.catalog = root / "catalog"
        self.backup.mkdir()
        self.catalog.mkdir()
        self.new = {}
        for name, version in BASE.items():
            requirements = ("miyoushe-account",) if name == "genshin-redeem" else ()
            release(self.catalog, name, version, WORKING, requires=requirements)
            if name != "game-updates":
                target = maintenance.TARGETS.get(name, "1.1.1")
                constraint = {"miyoushe-account": {"min": "1.1.2"}} if requirements else None
                self.new[name] = release(self.catalog, name, target, WORKING,
                                         requires=requirements, constraints=constraint)
        release(self.catalog, "feed-subscriptions", "1.0.2", WORKING)

        hub = Hub(self.data, self.catalog)
        try:
            for name, version in BASE.items():
                hub.install("local", name, version)
            manager = DockManager(hub)
            manager.bootstrap()
            manager.save_settings({"auto": False, "check": False})
            manager.remember_origin("miyoushe-account", "git-test")
            manager.remember_origin("miyoushe-captcha", "cache")
            with closing(hub.db()) as db, db:
                db.execute("UPDATE modules SET running=1 WHERE id IN ('miyoushe-account','genshin-redeem')")
        finally:
            hub.close()
        self.workspace_file = self.data / "data/automation-workspace/miyoushe.sqlite3"
        self.workspace_file.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.workspace_file)) as db, db:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("INSERT INTO settings VALUES ('sign_jitter_minutes','17')")
            db.execute("CREATE TABLE activity(detail TEXT)")
        self.sentinel = self.data / "data/miyoushe-captcha/local.test"
        self.sentinel.parent.mkdir()
        self.sentinel.write_bytes(b"existing private plugin data")

        self.entries = decode_catalog((self.catalog / "catalog.json").read_bytes())
        self.before = maintenance.snapshot(self.data)

    def command(self, action, *, backup=None):
        with redirect_stdout(StringIO()) as output, patch(
                "sys.argv", ["audit_maintenance", action, "--data", str(self.data),
                             "--catalog", str(self.catalog), "--backup", str(backup or self.backup)]), patch.object(
                maintenance, "FRAMEWORK_VERSION", maintenance.RELEASE):
            maintenance.main()
        return output.getvalue()

    def capture(self):
        return maintenance.capture(self.data, self.catalog, self.entries)

    def test_preserves_versions_sources_config_and_business_data(self):
        self.assertIn("COLD_SNAPSHOT_SAVED", self.command("snapshot"))
        saved = json.loads((self.backup / maintenance.BASELINE).read_text())
        old_data_hash = saved["business"]
        with patch.object(Hub, "activate", side_effect=AssertionError("plugin executed")):
            applied = self.command("apply")
            self.assertIn("OFFLINE_UPGRADE_VERIFIED", applied)
            self.assertLess(applied.index("STAGED miyoushe-account"), applied.index("STAGED genshin-redeem"))
            self.assertLess(applied.index("STAGED genshin-redeem"), applied.index("STAGED automation-workspace"))
        after = maintenance.snapshot(self.data)
        self.assertEqual(set(after), set(BASE))
        self.assertEqual(after["miyoushe-account"]["version"], "1.1.2")
        self.assertEqual(after["genshin-redeem"]["version"], "1.1.1")
        self.assertFalse(after["automation-workspace"]["enabled"])
        for name in ("miyoushe-captcha", "game-updates"):
            self.assertEqual(self.before[name], after[name])
        self.assertEqual(maintenance.config_hashes(self.data), saved["config"])
        self.assertEqual(maintenance.business_hashes(self.data), old_data_hash)
        self.assertNotIn("feed-subscriptions", after)
        self.assertEqual(self.sentinel.read_bytes(), b"existing private plugin data")
        with closing(sqlite3.connect(self.workspace_file)) as db, db:
            db.execute("INSERT INTO activity VALUES ('synthetic startup')")
        self.assertIn("SQLITE_VERIFIED 2", self.command("verify"))
        with closing(sqlite3.connect(self.data / "modules.sqlite3")) as db, db:
            db.execute("UPDATE dock_origins SET source='unexpected' WHERE id='miyoushe-account'")
        with self.assertRaisesRegex(SystemExit, "1"), patch("sys.stderr", new_callable=StringIO) as errors:
            self.command("verify")
        self.assertIn("dock_origins", errors.getvalue())

    def test_corrupt_package_never_switches_any_selection(self):
        saved = self.capture()
        self.new["genshin-redeem"].write_bytes(b"not the reviewed package")
        with redirect_stdout(StringIO()), self.assertRaisesRegex(
                ModuleError, "Invalid archive digest: genshin-redeem"):
            maintenance.apply(self.data, self.catalog, self.entries, saved)
        self.assertEqual(maintenance.snapshot(self.data), self.before)

    def test_catalog_cannot_relabel_archive_with_a_matching_digest(self):
        key = ("genshin-redeem", "1.1.1")
        self.entries[key] = {**self.entries[key], "title": "Unexpected catalog title"}
        with self.assertRaisesRegex(ModuleError, "Archive manifest differs"):
            self.capture()
        self.assertEqual(maintenance.snapshot(self.data), self.before)

    def test_refuses_backup_under_the_data_volume(self):
        nested = self.data / "nested-backup"
        nested.mkdir()
        with self.assertRaisesRegex(SystemExit, "1"), patch("sys.stderr", new_callable=StringIO) as errors:
            self.command("snapshot", backup=nested)
        self.assertIn("directories must be separate", errors.getvalue())
        self.assertFalse((nested / maintenance.BASELINE).exists())

    def test_rejects_package_path_reparse_point_inside_volume(self):
        saved = self.capture()
        meta = self.entries[("miyoushe-account", "1.1.2")]
        folder = maintenance.package_location(self.data, meta["id"], meta["version"], meta["sha256"])
        redirect = self.data / "package-redirect"
        redirect.mkdir()
        try:
            folder.symlink_to(redirect, target_is_directory=True)
        except (NotImplementedError, OSError):
            self.skipTest("Creating directory links is unavailable")
        with self.assertRaisesRegex(ModuleError, "Unexpected path or link"):
            maintenance.apply(self.data, self.catalog, self.entries, saved)
        self.assertEqual(maintenance.snapshot(self.data), self.before)
        self.assertEqual(list(redirect.iterdir()), [])

    def test_selection_write_failure_rolls_back_the_batch(self):
        saved = self.capture()
        with closing(sqlite3.connect(self.data / "modules.sqlite3")) as db, db:
            db.executescript("""
                CREATE TRIGGER fail_redeem_version BEFORE UPDATE OF manifest ON modules
                WHEN OLD.id='genshin-redeem' BEGIN SELECT RAISE(ABORT, 'mock commit failure'); END;
            """)
        with redirect_stdout(StringIO()), self.assertRaisesRegex(sqlite3.IntegrityError, "mock commit failure"):
            maintenance.apply(self.data, self.catalog, self.entries, saved)
        self.assertEqual(maintenance.snapshot(self.data), self.before)

    def test_cold_preflight_rejects_conflicting_manual_update(self):
        with closing(sqlite3.connect(self.data / "modules.sqlite3")) as db, db:
            db.execute("INSERT INTO dock_pending VALUES ('genshin-redeem',?,'synthetic request')",
                       (json.dumps({"manual": True, "sha256": self.before["genshin-redeem"]["sha256"]}),))
        with self.assertRaisesRegex(ModuleError, "Conflicting queued manual update: genshin-redeem"):
            self.capture()
        self.assertEqual(maintenance.snapshot(self.data), self.before)

    def test_checkpointed_wal_database_is_verified_without_creating_sidecars(self):
        with closing(sqlite3.connect(self.workspace_file)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        files = sorted(self.workspace_file.parent.iterdir())
        before = maintenance.business_hashes(self.data)
        self.assertEqual(files, [self.workspace_file])
        self.command("snapshot")
        self.command("apply")
        self.assertEqual(sorted(self.workspace_file.parent.iterdir()), files)
        self.assertEqual(maintenance.business_hashes(self.data), before)

    def leave_cold_wal(self):
        with tempfile.TemporaryDirectory() as location:
            live = Path(location).resolve() / self.workspace_file.name
            shutil.copyfile(self.workspace_file, live)
            with closing(sqlite3.connect(live)) as writer:
                self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
                writer.execute("PRAGMA wal_autocheckpoint=0")
                writer.execute("UPDATE settings SET value='42' WHERE key='sign_jitter_minutes'")
                writer.commit()
                shutil.copyfile(live, self.workspace_file)
                wal = self.workspace_file.with_name(self.workspace_file.name + "-wal")
                shutil.copyfile(live.with_name(live.name + "-wal"), wal)
        return wal

    def test_cold_reader_sees_committed_wal_frames_without_touching_original_files(self):
        wal = self.leave_cold_wal()
        before = maintenance.business_hashes(self.data)
        self.command("snapshot")
        self.command("apply")
        self.assertEqual(set(self.workspace_file.parent.iterdir()), {self.workspace_file, wal})
        self.assertEqual(maintenance.business_hashes(self.data), before)
        with maintenance.readonly(self.workspace_file) as db:
            self.assertEqual(db.execute("SELECT value FROM settings").fetchone(), ("42",))
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly database"):
                db.execute("UPDATE settings SET value='43'")

    def test_cold_reader_refuses_copy_larger_than_its_budget(self):
        wal = self.leave_cold_wal()
        budget = self.workspace_file.stat().st_size + wal.stat().st_size - 1
        with patch.object(maintenance, "MAX_WAL_COPY", budget), self.assertRaisesRegex(
                ModuleError, "SQLite WAL copy exceeds offline verification limit"):
            self.capture()
        self.assertEqual(set(self.workspace_file.parent.iterdir()), {self.workspace_file, wal})

    def test_cold_reader_does_not_use_a_partial_copy_if_its_source_changes(self):
        wal = self.leave_cold_wal()
        original = maintenance.copy_cold_file

        def grow_wal(path, target, info):
            original(path, target, info)
            if path == self.workspace_file:
                with wal.open("ab") as file:
                    file.write(b"simulated concurrent append")

        with patch.object(maintenance, "copy_cold_file", side_effect=grow_wal), self.assertRaisesRegex(
                ModuleError, "SQLite file changed during cold verification"):
            self.capture()
        self.assertEqual(set(self.workspace_file.parent.iterdir()), {self.workspace_file, wal})

    def test_online_verify_catches_setting_change_in_uncheckpointed_wal(self):
        self.command("snapshot")
        self.command("apply")
        with closing(sqlite3.connect(self.workspace_file)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            writer.execute("PRAGMA wal_autocheckpoint=0")
            self.assertIn("SQLITE_VERIFIED 2", self.command("verify"))
            writer.execute("UPDATE settings SET value='42'")
            writer.commit()
            with self.assertRaisesRegex(SystemExit, "1"), patch("sys.stderr", new_callable=StringIO) as errors:
                self.command("verify")
            self.assertIn("Existing configuration changed", errors.getvalue())

    def test_cold_reader_refuses_unresolved_rollback_journal(self):
        journal = self.workspace_file.with_name(self.workspace_file.name + "-journal")
        journal.write_bytes(b"synthetic unresolved rollback journal")
        with self.assertRaisesRegex(ModuleError, "Nonempty SQLite rollback journal"):
            self.capture()
        self.assertEqual(maintenance.snapshot(self.data), self.before)

    def test_package_selection_never_writes_an_uncheckpointed_framework_wal(self):
        saved = self.capture()
        framework = self.data / "modules.sqlite3"
        with closing(sqlite3.connect(framework)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("INSERT INTO dock_config VALUES ('test', 'true')")
            writer.commit()
            with self.assertRaisesRegex(ModuleError, "Framework database WAL requires recovery"):
                maintenance.apply(self.data, self.catalog, self.entries, saved)
            self.assertEqual(maintenance.snapshot(self.data, cold=False), self.before)

    def test_package_selection_rejects_nonregular_framework_sidecar(self):
        saved = self.capture()
        (self.data / "modules.sqlite3-shm").mkdir()
        with self.assertRaisesRegex(ModuleError, "Unexpected SQLite file type"):
            maintenance.apply(self.data, self.catalog, self.entries, saved)
        self.assertEqual(maintenance.snapshot(self.data), self.before)
