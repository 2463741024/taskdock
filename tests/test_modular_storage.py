import json
import sqlite3
import shutil
import tempfile
import unittest
from unittest.mock import patch
from contextlib import closing
from pathlib import Path

from module_runtime import Hub
from test_runtime import ROOT, release
from scripts.build_layout_release import AI_BRIDGE


VERSIONS = {
    name: json.loads((ROOT / "modules_src" / name / "module.json").read_text(encoding="utf-8"))["version"]
    for name in ("automation-workspace", "miyoushe-account", "ai-checkin", "miyoushe-sign",
                 "genshin-redeem", "mail-delivery")
}


def source_catalog(path):
    for name in VERSIONS:
        directory = ROOT / "modules_src" / name
        meta = json.loads((directory / "module.json").read_text(encoding="utf-8"))
        files = {file.relative_to(directory).as_posix(): file.read_text(encoding="utf-8")
                 for file in directory.rglob("*") if file.is_file()
                 and file.suffix in (".py", ".json", ".html", ".css", ".js", ".mjs")
                 and file.name not in ("__init__.py", "module.json")}
        if name == "ai-checkin":
            files.pop("credit_bridge.py", None)
        release(path, name, meta["version"], (directory / "__init__.py").read_text(encoding="utf-8"),
                requires=meta["requires"], constraints=meta.get("requires_versions"), files=files,
                schedule=meta.get("schedule"))


class ModularStorage(unittest.TestCase):
    def test_mail_queue_migration_keeps_ambiguous_attempts_terminal(self):
        from test_skland import load_plugin
        mail = load_plugin("mail-delivery", "test_migrated_mail")
        with tempfile.TemporaryDirectory() as temp:
            with closing(sqlite3.connect(Path(temp) / "state.sqlite3")) as db, db:
                db.execute("""CREATE TABLE redemption_update(id INTEGER PRIMARY KEY,codes TEXT NOT NULL,
                           report TEXT,attempted INTEGER DEFAULT 0,sent INTEGER DEFAULT 0,
                           delivery_state TEXT DEFAULT 'queued')""")
                db.executemany("""INSERT INTO redemption_update(id,codes,report,attempted,delivery_state)
                                  VALUES (?, '{}', 'old', 100, ?)""",
                               [(1, "sending"), (2, "queued"), (3, "retry")])
            for _ in range(2):
                store = mail.Store(Path(temp), lambda _: None)
                self.assertIsNone(store.claim_code_mail(1899))
            self.assertEqual(store.claim_code_mail(1900), (3, "old"))
            store.finish_code_mail(3, "failed", now=1900)
            store.maintain(1900 + 30 * 86400)
            for ident in (1, 2, 3):
                store.enqueue_report(ident, "duplicate")
            with store.connection() as db:
                self.assertEqual(db.execute("SELECT delivery_state,report FROM redemption_update ORDER BY id").fetchall(),
                                 [("uncertain", ""), ("uncertain", ""), ("failed", "")])

    def test_cleared_credit_directory_does_not_reimport_legacy_data(self):
        from test_skland import load_plugin

        load_plugin("ai-checkin", "test_credit_migration")
        from test_credit_migration.credit_bridge import CreditBridge
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            legacy = root / "automation-workspace" / "credit"
            legacy.mkdir(parents=True)
            (legacy / "fixture").touch()
            target = root / "ai-checkin"
            with closing(CreditBridge(target, None)) as bridge:
                self.assertTrue((bridge.directory / "fixture").is_file())
            destination = (target / "credit").resolve()
            self.assertEqual(destination, root / "ai-checkin" / "credit")
            shutil.rmtree(destination)
            with closing(CreditBridge(target, None)) as bridge:
                self.assertTrue(bridge.directory.is_dir())
                self.assertFalse((bridge.directory / "fixture").exists())
            self.assertTrue((legacy / "fixture").is_file())

    @patch.dict("module_runtime.MINIMUM_START_VERSIONS", clear=True)
    def test_legacy_migration_ownership_restart_and_mail_deduplication(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            hub = Hub(root / "state", ROOT / "catalog")
            hub.install("local", "automation-workspace", "1.1.1")
            hub.change("automation-workspace", "start")
            old = hub.active["automation-workspace"].exports["store"]
            old.save_settings(dict(old.settings(), auto_sign=False, auto_redeem=False))
            account = {"uid": "10000", "source": "cookie", "stoken": "private-test-token", "roles": []}
            old.save_account(account)
            with old.connection() as db:
                db.execute("CREATE TABLE IF NOT EXISTS account_note (uid TEXT PRIMARY KEY, note TEXT NOT NULL)")
                db.execute("INSERT INTO account_note VALUES ('10000', '主号')")
            old.save_mail({"host": "smtp.example.invalid", "password": "private-smtp-token",
                           "enabled": False, "redeem_enabled": False})
            old.record_check("2026-11-27", "10000", "community", "测试账号", "成功", "已打卡")
            old.set_checked("10000", "2026-11-27")
            old.mark_batch("2026-11-27")
            old.claim_mail("2026-11-27", 1)
            old.finish_mail("2026-11-27")
            old.set_redeemed(account, ("hk4e_cn", "cn_gf01", "20000"), "OLD", 0)
            with old.connection() as db:
                db.execute("INSERT INTO redemption_update(codes, report, sent) VALUES ('{}', '已发送', 1)")
                db.execute("INSERT INTO redemption_update(codes, report) VALUES ('{}', '待发送')")
                db.execute("INSERT INTO redemption_update(codes) VALUES ('{}')")
            legacy = old.path
            legacy_bytes = legacy.read_bytes()
            credit = legacy.parent / "credit"
            credit.mkdir()
            (credit / "account-test").write_text("private-ai-test-token")
            hub.close()

            catalog = root / "catalog"
            catalog.mkdir()
            source_catalog(catalog)
            hub = Hub(root / "state", catalog)
            try:
                for name, version in VERSIONS.items():
                    hub.install("local", name, version)
                from scripts.migrate_plugin_data import migrate
                migrate(hub)
                for name in VERSIONS:
                    hub.change(name, "start")
                    if name == "automation-workspace":
                        legacy_bytes = legacy.read_bytes()
                api = {name: hub.active[name].exports for name in VERSIONS}
                store = api["automation-workspace"]["store"]
                account_api = api["miyoushe-account"]
                self.assertNotIn("api", api["automation-workspace"])
                self.assertEqual(account_api["accounts"]()[0]["note"], "主号")
                self.assertEqual(account_api["accounts"]()[0]["stoken"], "private-test-token")
                with account_api["connect"]() as client:
                    self.assertIn("model", client.device)
                self.assertTrue(api["miyoushe-sign"]["checked"]("10000", "2026-11-27"))
                self.assertEqual(store.statistics("2026-11-27")["redeemed"], 1)
                self.assertEqual(api["mail-delivery"]["mail"]()["password"], "private-smtp-token")
                self.assertFalse(api["mail-delivery"]["claim_mail"]("2026-11-27", 999999))
                api["mail-delivery"]["send_codes"]()
                pending = api["mail-delivery"]["claim_code_mail"](999999)
                self.assertEqual(pending, (2, "待发送"))
                api["mail-delivery"]["finish_code_mail"](2)
                api["genshin-redeem"]["complete_code_update"](3, "新完成")
                api["mail-delivery"]["send_codes"]()
                self.assertEqual(api["mail-delivery"]["claim_code_mail"](999999), (3, "新完成"))
                api["mail-delivery"]["finish_code_mail"](3)
                api["mail-delivery"]["send_codes"]()
                self.assertIsNone(api["mail-delivery"]["claim_code_mail"](9999999))
                self.assertEqual(legacy.read_bytes(), legacy_bytes)
                self.assertTrue((credit / "account-test").is_file())
                for name in ("miyoushe-account", "mail-delivery"):
                    raw = (root / f"state/data/{name}/state.sqlite3").read_bytes()
                    self.assertNotIn(b"private-test-token", raw)
                    self.assertNotIn(b"private-smtp-token", raw)
                self.assertNotEqual((legacy.parent / "master.key").read_bytes(),
                                    (root / "state/data/miyoushe-account/master.key").read_bytes())
                account_api["remove_account"]("10000")
                for name in reversed(VERSIONS):
                    hub.change(name, "stop")
                # Restart without the workbench: account and AI storage remain usable.
                hub.change("miyoushe-account", "start")
                hub.change("ai-checkin", "start")
                self.assertEqual(hub.active["miyoushe-account"].exports["accounts"](), [])
                self.assertNotIn("automation-workspace", hub.active)
                if shutil.which("node"):
                    self.assertEqual(hub.active["ai-checkin"].exports["call"]("status")["accounts"], [])
                for name in ("miyoushe-sign", "genshin-redeem", "mail-delivery"):
                    hub.change(name, "start")
                self.assertEqual(hub.active["miyoushe-sign"].exports["report"]("2026-11-27")[0][3], "成功")
                self.assertEqual(hub.active["genshin-redeem"].exports["redeemed_count"](), 1)
                self.assertEqual(hub.active["mail-delivery"].exports["mail"]()["password"], "private-smtp-token")
                for name, expected in {
                    "miyoushe-account": {"account", "account_note", "settings", "migration"},
                    "miyoushe-sign": {"checked", "check_result", "check_result_time", "completed_batch", "migration",
                                     "retry_target", "automatic_retry", "retry_identity", "sign_schedule"},
                    "genshin-redeem": {"redemption", "redemption_attempt", "discovered_code",
                                       "redemption_update", "migration", "scan_schedule", "scan_interval"},
                    "mail-delivery": {"settings", "daily_mail", "redemption_update", "signin_delivery",
                                      "signin_collection", "migration"},
                }.items():
                    with closing(sqlite3.connect(root / f"state/data/{name}/state.sqlite3")) as db:
                        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    self.assertEqual(tables, expected)
            finally:
                hub.close()

    def test_failed_migration_is_atomic_and_retryable(self):
        from plugin_storage import Database
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old = Database(root / "automation-workspace",
                           "CREATE TABLE account (uid TEXT PRIMARY KEY, credentials TEXT NOT NULL)",
                           filename="miyoushe.sqlite3")
            with old.connection() as db:
                db.execute("INSERT INTO account VALUES ('1', ?)", (old.encrypt({"uid": "1"}),))
                db.execute("INSERT INTO account VALUES ('2', 'damaged')")
            new = Database(root / "miyoushe-account",
                           "CREATE TABLE account (uid TEXT PRIMARY KEY, credentials TEXT NOT NULL)")
            with self.assertRaises(Exception):
                new.migrate_legacy(("account",), encrypted={"account": ("credentials",)})
            with new.connection() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM account").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM migration").fetchone()[0], 0)
            with old.connection() as db:
                db.execute("DELETE FROM account WHERE uid='2'")
            new.migrate_legacy(("account",), encrypted={"account": ("credentials",)})
            with new.connection() as db:
                self.assertEqual(new.decrypt(db.execute("SELECT credentials FROM account").fetchone()[0]),
                                 {"uid": "1"})
