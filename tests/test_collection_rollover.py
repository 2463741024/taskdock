import sqlite3
import re
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_daily_aggregation import CONFIG, plugin, report
from test_skland import load_plugin


workspace = load_plugin("automation-workspace", "test_collection_workbench")


class MailTestRequests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.clock = SimpleNamespace(monotonic=lambda: self.now)
        self.gate = workspace.app.mail_test_gate
        self.enterContext(patch.object(self.gate, "cooldown_until", 0.0))
        self.enterContext(patch.object(workspace.app, "time", self.clock))
        self.send = Mock()
        mail = SimpleNamespace(exports={"mail": lambda: CONFIG, "send": self.send})
        hub = SimpleNamespace(active={"mail-delivery": mail},
                              installed=lambda: {"mail-delivery": {"version": "1.3.12"}})
        self.context = SimpleNamespace(data=Path(self.enterContext(tempfile.TemporaryDirectory())), hub=hub)
        with patch.object(workspace.threading.Thread, "start"):
            self.addon = workspace.create(self.context)
        self.tasks = self.addon.wsgi.extensions["workspace"][1]
        self.client = self.mail_client(self.addon)

    @staticmethod
    def mail_client(addon):
        client = addon.wsgi.test_client()
        with client.session_transaction() as session:
            session["token"] = "fixture"
        return client

    @staticmethod
    def post(client):
        return client.post("/api/mail/test", json={}, headers={"X-Local-Token": "fixture"})

    def assert_cooldown(self, client, seconds):
        response = self.post(client)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["Retry-After"], str(seconds))
        self.assertEqual(response.json["retry_after"], seconds)
        self.assertIn(str(seconds), response.json["error"])

    def test_mail_test_api_never_echoes_provider_errors(self):
        self.send.side_effect = [ValueError("private@example.invalid"),
                                 plugin.notifications.MailRejected(code=535, auth=True),
                                 plugin.notifications.MailUncertain(accepted=1, total=2),
                                 plugin.notifications.MailUncertain()]
        for text in ("失败", "535", "1/2", "待核实"):
            response = self.post(self.client)
            self.assertEqual(response.status_code, 400)
            self.assertNotIn("private", response.json["error"])
            self.assertIn(text, response.json["error"])
            self.assertFalse(self.gate.in_flight)
            self.assert_cooldown(self.client, 30)
            self.now += 30
        self.assertEqual(self.send.call_count, 4)

    def test_mail_test_config_failure_is_sanitized_and_cooled_down(self):
        self.context.hub.active["mail-delivery"].exports["mail"] = Mock(side_effect=ValueError("private"))
        result = self.post(self.client)
        self.assertEqual(result.status_code, 400)
        self.assertNotIn("private", result.json["error"])
        self.assert_cooldown(self.client, 30)
        self.send.assert_not_called()

    def test_credit_remove_acknowledges_provider_without_return_value(self):
        call = Mock(return_value=None)
        self.context.hub.active["ai-checkin"] = SimpleNamespace(exports={"call": call})
        self.context.hub.installed = lambda: {"ai-checkin": {"version": "1.4.7"}}
        result = self.client.post("/api/credit/remove", json={"id": 7}, headers={"X-Local-Token": "fixture"})
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.json["ok"])
        call.assert_called_once_with("remove", {"id": 7})

    def test_mail_test_concurrent_clients_and_reload_share_completion_cooldown(self):
        other = self.mail_client(self.addon)
        reloaded = load_plugin("automation-workspace", "test_collection_workbench_reloaded")
        self.enterContext(patch.object(reloaded.app, "time", self.clock))
        with patch.object(reloaded.threading.Thread, "start"):
            replacement = reloaded.create(self.context)
        fresh = self.mail_client(replacement)
        entered, finish = threading.Event(), threading.Event()

        def blocked(*_args):
            entered.set()
            if not finish.wait(5):
                raise TimeoutError()

        self.send.side_effect = blocked
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.post, self.client)
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(self.gate.lock.locked())
                self.assertFalse(self.tasks.scheduler_lock.locked())
                self.assertFalse(self.tasks.lock.locked())
                self.now += 45
                for client in (other, fresh):
                    self.assertEqual(self.post(client).status_code, 409)
                for addon in (self.addon, replacement):
                    with addon.update_guard(0) as reason:
                        self.assertTrue(reason)
                self.send.assert_called_once()
            finally:
                finish.set()
            self.assertEqual(pending.result(timeout=2).status_code, 200)
        self.assert_cooldown(other, 30)
        self.now += 29.25
        self.assert_cooldown(fresh, 1)
        self.send.assert_called_once()
        self.now += 0.75
        self.send.side_effect = None
        self.assertEqual(self.post(fresh).status_code, 200)
        self.assert_cooldown(self.client, 30)
        self.assertEqual(self.send.call_count, 2)

    def test_mail_test_rejects_contention_maintenance_and_stop_before_sending(self):
        with ThreadPoolExecutor(max_workers=1) as pool, self.gate.lock:
            pending = pool.submit(self.post, self.client)
            self.assertEqual(pending.result(timeout=2).status_code, 409)
        with self.addon.update_guard(0) as reason:
            self.assertFalse(reason)
            self.assertEqual(self.post(self.client).status_code, 409)
        self.assertFalse(self.gate.reserved.is_set())
        self.addon.quiesce()
        self.assertEqual(self.post(self.client).status_code, 409)
        self.send.assert_not_called()

    def test_mail_test_distinguishes_session_from_origin_and_stop_during_lookup(self):
        expired = self.client.post("/api/mail/test", json={})
        self.assertEqual(expired.status_code, 403)
        self.assertEqual(expired.json["code"], "plugin_session_expired")
        denied = self.client.post("/api/mail/test", json={}, headers={"Origin": "https://other.test"})
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn("code", denied.json)
        self.context.hub.active["mail-delivery"].exports["mail"] = self.addon.quiesce
        self.assertEqual(self.post(self.client).status_code, 409)
        self.assertFalse(self.gate.in_flight)
        self.assertEqual(self.gate.cooldown_until, 0.0)
        self.send.assert_not_called()


class CollectionRollover(unittest.TestCase):
    def test_credit_cycle_is_unlocked_but_reserved_and_stops_after_auth(self):
        for action in ("auth_failed", "stop", "maintenance", "normal", "provider_error"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp:
                observations = []
                daily = Mock()

                def codes():
                    with addon.update_guard(0) as reason:
                        observations.append((tasks.scheduler_lock.locked(), bool(reason)))
                    if action == "stop":
                        tasks.stopping.set()
                    if action == "maintenance":
                        tasks.maintenance.set()
                    if action == "provider_error":
                        raise ValueError("private")
                    return action

                mail = SimpleNamespace(exports={"mail": lambda: {"enabled": True},
                                                "send_codes": codes, "daily_reports": daily})
                hub = SimpleNamespace(active={"mail-delivery": mail},
                                      installed=lambda: {"mail-delivery": {"version": "1.3.12"}})
                with patch.object(workspace.threading.Thread, "start"):
                    addon = workspace.create(SimpleNamespace(data=Path(tmp), hub=hub))
                app = addon.wsgi
                tasks = app.extensions["workspace"][1]
                with patch.object(tasks.stopping, "wait", side_effect=lambda _: tasks.stopping.set()):
                    app.extensions["schedule_credit"](tasks.stopping)
                self.assertEqual(observations, [(False, True)])
                self.assertEqual(daily.call_count, int(action in ("normal", "provider_error")))
                tasks.maintenance.clear()
                tasks.stopping.clear()
                with addon.update_guard(0) as reason:
                    self.assertFalse(reason)
                    with patch.object(tasks.stopping, "wait", side_effect=lambda _: tasks.stopping.set()):
                        app.extensions["schedule_credit"](tasks.stopping)
                self.assertEqual(len(observations), 1)

    def test_current_workbench_rejects_legacy_exports(self):
        with tempfile.TemporaryDirectory() as temp:
            old_scan = Mock()
            active = {"genshin-redeem": SimpleNamespace(exports={"scan": old_scan})}
            installed = {"genshin-redeem": {"version": "1.1.6"}}
            app = workspace.app.create_app(Path(temp), SimpleNamespace(active=active, installed=lambda: installed))
            with app.test_client() as client:
                token = re.search(rb'name="local-token" content="([^"]+)"', client.get("/").data)[1].decode()
                headers = {"X-Local-Token": token}
                status = client.get("/api/status", headers=headers)
                self.assertEqual(status.status_code, 200)
                self.assertFalse(status.json["features"]["genshin-redeem"])
                self.assertIsNone(status.json["scan_scheduled_at"])
                self.assertIsNone(status.json["sign_scheduled_at"])
                response = client.post("/api/tasks", json={"job": "scan"}, headers=headers)
                self.assertEqual(response.status_code, 400)
                self.assertIn("1.1.8", response.json["error"])
            old_scan.assert_not_called()

    def test_workbench_mail_cycle_does_not_run_signin_plugins(self):
        with tempfile.TemporaryDirectory() as temp:
            summary = {"items": [{"journalStatus": "confirmed"}]}
            daily = Mock()
            ai_call = Mock(return_value=summary)
            ids = {
                "mail-delivery": {"send_codes": Mock(), "daily_reports": daily, "mail": lambda: {"enabled": True}},
                "ai-checkin": {"call": ai_call, "schedule_autonomous_v1": True},
            }
            active = {name: SimpleNamespace(exports=exports) for name, exports in ids.items()}
            hub = SimpleNamespace(active=active, installed=lambda: {
                "mail-delivery": {"version": "1.3.12"}, "ai-checkin": {"version": "1.4.7"},
            })
            app = workspace.app.create_app(Path(temp), hub)
            waits = []
            stop = SimpleNamespace(is_set=lambda: bool(waits), wait=waits.append)
            app.extensions["schedule_credit"](stop)
            daily.assert_called_once()
            ai_call.assert_not_called()

    def test_late_completion_is_collected_after_midnight_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            before, after = "2026-12-01", "2026-12-02"
            clock = [10000]
            def provider(day):
                done = day == before and clock[0] > 10000
                return report("module-a", completed=done, attempted=done)
            api = {"first": Mock(side_effect=provider)}
            ctx = SimpleNamespace(data=Path(tmp), optional=lambda _: None, optional_all=lambda _: api)
            mail = plugin.create(ctx).exports
            mail["save_mail"](CONFIG)
            with patch.object(plugin.time, "time", side_effect=lambda: clock[0]), \
                 patch.object(plugin.notifications, "send_mail") as send:
                mail["daily_reports"](before)
                self.assertFalse(send.called)
                clock[0] += 30
                api["new"] = Mock(return_value=report("new-module", completed=False, attempted=False))
                mail = plugin.create(ctx).exports
                mail["daily_reports"](after)
                self.assertEqual(send.call_count, 1)
                self.assertIn(before, send.call_args.args[1])
                self.assertIn("module-a", send.call_args.args[2])
                api["new"].assert_called_once_with(after)
                clock[0] += 400
                mail["daily_reports"](after)
                self.assertEqual(send.call_count, 1)
                self.assertEqual([call.args[0] for call in api["first"].call_args_list],
                                 [before, after, before, after])

    def test_disabled_and_empty_days_do_not_generate_historical_mail(self):
        with tempfile.TemporaryDirectory() as tmp:
            day, next_day, later = "2026-12-01", "2026-12-02", "2026-12-03"
            provider = Mock(return_value=report("module", expected=False, completed=False, attempted=False))
            ctx = SimpleNamespace(data=Path(tmp), optional=lambda _: None, optional_all=lambda _: {"a": provider})
            mail = plugin.create(ctx).exports
            mail["save_mail"](CONFIG)
            with patch.object(plugin.notifications, "send_mail") as send:
                mail["daily_reports"](day)
                mail["save_mail"]({**CONFIG, "enabled": False})
                mail["save_mail"](CONFIG)
                mail["daily_reports"](next_day)
                mail["daily_reports"](later)
                mail["daily_reports"](later)
            self.assertFalse(send.called)
            self.assertEqual([call.args[0] for call in provider.call_args_list], [day, next_day, later, next_day, later])

    def test_previous_main_waits_for_temporarily_absent_participant(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, today = "2026-12-01", "2026-12-02"
            now = [10000]
            def provider(key):
                return lambda day: report(key, completed=(day == old and now[0] > 10000),
                                          attempted=(day == old and now[0] > 10000))
            providers = {"a": provider("module-a"), "b": provider("module-b")}
            ctx = SimpleNamespace(data=Path(tmp), optional=lambda _: None, optional_all=lambda _: dict(providers))
            api = plugin.create(ctx).exports
            api["save_mail"](CONFIG)
            with patch.object(plugin.notifications, "send_mail") as send, patch.object(
                    plugin.time, "time", side_effect=lambda: now[0]):
                api["daily_reports"](old)
                absent = providers.pop("b")
                now[0] += 30
                api["daily_reports"](today)
                send.assert_not_called()
                providers["b"] = absent
                now[0] += 301
                api["daily_reports"](today)
                send.assert_called_once()
                self.assertIn(old, send.call_args.args[1])
                self.assertIn("module-b", send.call_args.args[2])

    def test_current_report_is_sent_before_retrying_a_previous_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, today = "2026-12-01", "2026-12-02"
            clock = [10000]
            events = []
            def provider(day):
                events.append(("read", day))
                if day == old and clock[0] == 10030:
                    raise sqlite3.OperationalError("locked")
                done = clock[0] != 10000
                return report("module", completed=done, attempted=done)
            ctx = SimpleNamespace(data=Path(tmp), optional=lambda _: None, optional_all=lambda _: {"a": provider})
            mail = plugin.create(ctx).exports
            mail["save_mail"](CONFIG)
            def send(config, subject, body):
                events.append(("sent", today if today in subject else old))
            with patch.object(plugin.time, "time", side_effect=lambda: clock[0]), \
                 patch.object(plugin.notifications, "send_mail", side_effect=send):
                mail["daily_reports"](old)
                clock[0] += 30
                mail["daily_reports"](today)
                self.assertEqual(events[-3:], [("read", today), ("sent", today), ("read", old)])
                clock[0] += 300
                mail["daily_reports"](today)
                self.assertEqual(events[-2:], [("read", old), ("sent", old)])

    def test_removed_provider_does_not_drop_completed_report_after_waiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, today, later = "2026-12-01", "2026-12-02", "2026-12-03"
            providers = {
                "a": lambda day: report("module-a", expected=day == old, completed=day == old, attempted=day == old),
                "b": lambda day: report("module-b", expected=day == old, completed=False, attempted=False),
            }
            ctx = SimpleNamespace(data=Path(tmp), optional=lambda _: None, optional_all=lambda _: dict(providers))
            mail = plugin.create(ctx).exports
            mail["save_mail"](CONFIG)
            with patch.object(plugin.notifications, "send_mail") as send, patch.object(plugin.time, "time") as now:
                now.return_value = 10_000
                mail["daily_reports"](old)
                providers.pop("b")
                now.return_value += 86_400
                mail["daily_reports"](today)
                send.assert_not_called()
                now.return_value += 86_400
                mail["daily_reports"](later)
                send.assert_called_once()
                self.assertIn(old, send.call_args.args[1])
                self.assertIn("module-a", send.call_args.args[2])
                self.assertNotIn("module-b", send.call_args.args[2])
                now.return_value += 400
                mail["daily_reports"](later)
                send.assert_called_once()

    def test_credit_loop_survives_optional_lookup_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            send_codes = Mock()
            addon = SimpleNamespace(exports={"send_codes": send_codes, "mail": lambda: {"enabled": False}})
            attempts = []
            def running(name):
                if name == "mail-delivery":
                    attempts.append(name)
                    if len(attempts) == 1:
                        raise sqlite3.OperationalError("temporarily locked")
                    return addon
            hub = SimpleNamespace(active={}, running_addon=running,
                                  installed=lambda: {"mail-delivery": {"version": "1.3.12"}})
            app = workspace.app.create_app(Path(tmp), hub)
            waits = []
            stop = SimpleNamespace(is_set=lambda: len(waits) >= 2, wait=waits.append)
            app.extensions["schedule_credit"](stop)
            send_codes.assert_called_once_with()
