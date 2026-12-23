import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_genshin_events import DEFAULTS as EVENT_DEFAULTS, Service as Events, context as event_context
from test_skland import ARK, TZ, Service as Skland, context as skland_context, create_app, headers
from test_webpage_monitor import Service as Monitor, context as monitor_context
from test_genshin_notes import Service as Notes
from test_feed_subscriptions import Service as Feeds


class PluginGuardRecovery(unittest.TestCase):
    def test_new_plugins_release_failed_and_nested_update_reservations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            services = (
                (Notes(SimpleNamespace(data=root / "notes")), "operation", "settings"),
                (Feeds(SimpleNamespace(data=root / "feeds")), "lock", "feeds"),
            )
            for service, lock_name, query in services:
                with self.subTest(service=type(service).__module__):
                    lock = getattr(service, lock_name)
                    with patch.object(service.store, query, side_effect=sqlite3.OperationalError("locked")):
                        with service.update_guard(10) as reason:
                            self.assertTrue(reason)
                            self.assertFalse(lock.locked())
                            self.assertTrue(service.paused)
                            with service.update_guard(10) as nested_reason:
                                self.assertTrue(nested_reason)
                            self.assertTrue(service.paused)
                    self.assertFalse(service.paused)
                    with service.update_guard(10) as reason:
                        self.assertEqual(reason, "")

    def test_guard_query_failure_and_overlapping_checks_release_only_owned_reservations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            event_service = Events(event_context(root / "events"))
            event_service.store.save_settings({**EVENT_DEFAULTS, "auto_sync": False})
            services = [(event_service, "settings"),
                        (Monitor(monitor_context(root / "monitor")), "monitors"),
                        (Skland(skland_context(root / "sign")), "settings")]
            for service, query in services:
                with self.subTest(service=type(service).__module__):
                    with patch.object(service.store, query, side_effect=sqlite3.OperationalError("locked")):
                        with service.update_guard(10) as reason:
                            self.assertTrue(reason)
                            self.assertFalse(service.operation.locked())
                            with service.update_guard(10) as nested_reason:
                                self.assertTrue(nested_reason)
                            self.assertTrue(service.maintenance.is_set())
                    self.assertFalse(service.maintenance.is_set())
                    with service.update_guard(10) as reason:
                        self.assertEqual(reason, "")

    def test_accepted_manual_sync_waits_out_guard_and_lock_and_fetches_both_sources_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = Mock()
            client.fetch.return_value = ([], "")
            service = Events(event_context(tmp), client=client)
            service.store.save_settings({**EVENT_DEFAULTS, "auto_sync": False})
            service.request_sync()
            with service.update_guard(10) as reason:
                self.assertTrue(reason)
                service.sync(scheduled=True)
                self.assertTrue(service.requested)
                self.assertEqual(service.revision, 0)
            with patch.object(service.wake, "wait") as wait:
                def polling(_):
                    if wait.call_count == 1:
                        service.operation.acquire()
                    elif wait.call_count == 2:
                        self.assertTrue(service.requested)
                        service.operation.release()
                    elif wait.call_count == 4:
                        service.stopping.set()
                wait.side_effect = polling
                service.schedule()
            self.assertFalse(service.requested)
            self.assertCountEqual([call.args[0] for call in client.fetch.call_args_list], ["game", "web"])

    def test_skland_transient_read_keeps_manual_request_for_next_poll(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = Skland(skland_context(tmp))
            service.request_run()
            original = service.store.settings
            polls = 0
            def wait(_):
                nonlocal polls
                polls += 1
                if polls == 2:
                    self.assertIs(service.requested, False)
                    self.assertEqual(service.revision, 0)
                    self.assertTrue(service.status()["busy"])
                    self.assertEqual(service.last_auto, "")
                elif polls == 3:
                    service.stopping.set()
            def settings():
                if polls == 1:
                    raise sqlite3.OperationalError("locked")
                return original()
            with patch.object(service.store, "settings", side_effect=settings), patch.object(service.wake, "wait", side_effect=wait):
                service.schedule()
            self.assertIsNone(service.requested)
            self.assertEqual(service.revision, 1)
            self.assertFalse(service.status()["error"])

    def test_skland_manual_account_read_failure_publishes_error_and_allows_resubmission(self):
        with tempfile.TemporaryDirectory() as tmp:
            attendance = Mock(return_value=dict(already=True, data={}))
            service = Skland(skland_context(tmp, attendance=attendance))
            accounts = [dict(id="test", name="fixture", valid=True, roles=[ARK])]
            snapshot = Mock(side_effect=[RuntimeError("private fixture detail"), accounts])
            service.context.require("skland-account")["accounts"] = snapshot
            client = create_app(service).test_client()
            local = headers(client)

            def status():
                response = client.get("/api/status", headers=local)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("private fixture detail", response.get_data(as_text=True))
                return response.get_json()

            revision = status()["revision"]
            self.assertEqual(client.post("/api/run", json={}, headers=local).status_code, 202)
            self.assertTrue(status()["busy"])
            published = []
            release = service.idle.set

            def on_release():
                published.append((service.revision, service.error))
                release()

            def poll(_):
                if wait.call_count == 2:
                    failed = status()
                    self.assertFalse(failed["busy"])
                    self.assertEqual(failed["revision"], revision + 1)
                    self.assertTrue(failed["error"])
                    self.assertEqual(published, [(revision + 1, failed["error"])])
                    self.assertEqual(failed["results"], [])
                    attendance.assert_not_called()
                    self.assertEqual(client.post("/api/run", json={"retry": True}, headers=local).status_code, 202)
                elif wait.call_count == 3:
                    service.stopping.set()

            with (patch.object(service.idle, "set", side_effect=on_release),
                  patch.object(service.wake, "wait", side_effect=poll) as wait):
                service.schedule()
            completed = status()
            self.assertFalse(completed["busy"])
            self.assertFalse(completed["error"])
            self.assertEqual(completed["revision"], revision + 2)
            self.assertEqual(completed["results"][0]["state"], "already")
            self.assertEqual(snapshot.call_count, 2)
            attendance.assert_called_once_with("test", ARK["game"], ARK["uid"], ARK["server"])

    def test_skland_retry_storage_failure_releases_operation(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = datetime(2026, 12, 6, 8, tzinfo=TZ).timestamp()
            attendance = Mock(side_effect=ValueError("签到接口返回错误码 500；请核实后再试"))
            accounts = [dict(id="test", name="fixture", valid=True, roles=[ARK])]
            service = Skland(skland_context(tmp, accounts=accounts, attendance=attendance))
            with service.store.connection() as db:
                db.execute("""CREATE TRIGGER abort_plan BEFORE INSERT ON automatic_retry
                              BEGIN SELECT RAISE(ABORT, 'fixture plan failed'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture plan failed"):
                service.run(now=now)
            self.assertFalse(service.operation.locked())
            self.assertFalse(service.status()["busy"])
            self.assertEqual(service.store.results()[0]["state"], "uncertain")
            with service.store.connection() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM retry_target").fetchone()[0], 0)
                db.execute("DROP TRIGGER abort_plan")
            self.assertTrue(service.run(now=now))
            attendance.assert_called_once()
