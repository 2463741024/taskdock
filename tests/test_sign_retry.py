import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from module_runtime import ModuleError

from test_skland import ARK, END, Client as SklandClient, Service, TZ, context, load_plugin
from test_skland_sign.storage import DEFAULTS

sign = load_plugin("miyoushe-sign", "test_retry_sign")
account = load_plugin("miyoushe-account", "test_retry_account").miyoushe

DAY = "2026-11-30"


def at(hour, minute=0):
    return datetime(2026, 11, 30, hour, minute, tzinfo=TZ).timestamp()


class SignRetry(unittest.TestCase):
    def sign_store(self, temp, **config):
        settings = dict(timezone="Asia/Shanghai", auto_sign=True, sign_jitter_minutes=0, **config)
        return sign.Store(temp, lambda: [], lambda: settings, lambda _: None,
                          lambda uid: uid, lambda uid, role: str(role))

    def sign_api(self):
        roles = [("hk4e_cn", "cn_gf01", str(index)) for index in range(3)]
        client = Mock()
        client.community.return_value = "打卡成功"
        client.roles.return_value = roles
        client.sign_game.return_value = "签到成功"
        api = dict(api=account, accounts=Mock(return_value=[dict(uid="a", source="cookie", roles=roles)]),
                   masked=str, role_label=lambda uid, role: role[-1],
                   connect=Mock(side_effect=lambda: nullcontext(client)))
        return api, client

    def test_miyoushe_scheduler_recovers_only_unvisited_after_restart(self):
        for failure in ("accounts", "connect", "middle"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temp:
                api, client = self.sign_api()
                ctx = SimpleNamespace(data=Path(temp), optional=lambda _: None, require=lambda _: api)
                if failure == "middle":
                    client.sign_game.side_effect = ["签到成功", RuntimeError("interrupted"), "签到成功"]
                else:
                    api[failure].side_effect = RuntimeError("interrupted")
                with patch.object(sign, "attach_scheduler", side_effect=lambda _, addon, name, run, sec:
                                  (addon.exports, run)), patch.object(sign, "datetime", wraps=datetime) as date, \
                        patch.object(sign.time, "time", return_value=at(10)) as clock:
                    date.now.return_value = datetime.fromtimestamp(at(10), TZ)
                    exports, tick = sign.create(ctx)
                    exports["sign_schedule_save_v1"](dict(exports["sign_schedule_config_v1"](),
                                                           auto_sign=True, sign_at="08:00", sign_jitter_minutes=0))
                    with self.assertRaisesRegex(RuntimeError, "interrupted"):
                        tick()
                    self.assertFalse(exports["batch_completed"](DAY))
                    api["accounts"].side_effect = None
                    api["connect"].side_effect = lambda: nullcontext(client)
                    exports, tick = sign.create(ctx)
                    api["accounts"].reset_mock()
                    clock.return_value += 59
                    tick()
                    api["accounts"].assert_not_called()
                    clock.return_value += 1
                    tick()
                    tick()
                    self.assertTrue(exports["batch_completed"](DAY))
                    client.community.assert_called_once()
                    self.assertEqual([c.args[1] for c in client.sign_game.call_args_list], client.roles.return_value)
                    rows = {row[1]: row[3] for row in exports["report"](DAY)}
                    self.assertNotIn("batch", rows)
                    if failure == "middle":
                        self.assertEqual(rows["hk4e_cn:cn_gf01:1"], "待核实")

    def test_miyoushe_safe_failure_and_schedule_roll_back_together(self):
        for table in ("retry_target", "automatic_retry"):
            with self.subTest(table=table), tempfile.TemporaryDirectory() as temp:
                store = self.sign_store(temp)
                api, client = self.sign_api()
                client.community.side_effect = account.APIError("签到", 429)
                with store.connection() as db:
                    db.execute(f"""CREATE TRIGGER fail BEFORE INSERT ON {table}
                                   BEGIN SELECT RAISE(ABORT, 'fixture write'); END""")
                with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture write"):
                    sign.check(None, store, api, DAY)
                reopened = self.sign_store(temp)
                self.assertEqual(reopened.target_state(DAY, "a", "community"), "待核实")
                self.assertFalse(reopened.retry_target(DAY, "a", "community"))
                with reopened.connection() as db:
                    self.assertFalse(db.execute("SELECT 1 FROM automatic_retry").fetchall())
                    db.execute("DROP TRIGGER fail")
                sign.check(None, reopened, api, DAY)
                client.community.assert_called_once()
                self.assertEqual(client.sign_game.call_count, 3)

    def test_miyoushe_retry_uses_live_targets_not_checked_or_deleted_accounts(self):
        for change in ("checked", "deleted", "unbound"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temp, \
                    patch.object(sign.time, "time", return_value=at(8)) as clock:
                api, client = self.sign_api()
                store = self.sign_store(temp)
                client.sign_game.side_effect = [account.APIError("签到", 429), "签到成功", "签到成功"]
                sign.check(None, store, api, DAY)
                self.assertEqual(store.retry_due(DAY), at(14))
                if change == "checked":
                    store.set_checked("a", DAY)
                elif change == "deleted":
                    api["accounts"].return_value = []
                else:
                    client.roles.return_value = client.roles.return_value[1:]
                clock.return_value = at(14)
                client.sign_game.side_effect = None
                client.sign_game.reset_mock()
                sign.check(None, store, api, DAY, automatic_retry=True)
                client.community.assert_called_once()
                self.assertEqual(client.sign_game.call_count, int(change == "checked"))
                self.assertIsNone(store.retry_due(DAY))
                self.assertIsNone(store.recovery_due(DAY))
                with store.connection() as db:
                    self.assertEqual(db.execute("SELECT used FROM automatic_retry").fetchone(),
                                     (int(change == "checked"),))

    def test_miyoushe_role_discovery_retry_waits_for_first_real_target(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(sign.time, "time", return_value=at(8)) as clock:
            api, client = self.sign_api()
            api["accounts"].return_value[0]["roles"] = []
            store = self.sign_store(temp)
            client.roles.side_effect = account.APIError("角色", 429)
            sign.check(None, store, api, DAY)
            clock.return_value = at(14)
            sign.check(None, store, api, DAY, automatic_retry=True)
            self.assertEqual(store.retry_due(DAY), at(14))
            self.assertTrue(store.retry_target(DAY, "a", "roles"))
            client.sign_game.assert_not_called()
            client.roles.side_effect = None
            clock.return_value += 60
            sign.check(None, store, api, DAY, automatic_retry=True)
            self.assertEqual([c.args[1] for c in client.sign_game.call_args_list], client.roles.return_value)
            client.community.assert_called_once()
            self.assertFalse(store.retry_target(DAY, "a", "roles"))
            with store.connection() as db:
                self.assertEqual(db.execute("SELECT used FROM automatic_retry").fetchone(), (1,))

    def test_miyoushe_retry_budget_claim_and_interruption_boundaries(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(sign.time, "time", return_value=at(8)) as clock:
            api, client = self.sign_api()
            store = self.sign_store(temp)
            client.community.side_effect = account.APIError("签到", 429)
            client.sign_game.side_effect = RuntimeError("interrupted")
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                sign.check(None, store, api, DAY)
            self.assertEqual(store.retry_due(DAY), at(14))
            client.sign_game.side_effect = None
            clock.return_value = at(15)
            sign.check(None, store, api, DAY)
            client.community.assert_called_once()
            self.assertEqual(store.retry_due(DAY), at(14))
            for name in ("accounts", "connect"):
                with patch.dict(api, {name: Mock(side_effect=RuntimeError("unavailable"))}):
                    with self.assertRaisesRegex(RuntimeError, "unavailable"):
                        sign.check(None, store, api, DAY, automatic_retry=True)
                    self.assertEqual(store.retry_due(DAY), at(14))
            with store.connection() as db:
                db.execute("""CREATE TRIGGER fail BEFORE INSERT ON check_result WHEN NEW.status='待核实'
                              BEGIN SELECT RAISE(ABORT, 'fixture claim failed'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture claim failed"):
                sign.check(None, store, api, DAY, automatic_retry=True)
            self.assertEqual(store.target_state(DAY, "a", "community"), "失败")
            self.assertEqual(store.retry_due(DAY), at(14))
            with store.connection() as db:
                db.execute("DROP TRIGGER fail")
            client.community.side_effect = SystemExit("after claim")
            with self.assertRaisesRegex(SystemExit, "after claim"):
                sign.check(None, store, api, DAY, automatic_retry=True)
            reopened = self.sign_store(temp)
            with reopened.connection() as db:
                self.assertEqual(db.execute("SELECT used FROM automatic_retry").fetchone(), (1,))
            self.assertEqual(reopened.target_state(DAY, "a", "community"), "待核实")
            self.assertFalse(reopened.retry_target(DAY, "a", "community"))
            sign.check(None, reopened, api, DAY, automatic_retry=True)
            self.assertEqual(client.community.call_count, 2)
            self.assertEqual(client.sign_game.call_count, 3)

    def test_both_python_schedules_boundaries(self):
        with tempfile.TemporaryDirectory() as temp:
            store = self.sign_store(temp)
            for hour, minute, expected in [(8, 5, at(14, 5)), (16, 29, at(22, 29)),
                                           (16, 30, at(22, 30)), (16, 31, at(22)),
                                           (17, 59, at(22)),
                                           (18, 0, at(22)), (21, 59, at(22)),
                                           (22, 0, None), (23, 0, None)]:
                with store.connection() as db:
                    db.execute("DELETE FROM automatic_retry")
                store.record_check(DAY, "a", "community", "测试", "失败", "连接尚未建立")
                store.retry_target(DAY, "a", "community", True)
                store.plan_retry(DAY, at(hour, minute))
                self.assertEqual(store.retry_due(DAY), expected)
                service = Service(context(temp + "/skland"))
                self.assertEqual(service.retry_at(at(hour, minute), dict(DEFAULTS, jitter_minutes=0)), expected)

    def test_miyoushe_persist_once_jitter_and_day(self):
        with tempfile.TemporaryDirectory() as temp:
            store = self.sign_store(temp, sign_at="09:30")
            store.settings = lambda: dict(timezone="Asia/Shanghai", sign_jitter_minutes=120)
            store.record_check(DAY, "a", "community", "测试", "失败", "连接尚未建立")
            store.retry_target(DAY, "a", "community", True)
            store.plan_retry(DAY, at(21, 59))
            due = store.retry_due(DAY)
            self.assertGreater(due, at(21, 59))
            self.assertLessEqual(due, at(23, 59) + 59)
            reopened = self.sign_store(temp)
            reopened.plan_retry(DAY, at(8))
            self.assertEqual(reopened.retry_due(DAY), due)
            self.assertIsNone(reopened.retry_due("2026-12-01"))
            self.assertTrue(reopened.claim_retry(DAY))
            self.assertFalse(reopened.claim_retry(DAY))
            self.assertIsNone(reopened.retry_due(DAY))

    def test_miyoushe_only_failed_target_and_no_third_attempt(self):
        with tempfile.TemporaryDirectory() as temp:
            calls = []
            role = ("hk4e_cn", "cn_gf01", "20000")
            acc = dict(uid="10000", source="cookie", roles=[role])
            class Client:
                def community(self, *_args, **_kw):
                    calls.append("community")
                    return "打卡成功"
                def roles(self, _):
                    return [role]
                def sign_game(self, *_args, **_kw):
                    calls.append("game")
                    raise account.APIError("签到", 429)
            api = dict(api=SimpleNamespace(APIError=account.APIError), accounts=lambda: [acc],
                       masked=lambda uid: uid, role_label=lambda uid, role: "原神",
                       connect=lambda: nullcontext(Client()))
            store = self.sign_store(temp)
            store.accounts = api["accounts"]
            with patch.object(sys.modules[store.__class__.__module__].time, "time", return_value=at(8)):
                sign.check(SimpleNamespace(optional=lambda _: None), store, api, DAY)
                self.assertEqual(store.retry_due(DAY), at(14))
                sign.check(SimpleNamespace(optional=lambda _: None), store, api, DAY, automatic_retry=True)
                sign.check(SimpleNamespace(optional=lambda _: None), store, api, DAY, automatic_retry=True)
            self.assertEqual(calls, ["community", "game", "game"])
            self.assertIsNone(store.retry_due(DAY))

    def test_miyoushe_transport_replay_protection(self):
        for method, error, expected in [
            ("GET", httpx.ReadTimeout("synthetic"), True),
            ("POST", httpx.ReadTimeout("synthetic"), False),
            ("POST", httpx.ConnectError("synthetic"), True),
        ]:
            def handler(_):
                raise error
            with httpx.Client(transport=httpx.MockTransport(handler)) as http:
                client = account.Client({}, http)
                with self.assertRaises(account.APIError) as caught:
                    client.request("签到", method, "https://example.test/")
                self.assertEqual(caught.exception.retryable, expected)
        for code in (-100, -1071, 1034):
            self.assertFalse(account.APIError("签到", code).retryable)

    def test_successful_and_uncertain_miyoushe_targets_are_not_enqueued(self):
        with tempfile.TemporaryDirectory() as temp:
            store = self.sign_store(temp)
            for target, state in [("community", "成功"), ("game", "待核实")]:
                store.record_check(DAY, "a", target, "测试", state, "测试")
                store.retry_target(DAY, "a", target, True)
                self.assertFalse(store.retry_target(DAY, "a", target))
            store.plan_retry(DAY, at(8))
            self.assertIsNone(store.retry_due(DAY))

    def test_skland_safe_failure_commits_retry_atomically(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Service(context(temp)).store
            key = (DAY, "test", ARK["game"], ARK["uid"], ARK["server"])
            self.assertTrue(store.claim(DAY, "test", ARK, at(8), "fixture"))
            with store.connection() as db:
                db.execute("""CREATE TRIGGER abort_plan BEFORE INSERT ON automatic_retry
                              BEGIN SELECT RAISE(ABORT, 'fixture plan failed'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture plan failed"):
                store.finish(key, "failed", "fixture", eligible=True, due=at(14))
            self.assertEqual(store.day_results(DAY)[0]["state"], "running")
            self.assertFalse(store.retry_target(key))
            with store.connection() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM automatic_retry").fetchone()[0], 0)
                db.execute("DROP TRIGGER abort_plan")
            store.finish(key, "failed", "fixture", eligible=True, due=at(14))
            store.finish(key, "success", "late")
            self.assertTrue(store.retry_target(key))
            self.assertEqual(store.retry_status(DAY), (at(14), False))

    def test_skland_first_failure_time_is_durable_before_next_role(self):
        with tempfile.TemporaryDirectory() as temp:
            observed = []
            clock = SimpleNamespace(time=lambda: at(8))

            def attendance(_id, game, *_):
                if game == "arknights":
                    clock.time = lambda: at(8, 13)
                else:
                    observed.append(service.store.retry_due(DAY))
                    clock.time = lambda: at(22)
                raise ValueError("签到接口返回错误码 500；请核实后再试")

            accounts = [dict(id="test", name="fixture", valid=True, roles=[ARK, END])]
            service = Service(context(temp, accounts=accounts, attendance=attendance))
            service.store.save_settings(dict(DEFAULTS, jitter_minutes=0))
            with patch.object(sys.modules[Service.__module__], "time", clock):
                service.run()
            self.assertEqual(observed, [at(14, 13)])
            self.assertEqual(service.store.retry_due(DAY), at(14, 13))
            self.assertFalse(service.store.retry_target((DAY, "test", "endfield", END["uid"], END["server"])))

    def test_skland_only_failed_target_persistence_and_uncertain(self):
        with tempfile.TemporaryDirectory() as temp:
            calls = []
            accounts = [dict(id="test", name="测试", valid=True, roles=[ARK, END])]
            def attendance(_id, game, *_):
                calls.append(game)
                if game == "endfield":
                    raise ValueError("签到接口返回错误码 500；请核实后再试")
                return dict(already=False, data={})
            ctx = context(temp, accounts=accounts, attendance=attendance)
            service = Service(ctx)
            service.store.save_settings(dict(DEFAULTS, auto=True, jitter_minutes=0))
            service.run(now=at(8))
            self.assertEqual(service.store.retry_due(DAY), at(14))
            reopened = Service(ctx)
            self.assertEqual(reopened.next_at(at(10)), at(14))
            accounts[0]["roles"].append(END.copy())
            self.assertTrue(reopened.run(now=at(14), scheduled=True))
            self.assertFalse(reopened.run(now=at(15), scheduled=True))
            self.assertEqual(calls, ["arknights", "endfield", "endfield"])
            self.assertEqual(reopened.store.retry_status(DAY), (None, True))
            self.assertFalse(reopened.store.retry_target((DAY, "test", "endfield", END["uid"], END["server"])))

    def skland_due_retry(self, temp, roles):
        accounts = [dict(id="test", name="fixture", valid=True, roles=roles)]
        attendance = Mock(side_effect=ValueError("签到接口返回错误码 500；请核实后再试"))
        service = Service(context(temp, accounts=accounts, attendance=attendance))
        service.store.save_settings(dict(DEFAULTS, auto=True, jitter_minutes=0))
        service.run(now=at(8))
        attendance.reset_mock()
        attendance.side_effect = None
        attendance.return_value = dict(already=True, data={})
        return service, accounts, attendance

    def test_skland_due_retry_prunes_missing_and_disabled_targets_only_on_run(self):
        for change in ("deleted", "unbound", "disabled"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temp:
                service, accounts, attendance = self.skland_due_retry(temp, [ARK])
                key = (DAY, "test", ARK["game"], ARK["uid"], ARK["server"])
                if change == "deleted":
                    accounts.clear()
                elif change == "unbound":
                    accounts[0]["roles"] = [dict(ARK, server="other")]
                else:
                    service.save_settings(dict(service.store.settings(), arknights=False))
                module = sys.modules[Service.__module__]
                with (patch.object(module.time, "time", return_value=at(14)),
                      patch.object(module, "datetime", wraps=datetime) as clock):
                    clock.now.return_value = datetime.fromtimestamp(at(14), TZ)
                    service.timeline()
                    service.status()
                    self.assertTrue(service.store.retry_target(key))
                    service.run(now=at(14), scheduled=True)
                    self.assertFalse(service.store.retry_target(key))
                    self.assertEqual(service.store.retry_status(DAY), (None, False))
                    self.assertEqual(service.store.day_results(DAY)[0]["state"], "failed")
                    self.assertFalse(service.run(now=at(14) + 1, scheduled=True))
                    with service.update_guard(5) as reason:
                        self.assertFalse(reason)
                attendance.assert_not_called()

    def test_skland_due_retry_prunes_stale_target_but_claims_live_role(self):
        with tempfile.TemporaryDirectory() as temp:
            service, accounts, attendance = self.skland_due_retry(temp, [ARK, END])
            accounts[0]["roles"] = [END]
            self.assertTrue(service.run(now=at(14), scheduled=True))
            self.assertFalse(service.store.retry_target((DAY, "test", "arknights", ARK["uid"], ARK["server"])))
            attendance.assert_called_once_with("test", "endfield", END["uid"], END["server"])
            self.assertEqual(service.store.retry_status(DAY), (None, True))

    def test_skland_due_retry_schedule_backs_off_or_retires_without_polling_accounts(self):
        for change in ("invalid", "empty_roles", "disabled"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temp:
                service, accounts, attendance = self.skland_due_retry(temp, [ARK])
                snapshot = Mock(return_value=accounts)
                service.context.require("skland-account")["accounts"] = snapshot
                key = (DAY, "test", ARK["game"], ARK["uid"], ARK["server"])
                if change == "invalid":
                    accounts[0]["valid"] = False
                elif change == "empty_roles":
                    accounts[0]["roles"] = []
                else:
                    service.save_settings(dict(service.store.settings(), arknights=False))

                due = at(14)
                tomorrow = at(8) + timedelta(days=1).total_seconds()
                offsets = iter((0, 1, 2, 59, 60, 61))
                clock = SimpleNamespace(time=Mock())

                def poll(_):
                    offset = next(offsets, None)
                    if offset is None:
                        service.stopping.set()
                        return
                    clock.time.return_value = due + offset
                    if offset in (1, 2, 59, 60):
                        invalid = change == "invalid"
                        run.assert_called_once_with(scheduled=True)
                        snapshot.assert_called_once_with()
                        attendance.assert_not_called()
                        self.assertEqual(service.store.retry_target(key), invalid)
                        self.assertEqual(service.store.retry_status(DAY), (due if invalid else None, False))
                        self.assertEqual(service.next_at(due + offset), due + 60 if invalid else tomorrow)
                        if offset == 1 and invalid:
                            accounts[0]["valid"] = True

                with (patch.object(sys.modules[Service.__module__], "time", clock),
                      patch.object(service.wake, "wait", side_effect=poll),
                      patch.object(service, "run", wraps=service.run) as run):
                    service.schedule()
                expected = 2 if change == "invalid" else 1
                self.assertEqual(run.call_count, expected)
                self.assertEqual(snapshot.call_count, expected)
                if change == "invalid":
                    attendance.assert_called_once_with("test", ARK["game"], ARK["uid"], ARK["server"])
                else:
                    attendance.assert_not_called()
                self.assertFalse(service.store.retry_target(key))
                self.assertEqual(service.store.retry_status(DAY), (None, change == "invalid"))
                self.assertEqual(service.next_at(due + 61), tomorrow)

    def test_skland_due_retry_defers_unavailable_snapshot_or_auth_without_spending(self):
        for cause in ("read", "malformed", "missing_id", "auth"):
            with self.subTest(cause=cause), tempfile.TemporaryDirectory() as temp:
                service, accounts, attendance = self.skland_due_retry(temp, [ARK])
                api = service.context.require("skland-account")
                snapshot = api["accounts"] = Mock(return_value=accounts)
                if cause == "read":
                    snapshot.side_effect = RuntimeError("fixture unavailable")
                    with self.assertRaisesRegex(RuntimeError, "fixture unavailable"):
                        service.run(now=at(14), scheduled=True)
                elif cause in ("malformed", "missing_id"):
                    snapshot.return_value = {} if cause == "malformed" else [dict(valid=True, roles=[])]
                    with self.assertRaises(ModuleError):
                        service.run(now=at(14), scheduled=True)
                else:
                    accounts[0]["valid"] = False
                    service.run(now=at(14), scheduled=True)
                self.assertEqual(service.store.retry_status(DAY), (at(14), False))
                self.assertFalse(service.run(now=at(14) + 1, scheduled=True))
                snapshot.assert_called_once()
                attendance.assert_not_called()
                resume = service.next_at(at(14) + 1)
                self.assertGreater(resume, at(14) + 1)
                self.assertLess(resume, at(22))
                snapshot.side_effect = None
                snapshot.return_value = accounts
                accounts[0]["valid"] = True
                self.assertTrue(service.run(now=resume, scheduled=True))
                attendance.assert_called_once()
                self.assertEqual(service.store.retry_status(DAY), (None, True))

    def test_skland_retry_claim_rolls_back_together_and_is_not_replayed_after_crash(self):
        with tempfile.TemporaryDirectory() as temp:
            calls = []
            accounts = [dict(id="test", name="Fixture", valid=True, roles=[ARK, END])]

            def attendance(_id, game, *_):
                calls.append(game)
                if len(calls) > 2:
                    self.assertEqual(service.store.retry_status(DAY), (None, True))
                    rows = {row["game"]: row["state"] for row in service.store.day_results(DAY)}
                    self.assertEqual(rows, {"arknights": "running", "endfield": "failed"})
                    raise SystemExit("fixture interruption after durable claim")
                raise ValueError("签到接口返回错误码 500；请核实后再试")

            ctx = context(temp, accounts=accounts, attendance=attendance)
            service = Service(ctx)
            service.store.save_settings(dict(DEFAULTS, auto=True, jitter_minutes=0))
            service.run(now=at(8))
            with service.store.connection() as db:
                db.execute("""CREATE TRIGGER abort_claim BEFORE INSERT ON result
                              WHEN NEW.state='running' BEGIN
                                SELECT RAISE(ABORT, 'fixture claim write failed');
                              END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture claim write failed"):
                service.run(now=at(14), scheduled=True)
            self.assertEqual(calls, ["arknights", "endfield"])
            self.assertEqual(service.store.retry_status(DAY), (at(14), False))
            self.assertEqual({row["state"] for row in service.store.day_results(DAY)}, {"failed"})
            with service.store.connection() as db:
                db.execute("DROP TRIGGER abort_claim")

            service = Service(ctx)
            with self.assertRaisesRegex(SystemExit, "fixture interruption"):
                service.run(now=at(14), scheduled=True)
            restarted = Service(ctx)
            self.assertFalse(restarted.run(now=at(15), scheduled=True))
            self.assertEqual(calls, ["arknights", "endfield", "arknights"])
            self.assertEqual(restarted.store.retry_status(DAY), (None, True))
            self.assertEqual({row["game"]: row["state"] for row in restarted.store.day_results(DAY)},
                             {"arknights": "uncertain", "endfield": "failed"})

    def test_skland_uncertain_and_invalid_do_not_retry(self):
        auth = ValueError("fixture")
        auth.kind, auth.retryable = "auth", True
        for valid, error in [(True, ValueError("响应未知")), (False, None), (True, auth)]:
            with tempfile.TemporaryDirectory() as temp:
                def attendance(*_):
                    raise error
                ctx = context(temp, accounts=[dict(id="test", name="测试", valid=valid, roles=[ARK])],
                              attendance=attendance)
                service = Service(ctx)
                service.run(now=at(8))
                self.assertIsNone(service.store.retry_due(DAY))
                self.assertFalse(service.store.retry_target((DAY, "test", "arknights", ARK["uid"], ARK["server"])))

    def test_skland_transport_before_and_after_submission(self):
        for error, expected in [(httpx.ConnectError("synthetic"), True),
                                (httpx.ReadTimeout("synthetic"), False)]:
            def handler(_):
                raise error
            client = SklandClient(httpx.MockTransport(handler))
            try:
                with self.assertRaises(ValueError) as caught:
                    client.request("POST", "https://zonai.skland.com/api/v1/game/attendance")
                self.assertEqual(getattr(caught.exception, "retryable", False), expected)
                self.assertNotIn("synthetic", str(caught.exception))
            finally:
                client.close()

    def test_skland_scheduler_and_update_guard_include_retry(self):
        with tempfile.TemporaryDirectory() as temp:
            calls = []
            def attendance(*_):
                calls.append(1)
                raise ValueError("签到接口返回错误码 500；请核实后再试")
            service = Service(context(temp, accounts=[dict(id="test", name="测试", valid=True, roles=[ARK])],
                                      attendance=attendance))
            service.store.save_settings(dict(DEFAULTS, auto=True, jitter_minutes=0))
            service.run(now=at(8))
            module = sys.modules[Service.__module__]
            with (patch.object(module.time, "time", return_value=at(13, 59)),
                  patch.object(module, "datetime", wraps=datetime) as clock):
                clock.now.return_value = datetime.fromtimestamp(at(13, 59), TZ)
                with service.update_guard(5) as reason:
                    self.assertIn("保护窗口", reason)
            def tick(moment):
                service.stopping.clear()
                waits = []
                def wait(_):
                    waits.append(1)
                    if len(waits) > 1:
                        service.stopping.set()
                with patch.object(service.wake, "wait", wait), patch.object(module.time, "time", return_value=moment):
                    service.schedule()
            with patch.object(service, "run", wraps=service.run) as run:
                tick(at(13, 59))
                run.assert_not_called()
            self.assertEqual(len(calls), 1)
            tick(at(14))
            self.assertEqual(len(calls), 2)
            tick(at(15))
            self.assertEqual(len(calls), 2)

if __name__ == "__main__":
    unittest.main()
