import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from module_runtime import Addon, Hub, ModuleError, attach_scheduler
from test_runtime import ROOT
from test_skland import load_plugin


class ScheduleHandoff(unittest.TestCase):
    def test_scheduler_wait_timeout_keeps_resources_open_for_retry(self):
        events = []
        entered, release = threading.Event(), threading.Event()
        addon = Addon(quiesce=lambda: events.append("quiesce"), stop=lambda: events.append("close"))
        from types import SimpleNamespace
        ctx = SimpleNamespace(hub=SimpleNamespace(running_addon=lambda _: addon))

        def run():
            entered.set()
            release.wait(3)
            events.append("finished")

        attach_scheduler(ctx, addon, "fixture", run, 0.01)
        addon.start()
        try:
            self.assertTrue(entered.wait(1))
            original_join = threading.Thread.join
            with patch.object(threading.Thread, "join", lambda worker, timeout: original_join(worker, 0.01)):
                with self.assertRaises(ModuleError):
                    addon.stop()
            self.assertEqual(events, ["quiesce"])
        finally:
            release.set()
            addon.stop()
        self.assertEqual(events, ["quiesce", "finished", "close"])

    def fixture(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        hub = Hub(root / "data", ROOT / "catalog")
        self.addCleanup(hub.close)
        return hub

    def test_retired_workbench_cannot_start_and_autonomy_needs_no_workbench(self):
        hub = self.fixture()
        hub.install("local", "automation-workspace", "1.4.1")
        hub.install("local", "ai-checkin", "1.4.6")
        with self.assertRaisesRegex(ModuleError, "1.4.9"):
            hub.change("automation-workspace", "start")
        hub.change("ai-checkin", "start")
        hub.install("local", "automation-workspace", "1.4.9")
        hub.change("automation-workspace", "start")
        ai = hub.active["ai-checkin"]
        self.assertTrue(ai.exports["schedule_autonomous_v1"])
        hub.change("automation-workspace", "stop")
        self.assertIs(hub.running_addon("ai-checkin"), ai)

    def test_standalone_scheduled_sign_and_redemption_use_existing_claims(self):
        hub = self.fixture()
        registered = {}

        def capture(context, addon, name, run, interval):
            registered[name] = run
            result = attach_scheduler(context, addon, name, run, interval)
            result.start = None
            return result

        with patch("module_runtime.attach_scheduler", capture):
            for name, version in (("miyoushe-account", "1.1.3"), ("miyoushe-sign", "1.3.6"),
                                  ("genshin-redeem", "1.1.9")):
                hub.install("local", name, version)
                hub.change(name, "start")
            hub.active["miyoushe-account"].exports["save_account"](
                {"uid": "12345678", "roles": [], "source": "cookie"})
            sign = hub.active["miyoushe-sign"]
            sign.exports["sign_schedule_save_v1"](sign.exports["sign_schedule_config_v1"]() |
                                                  {"auto_sign": True, "sign_at": "00:00",
                                                   "sign_jitter_minutes": 0})
            sign_module = hub.namespaces["miyoushe-sign"]
            from importlib import import_module
            def record(_context, store, _account, day, **kwargs):
                store.mark_batch(day)
            with patch.object(import_module(sign_module), "check", side_effect=record) as check:
                registered["miyoushe-sign"]()
                registered["miyoushe-sign"]()
                check.assert_called_once()
            redeem_module = hub.namespaces["genshin-redeem"]
            with hub.active["genshin-redeem"].update_guard(60) as reason:
                self.assertFalse(reason)
            with patch.object(import_module(redeem_module), "scan") as scan:
                registered["genshin-redeem"]()
                hub.change("genshin-redeem", "stop")
                hub.change("genshin-redeem", "start")
                with patch.object(import_module(redeem_module), "scan", scan):
                    registered["genshin-redeem"]()
                scan.assert_called_once()

    def test_ai_guard_uses_fresh_snapshot_without_calling_bridge(self):
        plugin = load_plugin("ai-checkin", "test_autonomous_ai")
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "bridge.mjs").touch()
        from types import SimpleNamespace
        day = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
        bridge = Mock()
        bridge.call.return_value = {"day": day, "items": []}
        bridge.lock.locked.return_value = False
        with patch.object(plugin, "CreditService", return_value=bridge):
            addon = plugin.create(SimpleNamespace(data=root, directory=root))
        self.addCleanup(addon.stop)
        with addon.update_guard(10) as reason:
            self.assertIn("刷新", reason)
        addon.exports["call"]("tick")
        with addon.update_guard(10) as reason:
            self.assertFalse(reason)
        with patch.object(plugin.time, "monotonic", return_value=plugin.time.monotonic() + 91):
            with addon.update_guard(10) as reason:
                self.assertIn("刷新", reason)
        bridge.call.assert_called_once()

    def test_skland_resume_skips_uncertain_submission_after_restart(self):
        plugin = load_plugin("skland-sign", "test_autonomous_skland")
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        from types import SimpleNamespace
        moment = datetime(2026, 12, 6, 12, tzinfo=plugin.service.TZ)
        day = moment.date().isoformat()
        role = {"game": "arknights", "uid": "synthetic", "server": "test"}
        attendance = Mock()
        context = SimpleNamespace(data=root, require=lambda _: {
            "accounts": lambda: [{"id": "fixture", "name": "fixture", "valid": True, "roles": [role]}],
            "attendance": attendance,
        })
        previous = plugin.Service(context)
        previous.store.save_settings({**previous.store.settings(), "auto": True, "jitter_minutes": 0})
        previous.store.run_state(day, "running")
        self.assertTrue(previous.store.claim(day, "fixture", role, 1, "fixture"))
        resumed = plugin.Service(context)
        self.assertEqual(resumed.last_auto, "")
        self.assertTrue(resumed.run(now=moment.timestamp(), scheduled=True))
        attendance.assert_not_called()
        self.assertEqual(resumed.store.day_results(day)[0]["state"], "uncertain")
        self.assertEqual(plugin.Service(context).store.run_state(day), "completed")

    def test_skland_second_instance_cannot_clobber_active_writer_lease(self):
        plugin = load_plugin("skland-sign", "test_autonomous_skland")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            entered, release = threading.Event(), threading.Event()

            def attendance_first(*args):
                entered.set()
                release.wait(5)
                return {"already": False, "data": {}}

            role = {"game": "arknights", "uid": "fixture", "server": "fixture"}
            first_account = {
                "id": "fixture", "name": "fixture", "valid": True, "roles": [role],
            }
            first_context = SimpleNamespace(data=root, require=lambda _: {
                "accounts": lambda: [first_account],
                "attendance": attendance_first,
            })
            first = plugin.Service(first_context)
            first.store.save_settings({
                **first.store.settings(), "auto": True, "time": "08:00", "jitter_minutes": 0,
            })

            now = datetime(2026, 12, 6, 9, 0, tzinfo=plugin.service.TZ)
            day = now.date().isoformat()
            errors = []

            def run_first():
                try:
                    first.run(now=now.timestamp())
                except BaseException as exc:
                    errors.append(exc)

            worker = threading.Thread(target=run_first, daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(first.store.run_state(day), "running")
                self.assertEqual([row["state"] for row in first.store.day_results(day)], ["running"])

                second_attendance = Mock(return_value={"already": False, "data": {}})
                second_role = {"game": "arknights", "uid": "fixture-second", "server": "fixture"}
                second_account = {
                    "id": "second", "name": "fixture", "valid": True, "roles": [second_role],
                }
                second_context = SimpleNamespace(data=root, require=lambda _: {
                    "accounts": lambda: [second_account],
                    "attendance": second_attendance,
                })

                second = None
                try:
                    second = plugin.Service(second_context)
                except ModuleError:
                    pass

                self.assertEqual(first.store.run_state(day), "running")
                self.assertEqual([row["state"] for row in first.store.day_results(day)], ["running"])

                if second is not None:
                    try:
                        result = second.run(now=now.timestamp(), scheduled=True)
                    except ModuleError:
                        pass
                    else:
                        self.assertFalse(result)

                    second_attendance.assert_not_called()
                    self.assertEqual(first.store.run_state(day), "running")
                    self.assertEqual([row["state"] for row in first.store.day_results(day)], ["running"])
            finally:
                release.set()
                worker.join(5)

            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])

    def test_skland_finishes_unvisited_roles_before_a_due_retry(self):
        plugin = load_plugin("skland-sign", "test_autonomous_skland")
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        from types import SimpleNamespace
        tz = plugin.service.TZ
        moment = datetime(2026, 12, 6, 14, tzinfo=tz)
        day = moment.date().isoformat()
        roles = [{"game": "arknights", "uid": uid, "server": "test"}
                 for uid in ("failed", "uncertain", "unvisited")]
        attendance = Mock(return_value={"already": True, "data": {}})
        account = {"id": "fixture", "name": "fixture", "valid": True, "roles": roles}
        accounts = Mock(return_value=[account])
        context = SimpleNamespace(data=root, require=lambda _: {
            "accounts": accounts,
            "attendance": attendance,
        })
        old = plugin.Service(context)
        old.store.save_settings({**old.store.settings(), "auto": True, "time": "08:00", "jitter_minutes": 0})
        old.store.run_state(day, "running")
        for role in roles[:2]:
            self.assertTrue(old.store.claim(day, "fixture", role, 1, "fixture"))
        key = (day, "fixture", "arknights", "failed", "test")
        old.store.finish(key, "failed", "fixture", eligible=True, due=moment.timestamp())
        old.store.retry_target((day, "fixture", "arknights", "uncertain", "test"), True)
        resumed = plugin.Service(context)
        self.assertEqual(resumed.store.run_state(day), "interrupted")
        self.assertFalse(resumed.store.retry_target((day, "fixture", "arknights", "uncertain", "test")))

        def tick(service, at):
            waits = iter((False, True))

            def wait(_):
                if next(waits):
                    service.stopping.set()

            with (patch.object(service.wake, "wait", wait),
                  patch.object(plugin.service.time, "time", return_value=at.timestamp())):
                service.schedule()
            service.stopping.clear()

        before_due = moment - timedelta(minutes=1)
        with patch.object(plugin.service, "datetime", wraps=datetime) as clock:
            clock.now.return_value = before_due
            row, = resumed.timeline()
            self.assertEqual(row["state"], "waiting")
            self.assertEqual(row["planned_at"], moment.replace(hour=8).timestamp())
            self.assertEqual(row["next_at"], resumed.next_at())
        with resumed.operation:
            tick(resumed, moment)
        attendance.assert_not_called()
        self.assertEqual(resumed.store.retry_status(day), (moment.timestamp(), False))

        tick(resumed, moment)
        attendance.assert_called_once_with("fixture", "arknights", "unvisited", "test")
        self.assertEqual(resumed.store.run_state(day), "completed")
        with patch.object(plugin.service, "datetime", wraps=datetime) as clock:
            clock.now.return_value = moment
            row, = resumed.timeline()
            self.assertEqual(row["state"], "retry")
            self.assertEqual(row["next_at"], moment.timestamp())
            self.assertEqual(row["next_at"], resumed.next_at())

        accounts.side_effect = RuntimeError("fixture account read failed")
        tick(resumed, moment)
        self.assertTrue(resumed.error)
        attendance.assert_called_once()
        self.assertEqual(resumed.store.retry_status(day), (moment.timestamp(), False))
        accounts.side_effect = None

        restarted = plugin.Service(context)
        account["valid"] = False
        tick(restarted, moment)
        self.assertEqual(restarted.store.retry_status(day), (moment.timestamp(), False))
        attendance.assert_called_once()

        account["valid"] = True
        tick(restarted, moment)
        self.assertEqual([call.args[2] for call in attendance.call_args_list], ["unvisited", "failed"])
        self.assertEqual(restarted.store.retry_status(day), (None, True))
        self.assertEqual({row["uid"]: row["state"] for row in resumed.store.day_results(day)},
                         {"failed": "already", "uncertain": "uncertain", "unvisited": "already"})

        restarted = plugin.Service(context)
        after_due = moment + timedelta(minutes=1)
        tomorrow = (moment + timedelta(days=1)).replace(hour=8)
        with patch.object(plugin.service, "datetime", wraps=datetime) as clock:
            clock.now.return_value = after_due
            row, = restarted.timeline()
            self.assertEqual(row["next_at"], tomorrow.timestamp())
            self.assertEqual(row["next_at"], restarted.next_at())
        tick(restarted, after_due)
        self.assertEqual([call.args[2] for call in attendance.call_args_list], ["unvisited", "failed"])
