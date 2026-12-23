import importlib.util
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from module_runtime import Hub
from plugin_storage import Database
from test_modular_storage import VERSIONS, source_catalog
from test_runtime import ROOT
from test_skland import load_plugin


def load_file(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SignPresentation(unittest.TestCase):
    def test_game_order_for_roles_and_report(self):
        miyoushe = load_file(
            "sign_presentation_miyoushe",
            "modules_src/miyoushe-account/miyoushe.py",
        )
        storage = load_file(
            "sign_presentation_storage_order",
            "modules_src/miyoushe-sign/storage.py",
        )
        expected = ("hk4e_cn", "hkrpg_cn", "nap_cn", "bh3_cn", "bh2_cn", "nxx_cn")
        self.assertEqual(miyoushe.GAME_ORDER, expected)
        self.assertEqual(tuple(miyoushe.GAMES), expected)

        client = miyoushe.Client({"id": "fixture", "fp": "fixture"}, None)
        client.signed = lambda *args, **kwargs: {}
        client.request = lambda *args, **kwargs: ({
            "retcode": 0,
            "data": {"list": [
                {"game_biz": "bh3_cn", "game_uid": "4", "region": "pc01"},
                {"game_biz": "nap_cn", "game_uid": "3", "region": "prod_gf_cn"},
                {"game_biz": "hk4e_cn", "game_uid": "1", "region": "cn_gf01"},
                {"game_biz": "hkrpg_cn", "game_uid": "2", "region": "prod_gf_cn"},
                {"game_biz": "hk4e_cn", "game_uid": "1", "region": "cn_gf01"},
            ]},
        }, {})
        roles = client.roles({"uid": "10000", "mid": "fixture", "stoken": "fixture"})
        self.assertEqual(
            [role[0] for role in roles],
            ["hk4e_cn", "hkrpg_cn", "nap_cn", "bh3_cn"],
        )

        with tempfile.TemporaryDirectory() as temp:
            accounts = [{"uid": "10000", "note": "主号", "roles": []}]
            store = storage.Store(
                Path(temp), lambda: accounts, lambda: {"auto_sign": True},
                lambda message: None, lambda uid: "尾号 " + uid[-4:],
                lambda uid, role: role[0], miyoushe.GAMES,
            )
            day = "2026-12-19"
            for target in (
                "bh3_cn:pc01:4", "nap_cn:prod_gf_cn:3", "hkrpg_cn:prod_gf_cn:2",
                "hk4e_cn:cn_gf01:1", "community",
            ):
                store.record_check(day, "10000", target, target, "成功", "fixture")
            self.assertEqual(
                [row[1].split(":", 1)[0] for row in store.report(day)],
                ["community", "hk4e_cn", "hkrpg_cn", "nap_cn", "bh3_cn"],
            )
            self.assertEqual(
                [row["game"] for row in store.report_items(day)],
                ["米游社", "原神", "崩坏：星穹铁道", "绝区零", "崩坏3"],
            )

    def test_timestamp_upgrade_names_and_legacy_report_contract(self):
        storage = load_file("sign_presentation_store", "modules_src/miyoushe-sign/storage.py")
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / "miyoushe-sign"
            previous = Database(directory, """
                CREATE TABLE check_result (
                    day TEXT, account TEXT, target TEXT, label TEXT, status TEXT, detail TEXT,
                    PRIMARY KEY(day, account, target));
            """)
            with previous.connection() as db:
                db.execute("INSERT INTO migration VALUES ('workspace-v1')")
                db.execute("INSERT INTO check_result VALUES (?, ?, ?, ?, ?, ?)",
                           ("2026-11-28", "10000", "community", "尾号 0000 · 社区", "成功", "打卡成功"))
            accounts = [{"uid": "10000", "note": "主号", "roles": []}]
            store = storage.Store(directory, lambda: accounts, lambda: {"auto_sign": True},
                                  lambda message: None, lambda uid: "尾号 " + uid[-4:], lambda uid, role: "",
                                  {"hk4e_cn": SimpleNamespace(name="原神")})
            items = store.report_items("2026-11-28")
            self.assertIsNone(items[0]["at"])
            self.assertEqual(items[0]["account_name"], "主号")
            self.assertEqual(items[0]["game"], "米游社")
            with patch.object(storage.time, "time", return_value=1800000000):
                store.record_check("2026-11-28", "10000", "hk4e_cn:cn_gf01:20000",
                                   "尾号 0000 · 原神 · cn_gf01 · 尾号 0000", "成功", "签到成功")
            items = store.report_items("2026-11-28")
            self.assertEqual(items[1]["at"], 1800000000)
            self.assertEqual(items[1]["game"], "原神")
            self.assertEqual(len(store.report("2026-11-28")[1]), 5)
            with patch.object(storage.time, "time", return_value=1800000100):
                store.record_check("2026-11-28", "10000", "hk4e_cn:cn_gf01:20000",
                                   "旧标签", "已完成", "今日已签到")
            self.assertEqual(store.report_items("2026-11-28")[1]["at"], 1800000000)
            accounts[0]["note"] = "新备注"
            self.assertEqual(store.report_items("2026-11-28")[1]["account_name"], "新备注")
            accounts[0]["note"] = ""
            self.assertEqual(store.report_items("2026-11-28")[1]["account_name"], "尾号 0000")
            with store.connection() as db:
                self.assertEqual(len(db.execute("PRAGMA table_info(check_result)").fetchall()), 6)
                db.execute("INSERT INTO check_result VALUES (?, ?, ?, ?, ?, ?)",
                           ("2026-11-27", "10000", "community", "旧版写入", "已完成", "今日已打卡"))
            self.assertIsNone(store.report_items("2026-11-27")[0]["at"])
            pending = store.report_items("2026-11-29")[0]
            self.assertEqual(pending["status"], "未执行")
            self.assertIsNone(pending["at"])
            accounts.clear()
            historical = store.report_items("2026-11-28")[0]
            self.assertEqual((historical["account_id"], historical["account_name"]), ("10000", "尾号 0000"))

    def test_daily_mail_sections_and_legacy_fallback(self):
        notifications = load_plugin("mail-delivery", "presentation_mail").notifications
        items = [
            {"account_id": "10000", "account_name": "主号", "game": "米游社",
             "status": "成功", "detail": "打卡成功"},
            {"account_id": "10000", "account_name": "主号", "game": "原神",
             "status": "成功", "detail": "签到成功"},
            {"account_id": "20000", "account_name": "备用号", "game": "崩坏3",
             "status": "失败", "detail": "需要人工验证"},
        ]
        text = notifications.daily_text("2026-11-28", items, {"items": []})
        self.assertIn("账号：主号\n\n米游社：\n今日社区打卡完成！\n\n原神：\n今天签到完成！", text)
        self.assertIn("账号：备用号\n\n崩坏3：\n失败：需要人工验证", text)
        self.assertNotIn("AI 工具", text)
        self.assertNotIn("10000", text)
        self.assertNotIn("连续", text)
        old = [("10000", "hk4e_cn:cn_gf01:20000",
                "尾号 0000 · 原神 · cn_gf01 · 尾号 0000", "已完成", "今日已签到")]
        text = notifications.daily_text("2026-11-28", old, {"items": []})
        self.assertIn("原神：\n今天已经签到完成了！", text)
        self.assertNotIn("cn_gf01", text)
        ai = {"day": "2026-11-28", "items": [
            {"provider": "示例平台", "variant": "标准", "uid": "12345",
             "journalStatus": "failed", "message": "连接失败", "amount": None},
        ]}
        text = notifications.daily_text("2026-11-28", [], ai)
        self.assertIn("失败\n连接失败", text)
        self.assertNotIn("没有米游社账号", text)

    def test_api_and_daily_report_work_without_workbench(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            catalog = root / "catalog"
            catalog.mkdir()
            source_catalog(catalog)
            hub = Hub(root / "state", catalog)
            try:
                for name in ("automation-workspace", "miyoushe-account", "miyoushe-sign", "mail-delivery"):
                    hub.install("local", name, VERSIONS[name])
                    hub.change(name, "start")
                    if name == "automation-workspace":
                        store = hub.active[name].exports["store"]
                        store.save_settings(dict(store.settings(), auto_sign=False, auto_redeem=False))
                account = hub.active["miyoushe-account"].exports
                account["save_account"]({"uid": "10000", "source": "cookie", "roles": []})
                account["save_account_note"]("10000", "主号")
                sign = hub.active["miyoushe-sign"].exports
                day = "2026-11-28"
                sign["record_check"](day, "10000", "community", "尾号 0000 · 社区", "成功", "打卡成功")
                sign["mark_batch"](day)
                app = hub.active["automation-workspace"].wsgi
                client = app.test_client()
                token = re.search(rb'name="local-token" content="([^"]+)"', client.get("/").data)[1].decode()
                state = client.get("/api/status", headers={"X-Local-Token": token}).json
                self.assertIn("report_items", state)
                self.assertIn("report", state)
                hub.change("automation-workspace", "stop")
                report = hub.active["miyoushe-sign"].capabilities["signin.daily-report.miyoushe.v1"](day)["items"]
                self.assertEqual(report[0]["account_name"], "主号")
                self.assertIsInstance(report[0]["at"], int)
                mail = hub.active["mail-delivery"].exports
                mail["save_mail"]({"enabled": True, "host": "smtp.example.invalid",
                                   "security": "tls", "port": 465, "username": "",
                                   "sender": "test@example.invalid", "recipient": "test@example.invalid"})
                with patch("smtplib.SMTP_SSL") as smtp:
                    smtp.return_value.send_message.return_value = {}
                    mail["daily_reports"](day)
                    message = smtp.return_value.send_message.call_args.args[0]
                    self.assertIn("主号", message.get_content())
                self.assertFalse(mail["claim_mail"](day, 9999999999))
            finally:
                hub.close()
