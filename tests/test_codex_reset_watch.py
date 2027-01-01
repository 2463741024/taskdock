import json
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx

from test_skland import load_plugin

load_plugin("codex-reset-watch", "test_codex_reset_watch_plugin")
from test_codex_reset_watch_plugin import client as api_client
from test_codex_reset_watch_plugin.app import create_app
from test_codex_reset_watch_plugin.service import ERROR_WAIT, MAX_IDLE_WAIT, Service, build_email

QUIET_STATUS = {
    "data": {
        "latest_reset": {
            "id": "2134413765903069224",
            "reset_type": "regular",
            "announced_at": "2026-12-19T22:21:11Z",
            "text": "Back to 100%.",
            "source": {
                "type": "x_post",
                "author": "thsottiaux",
                "url": "https://x.com/thsottiaux/status/2134413765903069224",
            },
        },
        "scheduled_reset": None,
        "active_watch": None,
        "stats": {
            "total": 78,
            "last_reset_at": "2026-12-19T22:21:11Z",
            "days_since_last": 2.6,
            "avg_interval_days": 6,
        },
    },
    "meta": {"api_version": "v1", "generated_at": "2026-12-22T11:56:50.779Z"},
}

RESETS_FIXTURE = {
    "data": [
        {
            "id": "r1",
            "reset_type": "regular",
            "announced_at": "2026-12-19T22:21:11Z",
            "text": "Back to 100%.",
            "source": {"type": "x_post", "author": "thsottiaux", "url": "https://x.com/thsottiaux/status/1"},
        },
        {
            "id": "r2",
            "reset_type": "banked",
            "announced_at": "2026-11-26T07:26:16Z",
            "text": "Banked reset is online",
            "source": {"type": "x_post", "author": "thsottiaux", "url": "https://x.com/thsottiaux/status/2"},
        },
        {
            "id": "r3",
            "reset_type": "regular",
            "announced_at": "2026-11-20T04:00:00Z",
            "text": "Regular reset 3",
            "source": {"type": "x_post", "author": "thsottiaux", "url": "https://x.com/thsottiaux/status/3"},
        },
        {
            "id": "r4",
            "reset_type": "regular",
            "announced_at": "2026-11-12T04:00:00Z",
            "text": "Regular reset 4",
            "source": {"type": "x_post", "author": "thsottiaux", "url": "https://x.com/thsottiaux/status/4"},
        },
        {
            "id": "r5",
            "reset_type": "regular",
            "announced_at": "2026-11-05T04:00:00Z",
            "text": "Regular reset 5",
            "source": {"type": "x_post", "author": "thsottiaux", "url": "https://x.com/thsottiaux/status/5"},
        },
        {
            "id": "r6",
            "reset_type": "regular",
            "announced_at": "2026-10-28T04:00:00Z",
            "text": "Regular reset 6 should be truncated from top 5",
            "source": {"type": "x_post", "author": "thsottiaux", "url": "https://x.com/thsottiaux/status/6"},
        },
    ]
}


def make_service(directory, fetcher=None, mail=None, hub=None):
    context = SimpleNamespace(
        data=Path(directory),
        hub=hub if hub is not None else SimpleNamespace(),
        optional=Mock(return_value=mail),
    )
    return Service(context, fetcher=fetcher or (lambda: api_client.parse_snapshot(QUIET_STATUS, RESETS_FIXTURE)))


def wait_mail(service):
    if service.mail_worker is not None:
        service.mail_worker.join(timeout=3)


class ClientParsingTests(unittest.TestCase):
    def test_quiet_state_utc8_and_elapsed(self):
        now = datetime(2026, 12, 22, 11, 21, 11, tzinfo=timezone.utc)
        snap = api_client.parse_snapshot(QUIET_STATUS, RESETS_FIXTURE, now=now)
        self.assertFalse(snap["has_upcoming"])
        self.assertIsNone(snap["upcoming"])
        # 2026-12-19 22:21:11 UTC == 2026-12-20 06:21:11 UTC+8
        self.assertEqual(snap["last_regular_at_utc8"], "2026-12-20 06:21:11 UTC+8")
        # 2 days 13 hours elapsed
        self.assertEqual(snap["elapsed_text"], "2 天 13 小时")
        self.assertEqual(snap["avg_interval_days"], 6.0)
        self.assertEqual(snap["total_resets"], 78)
        self.assertEqual(len(snap["recent_resets"]), 5)
        self.assertEqual(snap["recent_resets"][0]["reset_type_label"], "普通全局")
        self.assertEqual(snap["recent_resets"][1]["reset_type_label"], "备用重置")
        self.assertEqual(snap["recent_resets"][1]["announced_at_utc8"], "2026-11-26 15:26:16 UTC+8")

    def test_last_regular_skips_latest_banked_reset(self):
        status = json.loads(json.dumps(QUIET_STATUS))
        status["data"]["latest_reset"] = {
            "id": "b1",
            "reset_type": "banked",
            "announced_at": "2026-12-22T01:00:00Z",
            "text": "Banked reset landed",
        }
        now = datetime(2026, 12, 22, 11, 21, 11, tzinfo=timezone.utc)
        snap = api_client.parse_snapshot(status, RESETS_FIXTURE, now=now)
        # Should pick r1 (regular) instead of banked latest_reset
        self.assertEqual(snap["last_regular_at_utc8"], "2026-12-20 06:21:11 UTC+8")
        self.assertEqual(snap["elapsed_text"], "2 天 13 小时")

    def test_scheduled_reset_detected(self):
        status = json.loads(json.dumps(QUIET_STATUS))
        status["data"]["scheduled_reset"] = {
            "id": "sched-99",
            "reset_type": "regular",
            "scheduled_at": "2026-12-23T00:00:00Z",
            "text": "Global reset tomorrow by EOD",
            "source": {"url": "https://x.com/thsottiaux/status/99", "author": "thsottiaux"},
        }
        snap = api_client.parse_snapshot(status, RESETS_FIXTURE)
        self.assertTrue(snap["has_upcoming"])
        upcoming = snap["upcoming"]
        self.assertEqual(upcoming["kind"], "scheduled_reset")
        self.assertEqual(upcoming["kind_label"], "定时倒计时")
        self.assertEqual(upcoming["reset_type_label"], "普通全局")
        self.assertEqual(upcoming["expected_at_utc8"], "2026-12-23 08:00:00 UTC+8")
        self.assertEqual(upcoming["dedup_key"], "reset:id:sched-99")

    def test_live_scheduled_for_sample_parsed_and_rendered(self):
        status = {
            "data": {
                "latest_reset": {
                    "id": "2136595292728484104",
                    "reset_type": "regular",
                    "announced_at": "2026-12-25T22:49:48Z",
                    "text": "Mostly propagated. Second reset landing tomorrow by 4pm PST. Enjoy the holidays. https://t.co/eERjrvivMD",
                    "source": {
                        "type": "x_post",
                        "author": "thsottiaux",
                        "url": "https://x.com/thsottiaux/status/2136595292728484104",
                    },
                },
                "scheduled_reset": {
                    "id": "2136595292728484104",
                    "status": "scheduled",
                    "reset_type": "regular",
                    "announced_at": "2026-12-25T22:49:48Z",
                    "scheduled_for": "2026-12-27T00:00:00Z",
                    "text": "Mostly propagated. Second reset landing tomorrow by 4pm PST. Enjoy the holidays. https://t.co/eERjrvivMD",
                    "source": {
                        "type": "x_post",
                        "author": "thsottiaux",
                        "url": "https://x.com/thsottiaux/status/2136595292728484104",
                    },
                },
                "active_watch": None,
                "stats": {
                    "total": 79,
                    "last_reset_at": "2026-12-25T22:49:48Z",
                    "days_since_last": 0.3,
                    "avg_interval_days": 6,
                },
            },
            "meta": {"api_version": "v1", "generated_at": "2026-12-26T07:04:11.985Z"},
        }
        now = datetime(2026, 12, 26, 7, 4, 11, tzinfo=timezone.utc)
        snap = api_client.parse_snapshot(status, RESETS_FIXTURE, now=now)
        self.assertTrue(snap["has_upcoming"])
        upcoming = snap["upcoming"]
        self.assertEqual(upcoming["kind"], "scheduled_reset")
        self.assertEqual(upcoming["expected_at_ts"], int(datetime(2026, 12, 27, 0, 0, 0, tzinfo=timezone.utc).timestamp()))
        self.assertEqual(upcoming["expected_at_utc8"], "2026-12-27 08:00:00 UTC+8")
        self.assertEqual(upcoming["announced_at_utc8"], "2026-12-26 06:49:48 UTC+8")
        self.assertEqual(upcoming["dedup_key"], "reset:id:2136595292728484104")

        subject, body = build_email(upcoming, snap)
        self.assertIn("2026-12-27 08:00:00 UTC+8", body)
        self.assertNotIn("待官方进一步公布", body)

        with tempfile.TemporaryDirectory() as temp:
            mail = Mock(return_value="sent")
            service = make_service(temp, fetcher=lambda: snap, mail=mail)
            self.assertTrue(service.tick())
            wait_mail(service)
            self.assertEqual(mail.call_count, 1)
            self.assertEqual(service.status()["notifications"][0]["expected_at_utc8"], "2026-12-27 08:00:00 UTC+8")

    def test_active_watch_detected_without_id(self):
        status = json.loads(json.dumps(QUIET_STATUS))
        status["data"]["active_watch"] = {
            "expected_at": "2026-12-24T12:00:00Z",
            "summary": "Hint posted about reset soon",
        }
        snap = api_client.parse_snapshot(status, RESETS_FIXTURE)
        self.assertTrue(snap["has_upcoming"])
        self.assertEqual(snap["upcoming"]["kind"], "active_watch")
        self.assertEqual(snap["upcoming"]["kind_label"], "重置预告")
        self.assertEqual(snap["upcoming"]["expected_at_utc8"], "2026-12-24 20:00:00 UTC+8")
        self.assertTrue(snap["upcoming"]["dedup_key"].startswith("reset:expected:"))

    def test_banked_and_completed_upcoming_excluded(self):
        for payload in (
            {"id": "b1", "reset_type": "banked", "scheduled_at": "2026-12-23T00:00:00Z"},
            {"id": "b2", "type": "Banked Reset", "text": "Banked reset soon"},
            {"id": "u1", "reset_type": "unknown", "text": "Unknown type"},
            {"id": "c1", "reset_type": "regular", "status": "completed", "text": "Done"},
            {"id": "c2", "reset_type": "regular", "active": False, "text": "Inactive"},
        ):
            status = json.loads(json.dumps(QUIET_STATUS))
            status["data"]["active_watch"] = payload
            with self.subTest(payload=payload):
                self.assertIsNone(api_client.detect_upcoming_regular_reset(status))

    def test_parse_timestamp_bounds_string_iso(self):
        self.assertIsNone(api_client.parse_timestamp("0001-01-01T00:00:00Z"))
        self.assertIsNone(api_client.parse_timestamp("9999-12-31T23:59:59Z"))

    def test_dedup_key_stable_across_watch_to_scheduled_promotion(self):
        watch = json.loads(json.dumps(QUIET_STATUS))
        watch["data"]["active_watch"] = {"id": "evt-42", "reset_type": "regular", "text": "Soon"}
        sched = json.loads(json.dumps(QUIET_STATUS))
        sched["data"]["scheduled_reset"] = {"id": "evt-42", "reset_type": "regular", "scheduled_at": "2026-12-23T00:00:00Z"}
        self.assertEqual(
            api_client.detect_upcoming_regular_reset(watch)["dedup_key"],
            api_client.detect_upcoming_regular_reset(sched)["dedup_key"],
        )

    def test_safe_url_filters_unsafe_schemes(self):
        self.assertEqual(api_client.safe_http_url("javascript:alert(1)"), "")
        self.assertEqual(api_client.safe_http_url("https://user:pass@x.com/1"), "")
        self.assertEqual(
            api_client.safe_http_url("https://x.com/thsottiaux/status/1"),
            "https://x.com/thsottiaux/status/1",
        )

    def test_fetch_snapshot_with_mock_transport(self):
        seen_headers = []

        def handler(request):
            seen_headers.append((str(request.url), request.headers.get("User-Agent")))
            if request.url.path.endswith("/status"):
                return httpx.Response(200, json=QUIET_STATUS)
            return httpx.Response(200, json=RESETS_FIXTURE)

        snap = api_client.fetch_snapshot(transport=httpx.MockTransport(handler))
        self.assertFalse(snap["has_upcoming"])
        self.assertEqual(len(seen_headers), 2)
        self.assertEqual(seen_headers[0][1], api_client.USER_AGENT)

    def test_fetch_snapshot_rejects_http_error_and_oversize(self):
        def error_handler(request):
            return httpx.Response(503, text="unavailable")

        with self.assertRaises(RuntimeError):
            api_client.fetch_snapshot(transport=httpx.MockTransport(error_handler))

        def oversize_handler(request):
            return httpx.Response(200, content=b"x" * (api_client.MAX_RESPONSE_BYTES + 1))

        with self.assertRaises(ValueError):
            api_client.fetch_snapshot(transport=httpx.MockTransport(oversize_handler))

    def test_build_email_contains_required_info_and_no_bank_mistranslation(self):
        status = json.loads(json.dumps(QUIET_STATUS))
        status["data"]["scheduled_reset"] = {
            "id": "s1",
            "reset_type": "regular",
            "scheduled_at": "2026-12-23T00:00:00Z",
            "text": "Reset incoming",
            "source": {"url": "https://x.com/thsottiaux/status/1234"},
        }
        now = datetime(2026, 12, 22, 11, 21, 11, tzinfo=timezone.utc)
        snap = api_client.parse_snapshot(status, RESETS_FIXTURE, now=now)
        subject, body = build_email(snap["upcoming"], snap)
        self.assertIn("普通全局", subject)
        self.assertIn("消耗", body)
        self.assertIn("2026-12-23 08:00:00 UTC+8", body)
        self.assertIn("2 天 13 小时", body)
        self.assertIn("6.0 天", body)
        self.assertIn("备用重置", body)
        self.assertIn("https://x.com/thsottiaux/status/1234", body)
        self.assertNotIn("银行" + "重置", subject + body)


class ServiceTests(unittest.TestCase):
    def test_quiet_state_does_not_send_mail(self):
        with tempfile.TemporaryDirectory() as temp:
            mail = Mock(return_value="sent")
            service = make_service(temp, mail=mail)
            self.assertTrue(service.tick())
            wait_mail(service)
            mail.assert_not_called()
            st = service.status()
            self.assertEqual(st["last_error"], "")
            self.assertIsNotNone(st["snapshot"])
            self.assertEqual(len(st["notifications"]), 0)

    def test_upcoming_regular_triggers_once_and_deduplicates_across_reload(self):
        upcoming_status = json.loads(json.dumps(QUIET_STATUS))
        upcoming_status["data"]["scheduled_reset"] = {
            "id": "watch-20261223",
            "reset_type": "regular",
            "scheduled_at": "2026-12-23T00:00:00Z",
            "text": "Global reset soon",
            "source": {"url": "https://x.com/thsottiaux/status/999"},
        }
        fetcher = lambda: api_client.parse_snapshot(upcoming_status, RESETS_FIXTURE)
        with tempfile.TemporaryDirectory() as temp:
            mail = Mock(return_value="sent")
            service1 = make_service(temp, fetcher=fetcher, mail=mail)
            self.assertTrue(service1.tick())
            wait_mail(service1)
            self.assertEqual(mail.call_count, 1)
            self.assertEqual(service1.status()["notifications"][0]["mail"], "sent")

            # Same watch polled again -> no duplicate email
            service1.change("check", {})
            self.assertTrue(service1.tick())
            wait_mail(service1)
            self.assertEqual(mail.call_count, 1)

            # Reloaded service against same DB -> still deduplicated
            service2 = make_service(temp, fetcher=fetcher, mail=mail)
            service2.change("check", {})
            self.assertTrue(service2.tick())
            wait_mail(service2)
            self.assertEqual(mail.call_count, 1)

    def test_banked_upcoming_never_triggers_mail(self):
        banked_status = json.loads(json.dumps(QUIET_STATUS))
        banked_status["data"]["active_watch"] = {
            "id": "banked-1",
            "reset_type": "banked",
            "expected_at": "2026-12-23T00:00:00Z",
            "text": "Banked reset coming",
        }
        with tempfile.TemporaryDirectory() as temp:
            mail = Mock(return_value="sent")
            service = make_service(
                temp,
                fetcher=lambda: api_client.parse_snapshot(banked_status, RESETS_FIXTURE),
                mail=mail,
            )
            self.assertTrue(service.tick())
            wait_mail(service)
            mail.assert_not_called()
            self.assertEqual(service.status()["notifications"], [])

    def test_network_error_preserves_previous_snapshot(self):
        calls = [0]

        def flaky():
            calls[0] += 1
            if calls[0] == 1:
                return api_client.parse_snapshot(QUIET_STATUS, RESETS_FIXTURE)
            raise httpx.ReadTimeout("timeout")

        with tempfile.TemporaryDirectory() as temp:
            mail = Mock(return_value="sent")
            service = make_service(temp, fetcher=flaky, mail=mail)
            self.assertTrue(service.tick())
            self.assertIsNotNone(service.status()["snapshot"])
            service.change("check", {})
            self.assertTrue(service.tick())
            st = service.status()
            self.assertIn("拉取失败", st["last_error"])
            self.assertIsNotNone(st["snapshot"])
            mail.assert_not_called()

    def test_network_io_does_not_hold_operation_lock(self):
        entered = threading.Event()
        release = threading.Event()

        def slow_fetcher():
            entered.set()
            release.wait(timeout=3)
            return api_client.parse_snapshot(QUIET_STATUS, RESETS_FIXTURE)

        with tempfile.TemporaryDirectory() as temp:
            service = make_service(temp, fetcher=slow_fetcher)
            worker = threading.Thread(target=service.tick)
            worker.start()
            self.assertTrue(entered.wait(timeout=2))
            try:
                # Lock must NOT be held during network I/O
                acquired = service.operation.acquire(blocking=False)
                self.assertTrue(acquired)
                if acquired:
                    service.operation.release()
                # status() and change("save") must succeed while fetcher is blocked
                self.assertTrue(service.status()["busy"])
                service.change("save", {"interval": 5, "enabled": True, "email": False})
                # update_guard must refuse while checking=True
                with service.update_guard(5) as reason:
                    self.assertTrue(bool(reason))
            finally:
                release.set()
                worker.join(timeout=3)
            self.assertFalse(service.status()["busy"])
            with service.update_guard(5) as reason:
                self.assertEqual(reason, "")

    def test_wsgi_endpoints_and_validation(self):
        with tempfile.TemporaryDirectory() as temp:
            service = make_service(temp)
            app = create_app(service)
            client = app.test_client()
            html = client.get("/")
            self.assertEqual(html.status_code, 200)
            self.assertIn("Codex 重置监控", html.get_data(as_text=True))
            with client.session_transaction() as sess:
                token = sess["token"]
            headers = {"X-Local-Token": token}
            # Missing token rejected
            self.assertEqual(client.get("/api/status").status_code, 403)
            self.assertEqual(client.get("/api/status", headers=headers).status_code, 200)
            # Invalid settings rejected
            bad = client.post(
                "/api/save",
                json={"interval": 1, "enabled": True, "email": True},
                headers=headers,
            )
            self.assertEqual(bad.status_code, 400)
            ok = client.post(
                "/api/save",
                json={"interval": 5, "enabled": True, "email": True},
                headers=headers,
            )
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(client.post("/api/check", json={}, headers=headers).status_code, 202)
            self.assertEqual(client.post("/api/unknown", json={}, headers=headers).status_code, 404)

    def test_no_forbidden_mistranslation_in_plugin_source(self):
        plugin_dir = Path(__file__).resolve().parents[1] / "project" / "modules_src" / "codex-reset-watch"
        forbidden = "银行" + "重置"
        for file in plugin_dir.rglob("*"):
            if file.is_file() and file.suffix in {".py", ".json", ".html", ".css", ".js"}:
                text = file.read_text(encoding="utf-8")
                self.assertNotIn(forbidden, text, f"Forbidden term found in {file}")

    def test_next_wait_seconds_states_and_clamping(self):
        now = 20_000
        with tempfile.TemporaryDirectory() as temp:
            service = make_service(temp)
            self.assertEqual(service.next_wait_seconds(now=now), 0)

            with service.db.connection() as db:
                db.execute("UPDATE state SET next_at=? WHERE id=1", (now + 120,))
            self.assertEqual(service.next_wait_seconds(now=now), 120)

            with service.db.connection() as db:
                db.execute("UPDATE state SET next_at=? WHERE id=1", (now + 600,))
            self.assertEqual(service.next_wait_seconds(now=now), MAX_IDLE_WAIT)

            service.change("save", {"interval": 10, "enabled": False, "email": False})
            self.assertEqual(service.next_wait_seconds(now=now), MAX_IDLE_WAIT)

            service.change("check", {})
            self.assertEqual(service.next_wait_seconds(now=now), 0)

            service.maintenance.set()
            self.assertEqual(service.next_wait_seconds(now=now), MAX_IDLE_WAIT)

            service.stopping.set()
            self.assertEqual(service.next_wait_seconds(now=now), 0)

    def test_schedule_waits_by_deadline_without_extra_db_queries(self):
        now = 30_000
        # 1. Fetch success writes next_at=now+600 -> clamped to MAX_IDLE_WAIT with 2 DB ops (no extra query)
        with tempfile.TemporaryDirectory() as temp:
            service = make_service(temp)
            waits = []

            def fake_wait(timeout=None):
                waits.append(timeout)
                service.stopping.set()
                return True

            with patch("test_codex_reset_watch_plugin.service.time.time", return_value=now), \
                    patch.object(service, "operation_db", wraps=service.operation_db) as op_db, \
                    patch.object(service.wake, "wait", side_effect=fake_wait):
                service.schedule()
            self.assertEqual(waits, [MAX_IDLE_WAIT])
            self.assertEqual(op_db.call_count, 2)

        # 2. Fetch failure writes retry_at=now+300 -> waits min(300, MAX_IDLE_WAIT) with 2 DB ops
        with tempfile.TemporaryDirectory() as temp:
            service = make_service(temp, fetcher=Mock(side_effect=httpx.ReadTimeout("timeout")))
            waits = []

            def fake_wait(timeout=None):
                waits.append(timeout)
                service.stopping.set()
                return True

            with patch("test_codex_reset_watch_plugin.service.time.time", return_value=now), \
                    patch.object(service, "operation_db", wraps=service.operation_db) as op_db, \
                    patch.object(service.wake, "wait", side_effect=fake_wait):
                service.schedule()
            self.assertEqual(waits, [min(300, MAX_IDLE_WAIT)])
            self.assertEqual(op_db.call_count, 2)

        # 3. Idle not-due wait -> exact remaining seconds, 1 DB op only
        with tempfile.TemporaryDirectory() as temp:
            fetcher = Mock(return_value=api_client.parse_snapshot(QUIET_STATUS, RESETS_FIXTURE))
            service = make_service(temp, fetcher=fetcher)
            with service.db.connection() as db:
                db.execute("UPDATE state SET next_at=? WHERE id=1", (now + 120,))
            waits = []

            def fake_wait(timeout=None):
                waits.append(timeout)
                service.stopping.set()
                return True

            with patch("test_codex_reset_watch_plugin.service.time.time", return_value=now), \
                    patch.object(service, "operation_db", wraps=service.operation_db) as op_db, \
                    patch.object(service.wake, "wait", side_effect=fake_wait):
                service.schedule()
            self.assertEqual(waits, [120])
            self.assertEqual(op_db.call_count, 1)
            fetcher.assert_not_called()

        # 4. Disabled idle wait -> MAX_IDLE_WAIT, 1 DB op only
        with tempfile.TemporaryDirectory() as temp:
            fetcher = Mock(return_value=api_client.parse_snapshot(QUIET_STATUS, RESETS_FIXTURE))
            service = make_service(temp, fetcher=fetcher)
            service.change("save", {"interval": 10, "enabled": False, "email": False})
            waits = []

            def fake_wait(timeout=None):
                waits.append(timeout)
                service.stopping.set()
                return True

            with patch("test_codex_reset_watch_plugin.service.time.time", return_value=now), \
                    patch.object(service, "operation_db", wraps=service.operation_db) as op_db, \
                    patch.object(service.wake, "wait", side_effect=fake_wait):
                service.schedule()
            self.assertEqual(waits, [MAX_IDLE_WAIT])
            self.assertEqual(op_db.call_count, 1)
            fetcher.assert_not_called()

    def test_schedule_wakes_immediately_and_preserves_concurrent_wake(self):
        with tempfile.TemporaryDirectory() as temp:
            calls = 0

            def fake_fetcher():
                nonlocal calls
                idx = calls
                calls += 1
                if idx == 1:
                    # Trigger a concurrent manual check while fetch #2 is running
                    service.change("check", {})
                return api_client.parse_snapshot(QUIET_STATUS, RESETS_FIXTURE)

            service = make_service(temp, fetcher=fake_fetcher)
            service.change("save", {"interval": 60, "enabled": False, "email": False})
            wait_cond = threading.Condition()
            waits = []
            real_wait = service.wake.wait

            def tracked_wait(timeout=None):
                with wait_cond:
                    waits.append(timeout)
                    wait_cond.notify_all()
                return real_wait(timeout)

            def wait_for_sleep(count):
                with wait_cond:
                    self.assertTrue(wait_cond.wait_for(lambda: len(waits) >= count, timeout=2))

            with patch.object(service.wake, "wait", side_effect=tracked_wait):
                service.start()
                try:
                    # Wait until disabled worker enters MAX_IDLE_WAIT sleep
                    wait_for_sleep(1)
                    self.assertEqual(waits[-1], MAX_IDLE_WAIT)
                    # 1. save(enabled=True) immediately wakes disabled worker
                    service.change("save", {"interval": 60, "enabled": True, "email": False})
                    wait_for_sleep(2)
                    self.assertEqual(calls, 1)
                    self.assertEqual(waits[-1], MAX_IDLE_WAIT)
                    # 2. manual check wakes worker; concurrent check inside fetch #2 runs immediately as fetch #3
                    service.change("check", {})
                    wait_for_sleep(3)
                    self.assertEqual(calls, 3)
                    # 3. update_guard holds due check until exit, then wakes immediately
                    with service.update_guard(5) as reason:
                        self.assertEqual(reason, "")
                        with service.db.connection() as db:
                            db.execute("UPDATE state SET next_at=0 WHERE id=1")
                        service.wake.set()
                        wait_for_sleep(4)
                        self.assertEqual(calls, 3)
                    wait_for_sleep(5)
                    self.assertEqual(calls, 4)
                finally:
                    service.stop()
            self.assertFalse(service.worker.is_alive())

        # Concurrent wake.set() during idle tick must not be cleared before wait()
        with tempfile.TemporaryDirectory() as temp:
            service = make_service(temp)
            with service.db.connection() as db:
                db.execute("UPDATE state SET next_at=? WHERE id=1", (4_000_000_000,))
            ticks = 0
            second_tick = threading.Event()
            real_tick = service.tick

            def tick_with_concurrent_wake():
                nonlocal ticks
                result = real_tick()
                ticks += 1
                if ticks == 1:
                    service.wake.set()
                else:
                    second_tick.set()
                    service.stopping.set()
                return result

            with patch.object(service, "tick", side_effect=tick_with_concurrent_wake):
                service.start()
                try:
                    self.assertTrue(second_tick.wait(2))
                finally:
                    service.stop()
            self.assertEqual(ticks, 2)

    def test_schedule_backs_off_on_tick_exception(self):
        with tempfile.TemporaryDirectory() as temp:
            service = make_service(temp)
            waits = []

            def fake_wait(timeout=None):
                waits.append(timeout)
                service.stopping.set()
                return True

            with patch.object(service, "tick", side_effect=RuntimeError("boom")), \
                    patch.object(service.wake, "wait", side_effect=fake_wait), \
                    self.assertLogs(level="ERROR"):
                service.schedule()
            self.assertEqual(waits, [ERROR_WAIT])


if __name__ == "__main__":
    unittest.main()
