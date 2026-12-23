import importlib.util
import json
import re
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from module_runtime import Hub, ModuleError
from test_runtime import ROOT, release


def load_events():
    name = "taskdock_test_events"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, ROOT / "modules_src/genshin-events/__init__.py",
            submodule_search_locations=[str(ROOT / "modules_src/genshin-events")])
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


load_events()
from taskdock_test_events.app import create_app
from taskdock_test_events.service import Service
from taskdock_test_events.sources import (
    Client, LEGACY_ANNOUNCEMENT, OFFICIAL_NEWS, SourceError, TZ, category, event_range, event_timing,
    plain, title_text, web_name,
)
from taskdock_test_events.storage import DEFAULTS, MAX_AGE, Store, next_check


NOW = 1800000000


def at(hour, minute=0, day=1):
    return int(datetime(2026, 12, day, hour, minute, tzinfo=TZ).timestamp())


def event(ident="ann:1", *, source="game", kind="game", start=None, end=None,
          name=None, checked=True):
    return dict(id=ident, source=source, category=kind, title="测试活动",
                start=start, end=end, time_checked=checked, published=None, name=name,
                url="https://www.miyoushe.com/ys/article/1")


def context(directory, provider=None):
    return SimpleNamespace(data=Path(directory), hub=SimpleNamespace(),
                           optional=lambda capability: provider if capability == "notification.mail.v1" else None)


class EventParsing(unittest.TestCase):
    def test_announcement_client_ignores_environment_proxy(self):
        source = Client()
        with patch.dict("os.environ", {"HTTPS_PROXY": "http://proxy.example.invalid:8080"}), \
                patch("taskdock_test_events.sources.httpx.Client") as client, \
                patch.object(source, "game", return_value=[]):
            self.assertEqual(source.fetch("game"), [])
            self.assertIs(client.call_args.kwargs["trust_env"], False)

    def test_version_timing_without_inventing_dates(self):
        for section, text, phase in (
            ("<p>〓活动时间〓</p><p>{}</p>", "7.2版本期间持续开放", "version"),
            ("开放时间：{}", "7.0版本更新后永久开放", "permanent"),
            ("活动持续时间：{}", "7.2版本更新后至7.x版本结束前", "version"),
            ("持续时间：{}", "7.2版本更新后至7.3版本结束前", "version"),
        ):
            with self.subTest(text=text):
                self.assertEqual(event_timing(plain(section.format(text))), (None, None, {"text": text, "phase": phase}))
        self.assertEqual(event_timing("〓活动时间〓\n待定\n〓参与条件〓\n7.0版本更新后永久开放"),
                         (None, None, None))

    def test_title_strips_controls_and_direction_overrides(self):
        self.assertEqual(title_text("<b>测试</b>\0活动\r\n\u202e名称\x7f"), "测试 活动 名称")
        self.assertEqual(len(title_text("a" * 400)), 240)

    def test_explicit_range_html_entities_chinese_and_invalid_dates(self):
        content = ("<p>〓活动时间〓</p><p>&lt;t class='t_lc'&gt;2026/11/27 10:00&lt;/t&gt;"
                   " ~ &lt;t&gt;2026/12/07 03:59&lt;/t&gt;</p><p>〓参与条件〓</p>")
        start, end = event_range(content)
        self.assertIsInstance(start, int)
        self.assertGreater(end, start)
        self.assertEqual(event_range("整体活动时间：2026年11月27日10:00 至 2026年12月07日03:59"),
                         (start, end))
        self.assertEqual(event_range("活动时间：2026/02/30 10:00 ~ 2026/03/01 10:00"), (None, None))
        self.assertEqual(event_range("祈愿时间：2026/12/07 03:59 ~ 2026/11/27 10:00"), (None, None))

    def test_never_guess_relative_dates_publication_dates_or_unrelated_sections(self):
        for value in (
            "公告发布：2026/11/20 12:00 ~ 2026/12/20 12:00",
            "〓活动时间〓\n版本更新后 ~ 2026/12/07 03:59",
            "活动时间：11月27日 ~ 12月7日",
            "〓活动时间〓暂无明确时间〓领取时间〓2026/11/27 10:00",
            "活动时间：2026/11/27 10:00\n奖励兑换：2026/12/07 03:59",
        ):
            with self.subTest(value=value):
                self.assertEqual(event_range(value), (None, None))
        self.assertEqual(category("网页活动上线！"), "web")
        self.assertEqual(category("「测试」祈愿开启"), "gacha")
        self.assertEqual(category("【有奖】话题活动"), "community")
        self.assertIsNone(category("已知问题修复说明"))
        self.assertIsNone(web_name("《原神》网页活动上线"))
        self.assertEqual(web_name("《原神》「测试旅途」网页活动"), "测试旅途")

    def test_official_list_does_not_supply_event_time_and_bbs_403_degrades(self):
        def response(request):
            path = request.url.path
            if path.endswith("getAnnList"):
                value = {"list": [{"type_id": 1, "list": [
                    {"ann_id": 1, "title": "测试活动", "start_time": "2026-11-01 12:00:00",
                     "end_time": "2026-12-01 12:00:00"}]},
                    {"type_id": 26, "list": [{"ann_id": 2, "title": "「测试」网页活动"}]}]}
            elif path.endswith("getAnnContent"):
                value = {"list": [{"ann_id": 1, "content": "〓活动时间〓版本更新后 ~ 2026/12/01 12:00"}]}
            elif path.endswith("getNewsList"):
                value = {"list": [{"post": {"post_id": "99", "subject": "「测试」网页活动",
                                            "content": "", "created_at": NOW}}]}
            else:
                return httpx.Response(403)
            return httpx.Response(200, json={"retcode": 0, "data": value})
        client = Client(transport=httpx.MockTransport(response))
        rows, warning = client.fetch("game")
        self.assertEqual(len(rows), 2)
        self.assertIsNone(rows[0]["start"])
        self.assertIn("版本更新后", rows[0]["announcement"])
        self.assertEqual(rows[0]["url"], OFFICIAL_NEWS)
        self.assertEqual(rows[1]["category"], "web")
        rows, warning = client.fetch("web")
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["start"])
        self.assertIn("受限", warning)

    def test_changed_schema_business_errors_redirect_and_oversized_body_fail(self):
        for response in (
            httpx.Response(200, json={"retcode": -1, "data": {}}),
            httpx.Response(200, json={"retcode": 0, "data": {"list": {}}}),
            httpx.Response(302, headers={"Location": "http://127.0.0.1/private"}),
            httpx.Response(200, content=b"x" * 4_000_001),
        ):
            with self.subTest(response=response):
                client = Client(transport=httpx.MockTransport(lambda request: response))
                with self.assertRaises(SourceError):
                    client.fetch("game")


class EventStorage(unittest.TestCase):
    def test_cached_version_timing_survives_missing_body_but_not_confirmed_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Store(temp)
            text = "7.2版本更新后至7.x版本结束前"
            store.ingest("game", [{**event(), "announcement": "〓活动时间〓\n" + text}], NOW)
            self.assertEqual(store.events()[0]["timing"], {"text": text, "phase": "version"})
            store.ingest("game", [{**event(checked=False), "timing": None}], NOW + 1)
            self.assertEqual(store.events()[0]["timing"]["text"], text)
            store.reminders(NOW + 2)
            self.assertEqual(store.notices(), [])
            store.ingest("game", [{**event(), "timing": None}], NOW + 3)
            self.assertIsNone(store.events()[0]["timing"])

    def test_disabled_subscriptions_do_not_replay_pending_mail(self):
        for setting in ("email", "game", "notify_new"):
            with self.subTest(setting=setting), tempfile.TemporaryDirectory() as temp:
                store = Store(temp)
                store.save_settings({**DEFAULTS, "email": True})
                store.ingest("game", [], NOW)
                store.ingest("game", [event()], NOW + 1)
                self.assertEqual(len(store.pending()), 1)
                store.save_settings({**DEFAULTS, "email": True, setting: False})
                store.save_settings({**DEFAULTS, "email": True})
                self.assertEqual(store.pending(), [])
                self.assertEqual(store.notices()[0]["state"], "skipped")

    def test_first_success_per_source_restart_and_cross_channel_deduplication(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Store(temp)
            store.ingest("game", [], NOW)
            store.failure("web", NOW, "测试连接失败")
            store.ingest("web", [event("post:1", source="web", kind="web", name="测试")], NOW + 1)
            self.assertEqual(store.notices(), [])
            store.ingest("game", [event("ann:1", kind="web", name="测试",
                                       start=NOW + 86400, end=NOW + 172800)], NOW + 2)
            self.assertEqual(len(store.events()), 1)
            self.assertEqual(store.notices(), [])
            self.assertEqual(store.events()[0]["sources"], ["game", "web"])
            store.ingest("web", [event("post:2", source="web", kind="web", name="其他")], NOW + 3)
            self.assertEqual(len(store.notices()), 1)
            store = Store(temp)
            store.ingest("web", [event("post:2", source="web", kind="web", name="其他")], NOW + 4)
            self.assertEqual(len(store.notices()), 1)
            self.assertEqual(store.notices()[0]["state"], "local")
            store.ingest("web", [{**event("post:old", source="web", kind="web", name="历史"),
                                  "published": NOW - 86400}], NOW + 5)
            self.assertEqual(len(store.notices()), 1)

    def test_default_filters_reminder_deduplication_and_stale_dates(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Store(temp)
            self.assertFalse(store.settings()["gacha"])
            self.assertFalse(store.settings()["community"])
            store.save_settings({**DEFAULTS, "end_hours": 1})
            item = event(start=NOW + 300, end=NOW + 3900)
            store.ingest("game", [item], NOW)
            store.reminders(NOW)
            self.assertEqual(store.notices(), [])
            store.reminders(NOW + 300)
            store.reminders(NOW + 301)
            self.assertEqual({row["kind"] for row in store.notices()}, {"start", "end"})
            store.ingest("game", [event("ann:2", kind="gacha")], NOW + 302)
            self.assertEqual(len(store.notices()), 2)
            store.ingest("game", [event(checked=False)], NOW + MAX_AGE + 1)
            saved = next(item for item in store.events() if item["id"] == "ann:1")
            self.assertEqual(saved["start"], NOW + 300)
            self.assertTrue(store.fresh(saved, NOW + 15 * 3600))
            self.assertFalse(store.fresh(saved, NOW + MAX_AGE + 1))
            store.ingest("game", [event(checked=True)], NOW + MAX_AGE + 2)
            self.assertIsNone(next(item for item in store.events() if item["id"] == "ann:1")["start"])

    def test_no_late_start_and_failures_wait_for_next_fixed_slot(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Store(temp)
            store.ingest("game", [event(start=NOW - 300, end=NOW + 86400)], NOW)
            store.reminders(NOW)
            self.assertEqual(store.notices(), [])
            store.failure("game", at(9), "接口失败")
            self.assertEqual(store.sources()["game"]["next_at"], at(18))
            store.failure("game", at(18), "接口失败")
            self.assertEqual(store.sources()["game"]["next_at"], at(9, day=2))
            self.assertEqual(store.sources()["game"]["last_success"], NOW)
            store.save_settings({**DEFAULTS, "interval_minutes": 10})
            self.assertEqual(store.sources()["game"]["next_at"], at(9, day=2))
            self.assertNotIn("interval_minutes", store.settings())
            for bad in ({}, {**DEFAULTS, "email": 1},
                        {**DEFAULTS, "end_hours": 0}):
                with self.assertRaises(ValueError):
                    store.save_settings(bad)

    def test_upgrade_keeps_preferences_and_replaces_old_link_and_schedule(self):
        self.assertEqual(next_check(at(8, 59)), at(9))
        self.assertEqual(next_check(at(9)), at(18))
        self.assertEqual(next_check(at(18)), at(9, day=2))
        with tempfile.TemporaryDirectory() as temp:
            store = Store(temp)
            store.ingest("game", [{**event(), "url": LEGACY_ANNOUNCEMENT + "?game=hk4e"}], at(10))
            with store.connection() as db:
                store.put(db, "settings", {**DEFAULTS, "interval_minutes": 10, "email": True})
                store.put(db, "source:game", {"last_attempt": at(10), "next_at": at(10, 10)})
            store = Store(temp)
            self.assertEqual(store.settings(), {**DEFAULTS, "email": True})
            self.assertEqual(store.sources()["game"]["next_at"], at(18))
            self.assertEqual(store.events()[0]["url"], OFFICIAL_NEWS)
            store.ingest("game", [{**event(), "announcement": "正文", "url": OFFICIAL_NEWS}], at(18))
            store.ingest("game", [{**event(checked=False), "url": OFFICIAL_NEWS}], at(9, day=2))
            self.assertEqual(store.announcement("ann:1")["announcement"], "正文")
            self.assertNotIn("announcement", store.events()[0])


class EventService(unittest.TestCase):
    def test_permanent_mail_failure_is_terminal(self):
        with tempfile.TemporaryDirectory() as temp:
            service = Service(context(temp))
            calls = []
            service.context.optional = {"notification.mail.event.v1": lambda *a: calls.append(1) or "failed"}.get
            service.store.save_settings({**DEFAULTS, "email": True})
            service.store.ingest("game", [], NOW)
            service.store.ingest("game", [event()], NOW + 1)
            service.deliver(NOW + 2)
            service.deliver(NOW + 1802)
            self.assertEqual(calls, [1])
            self.assertEqual(service.store.notices()[0]["state"], "failed")

    def test_legacy_event_with_only_start_defers_end_notice(self):
        with tempfile.TemporaryDirectory() as temp:
            service = Service(context(temp, lambda *_args: "sent"))
            service.store.save_settings({**DEFAULTS, "email": True, "notify_end": True})
            legacy = event(start=NOW)
            del legacy["end"]
            with patch.object(service.store, "events", return_value=[legacy]), \
                    patch.object(service.store, "pending", return_value=[
                        {"event_id": legacy["id"], "kind": "end", "at": NOW},
                    ]), patch.object(service.store, "mark") as mark:
                service.deliver(NOW + 1)
                mark.assert_called_once_with(legacy["id"], "end", "pending", "活动时间待确认")

    def test_manual_sync_does_not_shift_fixed_slots_or_duplicate_automatic_checks(self):
        calls = []
        client = SimpleNamespace(fetch=lambda source: (calls.append(source) or [], ""))
        with tempfile.TemporaryDirectory() as temp:
            service = Service(context(temp), client=client)
            service.sync(force=True, now=at(8, 30))
            self.assertEqual(len(calls), 2)
            for hour, minute, count in ((8, 59, 2), (9, 0, 4), (9, 1, 4), (17, 59, 4), (18, 0, 6)):
                service.sync(now=at(hour, minute))
                self.assertEqual(len(calls), count)

    def test_settings_cannot_race_delivery_or_maintenance(self):
        with tempfile.TemporaryDirectory() as temp:
            service = Service(context(temp))
            service.operation.acquire()
            try:
                with self.assertRaises(ModuleError):
                    service.save_settings({**DEFAULTS, "email": True})
                self.assertFalse(service.store.settings()["email"])
            finally:
                service.operation.release()
            service.maintenance.set()
            with self.assertRaises(ModuleError):
                service.save_settings(DEFAULTS)
            service.maintenance.clear()
            service.save_settings({**DEFAULTS, "end_hours": 10})
            self.assertEqual(service.store.settings()["end_hours"], 10)

    def test_optional_mail_absent_disabled_failure_restart_manual_retry_and_dedup(self):
        with tempfile.TemporaryDirectory() as temp:
            service = Service(context(temp))
            service.store.save_settings({**DEFAULTS, "email": True})
            service.store.ingest("game", [], NOW)
            service.store.ingest("game", [event()], NOW + 1)
            service.deliver(NOW + 2)
            self.assertEqual(service.store.notices()[0]["state"], "pending")
            service.context.optional = {"notification.mail.v1": lambda subject, content: "disabled"}.get
            service.deliver(NOW + 3)
            self.assertEqual(service.store.notices()[0]["state"], "pending")

            def fail(subject, content):
                raise ValueError("private SMTP data must not appear")
            service.context.optional = {"notification.mail.v1": fail}.get
            service.deliver(NOW + 4)
            self.assertEqual(service.store.notices()[0]["state"], "uncertain")
            self.assertNotIn("private", json.dumps(service.status()))
            service = Service(context(temp))
            self.assertEqual(service.store.notices()[0]["state"], "uncertain")
            service.store.retry("ann:1", "new")
            calls = []
            service.context.optional = {
                "notification.mail.v1": lambda subject, content: calls.append(subject) or "sent",
            }.get
            service.deliver(NOW + 5)
            service.deliver(NOW + 6)
            self.assertEqual(len(calls), 1)
            self.assertEqual(service.store.notices()[0]["state"], "sent")
            with self.assertRaises(ValueError):
                service.store.retry("ann:1", "new")
            service.store.ingest("game", [event(), event("ann:2")], NOW + 7)
            self.assertTrue(service.store.claim("ann:2", "new"))
            recovered = Store(temp)
            self.assertEqual(next(row for row in recovered.notices() if row["event_id"] == "ann:2")["state"],
                             "uncertain")

    def test_activity_specific_recipients_are_private_and_require_new_mail_provider(self):
        from test_daily_aggregation import plugin as mail

        with tempfile.TemporaryDirectory() as temp:
            ctx = context(temp)
            routes, calls = {}, []
            ctx.optional = routes.get
            routes["notification.mail.v1"] = lambda *args: calls.append("default") or "sent"
            routes["notification.mail.validate-recipients.v1"] = (
                lambda value: mail.notifications.recipient_addresses(value, required=False))
            names = ["event-one@example.invalid", "event-two@example.invalid"]
            service = Service(ctx)
            service.save_settings({**DEFAULTS, "email": True, "recipients": "\n".join(names)})
            for invalid in ("invalid", ",；"):
                with self.assertRaises(ValueError):
                    service.save_settings({**DEFAULTS, "recipients": invalid})
            validate = routes["notification.mail.validate-recipients.v1"]
            routes["notification.mail.validate-recipients.v1"] = lambda value: []
            with self.assertRaises(ValueError):
                service.save_settings({**DEFAULTS, "recipients": [""]})
            routes["notification.mail.validate-recipients.v1"] = validate
            service.save_settings({**DEFAULTS, "email": True, "end_hours": 36})
            self.assertEqual(service.status()["recipients"], names)
            self.assertEqual(Store(temp).recipients(), names)
            self.assertNotIn(names[0].encode(), (Path(temp) / "state.sqlite3").read_bytes())
            service.store.ingest("game", [], NOW)
            service.store.ingest("game", [event()], NOW + 1)
            service.deliver(NOW + 2)
            self.assertEqual(service.store.notices()[0]["state"], "pending")
            self.assertFalse(calls)
            routes["notification.mail.v3"] = lambda *args, recipients: calls.append(recipients) or "retry"
            service.deliver(NOW + 3)
            self.assertEqual(calls, [names])
            self.assertEqual(service.store.notices()[0]["state"], "pending")
            self.assertIn("自动重试", service.status()["delivery"])
            routes["notification.mail.v3"] = lambda *args, recipients: calls.append(recipients) or "sent"
            service.deliver(NOW + 302)
            self.assertEqual(calls, [names])
            service.deliver(NOW + 303)
            self.assertEqual(calls, [names, names])
            self.assertEqual(service.store.notices()[0]["state"], "sent")
            service.save_settings({**DEFAULTS, "email": True, "recipients": ""})
            del routes["notification.mail.v3"]
            service.store.ingest("game", [event(), event("ann:2")], NOW + 304)
            service.deliver(NOW + 305)
            self.assertEqual(calls, [names, names, "default"])

    def test_sync_failures_independent_and_update_guard_prevents_new_task(self):
        class FakeClient:
            def fetch(self, source):
                if source == "web":
                    raise SourceError("接口失败")
                return [event()], ""
        with tempfile.TemporaryDirectory() as temp:
            service = Service(context(temp), client=FakeClient())
            service.sync(now=NOW)
            self.assertTrue(service.store.sources()["game"]["initialized"])
            self.assertFalse(service.store.sources()["web"].get("initialized", False))
            service.store.save_settings({**DEFAULTS, "auto_sync": False})
            with service.update_guard(10) as reason:
                self.assertEqual(reason, "")
                with self.assertRaises(ModuleError):
                    service.request_sync()
                service.sync(force=True, now=NOW + 1)
                self.assertEqual(service.store.sources()["game"]["last_success"], NOW)
            service.sync(force=True, now=NOW + 2)
            self.assertEqual(service.store.sources()["game"]["last_success"], NOW + 2)
            service.operation.acquire()
            try:
                with service.update_guard(10) as reason:
                    self.assertIn("正在执行", reason)
            finally:
                service.operation.release()

    def test_deferred_mail_rechecks_changed_time_and_does_not_send_a_late_start(self):
        calls = []
        provider = lambda subject, content: calls.append(subject) or "sent"
        with tempfile.TemporaryDirectory() as temp:
            service = Service(context(temp, provider))
            service.store.save_settings({**DEFAULTS, "email": True, "notify_new": False})
            item = event(start=NOW + 300, end=NOW + 86400)
            service.store.ingest("game", [item], NOW)
            service.store.reminders(NOW + 300)
            service.store.ingest("game", [{**item, "start": NOW + 1800}], NOW + 301)
            service.deliver(NOW + 302)
            self.assertEqual(calls, [])
            service.deliver(NOW + 1800)
            self.assertEqual(len(calls), 1)
            service.store.ingest("game", [event("ann:2", start=NOW + 300, end=NOW + 86400)], NOW)
            service.store.reminders(NOW + 300)
            service.deliver(NOW + 1300)
            self.assertEqual(len(calls), 1)
            self.assertEqual(next(row["state"] for row in service.store.notices()
                                  if row["event_id"] == "ann:2"), "skipped")

    def test_scheduler_stops_and_source_requests_observe_stop(self):
        started = threading.Event()
        class FakeClient:
            def fetch(self, source):
                started.set()
                return [], ""
        with tempfile.TemporaryDirectory() as temp:
            service = Service(context(temp), client=FakeClient())
            service.start()
            service.request_sync()
            self.assertTrue(started.wait(3))
            service.stop()
            self.assertFalse(service.worker.is_alive())
            with self.assertRaises(ModuleError):
                service.request_sync()
            client = Client(stopping=service.stopping)
            with self.assertRaises(SourceError):
                client.fetch("game")

    def test_routes_csrf_validation_settings_status_and_retry_confirmation(self):
        with tempfile.TemporaryDirectory() as temp:
            service = Service(context(temp))
            client = create_app(service).test_client()
            self.assertEqual(client.get("/api/status").status_code, 403)
            page = client.get("/")
            token = re.search(rb'name="local-token" content="([^"]+)"', page.data)[1].decode()
            headers = {"X-Local-Token": token}
            self.assertEqual(client.get("/api/status", headers=headers).status_code, 200)
            service.store.ingest("game", [{**event(), "announcement": "官方活动正文"}], NOW)
            self.assertEqual(client.get("/api/announcement?id=ann:1").status_code, 403)
            self.assertEqual(client.get("/api/announcement?id=ann:1", headers=headers).json["announcement"],
                             "官方活动正文")
            self.assertEqual(client.get("/api/announcement?id=missing", headers=headers).status_code, 404)
            self.assertEqual(client.post("/api/settings", json={}, headers=headers).status_code, 400)
            response = client.post("/api/settings", json={**DEFAULTS, "email": True}, headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(service.store.settings()["email"])
            self.assertEqual(client.post("/api/sync", json={}, headers=headers).status_code, 202)
            self.assertEqual(client.post("/api/sync", json={}, headers=headers).status_code, 400)
            self.assertEqual(client.post("/api/retry", json={}, headers=headers).status_code, 400)
            self.assertEqual(client.post("/api/settings", data="no", headers=headers).status_code, 415)
            self.assertIn("frame-ancestors 'self'", page.headers["Content-Security-Policy"])

    def test_mail_capability_hides_config_and_does_not_require_daily_report(self):
        with tempfile.TemporaryDirectory() as temp:
            # Load the provider through the actual plugin loader, without the workbench.
            directory = ROOT / "modules_src/mail-delivery"
            catalog = Path(temp) / "catalog"
            catalog.mkdir()
            files = {file.relative_to(directory).as_posix(): file.read_text(encoding="utf-8")
                     for file in directory.rglob("*") if file.suffix == ".py" and file.name != "__init__.py"}
            release(catalog, "mail-delivery", "1.2.0", (directory / "__init__.py").read_text(encoding="utf-8"),
                    files=files)
            hub = Hub(Path(temp) / "data", catalog)
            try:
                hub.install("local", "mail-delivery", "1.2.0")
                hub.change("mail-delivery", "start")
                addon = hub.active["mail-delivery"]
                notify = addon.capabilities["notification.mail.v1"]
                self.assertEqual(notify("测试", "正文"), "disabled")
                addon.exports["save_mail"]({"enabled": False, "host": "smtp.example.invalid",
                                            "password": "private-test-only"})
                target = sys.modules[hub.namespaces["mail-delivery"] + ".notifications"]
                with patch.object(target, "send_mail") as send:
                    self.assertEqual(notify("测试", "正文"), "sent")
                    send.assert_called_once()
                with self.assertRaises(ValueError):
                    notify("header\ninjection", "正文")
                with self.assertRaises(ValueError):
                    notify("header\x01injection", "正文")
                hub.change("mail-delivery", "stop")
                with self.assertRaises(ModuleError):
                    notify("测试", "正文")
            finally:
                hub.close()

    def test_real_install_restart_uninstall_keeps_owned_data_without_other_plugins(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            Store(root / "data/data/genshin-events").save_settings({**DEFAULTS, "auto_sync": False})
            hub = Hub(root / "data", ROOT / "catalog")
            try:
                hub.install("local", "genshin-events", "1.0.1")
                hub.change("genshin-events", "start")
                self.assertEqual(set(hub.active), {"genshin-events"})
                addon = hub.active["genshin-events"]
                app = addon.wsgi
                self.assertEqual(app.test_client().get("/").status_code, 200)
                service = app.extensions["genshin_events"]
                service.store.ingest("game", [event()], NOW)
                old_status = addon.exports["status"]
                hub.change("genshin-events", "stop")
                self.assertFalse(service.worker.is_alive())
                with self.assertRaises(ModuleError):
                    old_status()
                hub.change("genshin-events", "remove")
                self.assertTrue((root / "data/data/genshin-events/state.sqlite3").is_file())
                hub.install("local", "genshin-events", "1.0.1")
                hub.change("genshin-events", "start")
                self.assertEqual(len(hub.active["genshin-events"].exports["status"]()["events"]), 1)
            finally:
                hub.close()
