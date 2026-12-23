import sqlite3
import threading
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from module_runtime import ModuleError
from test_genshin_notes import Service, Store, create_app, headers, read_notes
from test_notes_plugin.service import (ENDPOINT, GAMES, NotesError, TRANSIENT_BACKOFF,
                                       VERIFICATION_COOLDOWN)


RAIL = ("hkrpg_cn", "prod_gf_cn", "123456789")
ZZZ = ("nap_cn", "prod_qd_cn", "123456789")
GENSHIN = ("hk4e_cn", "cn_gf01", "123456789")
GENSHIN_TWO = ("hk4e_cn", "cn_gf01", "987654321")
GENSHIN_DATA = dict(current_resin=190, max_resin=200, resin_recovery_time="600")
RAIL_DATA = dict(current_stamina=210, max_stamina=300, stamina_recover_time="32400")
ZZZ_DATA = dict(energy=dict(progress=dict(current=240, max=240), restore=0))


class DiagnosticResult(dict):
    def __init__(self, value, *, http_status):
        super().__init__(value)
        self.http_status = http_status


class RetcodeFailure(ValueError):
    def __init__(self, retcode, message="fixture failure"):
        self.retcode = retcode
        super().__init__(message)


class MultigameNotes(unittest.TestCase):
    def setUp(self):
        self.account = dict(uid="100000", mid="fixture", ltoken="fixture")
        self.api = SimpleNamespace(
            web_cookie=Mock(return_value={}),
            data=lambda response, _: response["data"],
            obj=lambda value, _: value if isinstance(value, dict) else {},
        )
        self.client = Mock()
        self.client.signed.return_value = {"fixture": "signed"}

    def service(self, directory, roles, reader, mail=None):
        self.client.roles.return_value = list(roles)

        @contextmanager
        def connect():
            yield self.client

        account_api = dict(accounts=lambda: [self.account], connect=connect, api=self.api)
        return Service(SimpleNamespace(data=Path(directory), hub=SimpleNamespace(),
                                       require=lambda _: account_api,
                                       optional=lambda _: mail), reader)

    def refresh(self, service, now):
        service.change("refresh")
        service.sync(now)

    def test_cn_request_contracts(self):
        cases = (
            (GENSHIN, "/game_record/app/genshin/api/dailyNote", GENSHIN_DATA, (190, 200, 600)),
            (RAIL, "/game_record/app/hkrpg/api/note", RAIL_DATA, (210, 300, 32400)),
            (ZZZ, "/event/game_record_zzz/api/zzz/note", ZZZ_DATA, (240, 240, 0)),
        )
        for role, path, data, expected in cases:
            with self.subTest(role=role[0]):
                self.client.request.return_value = (dict(retcode=0, data=data), {})
                self.assertEqual(read_notes(self.api, self.client, self.account, role), expected)
                self.api.web_cookie.assert_called_with(self.account)
                self.assertEqual(self.client.signed.call_args.kwargs,
                                 {"query": f"role_id={role[2]}&server={role[1]}"})
                self.assertEqual(self.client.request.call_args.args[1:],
                                 ("GET", "https://api-takumi-record.mihoyo.com" + path))
                self.assertEqual(self.client.request.call_args.kwargs,
                                 dict(query=dict(role_id=role[2], server=role[1]),
                                      headers={"fixture": "signed"}))

    def test_three_game_slots_isolate_endpoints_regions_and_queries(self):
        expected = {
            "hk4e_cn": (ENDPOINT, {"cn_gf01", "cn_qd01"}),
            "hkrpg_cn": ("https://api-takumi-record.mihoyo.com/game_record/app/hkrpg/api/note",
                         {"prod_gf_cn", "prod_qd_cn"}),
            "nap_cn": ("https://api-takumi-record.mihoyo.com/event/game_record_zzz/api/zzz/note",
                       {"prod_gf_cn", "prod_qd_cn"}),
        }
        self.assertEqual(set(GAMES), set(expected))
        for game, (endpoint, regions) in expected.items():
            with self.subTest(game=game):
                spec = GAMES[game]
                self.assertEqual(spec.endpoint, endpoint)
                self.assertEqual(set(spec.regions), regions)
                self.assertEqual(spec.query("123456789", next(iter(regions))),
                                 {"role_id": "123456789", "server": next(iter(regions))})
                self.assertTrue(callable(spec.parse))

    def test_known_game_failures_have_safe_actionable_diagnostics(self):
        cases = (
            (10102, "手动开启绝区零"),
            (1034, "官方验证"),
            (10035, "官方验证"),
            (5003, "接口校验未通过"),
        )
        sensitive_headers = {
            "X-RPC-AIGIS": "aigis-secret-value",
            "x-rpc-challenge": "challenge-secret-value",
            "x-rpc-device_id": "device-secret-value",
            "Set-Cookie": "cookie-secret-value",
        }
        for code, expected in cases:
            with self.subTest(code=code):
                self.client.request.return_value = (
                    DiagnosticResult({"retcode": code, "message": "token=message-secret"},
                                     http_status=429),
                    sensitive_headers,
                )
                with self.assertRaises(ValueError) as caught:
                    read_notes(self.api, self.client, self.account, ZZZ)
                self.assertIsInstance(caught.exception, NotesError)
                self.assertEqual(caught.exception.retcode, code)
                text = str(caught.exception)
                self.assertIn("读取绝区零便笺", text)
                self.assertIn("HTTP 429", text)
                self.assertIn(f"retcode {code}", text)
                self.assertIn(expected, text)
                self.assertIn("x-rpc-aigis", text)
                self.assertIn("x-rpc-challenge", text)
                for sensitive in ("aigis-secret-value", "challenge-secret-value", "device-secret-value",
                                  "cookie-secret-value", "x-rpc-device_id", "Set-Cookie", "message-secret"):
                    self.assertNotIn(sensitive, text)
                if code in (1034, 10035):
                    self.assertIn("人工验证", text)
                    self.assertIn("可重试", text)
                    self.assertIn("签到验证码插件不能用于便笺", text)
                    self.assertIn("不会自动验证或绕过", text)
                if code in (5003, -5003):
                    self.assertNotIn("盐", text)
                    self.assertNotIn("salt", text.lower())

    def test_unknown_message_is_sanitized_and_only_game_step_is_retained(self):
        self.client.request.return_value = (
            DiagnosticResult({
                "retcode": 12345,
                "message": ("服务繁忙 token=token-secret cookie_token=cookie-token-secret "
                            "account_mid_v2=mid-secret Authorization: Basic basic-secret "
                            "Authorization: Bearer bearer-secret 联系user@example.com "
                            "13800138000 角色123456789 " + "Abcd1234" * 4),
            }, http_status=503),
            {"x-rpc-aigis": "hidden-aigis", "x-rpc-unknown": "hidden-unknown"},
        )
        with self.assertRaises(ValueError) as caught:
            read_notes(self.api, self.client, self.account, ZZZ)
        self.assertEqual(caught.exception.retcode, 12345)
        text = str(caught.exception)
        self.assertIn("读取绝区零便笺", text)
        self.assertIn("HTTP 503", text)
        self.assertIn("retcode 12345", text)
        self.assertIn("服务繁忙", text)
        self.assertIn("x-rpc-aigis", text)
        for sensitive in ("token-secret", "cookie-secret", "bearer-secret", "user@example.com",
                          "cookie-token-secret", "mid-secret", "basic-secret", "13800138000",
                          "123456789", "Abcd1234Abcd1234Abcd1234Abcd1234",
                          "hidden-aigis", "x-rpc-unknown", "hidden-unknown"):
            self.assertNotIn(sensitive, text)

    def test_api_error_attributes_use_game_step_and_safe_fields(self):
        class UpstreamError(ModuleError):
            def __init__(self):
                self.step = "读取账号令牌"
                self.http_status = 503
                self.retcode = 1034
                self.code = 1034
                self.message = "token=upstream-secret"
                super().__init__("读取账号令牌：token=upstream-secret")

        self.client.request.side_effect = UpstreamError()
        with self.assertRaises(ValueError) as caught:
            read_notes(self.api, self.client, self.account, RAIL)
        self.assertEqual(caught.exception.retcode, 1034)
        text = str(caught.exception)
        self.assertIn("读取崩坏：星穹铁道便笺", text)
        self.assertIn("HTTP 503", text)
        self.assertIn("retcode 1034", text)
        self.assertIn("官方验证", text)
        self.assertIn("人工验证", text)
        self.assertNotIn("读取账号令牌", text)
        self.assertNotIn("upstream-secret", text)

    def test_disabled_malformed_and_unsupported_roles(self):
        self.client.request.return_value = (dict(retcode=10102), {})
        with self.assertRaisesRegex(ValueError, "手动开启绝区零"):
            read_notes(self.api, self.client, self.account, ZZZ)
        self.client.request.return_value = (dict(retcode=0, data=dict(energy={
            "progress": {"current": True, "max": 240}, "restore": 600,
        })), {})
        with self.assertRaisesRegex(ValueError, "电量数据无效"):
            read_notes(self.api, self.client, self.account, ZZZ)
        with self.assertRaises(ValueError):
            read_notes(self.api, self.client, self.account, ("nap_cn", "prod_gf_us", ZZZ[2]))
        self.assertEqual(self.client.request.call_count, 2)

    def test_refresh_status_and_cached_errors(self):
        mail = Mock(return_value="sent")
        self.client.roles.return_value = [GENSHIN, RAIL, ZZZ, ("bh3_cn", "prod_gf_cn", ZZZ[2])]

        @contextmanager
        def connect():
            yield self.client

        account_api = dict(accounts=lambda: [self.account], connect=connect, api=self.api)
        reader = Mock(return_value=(190, 200, 600))
        with tempfile.TemporaryDirectory() as directory:
            service = Service(SimpleNamespace(data=Path(directory), hub=SimpleNamespace(),
                                              require=lambda _: account_api, optional=lambda _: mail), reader)
            service.store.save(dict(auto=False, email=True, interval=15, before_minutes=30))
            http = create_app(service).test_client()
            auth = headers(http)
            self.assertIn("米游社实时便笺", http.get("/").get_data(as_text=True))
            self.assertEqual(http.post("/api/refresh", json={}, headers=auth).status_code, 202)
            service.sync(1000)
            self.assertEqual([call.args[-1] for call in reader.call_args_list], [GENSHIN, RAIL, ZZZ])
            rows = http.get("/api/status", headers=auth).json["notes"]
            self.assertEqual({row["resource"] for row in rows}, {"树脂", "开拓力", "电量"})
            self.assertTrue(all(row["uid"] == "尾号 6789" for row in rows))
            self.assertEqual(len({row["key"] for row in rows}), 3)
            self.assertEqual(mail.call_count, 1)

            reader.side_effect = [(191, 200, 500), ValueError("fixture failure"), (191, 200, 500)]
            service.change("refresh")
            service.sync(1100)
            rail = next(row for row in service.status()["notes"] if row["game"] == RAIL[0])
            self.assertEqual((rail["current"], rail["at"], rail["error"]), (190, 1000, "fixture failure"))
            self.assertTrue(rail["stale"])
            self.assertEqual(mail.call_count, 1)

    def test_only_genshin_reminders_reserve_the_update_window(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Service(SimpleNamespace(data=Path(directory), optional=lambda _: Mock()))
            service.store.save(dict(auto=True, email=True, interval=15, before_minutes=30))
            from time import time
            now = int(time())
            service.store.record("rail", "fixture", RAIL[1], RAIL[2], (190, 300, 600),
                                 now, game=RAIL[0])
            with service.update_guard(15) as reason:
                self.assertEqual(reason, "")
            service.store.record("genshin", "fixture", GENSHIN[1], GENSHIN[2], (190, 200, 600), now)
            with service.update_guard(15) as reason:
                self.assertIn("树脂回满提醒", reason)

    def test_candidate_migration_preserves_legacy_writes_and_separates_games(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            store = Store(path)
            settings = dict(auto=True, email=True, interval=30, before_minutes=10)
            store.save(settings)
            store.record("existing", "fixture", GENSHIN[1], GENSHIN[2], (190, 200, 600), 1000)
            store.finish("existing", "sent")
            store.checked(1050)
            with store.connection() as db:
                legacy_schema = db.execute("PRAGMA table_info(notes)").fetchall()
                self.assertEqual(len(legacy_schema), 10)
                db.execute("ALTER TABLE notes ADD COLUMN game TEXT NOT NULL DEFAULT 'hk4e_cn'")
                db.execute("INSERT INTO notes VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                           ("rail", "fixture", RAIL[1], RAIL[2], 210, 300, 1800, 1000,
                            "cached error", "pending", RAIL[0]))
            migrated = Store(path)
            self.assertEqual(migrated.settings(), settings)
            self.assertEqual(migrated.checked(), 1050)
            with migrated.connection() as db:
                self.assertEqual(db.execute("PRAGMA table_info(notes)").fetchall(), legacy_schema)
                self.assertEqual(db.execute("SELECT key FROM notes").fetchall(), [("existing",)])
                db.execute("INSERT OR REPLACE INTO notes VALUES(?,?,?,?,?,?,?,?,?,?)",
                           ("existing", "fixture", GENSHIN[1], GENSHIN[2], 191, 200, 1600,
                            1100, "", "sent"))
            rows = {row["key"]: row for row in Store(path).rows()}
            self.assertEqual((rows["existing"]["current"], rows["existing"]["full_at"],
                              rows["existing"]["mail"]), (191, 1600, "sent"))
            self.assertEqual((rows["rail"]["game"], rows["rail"]["at"], rows["rail"]["error"]),
                             (RAIL[0], 1000, "cached error"))

    def test_5003_uses_bounded_backoff_without_blocking_other_games(self):
        calls = []
        failing = [True]
        samples = {
            GENSHIN: (190, 200, 600),
            RAIL: (210, 300, 600),
            ZZZ: (240, 240, 0),
        }

        def reader(_api, _client, _account, role):
            calls.append(role)
            if role == GENSHIN and failing[0]:
                raise RetcodeFailure(5003)
            return samples[role]

        with tempfile.TemporaryDirectory() as directory:
            service = self.service(directory, (GENSHIN, RAIL, ZZZ), reader)
            self.refresh(service, 1000)
            key = next(row["key"] for row in service.store.rows() if row["game"] == GENSHIN[0])
            state = service.store.retry(key)
            self.assertEqual((state["retcode"], state["failures"], state["next_retry_at"]),
                             (5003, 1, 1000 + TRANSIENT_BACKOFF[0]))

            calls.clear()
            self.refresh(service, 1001)
            self.assertEqual(calls, [RAIL, ZZZ])
            self.assertEqual(service.store.retry(key), state)

            now = 1000
            delays = TRANSIENT_BACKOFF + (TRANSIENT_BACKOFF[-1],)
            for failures, delay in enumerate(delays, start=1):
                if failures > 1:
                    self.refresh(service, now)
                state = service.store.retry(key)
                self.assertEqual((state["retcode"], state["failures"], state["next_retry_at"]),
                                 (5003, failures, now + delay))
                now += delay
                if failures < len(delays):
                    calls.clear()
                    self.refresh(service, now - 1)
                    self.assertEqual(calls, [RAIL, ZZZ])
                    self.assertEqual(service.store.retry(key), state)

            failing[0] = False
            calls.clear()
            self.refresh(service, now)
            self.assertEqual(set(calls), {GENSHIN, RAIL, ZZZ})
            self.assertEqual(service.store.retry(key),
                             dict(key=key, retcode=0, failures=0, next_retry_at=0))
            self.assertEqual(next(row for row in service.store.rows()
                                  if row["key"] == key)["error"], "")

    def test_cooldown_and_sample_commit_together(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            store.record("role", "fixture", "cn_gf01", "1", None, 1000, "人工验证",
                         retry=(1034, 1, 87400))
            with store.connection() as db:
                db.execute("""CREATE TRIGGER abort_sample BEFORE INSERT ON notes
                              BEGIN SELECT RAISE(ABORT, 'sample failed'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "sample failed"):
                store.record("role", "fixture", "cn_gf01", "1", (180, 200, 600), 87400)
            self.assertEqual(store.rows()[0]["error"], "人工验证")
            self.assertEqual(store.retry("role")["next_retry_at"], 87400)

    def test_verification_retcodes_use_long_cooldown_and_skip_until_due(self):
        for code in (1034, 10035):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as directory:
                calls = []
                failing = [True]

                def reader(_api, _client, _account, role):
                    calls.append(role)
                    if role == GENSHIN and failing[0]:
                        raise RetcodeFailure(code, "需在米游社完成官方验证（人工验证）")
                    return (190, 200, 600) if role == GENSHIN else (210, 300, 600)

                service = self.service(directory, (GENSHIN, RAIL), reader)
                self.refresh(service, 1000)
                key = next(row["key"] for row in service.store.rows()
                           if row["game"] == GENSHIN[0])
                state = service.store.retry(key)
                self.assertEqual((state["retcode"], state["failures"], state["next_retry_at"]),
                                 (code, 1, 1000 + VERIFICATION_COOLDOWN))
                self.assertGreaterEqual(VERIFICATION_COOLDOWN, max(TRANSIENT_BACKOFF))
                self.assertIn("人工验证", next(row for row in service.store.rows()
                                             if row["key"] == key)["error"])

                calls.clear()
                self.refresh(service, state["next_retry_at"] - 1)
                self.assertEqual(calls, [RAIL])
                self.assertEqual(service.store.retry(key), state)

                failing[0] = False
                calls.clear()
                self.refresh(service, state["next_retry_at"])
                self.assertEqual(set(calls), {GENSHIN, RAIL})
                self.assertEqual(service.store.retry(key),
                                 dict(key=key, retcode=0, failures=0, next_retry_at=0))

    def test_restart_keeps_cooldown_and_cooling_role_never_sends_mail(self):
        mail = Mock(return_value="sent")
        calls = []
        failing = [False]

        def reader(_api, _client, _account, role):
            calls.append(role)
            if role == GENSHIN:
                if failing[0]:
                    raise RetcodeFailure(10035, "需在米游社完成官方验证（人工验证）")
                return 10, 200, 6000
            return 210, 300, 600

        with tempfile.TemporaryDirectory() as directory:
            service = self.service(directory, (GENSHIN, RAIL), reader, mail)
            service.store.save(dict(auto=False, email=True, interval=15, before_minutes=30))
            self.refresh(service, 1000)
            key = next(row["key"] for row in service.store.rows() if row["game"] == GENSHIN[0])
            self.assertEqual(mail.call_count, 0)

            failing[0] = True
            self.refresh(service, 5500)
            state = service.store.retry(key)
            self.assertEqual((state["retcode"], state["next_retry_at"]),
                             (10035, 5500 + VERIFICATION_COOLDOWN))
            self.assertEqual(mail.call_count, 0)

            restarted = self.service(directory, (GENSHIN, RAIL), reader, mail)
            self.assertEqual(restarted.store.retry(key), state)
            calls.clear()
            self.refresh(restarted, 5600)
            self.assertEqual(calls, [RAIL])
            self.assertEqual(restarted.store.retry(key), state)
            self.assertEqual(mail.call_count, 0)

    def test_empty_poll_clears_error_and_both_stores(self):
        self.client.roles.side_effect = ValueError("discovery failed")

        @contextmanager
        def connect():
            yield self.client

        accounts = Mock(side_effect=[[self.account], []])
        account_api = dict(accounts=accounts, connect=connect, api=self.api)
        with tempfile.TemporaryDirectory() as directory:
            service = Service(SimpleNamespace(data=Path(directory), require=lambda _: account_api))
            for role in (GENSHIN, RAIL):
                service.store.record(role[0], "fixture", role[1], role[2], (190, 200, 600), 900,
                                     game=role[0])
            service.change("refresh")
            service.sync(1000)
            self.assertTrue(service.status()["error"])
            service.sync(1050)
            self.assertTrue(service.status()["error"])
            service.change("refresh")
            service.sync(1100)
            status = service.status()
            self.assertEqual((status["error"], status["notes"], status["checked"]), ("", [], 1100))

    def test_role_failure_keeps_old_sample_stale_without_a_reminder(self):
        mail = Mock(return_value="sent")
        self.client.roles.return_value = [GENSHIN, GENSHIN_TWO]

        @contextmanager
        def connect():
            yield self.client

        calls = []

        def reader(_api, _client, _account, role):
            calls.append(role)
            if len(calls) <= 2:
                return 100, 200, 5000
            if role == GENSHIN:
                raise ValueError("first role failed")
            return 190, 200, 600

        account_api = dict(accounts=lambda: [self.account], connect=connect, api=self.api)
        with tempfile.TemporaryDirectory() as directory:
            service = Service(SimpleNamespace(data=Path(directory), require=lambda _: account_api,
                                              optional=lambda _: mail), reader)
            service.store.save(dict(auto=False, email=True, interval=15, before_minutes=30))
            service.change("refresh")
            service.sync(1000)
            self.assertEqual(mail.call_count, 0)
            service.change("refresh")
            service.sync(1100)
            rows = {row["uid"]: row for row in service.store.rows()}
            failed, fresh = rows[GENSHIN[2]], rows[GENSHIN_TWO[2]]
            self.assertEqual((failed["current"], failed["at"], failed["error"]),
                             (100, 1000, "first role failed"))
            self.assertEqual(failed["mail"], "pending")
            self.assertEqual((fresh["current"], fresh["at"], fresh["error"]), (190, 1100, ""))
            self.assertEqual(fresh["mail"], "sent")
            with patch(f"{Service.__module__}.time.time", return_value=1200):
                status = {row["key"]: row for row in service.status()["notes"]}
            self.assertTrue(status[failed["key"]]["stale"])
            self.assertFalse(status[fresh["key"]]["stale"])
            mail.assert_called_once()
            self.assertIn("4321", mail.call_args.args[1])
            self.assertNotIn("6789", mail.call_args.args[1])

    def test_per_role_sample_times_and_fresh_reminder(self):
        clock = [1000]
        mail = Mock(return_value="sent")
        self.client.roles.return_value = [GENSHIN, RAIL]

        @contextmanager
        def connect():
            yield self.client

        def reader(*args):
            clock[0] += 10
            return (190, 200, 600)

        account_api = dict(accounts=lambda: [self.account], connect=connect, api=self.api)
        clock_target = f"{Service.__module__}.time.time"
        with tempfile.TemporaryDirectory() as directory:
            service = Service(SimpleNamespace(data=Path(directory), require=lambda _: account_api,
                                              optional=lambda _: mail), reader)
            service.store.save(dict(auto=False, email=True, interval=15, before_minutes=30))
            with patch(clock_target, side_effect=lambda: clock[0]):
                service.change("refresh")
                service.sync()
                service.change("refresh")
                service.sync()
            rows = {row["game"]: row for row in service.store.rows()}
            self.assertEqual((rows[GENSHIN[0]]["at"], rows[GENSHIN[0]]["full_at"]), (1030, 1630))
            self.assertEqual((rows[RAIL[0]]["at"], rows[RAIL[0]]["full_at"]), (1040, 1640))
            mail.assert_called_once()

    def test_operation_releases_lock_during_read_and_blocks_reentry(self):
        entered, release = threading.Event(), threading.Event()
        calls = []
        self.client.roles.return_value = [GENSHIN]

        @contextmanager
        def connect():
            yield self.client

        def reader(*_args):
            calls.append(1)
            entered.set()
            if not release.wait(2):
                raise AssertionError("reader was not released")
            return 190, 200, 600

        account_api = dict(accounts=lambda: [self.account], connect=connect, api=self.api)
        with tempfile.TemporaryDirectory() as directory:
            service = Service(SimpleNamespace(data=Path(directory), require=lambda _: account_api,
                                              optional=lambda _: None), reader)
            service.change("refresh")
            failures = []

            def run():
                try:
                    service.sync(1000)
                except BaseException as exc:
                    failures.append(exc)

            worker = threading.Thread(target=run)
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(service.operation.locked())
                self.assertTrue(service.status()["busy"])
                with self.assertRaisesRegex(ModuleError, "正在读取"):
                    service.change("refresh")
                with service.update_guard(10) as reason:
                    self.assertIn("正在执行", reason)
                    self.assertFalse(service.paused)
                service.sync(2000)
                self.assertEqual(len(calls), 1)
            finally:
                release.set()
                worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(failures, [])
            self.assertFalse(service.busy)
            self.assertFalse(service.wake.is_set())

    def test_operation_releases_lock_during_mail_notification(self):
        entered, release = threading.Event(), threading.Event()
        self.client.roles.return_value = [GENSHIN]

        @contextmanager
        def connect():
            yield self.client

        def send(subject, content):
            entered.set()
            if not release.wait(2):
                raise AssertionError("mail was not released")
            return "sent"

        account_api = dict(accounts=lambda: [self.account], connect=connect, api=self.api)
        with tempfile.TemporaryDirectory() as directory:
            service = Service(SimpleNamespace(data=Path(directory), require=lambda _: account_api,
                                              optional=lambda _: send),
                              lambda *_args: (190, 200, 600))
            service.store.save(dict(auto=False, email=True, interval=15, before_minutes=30))
            service.change("refresh")
            failures = []

            def run():
                try:
                    service.sync(1000)
                except BaseException as exc:
                    failures.append(exc)

            worker = threading.Thread(target=run)
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(service.operation.locked())
                self.assertTrue(service.status()["busy"])
                with service.update_guard(10) as reason:
                    self.assertIn("正在执行", reason)
                self.assertFalse(service.paused)
            finally:
                release.set()
                worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(failures, [])
            self.assertFalse(service.busy)
            self.assertFalse(service.wake.is_set())
            self.assertEqual(service.store.rows()[0]["mail"], "sent")

    def test_update_guard_blocks_work_and_stop_keeps_the_reservation(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Service(SimpleNamespace(data=Path(directory), optional=lambda _: None))
            with service.update_guard(10) as reason:
                self.assertEqual(reason, "")
                self.assertTrue(service.status()["busy"])
                with self.assertRaisesRegex(ModuleError, "停止或更新"):
                    service.change("refresh")
                service.sync(1000)
                self.assertFalse(service.busy)
                with service.update_guard(10) as nested:
                    self.assertTrue(nested)
                self.assertTrue(service.paused)
                service.stop()
                self.assertTrue(service.stopping.is_set())
                self.assertTrue(service.paused)
                service.sync(1000)
            self.assertFalse(service.paused)
            self.assertTrue(service.wake.is_set())

    def test_stop_during_worker_read_releases_after_network_and_cleans_flags(self):
        entered, release = threading.Event(), threading.Event()
        self.client.roles.return_value = [GENSHIN]

        @contextmanager
        def connect():
            yield self.client

        def reader(*_args):
            entered.set()
            if not release.wait(2):
                raise AssertionError("reader was not released")
            return 190, 200, 600

        account_api = dict(accounts=lambda: [self.account], connect=connect, api=self.api)
        with tempfile.TemporaryDirectory() as directory:
            service = Service(SimpleNamespace(data=Path(directory), require=lambda _: account_api,
                                              optional=lambda _: None), reader)
            service.change("refresh")
            service.start()
            stop_done, failures = threading.Event(), []

            def stop():
                try:
                    service.stop()
                except BaseException as exc:
                    failures.append(exc)
                finally:
                    stop_done.set()

            stopper = None
            try:
                self.assertTrue(entered.wait(2))
                stopper = threading.Thread(target=stop)
                stopper.start()
                self.assertTrue(service.stopping.wait(1))
                self.assertFalse(service.operation.locked())
            finally:
                release.set()
                if stopper is not None:
                    self.assertTrue(stop_done.wait(2))
                    stopper.join(2)
            self.assertEqual(failures, [])
            self.assertFalse(service.worker.is_alive())
            self.assertFalse(service.busy)
            self.assertFalse(service.operation.locked())
