import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_feed_subscriptions import Service as Feeds, rss
from test_game_updates import Service as Updates, context as update_context, release, settings
from test_genshin_events import DEFAULTS, NOW, Service as Events, context as event_context, event
from test_genshin_notes import Service as Notes


class NotificationClocks(unittest.TestCase):
    def test_event_fetch_crossing_expiry_does_not_send_old_reminder(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            item = event(start=NOW - 7200, end=NOW + 60)
            client = SimpleNamespace(fetch=lambda source: ([item] if source == "game" else [], ""))
            service = Events(event_context(directory, lambda *args: calls.append(args) or "sent"), client=client)
            service.worker = object()
            service.store.save_settings({**DEFAULTS, "email": True, "end_hours": 1, "notify_new": False})
            service.store.ingest("game", [item], NOW - 7200)
            with service.store.connection() as db:
                service.store.enqueue(db, item["id"], "end", NOW, service.store.settings())
            with patch("taskdock_test_events.service.time.time", return_value=NOW + 120):
                service.sync(force=True, now=NOW)
            self.assertFalse(calls)
            self.assertEqual(service.store.notices()[0]["state"], "skipped")

    def test_event_batch_rechecks_expiry_before_each_message(self):
        with tempfile.TemporaryDirectory() as directory:
            clock, calls = [NOW], []
            def send(*args):
                calls.append(args)
                clock[0] = NOW + 120
                return "sent"
            service = Events(event_context(directory, send))
            service.worker = object()
            service.store.save_settings({**DEFAULTS, "email": True, "end_hours": 1, "notify_new": False})
            for ident in ("ann:1", "ann:2"):
                item = event(ident, start=NOW - 7200, end=NOW + 60)
                service.store.ingest("game", [item], NOW)
                with service.store.connection() as db:
                    service.store.enqueue(db, ident, "end", NOW, service.store.settings())
            with patch("taskdock_test_events.service.time.time", side_effect=lambda: clock[0]):
                service.deliver(NOW)
            self.assertEqual(len(calls), 1)
            self.assertCountEqual([n["state"] for n in service.store.notices()], ["sent", "skipped"])

    def test_version_batch_rechecks_expiry_before_each_message(self):
        with tempfile.TemporaryDirectory() as directory:
            clock, calls = [NOW], []
            def send(*args):
                calls.append(args)
                clock[0] = NOW + 120
                return "sent"
            service = Updates(update_context(directory, send))
            service.worker = object()
            service.store.save_settings(settings("hk4e", "hkrpg", email=True))
            for game in ("hk4e", "hkrpg"):
                service.store.ingest(game, [], NOW - 100)
                service.store.ingest(game, [release(game, start=NOW + 60)], NOW - 1)
            service.store.remind(NOW)
            with patch("test_game_updates_plugin.service.time.time", side_effect=lambda: clock[0]):
                service.deliver(NOW)
            self.assertEqual(len(calls), 1)
            self.assertCountEqual([r["mail"] for r in service.store.releases()], ["已发送", "已取消"])


class PollMaintenance(unittest.TestCase):
    def test_feed_idle_poll_yields_maintenance_and_keeps_manual_queue(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            service = Feeds(SimpleNamespace(data=Path(directory), optional=lambda _: None),
                            reader=lambda url: calls.append(url) or rss())
            ident = service.store.save(dict(name="feed", url="https://example.com/feed",
                                           words=[], minutes=15, enabled=True))
            with service.update_guard(30) as reason:
                self.assertEqual(reason, "")
                service.tick(NOW)
                self.assertFalse(calls)
                self.assertEqual(service.store.feeds()[0]["next_at"], 0)
            service.change("sync", {"id": ident})
            with service.update_guard(30) as reason:
                self.assertIn("排队", reason)
                service.tick(NOW)
                self.assertEqual(service.queued, ident)
            service.tick(NOW)
            self.assertEqual(len(calls), 1)

    def test_feed_only_protects_digests_with_unbatched_entries(self):
        from datetime import datetime
        from test_feed_subscriptions import TZ

        with tempfile.TemporaryDirectory() as directory:
            item = [rss("基线")]
            service = Feeds(SimpleNamespace(data=Path(directory), optional=lambda _: None),
                            reader=lambda _: item[0])
            ident = service.store.save(dict(name="feed", url="https://example.com/feed",
                                           words=[], minutes=15, enabled=False))
            at = int(datetime(2026, 12, 1, 20, tzinfo=TZ).timestamp())

            def guard(now, minutes):
                with patch("test_feed_plugin.service.time.time", return_value=now):
                    with service.update_guard(minutes) as reason:
                        return reason

            def sync(now):
                service.change("sync", {"id": ident})
                service.tick(now)

            sync(at - 3600)
            self.assertEqual(guard(at - 300, 5), "")
            item[0] = rss("到期前新内容", "2")
            sync(at - 1800)
            self.assertEqual(guard(at - 301, 5), "")
            self.assertIn("摘要", guard(at - 300, 5))
            self.assertIn("摘要", guard(at, 5))
            self.assertIn("摘要", guard(at + 3600, 5))
            self.assertEqual(service.store.records()["digests"], [])
            service.tick(at + 3600)
            self.assertEqual(service.store.records()["digests"][0]["mail"], "仅站内")
            self.assertEqual(guard(at + 3600, 5), "")

            item[0] = rss("下个截止归档", "3")
            sync(at + 3660)
            self.assertEqual(guard(at + 3700, 5), "")
            self.assertIn("摘要", guard(at + 86400 - 300, 5))

    def test_feed_restart_marks_interrupted_digest_without_resending(self):
        from datetime import datetime
        from test_feed_subscriptions import TZ

        with tempfile.TemporaryDirectory() as directory:
            calls = []
            context = SimpleNamespace(data=Path(directory),
                                      optional=lambda _: lambda *args: calls.append(args) or "sent")
            service = Feeds(context)
            store = service.store
            store.email(True)
            store.save(dict(name="feed", url="https://example.com/feed", words=[], minutes=15, enabled=False))
            at = int(datetime(2026, 12, 1, 20, tzinfo=TZ).timestamp())
            store.record(store.feeds()[0], {"1": ("基线", "")}, at - 120)
            store.record(store.feeds()[0], {"2": ("有新内容", "")}, at - 60)
            self.assertIsNotNone(store.daily(at))
            self.assertEqual(store.records()["digests"][0]["mail"], "发送中")

            restarted = Feeds(context)
            restarted.tick(at + 10)
            self.assertEqual(restarted.store.records()["digests"][0]["mail"], "待核实")
            self.assertFalse(calls)

    def test_notes_idle_poll_yields_but_real_resin_deadline_is_protected(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Notes(SimpleNamespace(data=Path(directory), optional=lambda _: lambda *args: "sent"))
            service.store.save(dict(auto=True, email=True, interval=15, before_minutes=30))
            service.store.checked(NOW)
            with patch("test_notes_plugin.service.time.time", return_value=NOW):
                with service.update_guard(30) as reason:
                    self.assertEqual(reason, "")
                    service.sync(NOW + 1000)
                    self.assertEqual(service.store.checked(), NOW)
                service.store.record("key", "account", "cn_gf01", "1234",
                                     (190, 200, 1800 + 300), NOW)
                with service.update_guard(30) as reason:
                    self.assertIn("提醒", reason)
                service.store.finish("key", "sent")
                with service.update_guard(30) as reason:
                    self.assertEqual(reason, "")
                service.change("refresh")
                with service.update_guard(30) as reason:
                    self.assertIn("排队", reason)
                    service.sync(NOW + 1000)
                    self.assertTrue(service.requested)

    def test_notes_uses_first_eligible_poll_instead_of_the_reminder_threshold(self):
        with tempfile.TemporaryDirectory() as directory:
            channel = [lambda *args: "sent"]
            service = Notes(SimpleNamespace(data=Path(directory), optional=lambda _: channel[0]))
            service.store.save(dict(auto=True, email=True, interval=15, before_minutes=30))
            service.store.checked(NOW - 10 * 60)
            with patch("test_notes_plugin.service.time.time", return_value=NOW):
                service.store.record("key", "account", "cn_gf01", "1234", (190, 200, 35 * 60), NOW - 10 * 60)
                with service.update_guard(10) as reason:
                    self.assertIn("提醒", reason)
                service.store.record("key", "account", "cn_gf01", "1234", (190, 200, 48 * 60), NOW - 10 * 60)
                with service.update_guard(10) as reason:
                    self.assertEqual(reason, "")
                with service.update_guard(25) as reason:
                    self.assertIn("提醒", reason)
                channel[0] = None
                with service.update_guard(25) as reason:
                    self.assertEqual(reason, "")
                channel[0] = lambda *args: "sent"
                service.store.record("key", "account", "cn_gf01", "1234", (200, 200, 0), NOW)
                with service.update_guard(25) as reason:
                    self.assertEqual(reason, "")

    def test_event_poll_yields_but_real_reminder_still_blocks_update(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            client = SimpleNamespace(fetch=lambda source: calls.append(source) or ([], ""))
            service = Events(event_context(directory), client=client)
            with patch("taskdock_test_events.service.time.time", return_value=NOW):
                with service.update_guard(30) as reason:
                    self.assertEqual(reason, "")
                    service.sync(now=NOW, scheduled=True)
                    self.assertFalse(calls)
                service.store.ingest("game", [event(start=NOW + 300, end=NOW + 7200)], NOW)
                with service.update_guard(30) as reason:
                    self.assertIn("提醒", reason)
                service.store.save_settings({**DEFAULTS, "notify_start": False, "notify_end": False})
                service.request_sync()
                with service.update_guard(30) as reason:
                    self.assertIn("排队", reason)
                    service.sync(now=NOW, scheduled=True)
                    self.assertTrue(service.requested)
