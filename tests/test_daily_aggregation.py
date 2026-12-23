import tempfile
import sqlite3
import ssl
import hashlib
import json
import zipfile
import threading
from contextlib import closing
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from module_runtime import Context, Hub, ModuleError, package_path
from test_modular_storage import VERSIONS, source_catalog
from test_skland import load_plugin, Service, context, ARK, DEFAULTS, TZ
from test_runtime import ROOT
from scripts.build_layout_release import AI_BRIDGE
from datetime import datetime


plugin = load_plugin("mail-delivery", "test_unified_mail")
from test_unified_mail.notifications import DailyMail, MailUncertain, send_mail
from test_unified_mail.storage import Store

DAY = "2026-11-29"
CONFIG = dict(enabled=True, host="smtp.example.invalid", security="tls", port=465,
              username="", password="", sender="test@example.invalid", recipient="test@example.invalid")


def report(key, order=10, expected=True, completed=True, attempted=True, status="成功"):
    return dict(key=key, title=key, order=order, expected=expected,
                completed=completed, attempted=attempted,
                items=[dict(account_id="synthetic", account_name="主号", game=key,
                            status=status, detail="签到成功")] if attempted else [])


class DailyAggregation(unittest.TestCase):
    def test_release_packages_match_sources(self):
        catalog = json.loads((ROOT / "catalog/catalog.json").read_text(encoding="utf-8"))["modules"]
        indexed = {(row["id"], row["version"]): row for row in catalog}
        for ident in ("automation-workspace", "miyoushe-sign", "skland-sign", "ai-checkin", "mail-delivery"):
            folder = ROOT / "modules_src" / ident
            meta = json.loads((folder / "module.json").read_text(encoding="utf-8"))
            entry = indexed[(ident, meta["version"])]
            archive = ROOT / "catalog" / package_path(entry)
            self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), entry["sha256"])
            with zipfile.ZipFile(archive) as package:
                sources = {file.relative_to(folder).as_posix(): file for file in folder.rglob("*")
                           if file.is_file() and file.suffix in (".py", ".json", ".html", ".css", ".js", ".mjs", ".txt")}
                if ident == "ai-checkin":
                    sources.pop("credit_bridge.py", None)
                self.assertEqual(set(package.namelist()), set(sources))
                for name, source in sources.items():
                    self.assertEqual(package.read(name), source.read_bytes())

    def store(self, directory):
        store = Store(Path(directory), lambda text: None)
        store.save_mail(CONFIG)
        return store

    def test_wait_for_all_in_any_completion_order_and_fixed_sections(self):
        for waiting in ("米游社签到", "森空岛签到", "AI 签到"):
            with self.subTest(waiting=waiting), tempfile.TemporaryDirectory() as temp:
                store = self.store(temp)
                daily = DailyMail(store)
                reports = [report("AI 签到", 200), report("其他功能", 300),
                           report("森空岛签到", 20), report("其他游戏", 30), report("米游社签到", 10)]
                row = next(row for row in reports if row["key"] == waiting)
                row.update(completed=False, attempted=False, items=[])
                with patch.object(plugin.notifications, "send_mail") as sender:
                    daily.send_reports(DAY, reports)
                    sender.assert_not_called()
                    row.update(report(waiting, row["order"]))
                    daily.send_reports(DAY, reports)
                    daily.send_reports(DAY, reports)
                    self.assertEqual(sender.call_count, 1)
                    body = sender.call_args.args[2]
                    headings = ["总结", "米游社签到", "森空岛签到", "其他游戏", "AI 签到", "其他功能"]
                    positions = [body.index("\n" + title + "\n") for title in headings]
                    self.assertEqual(positions, sorted(positions))
                    self.assertIn("账号：主号\n\n森空岛签到：\n今天签到完成！", body)

    def test_skip_then_late_run_is_single_supplement_after_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            reports = [report("米游社"), report("森空岛", 20, False, False, False),
                       report("AI", 200, False, False, False)]
            with patch.object(plugin.notifications, "send_mail") as sender:
                DailyMail(self.store(temp)).send_reports(DAY, reports)
                self.assertEqual(sender.call_count, 1)
                self.assertNotIn("森空岛", sender.call_args.args[2])
                reports[1] = report("森空岛", 20, False)
                DailyMail(self.store(temp)).send_reports(DAY, reports)
                self.assertEqual(sender.call_count, 2)
                self.assertIn("森空岛补运行", sender.call_args.args[1])
                self.assertNotIn("\n米游社\n", sender.call_args.args[2])
                DailyMail(self.store(temp)).send_reports(DAY, reports)
                self.assertEqual(sender.call_count, 2)
                reports[2] = report("AI", 200, False)
                DailyMail(self.store(temp)).send_reports(DAY, reports)
                self.assertEqual(sender.call_count, 3)
                DailyMail(self.store(temp)).send_reports("2026-11-30", [report("米游社")])
                self.assertEqual(sender.call_count, 4)

    def test_failures_pending_and_skipped_results_are_terminal(self):
        with tempfile.TemporaryDirectory() as temp:
            reports = [report("米游社", status="失败"), report("森空岛", 20, status="待核实"),
                       report("AI", 200, status="跳过")]
            with patch.object(plugin.notifications, "send_mail") as sender:
                DailyMail(self.store(temp)).send_reports(DAY, reports)
                self.assertEqual(sender.call_count, 1)
                self.assertIn("跳过 1 项，异常/待核实 2 项", sender.call_args.args[2])

    def test_safe_failure_retries_frozen_snapshot_after_30_minutes(self):
        with tempfile.TemporaryDirectory() as temp:
            store = self.store(temp)
            reports = [report("米游社")]
            with patch.object(plugin.notifications.time, "time", return_value=10000):
                with patch.object(plugin.notifications, "send_mail", side_effect=ValueError("连接失败")):
                    DailyMail(store).send_reports(DAY, reports)
            reports[0]["items"][0]["account_name"] = "之后改名"
            with patch.object(plugin.notifications, "send_mail") as sender:
                with patch.object(plugin.notifications.time, "time", return_value=11799):
                    DailyMail(self.store(temp)).send_reports(DAY, reports)
                    sender.assert_not_called()
                with patch.object(plugin.notifications.time, "time", return_value=11800):
                    DailyMail(self.store(temp)).send_reports(DAY, reports)
                self.assertEqual(sender.call_count, 1)
                self.assertIn("主号", sender.call_args.args[2])
                self.assertNotIn("之后改名", sender.call_args.args[2])

    def test_rejected_main_allows_one_supplement_after_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            reports = [report("main-provider"), report("late-provider", 20)]
            with patch.object(plugin.notifications, "send_mail",
                              side_effect=[plugin.notifications.MailRejected(code=550), None]) as sender:
                DailyMail(self.store(temp)).send_reports(DAY, reports[:1])
                for _ in range(2):
                    DailyMail(self.store(temp)).send_reports(DAY, reports)
            self.assertEqual(sender.call_count, 2)
            self.assertIn("late-provider", sender.call_args.args[2])
            self.assertNotIn("main-provider", sender.call_args.args[2])
            with self.store(temp).connection() as db:
                self.assertEqual(dict(db.execute("SELECT ident,state FROM signin_delivery")),
                                 {"main": "failed", "late-provider": "sent"})

    def test_ambiguous_delivery_and_interrupted_send_are_not_replayed(self):
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted), tempfile.TemporaryDirectory() as temp:
                store = self.store(temp)
                reports = [report("米游社")]
                if interrupted:
                    store.queue_daily(DAY, reports, 10000)
                    self.assertIsNotNone(store.claim_daily(DAY, 10000))
                else:
                    with patch.object(plugin.notifications, "send_mail", side_effect=MailUncertain("待核实")):
                        DailyMail(store).send_reports(DAY, reports)
                with patch.object(plugin.notifications, "send_mail") as sender:
                    DailyMail(self.store(temp)).send_reports(DAY, reports)
                    sender.assert_not_called()

    def test_disabled_and_empty_do_not_send_and_legacy_sent_does_not_repeat(self):
        with tempfile.TemporaryDirectory() as temp:
            store = self.store(temp)
            with patch.object(plugin.notifications, "send_mail") as sender:
                DailyMail(store).send_reports(DAY, [])
                store.save_mail({**CONFIG, "enabled": False})
                DailyMail(store).send_reports(DAY, [report("miyoushe-sign")])
                sender.assert_not_called()
                store.save_mail(CONFIG)
                store.claim_mail(DAY, 1)
                store.finish_mail(DAY)
                DailyMail(store).send_reports(DAY, [report("miyoushe-sign")])
                sender.assert_not_called()
                DailyMail(store).send_reports(DAY, [report("miyoushe-sign"), report("skland-sign", 20)])
                self.assertEqual(sender.call_count, 1)
                self.assertIn("skland-sign补运行", sender.call_args.args[1])
            with tempfile.TemporaryDirectory() as another:
                store = self.store(another)
                store.claim_mail(DAY, 1)
                store.finish_mail(DAY)
                with patch.object(plugin.notifications, "send_mail") as sender:
                    DailyMail(store).send_reports(DAY, [report("miyoushe-sign"), report("skland-sign", 20)])
                    self.assertEqual(sender.call_count, 1)
                    self.assertIn("skland-sign补运行", sender.call_args.args[1])

    def test_smtp_pre_submission_is_retryable_but_data_disconnect_is_uncertain(self):
        with patch("smtplib.SMTP_SSL", side_effect=OSError("network")):
            with self.assertRaises(ValueError) as raised:
                send_mail(CONFIG, "test", "test")
            self.assertNotIsInstance(raised.exception, MailUncertain)
        with patch("smtplib.SMTP_SSL") as smtp:
            def disconnect_after_data(message, *, to_addrs):
                smtp.return_value.getreply()
                raise OSError("network")
            smtp.return_value.getreply.return_value = (354, b"send data")
            smtp.return_value.send_message.side_effect = disconnect_after_data
            with self.assertRaises(MailUncertain):
                send_mail(CONFIG, "test", "test")

    def test_tls_disconnect_during_submission_is_not_retried(self):
        with patch("smtplib.SMTP_SSL", side_effect=ssl.SSLError("handshake")):
            with self.assertRaises(ValueError) as raised:
                send_mail(CONFIG, "test", "test")
            self.assertNotIsInstance(raised.exception, MailUncertain)
        with tempfile.TemporaryDirectory() as temp:
            store = self.store(temp)
            with patch("smtplib.SMTP_SSL") as smtp:
                def tls_disconnect_after_data(message, *, to_addrs):
                    smtp.return_value.getreply()
                    raise ssl.SSLError("TLS disconnect")
                smtp.return_value.getreply.return_value = (354, b"send data")
                smtp.return_value.send_message.side_effect = tls_disconnect_after_data
                DailyMail(store).send_reports(DAY, [report("miyoushe-sign")])
                self.assertEqual(smtp.return_value.send_message.call_count, 1)
            with patch("smtplib.SMTP_SSL") as smtp:
                DailyMail(self.store(temp)).send_reports(DAY, [report("miyoushe-sign")])
                smtp.assert_not_called()

    def test_registry_lifecycle_and_real_provider_integration(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            catalog = root / "catalog"
            catalog.mkdir()
            source_catalog(catalog)
            hub = Hub(root / "state", catalog)
            try:
                for name in ("miyoushe-account", "miyoushe-sign", "mail-delivery"):
                    hub.install("local", name, VERSIONS[name])
                    hub.change(name, "start")
                account = hub.active["miyoushe-account"].exports
                account["save_account"]({"uid": "10000", "source": "cookie", "roles": []})
                account["save_account_note"]("10000", "主号")
                sign = hub.active["miyoushe-sign"].exports
                sign["record_check"](DAY, "10000", "community", "旧标签", "成功", "打卡成功")
                sign["mark_batch"](DAY)
                mail = hub.active["mail-delivery"].exports
                mail["save_mail"](CONFIG)
                ctx = Context(root, root, hub, ())
                providers = ctx.optional_all("signin.daily-report.")
                saved = providers["signin.daily-report.miyoushe.v1"]
                self.assertEqual(saved(DAY)["items"][0]["account_name"], "主号")
                with patch("smtplib.SMTP_SSL") as smtp:
                    smtp.return_value.send_message.return_value = {}
                    mail["daily_reports"](DAY)
                    mail["daily_reports"](DAY)
                    self.assertEqual(smtp.return_value.send_message.call_count, 1)
                hub.change("miyoushe-sign", "stop")
                self.assertEqual(ctx.optional_all("signin.daily-report."), {})
                with self.assertRaises(ModuleError):
                    saved(DAY)
            finally:
                hub.close()

    def test_ai_provider_filters_skipped_accounts_but_waits_for_scheduled_accounts(self):
        ai = load_plugin("ai-checkin", "test_unified_ai")
        with tempfile.TemporaryDirectory() as temp:
            ctx = SimpleNamespace(data=Path(temp), directory=Path(temp))
            (Path(temp) / "bridge.mjs").touch()
            rows = [dict(id=1, uid="12345", provider="示例平台", variant="标准", autoEnabled=True,
                         canClaim=True, accountStatus="active", journalStatus=None, skippedToday=True)]
            with patch.object(ai, "CreditService") as bridge:
                bridge.return_value.call.return_value = dict(day=DAY, items=rows)
                provider = ai.create(ctx).capabilities["signin.daily-report.ai.v1"]
                self.assertFalse(provider(DAY)["expected"])
                rows.append({**rows[0], "id": 2, "skippedToday": False})
                self.assertTrue(provider(DAY)["expected"])
                self.assertFalse(provider(DAY)["completed"])
                rows[1]["journalStatus"] = "pending"
                bridge.return_value.lock.acquire.return_value = False
                self.assertFalse(provider(DAY)["completed"])
                bridge.return_value.lock.acquire.return_value = True
                self.assertTrue(provider(DAY)["completed"])
                self.assertTrue(provider(DAY)["attempted"])
                self.assertEqual(provider(DAY)["items"][0]["status"], "待核实")

    def test_blocked_ai_claim_defers_report_and_concurrent_daily_sends_once(self):
        for outcome, expected in (("success", "成功"), ("pending", "待核实")):
            with self.subTest(outcome=outcome):
                self._blocked_ai_claim(outcome, expected)

    def _blocked_ai_claim(self, outcome, expected):
        ai = load_plugin("ai-checkin", "test_unified_ai")
        entered, release = threading.Event(), threading.Event()

        def claim(*_):
            entered.set()
            if not release.wait(3):
                raise AssertionError("fixture claim was not released")
            return {"status": outcome, "message": "领取" + expected, "amount": 5 if outcome == "success" else None}

        adapter = SimpleNamespace(
            variants=[dict(id="default", label="Fixture", canClaim=True, onlineAuth=False)],
            verify=lambda _cred: {"uid": "fixture"},
            quota=lambda _cred: {"remaining": 5},
            state=lambda _cred: {"checked": False, "claimable": True},
            claim=claim,
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            noon = datetime(2026, 11, 29, 12, tzinfo=TZ).timestamp()
            service = ai.CreditService(root / "ai", now=lambda: noon, adapters={"fixture": adapter})
            ident = service.call("import", {"provider": "fixture", "variant": "default",
                                            "fields": {"uid": "fixture", "token": "synthetic"}})["id"]
            service.call("auto", {"id": ident, "enabled": True})
            with patch.object(ai, "CreditService", return_value=service):
                addon = ai.create(SimpleNamespace(data=root / "ai"))
            self.addCleanup(addon.stop)
            provider = addon.capabilities["signin.daily-report.ai.v1"]
            outcomes, failures = [], []

            def check():
                try:
                    outcomes.append(service.call("check", {"id": ident}))
                except BaseException as exc:
                    failures.append(exc)

            worker = threading.Thread(target=check)
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                status = addon.exports["call"]("status")
                self.assertEqual(status["daily"]["items"][0]["journalStatus"], "pending")
                running = provider(DAY)
                self.assertTrue(running["expected"])
                self.assertFalse(running["completed"])
                self.assertTrue(running["attempted"])
                self.assertEqual(running["items"][0]["status"], "待核实")
                mail = DailyMail(self.store(root / "mail"))
                with patch.object(plugin.notifications, "send_mail") as premature:
                    mail.send_reports(DAY, [running])
                    premature.assert_not_called()
                with mail.store.connection() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM signin_delivery").fetchone(), (0,))
            finally:
                release.set()
                worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertEqual(failures, [])
            self.assertEqual(outcomes[0]["status"], outcome)

            finished = provider(DAY)
            self.assertTrue(finished["completed"])
            self.assertTrue(finished["attempted"])
            self.assertEqual(finished["items"][0]["status"], expected)

            barrier = threading.Barrier(2)
            sent, send_failures = [], []

            def send_and_record(_config, subject, body, **_options):
                sent.append((subject, body))

            def concurrent_daily():
                try:
                    barrier.wait(2)
                    mail.send_reports(DAY, [finished])
                except BaseException as exc:
                    send_failures.append(exc)

            with patch.object(plugin.notifications, "send_mail", side_effect=send_and_record), \
                    patch.object(plugin.notifications.time, "time", return_value=noon):
                senders = [threading.Thread(target=concurrent_daily) for _ in range(2)]
                for sender in senders:
                    sender.start()
                for sender in senders:
                    sender.join(3)
            self.assertTrue(all(not sender.is_alive() for sender in senders))
            self.assertEqual(send_failures, [])
            self.assertEqual(len(sent), 1)
            self.assertIn("AI 签到", sent[0][1])
            self.assertIn("领取" + expected, sent[0][1])
            self.assertNotIn("领取待确认", sent[0][1])
            if outcome == "success":
                self.assertIn("今日奖励：5", sent[0][1])

    def test_compiled_ai_bridge_date_and_skipped_today_are_read_only(self):
        ai = load_plugin("ai-checkin", "test_unified_ai")
        with tempfile.TemporaryDirectory() as temp:
            bridge = ai.CreditService(Path(temp))
            try:
                self.assertEqual(bridge.call("daily", {"day": DAY})["day"], DAY)
                catalog = bridge.call("status")["catalog"]
                provider = catalog[0]["id"]
                variant = catalog[0]["variants"][0]["id"]
                future = int(datetime(2026, 11, 30, tzinfo=TZ).timestamp() * 1000)
                with closing(sqlite3.connect(bridge.storage.path)) as db, db:
                    db.execute("""INSERT INTO accounts
                        (provider,variant,uid,name,secret_enc,auto_enabled,next_run_at,created_at,updated_at)
                        VALUES (?,?,?,'演示账号','not-a-real-secret',1,?,'','')""",
                               (provider, variant, "synthetic-uid", future))
                self.assertTrue(bridge.call("daily", {"day": DAY})["items"][0]["skippedToday"])
                with closing(sqlite3.connect(bridge.storage.path)) as db, db:
                    db.execute("""INSERT INTO checkin_journal
                        (account_id,day,status,created_at,updated_at) VALUES (1,?,'pending','','')""", (DAY,))
                self.assertFalse(bridge.call("daily", {"day": DAY})["items"][0]["skippedToday"])
                with self.assertRaises(ModuleError):
                    bridge.call("daily", {"day": "bad-date"})
            finally:
                bridge.close()

    def test_skland_persistent_batch_busy_and_old_direct_mail_suppression(self):
        with tempfile.TemporaryDirectory() as temp:
            account = dict(id="10001", name="测试", note="主号", valid=True, roles=[ARK])
            ctx = context(temp, accounts=[account], attendance=lambda *args: {"already": True, "data": {}})
            service = Service(ctx)
            service.store.save_settings({**DEFAULTS, "auto": True, "email": True})
            self.assertEqual(service.status()["delivery"], "由统一签到日报发送")
            timestamp = datetime(2026, 11, 29, 12, tzinfo=TZ).timestamp()
            self.assertFalse(service.daily_report(DAY)["completed"])
            service.run(now=timestamp)
            service = Service(ctx)
            self.assertTrue(service.daily_report(DAY)["completed"])
            service.operation.acquire()
            try:
                service.store.save_settings({**DEFAULTS, "auto": False, "email": True})
                self.assertFalse(service.daily_report(DAY)["completed"])
                self.assertTrue(service.daily_report(DAY)["expected"])
            finally:
                service.operation.release()
            service.requested = False
            self.assertTrue(service.daily_report(DAY)["expected"])
            self.assertFalse(service.daily_report(DAY)["completed"])
            service.requested = None
            service.store.mail([(DAY, "10001", ARK["game"], ARK["uid"], ARK["server"])], "sent")
            value = service.daily_report(DAY)
            self.assertFalse(value["expected"])
            self.assertFalse(value["attempted"])
            self.assertEqual(value["items"], [])


if __name__ == "__main__":
    unittest.main()
