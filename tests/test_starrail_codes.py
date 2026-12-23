import hashlib
import json
import re
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from module_runtime import FRAMEWORK_VERSION, ModuleError, package_path
from test_runtime import Hub, release
from test_skland import load_plugin

load_plugin("miyoushe-account", "test_sr_miyoushe")
load_plugin("starrail-codes", "test_sr_codes")

from test_sr_miyoushe import miyoushe
from test_sr_codes.app import create_app
from test_sr_codes.service import CLAIM_HINT, MAIL_CONTENT_LIMIT, Collector, Service, build_mail
from test_sr_codes.storage import CodeRecord, Store, SCHEMA
from plugin_storage import Database


PLUGIN_DIR = Path(__file__).resolve().parents[1] / "project" / "modules_src" / "starrail-codes"


class FakeContext:
    def __init__(self, data_dir, *, mail=None, account=None):
        self.data = Path(data_dir)
        self.directory = PLUGIN_DIR
        self.hub = SimpleNamespace(trusted_hosts=["localhost", "127.0.0.1", "[::1]"])
        self._mail = mail
        self._account = account

    def require(self, name):
        if name == "miyoushe-account" and self._account is not None:
            return self._account
        raise ModuleError(f"missing {name}")

    def optional(self, capability):
        if capability == "notification.mail.v3":
            return self._mail() if callable(self._mail) and not hasattr(self._mail, "is_direct_provider") else self._mail
        return None


def make_mail_provider(fn):
    fn.is_direct_provider = True
    return fn


def make_account(live_codes_fn=None, *, report_fn=None):
    @contextmanager
    def connect():
        client = SimpleNamespace()

        if live_codes_fn is not None:
            client.live_codes = live_codes_fn

        if report_fn is not None:
            client.live_codes_report = report_fn

        yield client

    return {"api": miyoushe, "connect": connect}


def package_starrail_plugin(catalog_root):
    manifest = json.loads((PLUGIN_DIR / "module.json").read_text(encoding="utf-8"))
    meta = dict(manifest)
    path = Path(catalog_root) / package_path(meta)
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for file in sorted(PLUGIN_DIR.rglob("*")):
            if file.is_file() and file.suffix in {".py", ".json", ".html", ".css", ".js", ".mjs", ".txt"}:
                archive.write(file, file.relative_to(PLUGIN_DIR).as_posix())
    index_path = Path(catalog_root) / "catalog.json"
    modules = json.loads(index_path.read_text(encoding="utf-8"))["modules"] if index_path.exists() else []
    modules.append(dict(meta, sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
    index_path.write_text(json.dumps({"modules": modules}), encoding="utf-8")
    return path


class StarrailCodesUnitTests(unittest.TestCase):
    def test_permanent_mail_failure_is_terminal(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = Database(tmp, SCHEMA.replace(", 'failed'", ""), filename="starrail_codes.db")
            with old.connection() as db:
                db.execute("""INSERT INTO codes(code_key,code,discovered_at,claimed,notified_at,notify_state)
                              VALUES ('OLD','OLD',1,1,2,'sent')""")
            calls = []
            ctx = FakeContext(tmp, mail=make_mail_provider(lambda *args: calls.append(1) or "failed"))
            collector = SimpleNamespace(collect=lambda ts: [CodeRecord("CODE0001", expire_at=ts + 10000)])
            result = Service(ctx, collector=collector).check_now()
            self.assertEqual((result["delivery"], result["notified"]), ("failed", 0))
            restarted = Service(ctx, collector=collector)
            self.assertEqual(restarted.check_now()["delivery"], "empty")
            rows = {item["code"]: item for item in restarted.status()["codes"]}
            self.assertEqual(rows["CODE0001"]["notify_state"], "failed")
            self.assertEqual((rows["OLD"]["claimed"], rows["OLD"]["notified_at"]), (True, 2))
            self.assertEqual(calls, [1])

    def test_collect_dedup_and_merge_three_codes_into_one_mail(self):
        now = int(time.time())
        sent = []

        def mail_provider(subject, content):
            sent.append((subject, content))
            return "sent"

        collected = [
            miyoushe.CollectedCode("sr48aabbcc11", "miyoushe", now + 36000, title="300星琼（前瞻1）"),
            miyoushe.CollectedCode("sr48ddeeff22", "miyoushe", now + 36000, title=""),
            miyoushe.CollectedCode("SR48AABBCC11", "miyoushe", now + 36000, title="重复大小写"),
            miyoushe.CollectedCode("sr48gghhjj33", "miyoushe", None, title="100星琼（未标期限）"),
        ]
        account = make_account(lambda game, ts: list(collected) if game.gid == 6 else [])

        with tempfile.TemporaryDirectory() as tmp:
            ctx = FakeContext(tmp, mail=make_mail_provider(mail_provider), account=account)
            service = Service(ctx)
            with patch("test_sr_codes.service.timestamp", return_value=now):
                first = service.check_now()
                second = service.check_now()
                snap = service.status()

        self.assertEqual(first["collected"], 3)
        self.assertEqual(first["inserted"], 3)
        self.assertEqual(first["delivery"], "sent")
        self.assertEqual(first["notified"], 3)
        self.assertEqual(len(sent), 1)
        subject, body = sent[0]
        self.assertIn("3 个", subject)
        for code in ("sr48aabbcc11", "sr48ddeeff22", "sr48gghhjj33"):
            self.assertIn(code, body)
        self.assertIn("前瞻兑换码", body)
        self.assertIn("未标注有效期", body)
        self.assertIn(CLAIM_HINT, body)

        # Second check with identical + case-variant codes does not re-notify or duplicate.
        self.assertEqual(second["inserted"], 0)
        self.assertEqual(second["delivery"], "empty")
        self.assertEqual(len(sent), 1)
        self.assertEqual(snap["summary"]["total"], 3)
        self.assertEqual(snap["summary"]["available"], 3)
        self.assertEqual(snap["summary"]["pending"], 0)

    def test_metadata_refresh_preserves_claimed_and_notified_state(self):
        now = int(time.time())
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            store.save_collection(
                [CodeRecord("ABCD1234", title="", source="miyoushe", expire_at=None)],
                now,
            )
            store.set_claimed("abcd1234", True, now + 10)
            batch = store.claim_unnotified_batch(now + 20)
            self.assertIsNotNone(batch)
            store.finish_notify_batch(batch.key, "sent", now + 30)

            # Re-collecting with enriched title/expiry keeps claimed and notified_at intact.
            inserted = store.save_collection(
                [CodeRecord("abcd1234", title="补充标题 100星琼", source="miyoushe", expire_at=now + 7200)],
                now + 60,
            )
            # Blank title refresh does not overwrite existing non-empty title
            inserted = store.save_collection(
                [CodeRecord("abcd1234", title="   \t  ", source="miyoushe", expire_at=now + 7200)],
                now + 70,
            )
            snap = store.snapshot(now + 70)

        self.assertEqual(inserted, 0)
        self.assertEqual(len(snap["codes"]), 1)
        row = snap["codes"][0]
        self.assertEqual(row["title"], "补充标题 100星琼")
        self.assertEqual(row["expire_at"], now + 7200)
        self.assertTrue(row["claimed"])
        self.assertEqual(row["notified_at"], now + 30)
        self.assertEqual(row["notify_state"], "sent")

    def test_mail_retry_disabled_uncertain_unknown_and_crash_recovery(self):
        now = int(time.time())
        state = {"mode": "retry"}

        def mail_provider(subject, content):
            if state["mode"] == "raise":
                raise ModuleError("投递结果不明")
            return state["mode"]

        records = [CodeRecord("CODE0001", title="奖励1", expire_at=now + 10000)]

        with tempfile.TemporaryDirectory() as tmp:
            collector = SimpleNamespace(collect=lambda ts: list(records))
            ctx = FakeContext(tmp, mail=make_mail_provider(mail_provider))
            service = Service(ctx, collector=collector)

            with patch("test_sr_codes.service.timestamp", return_value=now):
                r1 = service.check_now()
            self.assertEqual(r1["delivery"], "retry")
            self.assertEqual(service.status()["summary"]["pending"], 1)

            state["mode"] = "disabled"
            with patch("test_sr_codes.service.timestamp", return_value=now + 10):
                r2 = service.check_now()
            self.assertEqual(r2["delivery"], "disabled")
            self.assertEqual(service.status()["summary"]["pending"], 1)

            # MailUncertain / provider exception locks batch into uncertain and prevents re-send.
            state["mode"] = "raise"
            with patch("test_sr_codes.service.timestamp", return_value=now + 20):
                with self.assertRaises(ModuleError):
                    service.check_now()
            snap_uncertain = service.status()
            self.assertEqual(snap_uncertain["summary"]["uncertain"], 1)
            self.assertEqual(snap_uncertain["summary"]["pending"], 0)
            self.assertEqual(snap_uncertain["settings"]["last_checked_at"], now + 20)

            # Subsequent check must not re-send uncertain code.
            state["mode"] = "sent"
            with patch("test_sr_codes.service.timestamp", return_value=now + 30):
                r3 = service.check_now()
            self.assertEqual(r3["delivery"], "empty")

            # Unknown outcome also falls back safely to uncertain.
            collector2 = SimpleNamespace(collect=lambda ts: [CodeRecord("CODE0002", expire_at=now + 10000)])
            service2 = Service(ctx, collector=collector2, store=service.store)
            state["mode"] = "weird-status"
            with patch("test_sr_codes.service.timestamp", return_value=now + 40):
                with self.assertRaises(ModuleError):
                    service2.check_now()
            self.assertEqual(service2.status()["summary"]["uncertain"], 2)

            # Simulate process restart while another code was stuck in 'sending'.
            service.store.save_collection([CodeRecord("CODE0003", expire_at=now + 10000)], now + 50)
            batch = service.store.claim_unnotified_batch(now + 50)
            self.assertIsNotNone(batch)
            reopened = Store(tmp)
            reopened_snap = reopened.snapshot(now + 60)
            self.assertEqual(reopened_snap["summary"]["uncertain"], 3)
            self.assertEqual(reopened_snap["settings"]["last_status"], "uncertain")

    def test_expired_codes_do_not_notify_and_oversized_batch_retained(self):
        now = int(time.time())
        sent = []
        mail_provider = make_mail_provider(lambda s, c: sent.append((s, c)) or "sent")

        with tempfile.TemporaryDirectory() as tmp:
            collector = SimpleNamespace(
                collect=lambda ts: [
                    CodeRecord("EXPIRED1", title="已过期", expire_at=now),
                    CodeRecord("EXPIRED2", title="更早过期", expire_at=now - 10),
                ]
            )
            ctx = FakeContext(tmp, mail=mail_provider)
            service = Service(ctx, collector=collector)

            with patch("test_sr_codes.service.timestamp", return_value=now):
                res = service.check_now()
                snap = service.status()
            self.assertEqual(res["delivery"], "empty")
            self.assertEqual(len(sent), 0)
            self.assertEqual(snap["summary"]["expired"], 2)
            self.assertEqual(snap["summary"]["available"], 0)
            self.assertEqual(snap["summary"]["pending"], 0)

            # Medium-large batch (e.g. 400 codes with long titles) uses compact mode to fit in one mail.
            compact_records = [
                CodeRecord(f"CMP{i:04d}", title="奖" * 150, expire_at=now + 9999)
                for i in range(400)
            ]
            compact_service = Service(ctx, collector=SimpleNamespace(collect=lambda ts: compact_records), store=service.store)
            with patch("test_sr_codes.service.timestamp", return_value=now + 10):
                compact_res = compact_service.check_now()
            self.assertEqual(compact_res["delivery"], "sent")
            self.assertEqual(len(sent), 1)
            self.assertLessEqual(len(sent[0][1]), MAIL_CONTENT_LIMIT)

            # Truly oversized batch (> 50,000 chars even in compact mode) stays pending without splitting.
            huge_records = [
                CodeRecord(f"HUGE{i:04d}", title="奖" * 40, expire_at=now + 9999)
                for i in range(1600)
            ]
            huge_service = Service(ctx, collector=SimpleNamespace(collect=lambda ts: huge_records), store=service.store)
            with patch("test_sr_codes.service.timestamp", return_value=now + 20):
                with self.assertRaisesRegex(ModuleError, "50000"):
                    huge_service.check_now()
            self.assertEqual(len(sent), 1)
            self.assertEqual(huge_service.status()["summary"]["pending"], 1600)

    def test_settings_claim_http_security_and_auto_check_off_manual_check(self):
        now = int(time.time())
        with tempfile.TemporaryDirectory() as tmp:
            collector = SimpleNamespace(collect=lambda ts: [CodeRecord("LIVE9999", title="100星琼", expire_at=now + 3600)])
            ctx = FakeContext(tmp, mail=None)
            service = Service(ctx, collector=collector)
            app = create_app(service)
            client = app.test_client()

            # Missing token -> 403
            self.assertEqual(client.get("/api/status").status_code, 403)
            self.assertEqual(client.post("/api/check", json={}).status_code, 403)

            home = client.get("/")
            self.assertEqual(home.status_code, 200)
            token = re.search(rb'name="local-token" content="([^"]+)"', home.data)[1].decode()
            headers = {"X-Local-Token": token}

            # Non-JSON POST -> 415
            self.assertEqual(client.post("/api/check", data="{}", headers=headers).status_code, 415)

            # Reject bool masquerading as int and int masquerading as bool, and bad payloads
            bad_settings = client.post(
                "/api/settings",
                json={"auto_check": False, "interval_hours": True, "email_enabled": True},
                headers=headers,
            )
            self.assertEqual(bad_settings.status_code, 400)
            bad_bool = client.post(
                "/api/settings",
                json={"auto_check": 1, "interval_hours": 6, "email_enabled": True},
                headers=headers,
            )
            self.assertEqual(bad_bool.status_code, 400)
            self.assertEqual(client.post("/api/check", json={"extra": 1}, headers=headers).status_code, 400)
            self.assertEqual(client.post("/api/claim", json={"code": "NOPE", "claimed": True}, headers=headers).status_code, 400)
            unknown_route = client.get("/api/nonexistent", headers=headers)
            self.assertEqual(unknown_route.status_code, 404)
            self.assertIn("error", unknown_route.get_json())

            # Turn off auto_check, then manual check must succeed without scheduling next_check_at
            ok_settings = client.post(
                "/api/settings",
                json={"auto_check": False, "interval_hours": 12, "email_enabled": True},
                headers=headers,
            )
            self.assertEqual(ok_settings.status_code, 200)
            self.assertIsNone(ok_settings.get_json()["settings"]["next_check_at"])

            with patch("test_sr_codes.service.timestamp", return_value=now):
                checked = client.post("/api/check", json={}, headers=headers)
            self.assertEqual(checked.status_code, 200)
            self.assertEqual(checked.get_json()["result"]["delivery"], "disabled")

            status_resp = client.get("/api/status", headers=headers).get_json()
            self.assertIsNone(status_resp["settings"]["next_check_at"])
            self.assertEqual(status_resp["summary"]["available"], 1)

            # Claim and unclaim
            claim_resp = client.post("/api/claim", json={"code": "live9999", "claimed": True}, headers=headers)
            self.assertEqual(claim_resp.status_code, 200)
            self.assertEqual(client.get("/api/status", headers=headers).get_json()["summary"]["claimed"], 1)
            unclaim_resp = client.post("/api/claim", json={"code": "LIVE9999", "claimed": False}, headers=headers)
            self.assertEqual(unclaim_resp.status_code, 200)
            self.assertEqual(client.get("/api/status", headers=headers).get_json()["summary"]["available"], 1)

    def test_concurrent_manual_and_scheduled_check_mutex(self):
        now = 1_765_500_000
        entered = threading.Event()
        proceed = threading.Event()
        calls = 0

        def slow_collect(ts):
            nonlocal calls
            calls += 1
            entered.set()
            proceed.wait(3)
            return []

        with tempfile.TemporaryDirectory() as tmp:
            ctx = FakeContext(tmp)
            service = Service(ctx, collector=SimpleNamespace(collect=slow_collect))
            worker_error = []

            def run_manual():
                try:
                    service.check_now()
                except Exception as exc:
                    worker_error.append(exc)

            t = threading.Thread(target=run_manual)
            t.start()
            self.assertTrue(entered.wait(2))
            with self.assertRaises(ModuleError):
                service.scheduled_check()
            proceed.set()
            t.join(2)
            self.assertEqual(worker_error, [])
            self.assertEqual(calls, 1)

            # Stop while update_guard is held must succeed (H1 fix).
            with service.reservation.guard(0) as reason:
                self.assertEqual(reason, "")
                service.stop()
            self.assertTrue(service.stopping.is_set())

            # Stop while an operation is active must reject cleanly without mutating ongoing work.
            with service.reservation.lock:
                service.reservation.operations = 1
            try:
                with self.assertRaisesRegex(ModuleError, "尚未结束"):
                    service.stop()
            finally:
                with service.reservation.lock:
                    service.reservation.operations = 0


class BatchBCollection(unittest.TestCase):
    def test_report_priority_partial_warning_survives_mail_and_success_clears(self):
        now = int(time.time())
        code = miyoushe.CollectedCode(
            "SR48PARTIAL1",
            "miyoushe",
            now + 36000,
            title="300星琼",
        )
        reports = [
            {
                "codes": [
                    code,
                    miyoushe.CollectedCode(
                        "sr48partial1",
                        "miyoushe",
                        now + 36000,
                        title="重复大小写",
                    ),
                ],
                "source_errors": ["首页导航：HTTP 500"],
                "successful_sources": ["活动1"],
            },
            {
                "codes": [code],
                "source_errors": [],
                "successful_sources": ["活动1"],
            },
        ]
        calls = {"report": 0, "legacy": 0}

        def report(game, ts):
            self.assertEqual(game.gid, 6)
            calls["report"] += 1
            return reports[calls["report"] - 1]

        def legacy(game, ts):
            calls["legacy"] += 1
            raise AssertionError("live_codes should not run when report exists")

        account = make_account(legacy, report_fn=report)
        sent = []
        mail = make_mail_provider(
            lambda subject, content: sent.append((subject, content)) or "sent"
        )

        with tempfile.TemporaryDirectory() as tmp:
            ctx = FakeContext(tmp, mail=mail, account=account)
            service = Service(ctx)

            with patch("test_sr_codes.service.timestamp", return_value=now):
                first = service.check_now()
                first_status = service.status()
                second = service.check_now()
                second_status = service.status()

        self.assertEqual(calls, {"report": 2, "legacy": 0})
        self.assertEqual(first["collected"], 1)
        self.assertEqual(first["inserted"], 1)
        self.assertEqual(first["delivery"], "sent")
        self.assertEqual(first["notified"], 1)
        self.assertEqual(first["collection_status"], "partial")
        self.assertTrue(first["partial"])
        self.assertEqual(first["source_errors"], ["首页导航：HTTP 500"])
        self.assertEqual(first["successful_sources"], ["活动1"])
        self.assertIn("首页导航：HTTP 500", first["warning"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(first_status["settings"]["last_status"], "sent")
        self.assertEqual(first_status["settings"]["last_error"], "")
        self.assertIn(
            "首页导航：HTTP 500",
            first_status["settings"]["last_warning"],
        )

        self.assertEqual(second["inserted"], 0)
        self.assertEqual(second["delivery"], "empty")
        self.assertEqual(second["collection_status"], "ok")
        self.assertFalse(second["partial"])
        self.assertEqual(second["source_errors"], [])
        self.assertEqual(second_status["settings"]["last_warning"], "")
        self.assertEqual(len(sent), 1)

    def test_partial_without_codes_is_partial_and_empty_success_is_normal(self):
        now = int(time.time())
        reports = [
            {
                "codes": [],
                "source_errors": ["官方帖子：HTTP 502"],
                "successful_sources": ["首页导航"],
            },
            {
                "codes": [],
                "source_errors": [],
                "successful_sources": ["首页导航", "官方帖子"],
            },
        ]

        def report(game, ts):
            return reports.pop(0)

        sent = []
        mail = make_mail_provider(
            lambda subject, content: sent.append((subject, content)) or "sent"
        )
        account = make_account(report_fn=report)

        with tempfile.TemporaryDirectory() as tmp:
            service = Service(
                FakeContext(tmp, mail=mail, account=account),
            )

            with patch("test_sr_codes.service.timestamp", return_value=now):
                partial = service.check_now()
                partial_status = service.status()
                empty = service.check_now()
                empty_status = service.status()

        self.assertEqual(partial["delivery"], "empty")
        self.assertEqual(partial["collection_status"], "partial")
        self.assertTrue(partial["partial"])
        self.assertEqual(partial["source_errors"], ["官方帖子：HTTP 502"])
        self.assertEqual(partial["successful_sources"], ["首页导航"])
        self.assertEqual(partial["notified"], 0)
        self.assertIn(
            "官方帖子：HTTP 502",
            partial_status["settings"]["last_warning"],
        )
        self.assertEqual(len(sent), 0)

        self.assertEqual(empty["delivery"], "empty")
        self.assertEqual(empty["collection_status"], "ok")
        self.assertFalse(empty["partial"])
        self.assertEqual(empty["source_errors"], [])
        self.assertEqual(empty["warning"], "")
        self.assertEqual(empty_status["settings"]["last_warning"], "")

    def test_collection_exception_fallback_classifies_stages_and_redacts_details(self):
        now = 1_765_500_000
        interval_seconds = 6 * 3600

        class APIError(Exception):
            def __init__(self, marker, *, http_status, retcode):
                self.http_status = http_status
                self.retcode = retcode
                request_params = {"token": f"{marker}-REQUEST-SECRET"}
                response_body = f"{marker}-RESPONSE-SECRET"
                self.request = SimpleNamespace(params=request_params)
                self.response = SimpleNamespace(
                    status_code=http_status,
                    text=response_body,
                    content=response_body.encode(),
                )
                super().__init__(
                    f"{marker}-RAW-EXC-SECRET "
                    f"params={request_params!r} body={response_body}"
                )

        class LeakyLegacyError(Exception):
            def __init__(self, marker):
                self.retcode = 5003
                self.request_params = {"token": f"{marker}-REQUEST-SECRET"}
                response_body = f"{marker}-RESPONSE-SECRET"
                self.response = SimpleNamespace(
                    status_code=502,
                    text=response_body,
                )
                super().__init__(
                    f"{marker}-RAW-EXC-SECRET "
                    f"params={self.request_params!r} body={response_body}"
                )

        @contextmanager
        def connect_failure():
            raise APIError("CONNECT", http_status=503, retcode=-1071)
            yield

        def report_failure(game, ts):
            raise APIError("REPORT", http_status=429, retcode=1034)

        def legacy_failure(game, ts):
            raise LeakyLegacyError("LEGACY")

        class BrokenReport:
            def __iter__(self):
                error = ValueError(
                    "PARSE-RAW-EXC-SECRET "
                    "PARSE-REQUEST-SECRET PARSE-RESPONSE-SECRET"
                )
                error.http_status = 500
                error.retcode = -100
                error.request_params = {
                    "token": "PARSE-REQUEST-SECRET",
                }
                error.response_body = "PARSE-RESPONSE-SECRET"
                raise error

        cases = [
            (
                "CONNECT",
                lambda tmp: Service(
                    FakeContext(
                        tmp,
                        account={"api": miyoushe, "connect": connect_failure},
                    )
                ),
                "connect",
                "APIError",
                ("HTTP 503", "业务码 -1071"),
            ),
            (
                "REPORT",
                lambda tmp: Service(
                    FakeContext(
                        tmp,
                        account=make_account(report_fn=report_failure),
                    )
                ),
                "report",
                "APIError",
                ("HTTP 429", "业务码 1034"),
            ),
            (
                "LEGACY",
                lambda tmp: Service(
                    FakeContext(
                        tmp,
                        account=make_account(legacy_failure),
                    )
                ),
                "legacy",
                "Exception",
                ("HTTP 502", "业务码 5003"),
            ),
            (
                "PARSE",
                lambda tmp: Service(
                    FakeContext(tmp),
                    collector=SimpleNamespace(
                        collect=lambda ts: BrokenReport(),
                    ),
                ),
                "parse",
                "ValueError",
                ("HTTP 500", "业务码 -100"),
            ),
        ]

        for label, factory, stage, error_type, details in cases:
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as tmp:
                service = factory(tmp)

                with patch("test_sr_codes.service.timestamp", return_value=now):
                    with self.assertRaises(ModuleError) as raised:
                        service.check_now()
                    snapshot = service.status()

                message = str(raised.exception)
                snapshot_json = json.dumps(snapshot, ensure_ascii=False)
                self.assertIn(f"阶段：{stage}", message)
                self.assertIn(f"异常：{error_type}", message)
                for detail in details:
                    self.assertIn(detail, message)
                self.assertNotIn("LeakyLegacyError", message)
                for secret in (
                    f"{label}-RAW-EXC-SECRET",
                    f"{label}-REQUEST-SECRET",
                    f"{label}-RESPONSE-SECRET",
                ):
                    self.assertNotIn(secret, message)
                    self.assertNotIn(secret, snapshot_json)
                self.assertEqual(snapshot["settings"]["last_status"], "error")
                self.assertEqual(snapshot["settings"]["last_error"], message)
                self.assertEqual(snapshot["settings"]["last_warning"], message)
                self.assertEqual(
                    snapshot["settings"]["next_check_at"],
                    now + interval_seconds,
                )

    def test_partial_and_all_failed_collection_keep_schedule_without_leaking(self):
        now = 1_765_500_000
        interval_seconds = 6 * 3600
        sent = []
        mail = make_mail_provider(
            lambda subject, content: sent.append((subject, content)) or "sent"
        )
        partial_report = {
            "codes": [
                miyoushe.CollectedCode(
                    "SR48PARTIAL9",
                    "miyoushe",
                    now + 36000,
                    title="部分成功",
                )
            ],
            "source_errors": [
                "首页导航：HTTP 503 业务码 -1071",
                "官方帖子：token=PARTIAL-REQUEST-SECRET "
                "body=PARTIAL-RESPONSE-SECRET",
            ],
            "successful_sources": ["活动1"],
        }

        with tempfile.TemporaryDirectory() as tmp:
            partial_service = Service(
                FakeContext(tmp, mail=mail),
                collector=SimpleNamespace(
                    collect=lambda ts: partial_report,
                ),
            )
            with patch("test_sr_codes.service.timestamp", return_value=now):
                partial = partial_service.check_now()
                partial_snapshot = partial_service.status()

        partial_output = json.dumps(
            {"result": partial, "status": partial_snapshot, "sent": sent},
            ensure_ascii=False,
        )
        self.assertTrue(partial["partial"])
        self.assertEqual(partial["collection_status"], "partial")
        self.assertEqual(partial["delivery"], "sent")
        self.assertEqual(
            partial["source_errors"],
            [
                "首页导航：HTTP 503 业务码 -1071",
                "官方帖子：请求或解析失败",
            ],
        )
        self.assertIn("HTTP 503 业务码 -1071", partial["warning"])
        self.assertEqual(partial_snapshot["settings"]["last_error"], "")
        self.assertIn(
            "首页导航：HTTP 503 业务码 -1071",
            partial_snapshot["settings"]["last_warning"],
        )
        self.assertEqual(
            partial_snapshot["settings"]["next_check_at"],
            now + interval_seconds,
        )
        self.assertEqual(len(sent), 1)
        self.assertNotIn("PARTIAL-REQUEST-SECRET", partial_output)
        self.assertNotIn("PARTIAL-RESPONSE-SECRET", partial_output)

        all_failed_report = {
            "codes": [],
            "source_errors": [
                "首页导航：HTTP 503 业务码 -1071",
                "官方帖子：token=ALL-REQUEST-SECRET "
                "body=ALL-RESPONSE-SECRET",
            ],
            "successful_sources": [],
        }

        with tempfile.TemporaryDirectory() as tmp:
            failed_service = Service(
                FakeContext(tmp),
                collector=SimpleNamespace(
                    collect=lambda ts: all_failed_report,
                ),
            )
            with patch("test_sr_codes.service.timestamp", return_value=now):
                with self.assertRaises(ModuleError) as raised:
                    failed_service.check_now()
                failed_snapshot = failed_service.status()

        failed_message = str(raised.exception)
        failed_output = json.dumps(
            {"error": failed_message, "status": failed_snapshot},
            ensure_ascii=False,
        )
        self.assertIn("来源全部失败", failed_message)
        self.assertIn("首页导航：HTTP 503 业务码 -1071", failed_message)
        self.assertIn("官方帖子：请求或解析失败", failed_message)
        self.assertNotIn("ALL-REQUEST-SECRET", failed_output)
        self.assertNotIn("ALL-RESPONSE-SECRET", failed_output)
        self.assertEqual(failed_snapshot["settings"]["last_status"], "error")
        self.assertEqual(failed_snapshot["settings"]["last_error"], failed_message)
        self.assertEqual(failed_snapshot["settings"]["last_warning"], failed_message)
        self.assertEqual(
            failed_snapshot["settings"]["next_check_at"],
            now + interval_seconds,
        )
        self.assertEqual(len(sent), 1)

    def test_all_sources_failed_saves_sanitized_error_and_raises_safe_error(self):
        now = int(time.time())

        def report(game, ts):
            return {
                "codes": [],
                "source_errors": [
                    "首页导航：HTTP 500",
                    "官方帖子：https://example.com/path?token=secret-value",
                ],
                "successful_sources": [],
            }

        account = make_account(report_fn=report)

        with tempfile.TemporaryDirectory() as tmp:
            service = Service(
                FakeContext(tmp, account=account),
            )

            with patch("test_sr_codes.service.timestamp", return_value=now):
                with self.assertRaises(ModuleError) as raised:
                    service.check_now()
            snap = service.status()

        message = str(raised.exception)
        self.assertIn("首页导航：HTTP 500", message)
        self.assertIn("[链接已隐藏]", message)
        self.assertNotIn("secret-value", message)
        self.assertNotIn("example.com", message)
        self.assertEqual(snap["settings"]["last_status"], "error")
        self.assertEqual(snap["settings"]["last_error"], message)
        self.assertEqual(snap["settings"]["last_warning"], message)

    def test_legacy_live_codes_and_injected_list_remain_compatible(self):
        now = int(time.time())
        sent = []
        mail = make_mail_provider(
            lambda subject, content: sent.append((subject, content)) or "sent"
        )

        def legacy(game, ts):
            return [
                miyoushe.CollectedCode(
                    "SR48LEGACY1",
                    "miyoushe",
                    now + 36000,
                    title="旧账号采集",
                )
            ]

        account = make_account(legacy)

        with tempfile.TemporaryDirectory() as tmp:
            ctx = FakeContext(tmp, mail=mail, account=account)
            service = Service(ctx)
            injected = Service(
                ctx,
                collector=SimpleNamespace(
                    collect=lambda ts: [
                        CodeRecord(
                            "SR48INJECT1",
                            title="注入列表",
                            expire_at=now + 36000,
                        )
                    ]
                ),
            )

            with patch("test_sr_codes.service.timestamp", return_value=now):
                legacy_result = service.check_now()
                injected_result = injected.check_now()

        self.assertEqual(legacy_result["delivery"], "sent")
        self.assertEqual(legacy_result["collection_status"], "ok")
        self.assertEqual(legacy_result["warning"], "")
        self.assertEqual(injected_result["delivery"], "sent")
        self.assertEqual(injected_result["collected"], 1)
        self.assertEqual(injected_result["collection_status"], "ok")
        self.assertEqual(injected_result["warning"], "")
        self.assertEqual(len(sent), 2)

    def test_old_database_adds_warning_column_and_keeps_it_independent(self):
        now = int(time.time())
        old_schema = SCHEMA.replace(
            ",\n    last_warning TEXT NOT NULL DEFAULT ''",
            "",
        )
        self.assertNotEqual(old_schema, SCHEMA)

        with tempfile.TemporaryDirectory() as tmp:
            old = Database(
                tmp,
                old_schema,
                filename="starrail_codes.db",
            )
            with old.connection() as db:
                db.execute(
                    """
                    UPDATE settings
                       SET auto_check = 0,
                           interval_hours = 12,
                           email_enabled = 0,
                           last_status = 'sent',
                           last_error = ''
                     WHERE id = 1
                    """
                )

            store = Store(tmp)
            migrated = store.snapshot(now)
            settings = migrated["settings"]
            self.assertEqual(
                (
                    settings["auto_check"],
                    settings["interval_hours"],
                    settings["email_enabled"],
                    settings["last_status"],
                    settings["last_error"],
                    settings["last_warning"],
                ),
                (False, 12, False, "sent", "", ""),
            )

            warning = "部分来源采集失败：首页导航：HTTP 500"
            store.save_collection(
                [CodeRecord("SR48WARN1", expire_at=now + 36000)],
                now + 10,
                warning=warning,
            )
            store.set_status("sent")
            after_mail = store.snapshot(now + 11)
            self.assertEqual(
                after_mail["settings"]["last_warning"],
                warning,
            )

            store.save_collection([], now + 20)
            after_success = store.snapshot(now + 21)
            self.assertEqual(after_success["settings"]["last_warning"], "")

    def test_network_runs_without_database_lock_and_stop_still_saves(self):
        now = int(time.time())
        active_connections = 0
        observed_active = []
        service_holder = {}

        def report(game, ts):
            observed_active.append(active_connections)
            service_holder["service"].stopping.set()
            return {
                "codes": [
                    miyoushe.CollectedCode(
                        "SR48STOP1",
                        "miyoushe",
                        now + 36000,
                    )
                ],
                "source_errors": ["官方帖子：HTTP 503"],
                "successful_sources": ["首页导航"],
            }

        account = make_account(report_fn=report)

        with tempfile.TemporaryDirectory() as tmp:
            service = Service(
                FakeContext(tmp, account=account),
            )
            service_holder["service"] = service
            original_connection = service.store.database.connection

            @contextmanager
            def tracked_connection():
                nonlocal active_connections
                active_connections += 1
                try:
                    with original_connection() as db:
                        yield db
                finally:
                    active_connections -= 1

            with patch.object(
                service.store.database,
                "connection",
                side_effect=tracked_connection,
            ):
                with patch(
                    "test_sr_codes.service.timestamp",
                    return_value=now,
                ):
                    with self.assertRaisesRegex(
                        ModuleError,
                        "采集结果已保存",
                    ):
                        service.check_now()

            snap = service.status()

        self.assertEqual(observed_active, [0])
        self.assertEqual(snap["summary"]["available"], 1)
        self.assertEqual(snap["codes"][0]["code"], "SR48STOP1")
        self.assertEqual(snap["settings"]["last_status"], "stopped")
        self.assertIn(
            "官方帖子：HTTP 503",
            snap["settings"]["last_warning"],
        )

    def test_app_and_codes_js_show_warning_as_text(self):
        now = int(time.time())

        def report(game, ts):
            return {
                "codes": [
                    miyoushe.CollectedCode(
                        "SR48VIEW1",
                        "miyoushe",
                        now + 36000,
                    )
                ],
                "source_errors": ["首页导航：HTTP 500"],
                "successful_sources": ["活动1"],
            }

        mail = make_mail_provider(lambda subject, content: "sent")
        account = make_account(report_fn=report)

        with tempfile.TemporaryDirectory() as tmp:
            service = Service(
                FakeContext(tmp, mail=mail, account=account),
            )
            client = create_app(service).test_client()
            home = client.get("/")
            token = re.search(
                rb'name="local-token" content="([^"]+)"',
                home.data,
            )[1].decode()
            headers = {"X-Local-Token": token}

            with patch("test_sr_codes.service.timestamp", return_value=now):
                checked = client.post(
                    "/api/check",
                    json={},
                    headers=headers,
                )
            status = client.get("/api/status", headers=headers)

        payload = checked.get_json()
        self.assertEqual(checked.status_code, 200)
        self.assertEqual(payload["result"]["collection_status"], "partial")
        self.assertTrue(payload["result"]["partial"])
        self.assertEqual(
            payload["result"]["source_errors"],
            ["首页导航：HTTP 500"],
        )
        self.assertEqual(payload["warning"], payload["result"]["warning"])
        self.assertIn("首页导航：HTTP 500", payload["message"])
        self.assertIn(
            "首页导航：HTTP 500",
            status.get_json()["settings"]["last_warning"],
        )

        javascript = (PLUGIN_DIR / "static" / "codes.js").read_text(
            encoding="utf-8",
        )
        self.assertIn(
            'el("div", settings.last_warning, "codes-alert")',
            javascript,
        )
        self.assertNotIn("innerHTML", javascript)


class StarrailCodesSchedulerIntegrationTests(unittest.TestCase):
    @patch.dict("module_runtime.MINIMUM_START_VERSIONS", clear=True)
    def test_hub_scheduler_health_idle_deferred_and_clean_stop(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        hub = Hub(root / "data", root)
        self.addCleanup(hub.close)

        hook_name = "_test_starrail_hub_hook"
        hook = SimpleNamespace(
            mode="ok",
            codes=[],
            mails=[],
            tick_event=threading.Event(),
        )

        class FakeAPIError(ModuleError):
            pass

        def live_codes(game, now):
            hook.tick_event.set()
            if hook.mode == "defer":
                raise FakeAPIError("upstream 429")
            return list(hook.codes)

        class FakeClient:
            def live_codes(self, game, now):
                return live_codes(game, now)

        @contextmanager
        def connect():
            yield FakeClient()

        hook.connect = connect
        hook.api = SimpleNamespace(GAMES={"hkrpg_cn": SimpleNamespace(gid=6, name="崩坏：星穹铁道")}, APIError=FakeAPIError)
        sys.modules[hook_name] = hook
        try:
            release(
                root,
                "miyoushe-account",
                "1.1.4",
                f"""
from module_runtime import Addon
import {hook_name} as hook
def create(context):
    return Addon(exports={{"api": hook.api, "connect": hook.connect}})
""",
            )
            release(
                root,
                "mail-delivery",
                "1.3.12",
                f"""
from module_runtime import Addon
import {hook_name} as hook
def send_v3(subject, content, *, recipients=None):
    hook.mails.append((subject, content))
    return "sent"
def create(context):
    return Addon(capabilities={{"notification.mail.v3": send_v3}})
""",
            )
            package_starrail_plugin(root)
            hub.refresh_local()
            for name in ("miyoushe-account", "mail-delivery", "starrail-codes"):
                version = max(row["version"] for row in hub.catalog() if row["id"] == name)
                hub.install("local", name, version)
                hub.change(name, "start")

            # First scheduled check runs on startup within 15s? Wait—accelerate by calling scheduled_check / check
            # and verify D-1 scheduler health registration and state transitions.
            snap = hub.scheduler_health()
            self.assertIn("starrail-codes", snap)
            self.assertEqual(snap["starrail-codes"]["scheduler_state"], "idle")

            # Direct check via Hub.call updates last_runs and sends merged mail.
            hook.codes = [
                miyoushe.CollectedCode("STARRAIL01", "miyoushe", int(time.time()) + 3600, title="100星琼"),
                miyoushe.CollectedCode("STARRAIL02", "miyoushe", int(time.time()) + 3600, title="100星琼"),
            ]
            res = hub.active["starrail-codes"].exports["check"]()
            self.assertEqual(res["delivery"], "sent")
            self.assertEqual(len(hook.mails), 1)
            self.assertIn("starrail-codes", hub.last_runs())

            # Test upstream APIError -> deferred without incrementing consecutive_errors
            hook.mode = "defer"
            status_before = hub.active["starrail-codes"].exports["status"]()
            self.assertIsNotNone(status_before["settings"]["next_check_at"])
            addon = hub.active["starrail-codes"]
            app = addon.wsgi
            service = app.extensions["starrail_codes"]
            with service.store.database.connection() as db:
                db.execute("UPDATE settings SET next_check_at = 0 WHERE id = 1")
            with self.assertRaises(ModuleError):
                service.scheduled_check()

            hub.change("starrail-codes", "stop")
            after_stop = hub.scheduler_health()
            self.assertEqual(after_stop["starrail-codes"]["scheduler_state"], "stopped")
        finally:
            sys.modules.pop(hook_name, None)

    @patch.dict("module_runtime.MINIMUM_START_VERSIONS", clear=True)
    def test_attach_scheduler_observes_idle_and_deferred_with_fast_interval(self):
        from module_runtime import Addon, attach_scheduler
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        hub = Hub(root / "data", root)
        self.addCleanup(hub.close)

        mode = {"value": "idle"}
        outcomes = []
        tick_seen = threading.Event()
        with tempfile.TemporaryDirectory() as plugin_data:
            ctx = SimpleNamespace(data=Path(plugin_data), hub=hub, optional=lambda c: None)
            service = Service(
                ctx,
                collector=SimpleNamespace(
                    collect=lambda ts: (_ for _ in ()).throw(ModuleError("upstream 429"))
                    if mode["value"] == "defer"
                    else []
                ),
            )
            service.store.save_settings(auto_check=False, interval_hours=6, email_enabled=False, now=int(time.time()))

            def wrapped_tick():
                try:
                    return service.scheduled_check()
                finally:
                    tick_seen.set()

            original_observe = hub._scheduler_observe

            def capture_observe(name, health, state, **kwargs):
                if state in ("ok", "deferred", "error"):
                    outcomes.append(state)
                res = original_observe(name, health, state, **kwargs)
                if state in ("ok", "deferred", "error"):
                    tick_seen.set()
                return res

            addon = Addon(quiesce=service.quiesce, stop=service.stop)
            attached = attach_scheduler(ctx, addon, "starrail-codes", wrapped_tick, 0.02)
            with patch.object(hub, "_scheduler_observe", side_effect=capture_observe):
                with hub.lock:
                    hub.active["starrail-codes"] = attached
                attached.start()
                try:
                    self.assertTrue(tick_seen.wait(2))
                    snap_idle = hub.scheduler_health()["starrail-codes"]
                    self.assertEqual(snap_idle["scheduler_state"], "idle")
                    self.assertEqual(snap_idle["consecutive_errors"], 0)

                    # Enable auto_check and trigger deferral via upstream ModuleError
                    mode["value"] = "defer"
                    service.save_settings({"auto_check": True, "interval_hours": 6, "email_enabled": False})
                    deadline = time.monotonic() + 2.0
                    while "deferred" not in outcomes and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertIn("deferred", outcomes)
                    snap_def = hub.scheduler_health()["starrail-codes"]
                    self.assertEqual(snap_def["consecutive_errors"], 0)
                finally:
                    with hub.lock:
                        hub.active.pop("starrail-codes", None)
                    attached.stop()
                    self.assertEqual(hub.scheduler_health()["starrail-codes"]["scheduler_state"], "stopped")
