import hashlib
import hmac
import importlib.util
import json
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from module_runtime import ModuleError

from tests import PROJECT as ROOT


def load_plugin(ident, name):
    if name not in sys.modules:
        folder = ROOT / "modules_src" / ident
        spec = importlib.util.spec_from_file_location(name, folder / "__init__.py",
                                                    submodule_search_locations=[str(folder)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


account_plugin = load_plugin("skland-account", "test_skland_account")
load_plugin("skland-sign", "test_skland_sign")
from test_skland_account.protocol import AuthError, Client
from test_skland_account.storage import Store
from test_skland_sign.service import Service, TZ, rewards, failure
from test_skland_sign.app import create_app
from test_skland_sign.storage import DEFAULTS

ARK = dict(game="arknights", uid="101", server="1", name="演示角色")
END = dict(game="endfield", uid="202", server="1", name="演示角色")
SECRET = dict(access_token="synthetic-access-token", cred="synthetic-cred",
              signing_key="synthetic-key", refreshed=time.time())


class Official:
    def __init__(self):
        self.calls, self.auth_failures = [], []
        self.ambiguous = False

    def respond(self, request):
        self.calls.append(request)
        path = request.url.path
        if path.endswith("grant"):
            return httpx.Response(200, json={"status": 0, "data": {"code": "synthetic-code"}})
        if path.endswith("generate_cred_by_code"):
            data = {"cred": SECRET["cred"], "token": SECRET["signing_key"]}
        elif path.endswith("auth/refresh"):
            data = {"token": "synthetic-renewed-key"}
        elif path.endswith("teenager"):
            data = {"teenager": {"userId": "100001"}}
        elif path.endswith("binding"):
            data = {"list": [
                {"appCode": "arknights", "bindingList": [{"uid": "101", "channelMasterId": "1", "nickName": "测试"}]},
                {"appCode": "endfield", "bindingList": [{"roles": [{"roleId": "202", "serverId": "1", "nickname": "测试"}]}]}]}
        elif path.endswith("attendance"):
            if self.ambiguous:
                raise httpx.ReadTimeout("sensitive upstream synthetic-access-token", request=request)
            if self.auth_failures:
                return httpx.Response(200, json={"code": self.auth_failures.pop(0), "message": "sensitive synthetic-cred"})
            data = {"awards": [{"resource": {"name": "合成玉"}, "count": 100}]}
        else:
            return httpx.Response(404)
        return httpx.Response(200, json={"code": 0, "data": data})


def context(directory, official=None, accounts=None, attendance=None, mail=None):
    api = {"accounts": lambda: accounts or [], "attendance": attendance}
    return SimpleNamespace(data=Path(directory), hub=SimpleNamespace(
        transport=httpx.MockTransport(official.respond) if official else None),
        require=lambda ident: api,
        optional=lambda name: mail if name == "notification.mail.v1" else None)


def headers(client):
    page = client.get("/")
    return {"X-Local-Token": re.search(rb'name="local-token" content="([^"]+)"', page.data)[1].decode()}


class AccountProtocol(unittest.TestCase):
    def test_signature_vector_has_exact_order_serialization_and_query(self):
        body = {"uid": "101", "gameId": "1"}
        signed = Client.signed(SECRET, "/api/v1/game/attendance", body, timestamp=1700000000)
        message = (b'/api/v1/game/attendance{"uid": "101", "gameId": "1"}1700000000'
                   b'{"platform":"","timestamp":"1700000000","dId":"","vName":""}')
        expected = hashlib.md5(hmac.new(b"synthetic-key", message, hashlib.sha256).hexdigest().encode()).hexdigest()
        self.assertEqual(signed["sign"], expected)
        self.assertNotEqual(Client.signed(SECRET, "/path?a=1", timestamp=1)["sign"],
                            Client.signed(SECRET, "/path?a=2", timestamp=1)["sign"])

    def test_login_bindings_and_both_game_request_shapes(self):
        official = Official()
        client = Client(httpx.MockTransport(official.respond))
        try:
            secret = client.login(SECRET["access_token"])
            ident, profile = client.profile(secret)
            self.assertEqual(ident, "100001")
            self.assertEqual([row["game"] for row in profile["roles"]], ["arknights", "endfield"])
            client.attendance(secret, ARK)
            request = official.calls[-1]
            self.assertEqual(json.loads(request.content), {"uid": "101", "gameId": "1"})
            client.attendance(secret, END)
            request = official.calls[-1]
            self.assertEqual(request.url.path, "/web/v1/game/endfield/attendance")
            self.assertEqual(request.headers["sk-game-role"], "3_202_1")
            self.assertEqual(request.content, b"")
            self.assertNotIn("access_token", str(request.headers))
        finally:
            client.close()

    def test_malformed_bindings_fail_closed_and_response_errors_are_redacted(self):
        for bad in ({"teenager": []}, {"teenager": {"userId": "100001"}, "list": [{"appCode": "arknights", "bindingList": [None]}]},
                    {"teenager": {"userId": "100001"}, "list": [{"appCode": "endfield", "bindingList": [{"roles": [None]}]}]}):
            client = Client(httpx.MockTransport(lambda request: httpx.Response(200, json={"code": 0, "data": bad})))
            try:
                with self.assertRaises(ValueError):
                    client.profile(SECRET)
            finally:
                client.close()
        official = Official()
        official.ambiguous = True
        client = Client(httpx.MockTransport(official.respond))
        try:
            with self.assertRaises(ValueError) as raised:
                client.attendance(SECRET, ARK)
            self.assertNotIn("synthetic", str(raised.exception))
            self.assertEqual(len(official.calls), 1)
        finally:
            client.close()

    def test_explicit_duplicate_response_is_already(self):
        client = Client(httpx.MockTransport(lambda request: httpx.Response(
            200, json={"code": 10001, "message": "请勿重复签到！"})))
        try:
            self.assertTrue(client.attendance(SECRET, ARK)["already"])
        finally:
            client.close()


class Accounts(unittest.TestCase):
    def test_skland_account_network_reserves_without_holding_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            lock = threading.Lock()
            official = Official()
            respond = official.respond
            observations = []

            def network(request):
                observations.append(lock.locked())
                with self.assertRaises(ModuleError):
                    addon.exports["remove"]("fixture")
                with addon.update_guard(0) as reason:
                    self.assertTrue(reason)
                if request.url.path.endswith("attendance"):
                    with self.assertRaises(ModuleError):
                        addon.stop()
                return respond(request)

            official.respond = network
            with patch.object(account_plugin, "threading", SimpleNamespace(Lock=lambda: lock, Event=threading.Event)):
                addon = account_plugin.create(context(temp, official))
            try:
                ident = addon.exports["import_token"](SECRET["access_token"])
                addon.exports["refresh"](ident)
                addon.exports["attendance"](ident, "arknights", "101", "1")
                self.assertTrue(observations)
                self.assertFalse(any(observations))
                with self.assertRaises(ModuleError):
                    addon.exports["refresh"](ident)
            finally:
                addon.stop()

    def test_import_encryption_note_reimport_restart_and_delete(self):
        with tempfile.TemporaryDirectory() as temp:
            official = Official()
            addon = account_plugin.create(context(temp, official))
            api = addon.exports
            try:
                ident = api["import_token"](SECRET["access_token"], "主号")
                self.assertEqual(api["accounts"]()[0]["note"], "主号")
                api["note"](ident, "新备注")
                api["import_token"](SECRET["access_token"])
                self.assertEqual(api["accounts"]()[0]["note"], "新备注")
                self.assertNotIn(b"synthetic-access-token", (Path(temp) / "state.sqlite3").read_bytes())
                self.assertNotIn("synthetic", json.dumps(api["accounts"]()))
                api["refresh"](ident)
            finally:
                addon.stop()
            addon = account_plugin.create(context(temp, official))
            try:
                self.assertEqual(addon.exports["accounts"]()[0]["note"], "新备注")
                addon.exports["remove"](ident)
                self.assertEqual(addon.exports["accounts"](), [])
            finally:
                addon.stop()

    def test_trusted_role_selection_auth_renewal_and_no_ambiguous_replay(self):
        with tempfile.TemporaryDirectory() as temp:
            official = Official()
            addon = account_plugin.create(context(temp, official))
            api = addon.exports
            try:
                ident = api["import_token"](SECRET["access_token"])
                with self.assertRaisesRegex(ValueError, "不属于"):
                    api["attendance"](ident, "arknights", "999", "1")
                for codes in ([10000], [10002], [10000, 10002]):
                    official.auth_failures = list(codes)
                    before = len([row for row in official.calls if row.url.path.endswith("attendance")])
                    api["attendance"](ident, "arknights", "101", "1")
                    after = len([row for row in official.calls if row.url.path.endswith("attendance")])
                    self.assertEqual(after - before, len(codes) + 1)
                official.ambiguous = True
                before = len(official.calls)
                with self.assertRaises(ValueError):
                    api["attendance"](ident, "arknights", "101", "1")
                self.assertEqual(len(official.calls) - before, 1)
            finally:
                addon.stop()

    def test_invalid_auth_rejects_new_requests_and_stop_guard(self):
        with tempfile.TemporaryDirectory() as temp:
            official = Official()
            addon = account_plugin.create(context(temp, official))
            try:
                ident = addon.exports["import_token"](SECRET["access_token"])
                official.auth_failures = [10002, 10002]
                with self.assertRaises(AuthError):
                    addon.exports["attendance"](ident, "arknights", "101", "1")
                self.assertFalse(addon.exports["accounts"]()[0]["valid"])
                with addon.update_guard(10) as reason:
                    self.assertEqual(reason, "")
                    with self.assertRaises(ModuleError):
                        addon.exports["refresh"](ident)
                addon.quiesce()
                with self.assertRaises(ModuleError):
                    addon.exports["remove"](ident)
            finally:
                addon.stop()

    def test_account_ui_csrf_validation_and_secret_not_returned(self):
        with tempfile.TemporaryDirectory() as temp:
            addon = account_plugin.create(context(temp, Official()))
            try:
                client = addon.wsgi.test_client()
                page = client.get("/").text
                self.assertIn('id="token-guide"', page)
                self.assertIn('href="https://www.skland.com/"', page)
                self.assertIn('href="https://web-api.skland.com/account/info/hg"', page)
                self.assertIn("data.content", page)
                self.assertEqual(client.get("/api/accounts").status_code, 403)
                auth = headers(client)
                self.assertEqual(client.post("/api/import", json={"token": None}, headers=auth).status_code, 400)
                response = client.post("/api/import", json={"token": SECRET["access_token"]}, headers=auth)
                self.assertEqual(response.status_code, 200)
                ident = addon.exports["accounts"]()[0]["id"]
                addon.exports["note"](ident, "主号")
                for payload in ({}, {"note": ""}, {"note": "   "}):
                    response = client.post("/api/import", json={"token": SECRET["access_token"], **payload}, headers=auth)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(addon.exports["accounts"]()[0]["note"], "主号")
                self.assertEqual(client.post("/api/note", json={"id": ident, "note": ""}, headers=auth).status_code, 200)
                self.assertEqual(addon.exports["accounts"]()[0]["note"], "")
                self.assertNotIn("synthetic", client.get("/api/accounts", headers=auth).text)
                self.assertEqual(client.post("/api/note", json=[], headers=auth).status_code, 400)
            finally:
                addon.stop()


class SignIn(unittest.TestCase):
    def single_role(self, temp, attendance):
        accounts = [dict(id="fixture", name="fixture", valid=True, roles=[ARK])]
        service = Service(context(temp, accounts=accounts, attendance=attendance))
        service.store.save_settings(dict(DEFAULTS, auto=True, email=True, jitter_minutes=0))
        return service

    def test_skland_network_reserves_without_holding_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            observed = []

            def attendance(*_):
                observed.append((service.operation.locked(), service.status()["busy"], service.timeline()[0]["state"]))
                self.assertFalse(service.run(scheduled=True))
                for action in (service.request_run, service.run, lambda: service.save_settings(DEFAULTS)):
                    with self.assertRaises(ModuleError):
                        action()
                with service.update_guard(0) as reason:
                    self.assertTrue(reason)
                self.assertFalse(service.daily_report(datetime.now(TZ).date().isoformat())["completed"])
                with self.assertRaises(ModuleError):
                    service.stop()
                return dict(already=False, data={})

            service = self.single_role(temp, attendance)
            self.assertTrue(service.run())
            self.assertEqual(observed, [(False, True, "running")])
            self.assertEqual(service.store.results()[0]["state"], "success")
            self.assertFalse(service.status()["busy"])
            service.stop()

    def test_skland_finish_locked_converges_without_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            attendance = Mock(return_value=dict(already=False, data={}))
            service = self.single_role(temp, attendance)
            store = service.store
            error = sqlite3.OperationalError("fixture locked")

            def locked(key, *_args, **_kwargs):
                store.retry_target(key, True)
                raise error

            mark = store.mark_uncertain
            attempts = []

            def transient(key):
                attempts.append(key)
                if len(attempts) == 1:
                    raise sqlite3.OperationalError("still locked")
                mark(key)

            with (patch.object(store, "finish", side_effect=locked),
                  patch.object(store, "mark_uncertain", side_effect=transient)):
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    service.run()
            self.assertIs(caught.exception, error)
            self.assertEqual(len(attempts), 2)
            row, = store.results()
            self.assertEqual(row["state"], "uncertain")
            self.assertFalse(store.retry_target((row["day"], "fixture", "arknights", "101", "1")))
            self.assertTrue(service.run())
            attendance.assert_called_once()
            self.assertTrue(service.run(retry=True))
            self.assertEqual(attendance.call_count, 2)

    def test_skland_recovery_abort_rolls_back_role_target_and_batch_with_auto_off(self):
        with tempfile.TemporaryDirectory() as temp:
            attendance = Mock(return_value=dict(already=False, data={}))
            service = self.single_role(temp, attendance)
            service.save_settings(dict(DEFAULTS, email=True))
            store = service.store
            day = "2026-12-16"
            now = datetime(2026, 12, 16, 8, tzinfo=TZ).timestamp()
            key = (day, "fixture", ARK["game"], ARK["uid"], ARK["server"])

            def fail_write(target, *_args, **_kwargs):
                store.retry_target(target, True)
                raise sqlite3.OperationalError("fixture result failed")

            with store.connection() as db:
                db.execute("""CREATE TRIGGER abort_recovery BEFORE UPDATE ON daily_run
                              WHEN NEW.state='interrupted' BEGIN
                                SELECT RAISE(ABORT, 'fixture recovery failed');
                              END""")
            with patch.object(store, "finish", side_effect=fail_write):
                with self.assertRaisesRegex(sqlite3.OperationalError, "fixture result failed"):
                    service.run(now=now)
            self.assertEqual(store.day_results(day)[0]["state"], "running")
            self.assertTrue(store.retry_target(key))
            self.assertEqual(store.run_state(day), "running")
            self.assertIn(key, service.pending_uncertain)
            self.assertEqual(service.status()["results"][0]["state"], "uncertain")
            with self.assertRaises(ModuleError):
                service.run(now=now, scheduled=True)
            with store.connection() as db:
                db.execute("DROP TRIGGER abort_recovery")
            self.assertFalse(service.run(now=now, scheduled=True))
            self.assertFalse(service.pending_uncertain)
            self.assertEqual(store.day_results(day)[0]["state"], "uncertain")
            self.assertFalse(store.retry_target(key))
            self.assertEqual(store.run_state(day), "interrupted")
            self.assertTrue(service.daily_report(day)["completed"])
            attendance.assert_called_once()

    def test_skland_real_write_lock_recovers_on_poll_even_with_auto_off(self):
        with tempfile.TemporaryDirectory() as temp:
            def lock_after_submission(*_):
                writer.execute("BEGIN IMMEDIATE")
                return dict(already=False, data={})

            attendance = Mock(side_effect=lock_after_submission)
            service = self.single_role(temp, attendance)
            service.save_settings(DEFAULTS)
            with service.store.connection() as writer:
                start = time.monotonic()
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    service.run()
                self.assertLess(time.monotonic() - start, 3)
                self.assertEqual(service.store.results()[0]["state"], "running")
                self.assertEqual(service.status()["results"][0]["state"], "uncertain")
            with patch.object(service.wake, "wait") as wait:
                def tick(_):
                    if wait.call_count == 2:
                        service.stopping.set()
                wait.side_effect = tick
                service.schedule()
            row, = service.store.results()
            self.assertEqual(row["state"], "uncertain")
            self.assertEqual(service.store.run_state(row["day"]), "interrupted")
            attendance.assert_called_once()

    def test_skland_persistent_lock_is_read_only_and_blocks_replay_until_reconciled(self):
        for recovery in ("settings", "run", "stop"):
            with self.subTest(recovery=recovery), tempfile.TemporaryDirectory() as temp:
                attendance = Mock(return_value=dict(already=True, data={}))
                service = self.single_role(temp, attendance)
                store = service.store
                day = datetime.now(TZ).date().isoformat()
                error = sqlite3.OperationalError("original write failed")
                with (patch.object(store, "finish", side_effect=error),
                      patch.object(store, "mark_uncertain", side_effect=sqlite3.OperationalError("locked")) as mark):
                    with self.assertRaises(sqlite3.OperationalError) as caught:
                        service.run()
                    self.assertIs(caught.exception, error)
                    self.assertTrue(1 <= mark.call_count <= 3)
                    mark.reset_mock()
                    status = service.status()
                    self.assertFalse(status["busy"])
                    self.assertTrue(status["error"])
                    self.assertEqual(status["results"][0]["state"], "uncertain")
                    timeline_row = service.timeline()[0]
                    self.assertEqual(timeline_row["state"], "failed")
                    self.assertIs(timeline_row.get("uncertain"), True)
                    self.assertFalse(any(item["status"] == "执行中" for item in service.daily_report(day)["items"]))
                    mark.assert_not_called()
                    self.assertEqual(store.results()[0]["state"], "running")
                    with self.assertRaises(ModuleError):
                        service.run(retry=True)
                    attendance.assert_called_once()
                if recovery == "settings":
                    service.save_settings(DEFAULTS)
                elif recovery == "stop":
                    service.stop()
                else:
                    self.assertTrue(service.run())
                self.assertEqual(store.results()[0]["state"], "uncertain")
                attendance.assert_called_once()

    def test_skland_finish_raised_after_commit_never_overwrites_success(self):
        with tempfile.TemporaryDirectory() as temp:
            attendance = Mock(return_value=dict(already=False, data={}))
            service = self.single_role(temp, attendance)
            finish = service.store.finish

            def committed(*args, **kwargs):
                finish(*args, **kwargs)
                raise sqlite3.OperationalError("after commit")

            with (patch.object(service.store, "finish", side_effect=committed),
                  patch.object(service.store, "interrupt", side_effect=sqlite3.OperationalError("locked"))):
                with self.assertRaisesRegex(sqlite3.OperationalError, "after commit"):
                    service.run()
            row, = service.store.results()
            self.assertEqual(row["state"], "success")
            self.assertEqual(service.store.run_state(row["day"]), "interrupted")
            service.run(retry=True)
            attendance.assert_called_once()

    def test_timeline_keeps_next_day_after_daily_completion(self):
        with tempfile.TemporaryDirectory() as temp:
            service = Service(context(temp, accounts=self.accounts()))
            config = dict(service.store.settings(), auto=True, arknights=True)
            service.store.save_settings(config)
            today = datetime.now(TZ).date()
            service.store.run_state(today.isoformat(), "completed")
            row, = service.timeline()
            self.assertEqual(row["state"], "completed")
            self.assertEqual(row["planned_at"], service.daily_due(today, config))
            self.assertEqual(row["next_at"], service.daily_due(today + timedelta(days=1), config))

    def test_timeline_separates_uncertain_from_failed_records(self):
        from task_timeline import snapshot as timeline_snapshot

        with tempfile.TemporaryDirectory() as temp:
            service = Service(context(temp, accounts=self.accounts()))
            config = dict(service.store.settings(), auto=True, arknights=True, endfield=True)
            service.store.save_settings(config)
            today = datetime.now(TZ).date().isoformat()
            service.store.claim(today, "100001", ARK, 1, "主号")
            service.store.finish((today, "100001", "arknights", ARK["uid"], ARK["server"]), "uncertain", "待核实")
            service.store.run_state(today, "completed")
            row, = service.timeline()
            self.assertEqual(row["state"], "failed")
            self.assertIs(row.get("uncertain"), True)
            ctx = SimpleNamespace(optional_all=lambda prefix: {"schedule.timeline.skland.v1": service.timeline})
            snap = timeline_snapshot(ctx)["items"][0]
            self.assertEqual(snap["state"], "uncertain")
            self.assertEqual(snap["label"], "待核实")
            self.assertIs(snap.get("uncertain"), True)

            # A confirmed failure takes precedence over uncertain rows.
            service.store.claim(today, "100001", END, 2, "主号")
            service.store.finish((today, "100001", "endfield", END["uid"], END["server"]), "failed", "失败")
            row, = service.timeline()
            self.assertEqual(row["state"], "failed")
            self.assertNotIn("uncertain", row)
            snap = timeline_snapshot(ctx)["items"][0]
            self.assertEqual(snap["state"], "failed")
            self.assertNotIn("uncertain", snap)

    def accounts(self):
        return [dict(id="100001", name="测试账号", note="主号", valid=True, roles=[ARK, END])]

    def test_defaults_dedup_restart_rewards_and_own_storage(self):
        with tempfile.TemporaryDirectory() as temp:
            calls = []
            def attendance(*args):
                calls.append(args)
                return {"already": False, "data": {"awards": [{"resource": {"name": "合成玉"}, "count": 100}]}}
            service = Service(context(temp, accounts=self.accounts(), attendance=attendance))
            self.assertFalse(service.store.settings()["auto"])
            self.assertFalse(service.store.settings()["email"])
            service.run()
            service.run()
            self.assertEqual(len(calls), 2)
            self.assertEqual(len(service.status()["results"]), 2)
            self.assertTrue(any(row["detail"] == "合成玉 ×100" for row in service.status()["results"]))
            service = Service(context(temp, accounts=self.accounts(), attendance=attendance))
            service.run()
            self.assertEqual(len(calls), 2)
            self.assertNotIn("100001", json.dumps(service.status()))
            self.assertEqual(rewards("endfield", {"awardIds": [{"id": "7"}],
                                                  "resourceInfoMap": {"7": {"name": "折金票", "count": 3}}}), "折金票 ×3")

    def test_uncertain_never_automatically_replayed_and_explicit_retry(self):
        with tempfile.TemporaryDirectory() as temp:
            calls = []
            def attendance(*args):
                calls.append(args)
                raise ValueError("sensitive synthetic-secret 100001")
            service = Service(context(temp, accounts=self.accounts(), attendance=attendance))
            service.run()
            service.run()
            self.assertEqual(len(calls), 2)
            self.assertEqual({row["state"] for row in service.status()["results"]}, {"uncertain"})
            self.assertNotIn("synthetic", json.dumps(service.status()))
            service.run(retry=True)
            self.assertEqual(len(calls), 4)
            self.assertEqual(failure(ValueError("签到接口返回错误码 10001；请核实后再试")),
                             ("failed", "签到接口返回错误码 10001，本次请求已被拒绝"))
            self.assertEqual(failure(ModuleError("synthetic-secret"))[0], "failed")

    def test_interrupted_journal_and_unified_report_without_direct_mail(self):
        with tempfile.TemporaryDirectory() as temp:
            service = Service(context(temp, accounts=self.accounts(), attendance=lambda *args: {"already": True, "data": {}}))
            service.store.save_settings({**DEFAULTS, "email": True})
            service.store.claim("2026-11-29", "100001", ARK, 1, "主号")
            restarted = Service(context(temp))
            self.assertEqual(restarted.store.results()[0]["state"], "uncertain")
            service.run()
            self.assertIn("统一签到日报", service.delivery)
            report = service.daily_report(datetime.now(TZ).date().isoformat())
            self.assertTrue(report["completed"])
            self.assertTrue(report["attempted"])
            self.assertEqual(report["items"][0]["account_name"], "主号")
        for result in ("sent", "disabled", "exception"):
            with self.subTest(result=result), tempfile.TemporaryDirectory() as temp:
                calls = []
                def provider(subject, content):
                    calls.append(content)
                    if result == "exception":
                        raise TimeoutError("sensitive")
                    return result
                service = Service(context(temp, accounts=self.accounts(), attendance=lambda *args: {"already": True, "data": {}}, mail=provider))
                service.store.save_settings({**DEFAULTS, "email": True})
                service.run()
                service.run()
                self.assertEqual(calls, [])
                self.assertEqual(service.store.results()[0]["mail"], "")
                self.assertTrue(service.daily_report(datetime.now(TZ).date().isoformat())["completed"])

    def test_settings_api_validation_queue_and_guard(self):
        with tempfile.TemporaryDirectory() as temp:
            service = Service(context(temp))
            client = create_app(service).test_client()
            self.assertEqual(client.get("/api/status").status_code, 403)
            auth = headers(client)
            for value in ([], {**DEFAULTS, "auto": 1}, {**DEFAULTS, "time": "24:00"}):
                self.assertEqual(client.post("/api/settings", json=value, headers=auth).status_code, 400)
            self.assertEqual(client.post("/api/settings", json=DEFAULTS, headers=auth).status_code, 200)
            service.operation.acquire()
            try:
                self.assertEqual(client.post("/api/run", json={}, headers=auth).status_code, 400)
            finally:
                service.operation.release()
            self.assertEqual(client.post("/api/run", json={}, headers=auth).status_code, 202)
            with service.update_guard(10) as reason:
                self.assertIn("排队", reason)
            service.run(scheduled=True)
            self.assertIsNone(service.requested)
            service.stop()

    def test_thread_shutdown_without_account_operations_when_auto_disabled(self):
        with tempfile.TemporaryDirectory() as temp:
            called = []
            ctx = context(temp)
            ctx.require = lambda name: called.append(name)
            service = Service(ctx)
            service.start()
            service.wake.set()
            service.stop()
            self.assertFalse(service.worker.is_alive())
            self.assertEqual(called, [])

    def test_daily_schedule_and_pending_request_survive_maintenance(self):
        with tempfile.TemporaryDirectory() as temp:
            service = Service(context(temp))
            service.store.save_settings({**DEFAULTS, "jitter_minutes": 0})
            now = datetime(2026, 11, 29, 9, 0, tzinfo=TZ).timestamp()
            self.assertEqual(service.next_at(now), datetime(2026, 11, 29, 8, 0, tzinfo=TZ).timestamp())
            service.last_auto = "2026-11-29"
            self.assertEqual(service.next_at(now), datetime(2026, 11, 30, 8, 0, tzinfo=TZ).timestamp())
            service.request_run(True)
            with service.update_guard(10) as reason:
                self.assertIn("排队", reason)
                self.assertFalse(service.run(scheduled=True))
                self.assertIs(service.requested, True)
            service.run(scheduled=True)
            self.assertIsNone(service.requested)
            service.stop()


if __name__ == "__main__":
    unittest.main()
