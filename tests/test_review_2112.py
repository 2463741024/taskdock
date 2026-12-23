import os
import shutil
import sqlite3
import stat
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import plugin_storage as storage
from app import create_app
from lan_access import enable_lan_access, set_password, setup_password_cli
from module_runtime import Hub
from plugin_storage import Database
from test_skland import load_plugin


class ReviewRegressions(unittest.TestCase):
    def link_file(self, path, target):
        try:
            path.symlink_to(target)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("file symlinks require Windows developer mode")
            raise

    def test_safe_path_confines_missing_paths_and_rejects_invalid_components(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "owned"
            child = root / "missing" / "file"
            self.assertEqual(storage.safe_path(root, child), child.absolute())
            root.mkdir()
            file = root / "regular"
            file.touch()
            for path in (root.parent / "outside", root / ".." / "outside", file / "child"):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    storage.safe_path(root, path)
            with self.assertRaises(ValueError):
                Database(root, "", filename="../outside")
            self.assertFalse((root.parent / "outside").exists())
            if hasattr(os, "mkfifo"):
                os.mkfifo(root / "pipe")
                with self.assertRaises(ValueError):
                    storage.safe_path(root, root / "pipe")

    def test_reparse_attribute_alone_blocks_ancestor_and_regular_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            file = root / "file"
            file.touch()
            lstat = os.lstat
            for blocked in (root, file):
                def inspect(path, **kwargs):
                    result = lstat(path, **kwargs)
                    if Path(path) == blocked:
                        return SimpleNamespace(st_mode=result.st_mode, st_nlink=result.st_nlink,
                                               st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                    return result

                with self.subTest(blocked=blocked), patch("os.lstat", side_effect=inspect), \
                        self.assertRaises(ValueError):
                    storage.safe_path(root, file)

    def test_linked_ancestor_blocks_database_secrets_passwords_and_legacy_import(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            real = root / "real"
            real.mkdir()
            alias = root / "automation-workspace"
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(real), str(alias))
            else:
                alias.symlink_to(real, target_is_directory=True)
            db = Database(root / "plugin", "")
            for operation in (
                lambda: Database(alias / "sub", ""),
                lambda: storage.private_cipher(alias / "master.key"),
                lambda: storage.prepare_database(alias / "new.db"),
                lambda: set_password(alias / "lan-password.hash", "fixture-only"),
                lambda: storage.legacy_workspace_schedule(root / "plugin"),
                lambda: db.migrate_legacy([]),
            ):
                with self.subTest(operation=operation), self.assertRaises(ValueError):
                    operation()
            self.assertEqual(list(real.iterdir()), [])
            with db.connection() as connection:
                self.assertIsNone(connection.execute("SELECT * FROM migration").fetchone())

    def test_private_file_rejects_descriptor_mismatch_before_permission_repair(self):
        with tempfile.TemporaryDirectory() as temp:
            path, other = Path(temp) / "file", Path(temp) / "other"
            path.touch()
            other.touch()
            before = other.stat().st_mode
            fd = os.open(other, os.O_RDONLY)
            with patch("plugin_storage.os.open", return_value=fd), self.assertRaises(ValueError):
                with storage.private_file(path):
                    self.fail("wrong descriptor was exposed")
            self.assertEqual(other.stat().st_mode, before)

    def test_private_file_rejects_hard_link_before_permission_repair(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "owned"
            root.mkdir()
            other = root.parent / "other"
            other.touch()
            before = os.lstat(other)
            self.assertEqual(before.st_nlink, 1)
            path = root / "master.key"
            os.link(other, path)
            self.assertEqual(os.lstat(other).st_nlink, 2)
            self.assertEqual(os.lstat(path).st_nlink, 2)
            with self.assertRaises(ValueError):
                storage.safe_path(root, path)
            with self.assertRaises(ValueError):
                with storage.private_file(path):
                    pass
            self.assertEqual(other.stat().st_mode, before.st_mode)
            path.unlink()
            self.assertEqual(os.lstat(other).st_nlink, 1)

    def test_linked_or_dangling_private_files_are_not_reused_or_recreated(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db = Database(root / "plugin", "")
            other = root / "other"
            db.path.rename(other)
            self.link_file(db.path, other)
            with self.assertRaises(ValueError):
                with db.connection():
                    pass
            for name in ("master.key", "session.key", "lan-password.hash"):
                path = root / name
                path.symlink_to(root / "missing")
                with self.subTest(name=name), self.assertRaises(ValueError):
                    if name == "master.key":
                        storage.private_cipher(path)
                    elif name == "session.key":
                        enable_lan_access(None, SimpleNamespace(root=root))
                    else:
                        set_password(path, "fixture-only", replace=True)
                self.assertTrue(path.is_symlink())
            self.assertFalse((root / "missing").exists())

    def test_legacy_key_link_rolls_back_import_and_allows_repair(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            schema = "CREATE TABLE records(id INTEGER PRIMARY KEY, value TEXT)"
            legacy = Database(root / "automation-workspace", schema, filename="miyoushe.sqlite3")
            with legacy.connection() as db:
                db.execute("INSERT INTO records VALUES (1, ?)", (legacy.encrypt("fixture"),))
            target = Database(root / "plugin", schema)
            key = legacy.path.parent / "master.key"
            original = key.rename(root / "original")
            self.link_file(key, original)
            with self.assertRaises(ValueError):
                target.migrate_legacy(["records"], encrypted={"records": ["value"]})
            with target.connection() as db:
                self.assertIsNone(db.execute("SELECT * FROM migration").fetchone())
                self.assertIsNone(db.execute("SELECT * FROM records").fetchone())
            key.unlink()
            original.rename(key)
            counts = target.migrate_legacy(["records"], encrypted={"records": ["value"]})
            self.assertEqual(counts["imported"], 1)
            with target.connection() as db:
                self.assertEqual(target.decrypt(db.execute("SELECT value FROM records").fetchone()[0]), "fixture")

    def test_linked_password_blocks_active_session_login_setup_and_cli(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = create_app(root / "data", root / "catalog", lan_host="192.0.2.1",
                             allow_setup=True, background=False, bootstrap=False)
            with closing(app.extensions["taskdock"]) as hub:
                client = app.test_client()
                base = "http://localhost:8082"
                client.get("/access/setup", base_url=base)
                with client.session_transaction(base_url=base) as session:
                    csrf = session["access_csrf"]
                password = "test-only passphrase"
                reply = client.post("/access/setup", base_url=base,
                                    data=dict(csrf=csrf, password=password, confirm=password))
                self.assertEqual(reply.status_code, 302)
                self.assertEqual(client.get("/", base_url=base).status_code, 200)
                path = hub.root / "lan-password.hash"
                original = path.rename(root / "original")
                self.link_file(path, original)
                for dangling in (False, True):
                    if dangling:
                        original.unlink()
                    with self.subTest(dangling=dangling):
                        self.assertEqual(client.get("/", base_url=base).status_code, 503)
                        self.assertEqual(client.get("/access/setup", base_url=base).status_code, 503)
                        self.assertEqual(app.test_client().post("/access/login", base_url=base).status_code, 503)
                        with patch("lan_access.getpass") as prompt, self.assertRaisesRegex(SystemExit, "不可用"):
                            setup_password_cli(path)
                        prompt.assert_not_called()
                        with self.assertRaises(ValueError):
                            set_password(path, password, replace=True)
                        self.assertTrue(path.is_symlink())

    def test_invalid_password_path_blocks_setup_login_and_replacement(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = create_app(root / "data", root / "catalog", lan_host="192.0.2.1",
                             allow_setup=True, background=False, bootstrap=False)
            with closing(app.extensions["taskdock"]) as hub:
                client = app.test_client()
                base = "http://localhost:8082"
                self.assertEqual(client.get("/access/setup", base_url=base).status_code, 200)
                path = hub.root / "lan-password.hash"
                path.mkdir()
                for route in ("/", "/access/setup", "/access/login", "/api/modules"):
                    with self.subTest(route=route):
                        response = client.get(route, base_url=base)
                        self.assertEqual(response.status_code, 503)
                        self.assertNotIn(b"password_required", response.data)
                for replace in (False, True):
                    with self.subTest(replace=replace), self.assertRaises(ValueError):
                        set_password(path, "fixture-only", replace=replace)

    @unittest.skipUnless(os.name == "posix", "requires POSIX mode bits")
    def test_reopening_plugin_and_login_repairs_private_permissions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db = Database(root / "plugin", "")
            password = root / "data" / "lan-password.hash"
            password.parent.mkdir()
            set_password(password, "test-only passphrase")
            paths = (db.path, db.path.parent / "master.key", password)
            for path in paths:
                path.chmod(0o644)
            with db.connection():
                pass
            self.assertEqual(stat.S_IMODE(db.path.stat().st_mode), 0o600)
            Database(root / "plugin", "")
            app = create_app(password.parent, root / "catalog", lan_host="192.0.2.1",
                             background=False, bootstrap=False)
            with closing(app.extensions["taskdock"]):
                self.assertEqual(app.test_client().get("/access/login").status_code, 200)
                for path in paths:
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            session_key = password.parent / "session.key"
            session_key.chmod(0o644)
            app = create_app(password.parent, root / "catalog", lan_host="192.0.2.1",
                             background=False, bootstrap=False)
            with closing(app.extensions["taskdock"]):
                self.assertEqual(stat.S_IMODE(session_key.stat().st_mode), 0o600)

    def test_foreign_keys_on_framework_and_plugin_connections_keep_rollback_journal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            hub = Hub(root / "data", root / "catalog")
            plugin = Database(root / "plugin", "")
            try:
                with closing(hub.db()) as db, plugin.connection() as plugin_db:
                    for connection in (db, plugin_db):
                        self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "delete")
                        self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone(), (1,))
                        self.assertEqual(connection.execute("PRAGMA busy_timeout").fetchone(), (10_000,))
                        connection.executescript("CREATE TABLE parents(id INTEGER PRIMARY KEY);"
                                                 "CREATE TABLE children(id INTEGER REFERENCES parents(id));")
                        with self.assertRaises(sqlite3.IntegrityError):
                            connection.execute("INSERT INTO children VALUES (1)")
            finally:
                hub.close()

    @unittest.skipUnless(os.name == "posix", "requires POSIX mode bits")
    def test_private_files_are_created_and_existing_permissions_repaired(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            original_umask = os.umask(0o022)
            try:
                with closing(Hub(root / "data", root / "catalog")) as hub:
                    paths = (hub.root / "catalog.key", hub.root / "modules.sqlite3")
                    sealed = hub.cipher.encrypt(b"synthetic")
                    for path in paths:
                        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                        path.chmod(0o644)
                with closing(Hub(root / "data", root / "catalog")) as hub:
                    self.assertEqual(hub.cipher.decrypt(sealed), b"synthetic")
                    for path in paths:
                        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            finally:
                os.umask(original_umask)

    def test_login_limits_one_address_and_caps_aggregate_failures(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = create_app(root / "data", root / "catalog", lan_host="192.0.2.1",
                             background=False, bootstrap=False)
            self.addCleanup(app.extensions["taskdock"].close)
            password = "test-only passphrase"
            set_password(root / "data" / "lan-password.hash", password)

            def browser():
                client = app.test_client()
                client.get("/access/login")
                with client.session_transaction() as session:
                    return client, session["access_csrf"]

            def attempt(browser, address, value="wrong"):
                client, csrf = browser
                return client.post("/access/login", data={"csrf": csrf, "password": value},
                                   headers={"X-Forwarded-For": "198.51.100.99"},
                                   environ_overrides={"REMOTE_ADDR": address})

            source, owner = browser(), browser()
            with patch("lan_access.time.monotonic", return_value=60) as clock:
                for _ in range(8):
                    self.assertEqual(attempt(source, "192.0.2.2").status_code, 401)
                self.assertEqual(attempt(source, "::ffff:192.0.2.2").status_code, 429)
                self.assertEqual(attempt(owner, "192.0.2.3", password).status_code, 302)
                for index in range(4, 7):
                    for _ in range(8):
                        self.assertEqual(attempt(source, f"192.0.2.{index}").status_code, 401)
                self.assertEqual(attempt(source, "192.0.2.7").status_code, 429)
                clock.return_value = 121
                self.assertEqual(attempt(source, "192.0.2.7").status_code, 401)

    @unittest.skipUnless(shutil.which("node"), "requires local Node")
    def test_bridge_stderr_is_drained_and_only_known_categories_are_logged(self):
        load_plugin("ai-checkin", "test_review_ai_bridge")
        from test_review_ai_bridge.credit_bridge import CreditBridge, CreditError

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            script = root / "fixture.mjs"
            script.write_text(
                'process.stderr.write("fixture-private-content".repeat(40_000) + "\\n", () => {\n'
                '  throw new TypeError("fixture-private-stack");\n'
                '});\n', encoding="utf-8")
            with closing(CreditBridge(root / "data", script, reply_timeout=5)) as bridge:
                with self.assertLogs("taskdock.ai-checkin.bridge", level="WARNING") as logs:
                    with self.assertRaisesRegex(CreditError, "连接中断"):
                        bridge.call("status")
                self.assertIn("TypeError", str(logs.output))
                self.assertNotIn("fixture-private", str(logs.output))
                self.assertIsNone(bridge.diagnostics)
