import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx

from test_skland import load_plugin


plugin = load_plugin("ai-checkin", "test_ai_python_plugin")
from test_ai_python_plugin.platform_http import PlatformError, PlatformHTTP, result
from test_ai_python_plugin.scheduler import account_tick, daily_target, retry_at, slot
from test_ai_python_plugin.service import DEFAULT_SETTINGS, Journal


class PythonAI(unittest.TestCase):
    day = "2026-12-06"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = Mock(return_value=slot(self.day, "11:00") / 1000)
        self.adapter = SimpleNamespace(
            variants=[dict(id="default", label="Fixture", canClaim=True, onlineAuth=False)],
            verify=Mock(return_value={"uid": "fixture"}),
            quota=Mock(return_value={"remaining": 5}),
            state=Mock(return_value={"checked": False, "claimable": True}),
            claim=Mock(return_value=result("success", "Fixture", 2)),
        )
        self.service = plugin.CreditService(self.root, now=self.now, adapters={"fixture": self.adapter})
        self.ident = self.service.call("import", dict(provider="fixture", variant="default",
                                                       fields={"uid": "fixture", "token": "synthetic"}))["id"]

    def test_pending_submission_survives_restart_without_replay(self):
        self.adapter.claim.side_effect = PlatformError("NETWORK", "Fixture transport")
        self.assertEqual(self.service.call("check", {"id": self.ident})["status"], "pending")
        restarted = plugin.CreditService(self.root, now=self.now, adapters={"fixture": self.adapter})
        self.assertEqual(restarted.call("check", {"id": self.ident})["status"], "pending")
        self.adapter.claim.assert_called_once()
        self.adapter.state.return_value["checked"] = True
        self.assertEqual(restarted.call("check", {"id": self.ident})["status"], "success")
        self.assertEqual(restarted.call("status")["daily"]["totals"]["success"], 1)
        self.adapter.claim.assert_called_once()

    def test_claimed_retry_remains_visible_after_interruption(self):
        self.service.call("auto", {"id": self.ident, "enabled": True})
        with self.service.storage.connection() as db:
            Journal(self.service.storage, self.ident, self.day, self.now).record(db, "retryable", None, "Fixture")
            db.execute("INSERT INTO signin_retry VALUES (?,?,?,1)", (self.ident, self.day, int(self.now() * 1000)))
        account_tick(self.service, self.service.get_account(self.ident), self.day, DEFAULT_SETTINGS)
        summary = self.service.call("daily", {"day": self.day})
        self.assertIn("自动重试未确认完成", summary["items"][0]["message"])
        self.adapter.claim.assert_not_called()

    def test_yesterday_report_keeps_today_schedule(self):
        yesterday = "2026-12-05"
        due = slot(self.day, "12:00")
        self.service.call("auto", {"id": self.ident, "enabled": True})
        with self.service.storage.connection() as db:
            db.execute("UPDATE accounts SET next_run_at=? WHERE id=?", (due, self.ident))
            Journal(self.service.storage, self.ident, yesterday, self.now).record(db, "confirmed", 2, "Fixture")
        with patch.object(plugin, "CreditService", return_value=self.service):
            addon = plugin.create(SimpleNamespace(data=self.root))
        self.addCleanup(addon.stop)
        timeline = addon.capabilities["schedule.timeline.ai.v1"]
        def day_at(seconds=None):
            return plugin.platforms.day_at(self.now() if seconds is None else seconds)

        with patch.object(plugin, "day_at", day_at):
            addon.exports["call"]("status")
            before = timeline()
            self.assertEqual(len(before), 1)
            self.assertEqual(before[0]["key"], str(self.ident))
            self.assertEqual(before[0]["next_at"], due / 1000)
            report = addon.capabilities["signin.daily-report.ai.v1"](yesterday)
            self.assertTrue(report["attempted"])
            self.assertEqual(len(report["items"]), 1)
            self.assertEqual(timeline(), before)

    def test_timeline_separates_pending_uncertain_from_failed_and_confirmed(self):
        from task_timeline import snapshot as timeline_snapshot

        today_due = slot(self.day, "12:00")
        tomorrow_due = slot("2026-12-07", "09:00")
        self.service.call("auto", {"id": self.ident, "enabled": True})
        with patch.object(plugin, "CreditService", return_value=self.service):
            addon = plugin.create(SimpleNamespace(data=self.root))
        self.addCleanup(addon.stop)
        timeline = addon.capabilities["schedule.timeline.ai.v1"]

        def day_at(seconds=None):
            return plugin.platforms.day_at(self.now() if seconds is None else seconds)

        def inspect(journal_status, due_ms):
            with self.service.storage.connection() as db:
                db.execute("UPDATE accounts SET next_run_at=? WHERE id=?", (due_ms, self.ident))
                Journal(self.service.storage, self.ident, self.day, self.now).record(db, journal_status, None, "Fixture")
            with patch.object(plugin, "day_at", day_at):
                addon.exports["call"]("status")
                raw = timeline()
            ctx = SimpleNamespace(optional_all=lambda prefix: {"schedule.timeline.ai.v1": lambda: raw})
            return raw[0], timeline_snapshot(ctx, now=self.now())["items"][0]

        raw, snap = inspect("pending", tomorrow_due)
        self.assertEqual(raw["state"], "failed")
        self.assertIs(raw.get("uncertain"), True)
        self.assertIsNone(raw["planned_at"])
        self.assertEqual(raw["next_at"], tomorrow_due / 1000)
        self.assertEqual(snap["state"], "uncertain")
        self.assertEqual(snap["label"], "待核实")
        self.assertIs(snap.get("uncertain"), True)

        raw, snap = inspect("confirmed", tomorrow_due)
        self.assertEqual(raw["state"], "completed")
        self.assertNotIn("uncertain", raw)
        self.assertEqual(snap["state"], "completed")

        raw, snap = inspect("failed", tomorrow_due)
        self.assertEqual(raw["state"], "failed")
        self.assertNotIn("uncertain", raw)
        self.assertEqual(snap["state"], "failed")

        raw, snap = inspect("retryable", today_due)
        self.assertEqual(raw["state"], "retry")
        self.assertNotIn("uncertain", raw)
        self.assertEqual(snap["state"], "retry")

        raw, snap = inspect("retryable", tomorrow_due)
        self.assertEqual(raw["state"], "failed")
        self.assertNotIn("uncertain", raw)
        self.assertEqual(snap["state"], "failed")

    def test_slow_network_call_leaves_status_readable(self):
        entered, release = threading.Event(), threading.Event()
        def claim(*_):
            entered.set()
            if not release.wait(3):
                raise AssertionError("status waited for the write operation")
            return result("success", "Fixture")
        self.adapter.claim.side_effect = claim
        checks = []
        thread = threading.Thread(target=lambda: checks.append(self.service.call("check", {"id": self.ident})))
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.service.call("status")["daily"]["items"][0]["journalStatus"], "pending")
        finally:
            release.set()
            thread.join(3)
        self.assertEqual(checks[0]["status"], "success")

    def test_original_encryption_format_and_missing_key(self):
        row = self.service.get_account(self.ident)
        self.assertEqual(self.service.storage.open(row)["token"], "synthetic")
        self.assertNotIn("synthetic", row["secret_enc"])
        (self.service.storage.directory / "master.key").unlink()
        with self.assertRaisesRegex(PlatformError, "master.key"):
            plugin.CreditService(self.root)

    def test_snapshot_is_readable_and_key_is_opt_in(self):
        import gzip
        name = self.service.storage.backup("synthetic", 2, False)
        backup = self.service.storage.directory / "backups"
        self.assertEqual({file.name for file in backup.iterdir()}, {name})
        with sqlite3.connect(":memory:") as restored:
            restored.deserialize(gzip.decompress((backup / name).read_bytes()))
            self.assertEqual(restored.execute("SELECT uid FROM accounts").fetchone(), ("fixture",))

    def test_midnight_and_retry_bounds(self):
        late = slot(self.day, "22:00")
        self.assertIsNone(retry_at(late, self.ident, 0))
        self.assertEqual(retry_at(slot(self.day, "12:00"), self.ident, 0), slot(self.day, "18:00"))
        for hour in ("00:00", "23:59"):
            target = daily_target(self.ident, self.day, DEFAULT_SETTINGS | {"checkinTime": hour, "jitterMinutes": 120})
            self.assertLessEqual(slot(self.day, "00:00"), target)
            self.assertLessEqual(target, slot(self.day, "23:59"))

    def test_allowed_platform_transport_rejects_redirect_and_large_body(self):
        response = Mock(return_value=httpx.Response(200, content=b"x" * 1_000_001))
        http = PlatformHTTP(httpx.MockTransport(response))
        with self.assertRaisesRegex(PlatformError, "允许范围"):
            http.get_json("https://example.invalid/")
        response.assert_not_called()
        with self.assertRaisesRegex(PlatformError, "大小"):
            http.get_json("https://agent.minimax.cn/")
        response.return_value = httpx.Response(302, headers={"Location": "https://example.invalid/"})
        with self.assertRaisesRegex(PlatformError, "重定向"):
            http.get_json("https://agent.minimax.cn/")
        self.assertEqual(response.call_count, 2)

    def test_quota_backoff_exponential_cap_and_account_isolation(self):
        clock = [slot(self.day, "11:00") / 1000]
        self.now.side_effect = lambda: clock[0]
        self.adapter.verify.side_effect = lambda cred: {"uid": cred["uid"]}
        ident2 = self.service.call("import", dict(provider="fixture", variant="default",
                                                  fields={"uid": "fixture-2", "token": "synthetic-2"}))["id"]
        self.service.call("settings", {"refreshMinutes": 5})

        calls = []

        def fake_quota(cred):
            calls.append(cred["uid"])
            if cred["uid"] == "fixture":
                raise PlatformError("NETWORK", "offline")
            return {"remaining": 9}

        self.adapter.quota.side_effect = fake_quota

        self.service.call("tick")
        self.assertEqual(calls, ["fixture", "fixture-2"])
        self.assertEqual(self.service.quota_backoff[self.ident], {"failures": 1, "until": clock[0] + 60})
        self.assertNotIn(ident2, self.service.quota_backoff)

        # 30 seconds later: failed account is skipped while still inside backoff window
        clock[0] += 30
        self.service.call("tick")
        self.assertEqual(calls, ["fixture", "fixture-2"])

        # Consecutive failures grow exponentially and cap at max(refreshMinutes*60, 300) = 300s
        expected_delays = [120, 240, 300, 300]
        for idx, delay in enumerate(expected_delays, start=2):
            clock[0] = self.service.quota_backoff[self.ident]["until"]
            self.service.call("tick")
            self.assertEqual(self.service.quota_backoff[self.ident], {"failures": idx, "until": clock[0] + delay})
        self.assertEqual(calls.count("fixture"), 5)
        # Healthy account keeps refreshing on its own 5-minute schedule
        self.assertGreaterEqual(calls.count("fixture-2"), 3)

        # With default 60-minute refreshMinutes, backoff caps at 3600s
        self.service.quota_backoff[self.ident] = {"failures": 6, "until": clock[0]}
        account_tick(self.service, self.service.get_account(self.ident), self.day, DEFAULT_SETTINGS)
        self.assertEqual(self.service.quota_backoff[self.ident], {"failures": 7, "until": clock[0] + 3600})

    def test_quota_backoff_allows_checkin_and_manual_refresh_resets(self):
        t0 = slot(self.day, "11:00") / 1000
        clock = [t0]
        self.now.side_effect = lambda: clock[0]
        self.service.call("auto", {"id": self.ident, "enabled": True})
        with self.service.storage.connection() as db:
            db.execute("UPDATE accounts SET next_run_at=? WHERE id=?", (int((t0 + 30) * 1000), self.ident))
        self.adapter.quota.side_effect = PlatformError("RATE_LIMITED", "429")

        self.service.call("tick")
        self.assertEqual(self.adapter.quota.call_count, 1)
        self.assertEqual(self.service.quota_backoff[self.ident], {"failures": 1, "until": t0 + 60})
        self.adapter.claim.assert_not_called()

        # Inside backoff window: quota is skipped, but scheduled checkin still runs
        clock[0] = t0 + 30
        self.service.call("tick")
        self.assertEqual(self.adapter.quota.call_count, 1)
        self.adapter.claim.assert_called_once()
        self.assertEqual(self.service.call("daily", {"day": self.day})["totals"]["success"], 1)

        # Manual refresh bypasses backoff and clears backoff state on success
        self.adapter.quota.side_effect = None
        self.adapter.quota.return_value = {"remaining": 7}
        self.assertEqual(self.service.call("quota", {"id": self.ident}), {"remaining": 7})
        self.assertEqual(self.adapter.quota.call_count, 2)
        self.assertNotIn(self.ident, self.service.quota_backoff)

    def test_quota_backoff_cleared_on_resume_import_remove_and_close(self):
        self.adapter.quota.side_effect = PlatformError("NETWORK", "offline")

        def trigger_backoff(ident):
            account_tick(self.service, self.service.get_account(ident), self.day, DEFAULT_SETTINGS)
            self.assertIn(ident, self.service.quota_backoff)

        trigger_backoff(self.ident)
        self.service.call("resume", {"id": self.ident})
        self.assertNotIn(self.ident, self.service.quota_backoff)

        trigger_backoff(self.ident)
        self.service.call("import", dict(provider="fixture", variant="default",
                                         fields={"uid": "fixture", "token": "synthetic-refreshed"}))
        self.assertNotIn(self.ident, self.service.quota_backoff)

        trigger_backoff(self.ident)
        self.service.call("remove", {"id": self.ident})
        self.assertNotIn(self.ident, self.service.quota_backoff)

        reimported = self.service.call("import", dict(provider="fixture", variant="default",
                                                      fields={"uid": "fixture", "token": "synthetic-3"}))["id"]
        trigger_backoff(reimported)
        self.service.close()
        self.assertEqual(self.service.quota_backoff, {})
