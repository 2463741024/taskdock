import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
from module_runtime import ModuleError
from scripts import backup_volume


class VolumeBackupTests(unittest.TestCase):
    def test_cold_export_recovers_hot_journal_in_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plugin = root / "source" / "data" / "fixture"
            plugin.mkdir(parents=True)
            path = plugin / "state.sqlite3"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE fixture(value TEXT)")
                db.executemany("INSERT INTO fixture VALUES (?)", [("a" * 3000,)] * 80)
            subprocess.run([sys.executable, "-c", """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA cache_size=4")
db.execute("BEGIN IMMEDIATE")
db.execute("UPDATE fixture SET value=?", ("b" * 3000,))
os._exit(0)
""", str(path)], check=True)
            journal = path.with_name(path.name + "-journal")
            self.assertGreater(journal.stat().st_size, 512)
            before = (path.read_bytes(), journal.read_bytes())
            password = b"synthetic-password"
            backup, restored = root / "fixture.tdb", root / "restored"
            backup_volume.export_volume(root / "source", backup, password, plugins=("fixture",))
            backup_volume.restore_volume(backup, password, restored)
            self.assertEqual((path.read_bytes(), journal.read_bytes()), before)
            with closing(sqlite3.connect(restored / "data" / "fixture" / path.name)) as db:
                self.assertEqual(db.execute("SELECT DISTINCT value FROM fixture").fetchall(), [("a" * 3000,)])

    def test_publish_respects_existing_file_and_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, destination = root / "staged", root / "target"
            source.write_text("candidate")
            destination.write_text("original")
            with self.assertRaises(ModuleError):
                backup_volume.publish_new(source, destination)
            self.assertEqual(destination.read_text(), "original")
            source_dir, destination_dir = root / "staged-dir", root / "target-dir"
            source_dir.mkdir()
            destination_dir.mkdir()
            (source_dir / "complete").touch()
            with self.assertRaises(ModuleError):
                backup_volume.publish_new(source_dir, destination_dir)
            self.assertEqual(list(destination_dir.iterdir()), [])
            backup_volume.publish_new(source_dir, root / "restored")
            self.assertTrue((root / "restored" / "complete").is_file())

    def test_selected_business_data_restores_without_host_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            plugin = source / "data" / "ai-checkin"
            plugin.mkdir(parents=True)
            (plugin / "master.key").write_bytes(b"synthetic-key")
            (source / "data" / "code-redemption").mkdir()
            (source / "packages").mkdir()
            with closing(sqlite3.connect(plugin / "state.sqlite3")) as db, db:
                db.execute("CREATE TABLE fixture (value TEXT)")
                db.execute("INSERT INTO fixture VALUES ('saved')")
            password = b"synthetic-password"
            backup, destination = root / "business.tdb", root / "new"
            self.assertEqual(backup_volume.export_volume(source, backup, password, plugins=["ai-checkin"]), 1)
            self.assertEqual(backup_volume.restore_volume(backup, password, destination), 1)
            self.assertEqual({item.name for item in destination.iterdir()}, {"data"})
            self.assertEqual({item.name for item in (destination / "data").iterdir()}, {"ai-checkin"})
            self.assertEqual((destination / "data" / "ai-checkin" / "master.key").read_bytes(), b"synthetic-key")

    def test_online_snapshot_reserves_all_writers_and_recovers_committed_wal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "source"
            plugin = source / "data" / "fixture"
            plugin.mkdir(parents=True)
            files = [source / "modules.sqlite3", plugin / "state.sqlite3"]
            with closing(sqlite3.connect(files[0])) as framework, closing(sqlite3.connect(files[1])) as writer:
                for db in (framework, writer):
                    db.execute("PRAGMA journal_mode=WAL")
                    db.execute("PRAGMA wal_autocheckpoint=0")
                    with db:
                        db.execute("CREATE TABLE fixture (value TEXT)")
                        db.execute("INSERT INTO fixture VALUES ('original')")
                writer.execute("BEGIN IMMEDIATE")
                backup = root / "volume.tdb"
                with self.assertRaisesRegex(ModuleError, "仍有写入"):
                    backup_volume.export_volume(source, backup, b"synthetic-password", online=True)
                self.assertFalse(backup.exists())
                writer.execute("ROLLBACK")

                coordinate = backup_volume.coordinate_databases

                @contextmanager
                def attempt_concurrent_writes(*args, **kwargs):
                    with coordinate(*args, **kwargs):
                        for db in (writer, framework):
                            db.execute("PRAGMA busy_timeout=0")
                            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                                db.execute("INSERT INTO fixture VALUES ('blocked')")
                        yield

                with patch.object(backup_volume, "coordinate_databases", attempt_concurrent_writes):
                    self.assertEqual(backup_volume.export_volume(source, backup, b"synthetic-password", online=True), 2)
                with writer:
                    writer.execute("INSERT INTO fixture VALUES ('after snapshot')")
                with framework:
                    framework.execute("INSERT INTO fixture VALUES ('after snapshot')")
            restored = root / "restored"
            self.assertEqual(backup_volume.restore_volume(backup, b"synthetic-password", restored), 2)
            for path in files:
                with closing(sqlite3.connect(restored / path.relative_to(source))) as db:
                    self.assertEqual(db.execute("SELECT value FROM fixture").fetchall(), [("original",)])

    def test_wal_and_encrypted_credential_restore_and_wrong_password(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "source"
            plugin = source / "data" / "fixture"
            plugin.mkdir(parents=True)
            key = Fernet.generate_key()
            (plugin / "master.key").write_bytes(key)
            (source / "session.key").write_bytes(b"invalidated-fixture-session")
            with closing(sqlite3.connect(source / "modules.sqlite3")) as db, db:
                db.execute("CREATE TABLE modules (id TEXT PRIMARY KEY)")
                db.execute("INSERT INTO modules VALUES ('fixture')")
            with closing(sqlite3.connect(plugin / "state.sqlite3")) as writer:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("PRAGMA wal_autocheckpoint=0")
                with writer:
                    writer.execute("CREATE TABLE secrets (value BLOB)")
                    writer.execute("INSERT INTO secrets VALUES (?)", (Fernet(key).encrypt(b"fixture payload"),))
                wal = plugin / "state.sqlite3-wal"
                original = wal.read_bytes()
                backup = root / "volume.tdb"
                password = b"synthetic-password"
                self.assertEqual(backup_volume.export_volume(source, backup, password), 2)
                self.assertEqual(wal.read_bytes(), original)
            restored = root / "restored"
            with self.assertRaisesRegex(ModuleError, "口令错误"):
                backup_volume.restore_volume(backup, b"other-password", restored)
            self.assertFalse(restored.exists())
            self.assertEqual(backup_volume.restore_volume(backup, password), 2)
            self.assertEqual(backup_volume.restore_volume(backup, password, restored), 2)
            written = restored / "data" / "fixture"
            self.assertFalse((restored / "session.key").exists())
            self.assertFalse((written / "state.sqlite3-wal").exists())
            with closing(sqlite3.connect(written / "state.sqlite3")) as db:
                blob = db.execute("SELECT value FROM secrets").fetchone()[0]
            self.assertEqual(Fernet((written / "master.key").read_bytes()).decrypt(blob), b"fixture payload")
            damaged = root / "damaged.tdb"
            damaged.write_bytes(backup.read_bytes()[:-1])
            with self.assertRaises(ModuleError):
                backup_volume.restore_volume(damaged, password)
            with self.assertRaisesRegex(ModuleError, "尚不存在"):
                backup_volume.restore_volume(backup, password, restored)

    def test_changed_source_does_not_publish_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "source"
            source.mkdir()
            with closing(sqlite3.connect(source / "modules.sqlite3")) as db, db:
                db.execute("CREATE TABLE modules (id TEXT PRIMARY KEY)")
            (source / "catalog.key").write_bytes(b"fixture")
            original = backup_volume.copy_cold_file

            def write_during_snapshot(path, target, info):
                original(path, target, info)
                path.write_bytes(b"modified after copy")

            backup = root / "volume.tdb"
            with patch.object(backup_volume, "copy_cold_file", write_during_snapshot):
                with self.assertRaisesRegex(ModuleError, "发生变化"):
                    backup_volume.export_volume(source, backup, b"synthetic-password")
            self.assertFalse(backup.exists())
