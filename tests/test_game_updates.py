import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from test_skland import load_plugin, headers

load_plugin("game-updates", "test_game_updates_plugin")
from test_game_updates_plugin.sources import (
    Client, GAMES, SourceError, TZ, article_body, candidate, flight, record, timing,
)
from test_game_updates_plugin.storage import LEAD, Store, next_check
from test_game_updates_plugin.service import Service
from test_game_updates_plugin.app import create_app

NOW = int(datetime(2026, 12, 2, 9, tzinfo=TZ).timestamp())


def settings(*games, email=False):
    return {**{game: game in games for game in GAMES}, "email": email}


def release(game="hk4e", start=NOW + LEAD + 3600, version="8.0"):
    return dict(id=game + ":" + version, game=game, version=version,
                title=version + "版本更新说明", start=start, evidence="官方维护时间",
                url="https://ys.mihoyo.com/main/news", official_id="1",
                published=NOW, body="维护时间：2026/12/04 10:00")


def context(directory, provider=None):
    return SimpleNamespace(data=Path(directory), hub=SimpleNamespace(),
                           optional=lambda capability: provider if capability == "notification.mail.v3" else None)


class VersionSources(unittest.TestCase):
    def test_announcement_client_ignores_environment_proxy(self):
        source = Client()
        with patch.dict("os.environ", {"HTTPS_PROXY": "http://proxy.example.invalid:8080"}), \
                patch("test_game_updates_plugin.sources.httpx.Client") as client, \
                patch.object(source, "announcements", return_value=[]):
            self.assertEqual(source.fetch("hk4e"), [])
            self.assertIs(client.call_args.kwargs["trust_env"], False)

    def test_maintenance_classification(self):
        for title in ("7.2版本更新说明", "3.4版本「更新名称」更新公告",
                      "3.4版本「长日终尽」预下载开启&更新通知",
                      "【公告】9.2版本维护通知、新活动预告",
                      "[明日方舟]12月02日06:00版本更新停机维护公告"):
            self.assertTrue(candidate(title), title)
        for title in ("7.2版本预下载公告", "4.7版本「无名勋礼」更新", "3.3版本已知问题及优化",
                      "《云·绝区零》3.3版本更新说明", "启动器版本更新", "7.2版本更新补偿",
                      "服务器停机维护公告", "7.2版本测试", "7.2版本商店刷新"):
            self.assertFalse(candidate(title), title)

    def test_explicit_time_and_escaped_tags(self):
        expected = int(datetime(2026, 12, 4, 6, tzinfo=TZ).timestamp())
        for body in ("维护时间：2026年12月04日06:00 ~ 12:00",
                     "【版本更新时间】2026/12/04 06:00开始，预计5小时",
                     "〓更新时间〓<p>2026/12/04 06:00开始，预计5小时</p>",
                     "更新时间：&lt;t class='t_gl'&gt;2026/12/04 06:00:00&lt;/t&gt;"):
            self.assertEqual(timing(body)[0], expected)
        for body in ("发布日期：2026/12/04 06:00", "活动时间：2026/12/04 06:00",
                     "维护时间：更新后开放\n补偿时间：2026/12/04 06:00",
                     "维护时间：2026/13/04 06:00"):
            self.assertIsNone(timing(body)[0])
        item = record("nap", "1", "3.4版本「长日终尽」预下载开启&更新通知",
                      "【版本更新时间】2026/12/04 06:00开始，预计5小时",
                      "https://zzz.mihoyo.com/news/1")
        self.assertIsNotNone(item)
        self.assertEqual(item["start"], expected)

    def test_official_title_year_boundary(self):
        published = int(datetime(2026, 12, 30, tzinfo=TZ).timestamp())
        value, _ = timing("", "1月2日06:00版本更新停机维护公告", published)
        self.assertEqual(value, int(datetime(2027, 1, 2, 6, tzinfo=TZ).timestamp()))
        self.assertIsNone(timing("", "1月2日版本更新说明", published)[0])
        self.assertIsNone(timing("", "1月2日06:00版本更新说明")[0])
        self.assertEqual(timing("维护时间：1月2日（周六）06:00~11:00", published=published)[0], value)

    def test_flight_utf8_text_reference(self):
        body = "<p>维护时间：2026/12/04 06:00</p>"
        text = 'a:T' + format(len(body.encode()), "x") + ',' + body + '\nb:{"data":"$a"}'
        page = "<script>self.__next_f.push(" + json.dumps([1, text]) + ")</script>"
        self.assertEqual(article_body(flight(page)), body)
        with self.assertRaises(SourceError):
            flight("<html>changed</html>")

    def test_mock_announcements_and_network_limits(self):
        def handler(request):
            self.assertEqual(request.url.host, "hk4e-api.mihoyo.com")
            row = dict(ann_id=1, title="8.0版本更新说明", content="维护时间：2026/12/04 06:00")
            data = {"list": [dict(type_id=1, list=[row])]} if request.url.path.endswith("getAnnList") else {"list": [row]}
            return httpx.Response(200, json=dict(retcode=0, data=data))
        rows, warning = Client(transport=httpx.MockTransport(handler)).fetch("hk4e")
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0]["start"])
        self.assertFalse(warning)
        for response in (httpx.Response(302, headers={"Location": "http://127.0.0.1"}),
                         httpx.Response(200, content=b"x" * 4_000_001)):
            with self.assertRaises(SourceError):
                Client(transport=httpx.MockTransport(lambda _: response)).fetch("hk4e")

    def test_missing_ann_body_warns(self):
        def handler(request):
            if request.url.path.endswith("getAnnContent"):
                return httpx.Response(403)
            return httpx.Response(200, json=dict(retcode=0, data={"list": [
                {"list": [{"ann_id": 1, "title": "8.0版本更新说明"}]}]}))
        rows, warning = Client(transport=httpx.MockTransport(handler)).fetch("hk4e")
        self.assertIsNone(rows[0]["start"])
        self.assertTrue(warning)


class VersionReminders(unittest.TestCase):
    def test_permanent_mail_failure_is_terminal(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            service = Service(context(directory, lambda *args: calls.append(1) or "failed"))
            service.store.save_settings(settings("hk4e", email=True))
            service.store.ingest("hk4e", [release()], NOW)
            service.store.remind(NOW + 3600)
            service.deliver(NOW + 3600)
            service.deliver(NOW + 5400)
            self.assertEqual(calls, [1])
            self.assertEqual(service.store.releases()[0]["mail"], "发送失败")

    def test_defaults_and_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            self.assertEqual(store.settings(), settings())
            self.assertEqual(len(GAMES), 8)
            for payload in ({}, [], {**settings(), "email": 1}, {**settings(), "other": True}):
                with self.assertRaises(ValueError):
                    store.save_settings(payload)
            self.assertEqual(next_check(NOW), NOW + 9 * 3600)
            self.assertEqual(next_check(NOW + 9 * 3600), NOW + 86400)

    def test_48_hour_boundary_and_restart_dedupe(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            store.save_settings(settings("hk4e"))
            store.ingest("hk4e", [release()], NOW)
            store.remind(NOW + 3599)
            self.assertEqual(store.releases()[0]["state"], "waiting")
            store.remind(NOW + 3600)
            self.assertEqual(store.releases()[0]["state"], "notified")
            Store(directory).remind(NOW + 4000)
            self.assertEqual(store.releases()[0]["notified_at"], NOW + 3600)

    def test_custom_lead_recalculates_pending_and_preserves_sent_history(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            service = Service(context(directory, lambda *args: calls.append(args) or "sent"))
            store = service.store
            store.save_settings(settings("hk4e", email=True))
            store.ingest("hk4e", [release()], NOW)
            store.save_settings({"lead_hours": 24}, partial=True)
            self.assertEqual(Store(directory).configuration(), (settings("hk4e", email=True), 24))
            deadline = NOW + 25 * 3600
            store.remind(deadline - 1)
            self.assertEqual(store.releases()[0]["state"], "waiting")
            store.remind(deadline)
            store.save_settings({"lead_hours": 12}, partial=True)
            service.deliver(deadline)
            store.remind(deadline + 13 * 3600)
            service.deliver(deadline + 13 * 3600)
            self.assertEqual(len(calls), 1)
            self.assertIn("更新前24小时", calls[0][1])
            self.assertEqual(store.releases()[0]["notified_at"], deadline)
            self.assertEqual(store.releases()[0]["lead_hours"], 24)

    def test_custom_lead_used_for_baseline_and_update_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Service(context(directory))
            store = service.store
            store.save_settings({**settings("hk4e"), "lead_hours": 72})
            store.ingest("hk4e", [release()], NOW)
            self.assertEqual(store.releases()[0]["state"], "baseline")
            start = NOW + 72 * 3600 + 60
            store.ingest("hk4e", [release(start=start)], NOW)
            with patch("test_game_updates_plugin.service.time.time", return_value=NOW):
                with service.update_guard(2) as reason:
                    self.assertIn("提醒即将执行", reason)

    def test_saved_lead_replans_only_fresh_baseline_evidence_without_refetch(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            store.save_settings(settings("hk4e"))
            start = NOW + 5 * 3600
            store.ingest("hk4e", [release(start=start), release(start=start + 5, version="8.1")], NOW)
            store.ingest("hk4e", [release(start=start)], NOW + 1)
            store.save_settings({"lead_hours": 1}, partial=True, now=NOW + 60)
            states = {row["version"]: row["state"] for row in store.releases()}
            self.assertEqual(states, {"8.0": "waiting", "8.1": "baseline"})
            store.remind(start - 3600)
            states = {row["version"]: row["state"] for row in store.releases()}
            self.assertEqual(states, {"8.0": "notified", "8.1": "baseline"})

    def test_first_baseline_and_later_late_discovery(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            store.save_settings(settings("hk4e"))
            store.ingest("hk4e", [release(start=NOW + 3600)], NOW)
            store.remind(NOW)
            self.assertEqual(store.releases()[0]["state"], "baseline")
            store.ingest("hk4e", [release(start=NOW + 7200, version="8.1")], NOW + 1)
            store.remind(NOW + 1)
            item = next(r for r in store.releases() if r["version"] == "8.1")
            self.assertEqual(item["state"], "notified")
            self.assertTrue(item["late"])

    def test_per_game_switch_cancel_and_preserve_history(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            store.save_settings(settings("hk4e", "hkrpg"))
            store.ingest("hk4e", [release()], NOW)
            store.ingest("hkrpg", [release("hkrpg")], NOW)
            store.save_settings(settings("hkrpg"))
            store.remind(NOW + 3600)
            rows = {r["game"]: r for r in store.releases()}
            self.assertEqual(rows["hk4e"]["state"], "cancelled")
            self.assertEqual(rows["hkrpg"]["state"], "notified")
            store.save_settings(settings("hk4e", "hkrpg"))
            store.remind(NOW + 3700)
            self.assertEqual(next(r for r in store.releases() if r["game"] == "hkrpg")["notified_at"], NOW + 3600)

    def test_reschedule_before_send(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            store.save_settings(settings("hk4e"))
            store.ingest("hk4e", [release()], NOW)
            store.ingest("hk4e", [release(start=NOW + LEAD + 7200)], NOW + 1)
            store.remind(NOW + 3600)
            self.assertEqual(store.releases()[0]["state"], "waiting")
            store.remind(NOW + 7200)
            self.assertEqual(store.releases()[0]["state"], "notified")
            store.ingest("hk4e", [release(start=NOW + LEAD + 9000)], NOW + 8000)
            store.remind(NOW + 9000)
            self.assertEqual(store.releases()[0]["notified_at"], NOW + 7200)

    def test_withdrawn_announcement_does_not_fire(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            store.save_settings(settings("hk4e"))
            store.ingest("hk4e", [release()], NOW)
            store.ingest("hk4e", [], NOW + 1)
            store.remind(NOW + 3600)
            self.assertEqual(store.releases()[0]["state"], "withdrawn")
            store.save_settings(settings())
            store.save_settings(settings("hk4e"))
            self.assertEqual(store.releases()[0]["state"], "withdrawn")

    def test_baseline_rescheduled_to_future_gets_new_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            store.save_settings(settings("hk4e"))
            store.ingest("hk4e", [release(start=NOW + 3600)], NOW)
            self.assertEqual(store.releases()[0]["state"], "baseline")
            store.ingest("hk4e", [release()], NOW + 1)
            self.assertEqual(store.releases()[0]["state"], "waiting")

    def test_same_maintenance_different_posts_sends_only_once(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            store.save_settings(settings("hk4e"))
            second = {**release(), "id": "hk4e:post-2", "version": ""}
            store.ingest("hk4e", [release(), second], NOW)
            store.remind(NOW + 3600)
            self.assertEqual(sum(r["state"] == "notified" for r in store.releases()), 1)
            self.assertEqual(sum(r["state"] == "duplicate" for r in store.releases()), 1)

    def test_failures_stale_and_expired_do_not_send(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            store.save_settings(settings("hk4e"))
            store.ingest("hk4e", [release()], NOW)
            store.source("hk4e", NOW + 1, error="官方不可用")
            store.remind(NOW + 3600)
            self.assertEqual(store.releases()[0]["state"], "waiting")
            store.remind(NOW + LEAD + 3600)
            self.assertEqual(store.releases()[0]["state"], "expired")

    def test_duplicate_posts_same_version_and_no_inferred_time(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            store.save_settings(settings("hk4e"))
            store.ingest("hk4e", [release(), release(start=None)], NOW)
            self.assertEqual(len(store.releases()), 1)
            self.assertIsNotNone(store.releases()[0]["start"])
            store.ingest("hk4e", [release(start=None)], NOW + 1, warning="正文暂不可用")
            self.assertIsNotNone(store.releases()[0]["start"])
            store.ingest("hk4e", [release(start=None)], NOW + 2)
            self.assertIsNone(store.releases()[0]["start"])

    def test_mail_once_and_uncertain_does_not_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            def provider(subject, body):
                calls.append(body)
                raise TimeoutError()
            service = Service(context(directory, provider))
            service.store.save_settings(settings("hk4e", email=True))
            service.store.ingest("hk4e", [release()], NOW)
            service.store.remind(NOW + 3600)
            service.deliver(NOW + 3600)
            service.deliver(NOW + 3601)
            self.assertEqual(len(calls), 1)
            self.assertEqual(service.store.releases()[0]["mail"], "待核实")
            self.assertIn("更新前48小时", calls[0])

    def test_custom_recipients_shared_by_platform_stored_and_never_fall_back(self):
        from test_daily_aggregation import plugin as mail

        with tempfile.TemporaryDirectory() as directory:
            routes = {}
            calls = []
            ctx = context(directory)
            ctx.optional = routes.get
            routes["notification.mail.v1"] = lambda *args: calls.append(("default", args)) or "sent"
            routes["notification.mail.validate-recipients.v1"] = (
                lambda value: mail.notifications.recipient_addresses(value, required=False))
            service = Service(ctx)
            service.store.save_settings(settings("hk4e", email=True))
            client = create_app(service).test_client()
            auth = headers(client)
            path = "/api/settings?platform=miyoushe"
            names = ["release-one@example.invalid", "release-two@example.invalid"]
            payload = {"recipients": "；".join(names + [names[0]])}
            self.assertEqual(client.post(path, json=payload, headers=auth).json["recipients"], names)
            self.assertEqual(client.get("/api/status?platform=skland", headers=auth).json["recipients"], names)
            for invalid in ("invalid", ",；"):
                self.assertEqual(client.post(path, json={"recipients": invalid, "hk4e": False},
                                             headers=auth).status_code, 400)
            validate = routes["notification.mail.validate-recipients.v1"]
            routes["notification.mail.validate-recipients.v1"] = lambda value: []
            self.assertEqual(client.post(path, json={"recipients": ",；"}, headers=auth).status_code, 400)
            routes["notification.mail.validate-recipients.v1"] = validate
            self.assertTrue(service.store.settings()["hk4e"])
            self.assertEqual(Store(directory).recipients(), names)
            self.assertNotIn(names[0].encode(), (Path(directory) / "state.sqlite3").read_bytes())
            service.store.ingest("hk4e", [release()], NOW)
            service.store.remind(NOW + 3600)
            service.deliver(NOW + 3600)
            self.assertEqual(service.store.releases()[0]["mail"], "pending")
            self.assertFalse(calls)
            routes["notification.mail.v3"] = lambda *args, recipients: calls.append(recipients) or "retry"
            service.deliver(NOW + 3600)
            self.assertEqual(calls, [names])
            self.assertEqual(service.store.releases()[0]["mail"], "pending")
            self.assertIn("自动重试", service.status()["mail_warning"])
            routes["notification.mail.v3"] = lambda *args, recipients: calls.append(recipients) or "sent"
            service.deliver(NOW + 3899)
            self.assertEqual(calls, [names])
            service.deliver(NOW + 3900)
            self.assertEqual(calls, [names, names])
            self.assertEqual(service.store.releases()[0]["mail"], "已发送")
            self.assertEqual(client.post(path, json={"recipients": ""}, headers=auth).json["recipients"], [])
            service.store.mail_state("hk4e:8.0", "pending")
            del routes["notification.mail.v3"]
            service.deliver(NOW + 3901)
            self.assertEqual(calls[2][0], "default")

    def test_unavailable_body_does_not_refresh_old_time_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            store.save_settings(settings("hk4e"))
            start = NOW + LEAD + 3 * 86400
            store.ingest("hk4e", [release(start=start)], NOW)
            for day in (1, 2, 3):
                store.ingest("hk4e", [release(start=None)], NOW + day * 86400,
                             warning="正文暂不可用")
            store.remind(NOW + 3 * 86400)
            self.assertEqual(store.releases()[0]["state"], "waiting")
            store.ingest("hk4e", [release(start=start)], NOW + 3 * 86400 + 1)
            store.remind(NOW + 3 * 86400 + 1)
            self.assertEqual(store.releases()[0]["state"], "notified")

    def test_pending_mail_rechecks_reschedule_and_missing_time(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            service = Service(context(directory, lambda *args: calls.append(args) or "sent"))
            service.store.save_settings(settings("hk4e", email=True))
            service.store.ingest("hk4e", [release()], NOW)
            service.store.remind(NOW + 3600)
            service.store.ingest("hk4e", [release(start=NOW + LEAD + 7200)], NOW + 3601)
            service.deliver(NOW + 3601)
            self.assertFalse(calls)
            service.deliver(NOW + 7200)
            self.assertEqual(len(calls), 1)
            service.store.mail_state("hk4e:8.0", "pending")
            service.store.ingest("hk4e", [release(start=None)], NOW + 7201)
            service.deliver(NOW + 7201)
            self.assertEqual(len(calls), 1)
            self.assertEqual(service.store.releases()[0]["mail"], "已取消")

    def test_cancel_pending_mail_and_recover_crash_claim(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            store.save_settings(settings("hk4e", email=True))
            store.ingest("hk4e", [release()], NOW)
            store.remind(NOW + 3600)
            store.save_settings(settings("hk4e", email=False))
            self.assertEqual(store.releases()[0]["mail"], "已取消")
            store.mail_state("hk4e:8.0", "sending")
            self.assertEqual(Store(directory).releases()[0]["mail"], "待核实")

    def test_api_csrf_queue_save_and_lifecycle_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            reader = SimpleNamespace(fetch=lambda game: ([release(game)], ""))
            service = Service(context(directory), reader)
            client = create_app(service).test_client()
            self.assertEqual(client.post("/api/settings", json=settings("hk4e")).status_code, 403)
            auth = headers(client)
            self.assertEqual(client.post("/api/settings", json=settings("hk4e", "hkrpg"), headers=auth).status_code, 200)
            generation = client.post("/api/sync", json={}, headers=auth).json["generation"]
            self.assertEqual(client.post("/api/settings", json=settings(), headers=auth).status_code, 400)
            service.tick(NOW)
            self.assertTrue(service.status()["busy"])
            service.tick(NOW)
            self.assertEqual(service.status()["sync_completed"], generation)
            with service.update_guard(0) as reason:
                self.assertFalse(reason)
                service.tick(NOW)
                self.assertEqual(client.post("/api/sync", json={}, headers=auth).status_code, 400)
            service.stop()
            self.assertEqual(client.post("/api/sync", json={}, headers=auth).status_code, 400)

    def test_platform_api_filters_reads_and_merges_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Service(context(directory), SimpleNamespace(fetch=lambda game: ([release(game)], "")))
            service.store.save_settings(settings("hk4e", "endfield", email=True))
            service.store.ingest("hk4e", [release()], NOW)
            service.store.ingest("endfield", [release("endfield")], NOW)
            client = create_app(service).test_client()
            auth = headers(client)
            path = "/api/settings?platform=miyoushe"
            for payload in ({"endfield": False}, {"lead_hours": 0}, {"lead_hours": 169},
                            {"lead_hours": 24.5}, {"lead_hours": True}, {"lead_hours": None}):
                self.assertEqual(client.post(path, json=payload, headers=auth).status_code, 400)
            response = client.post(path, json={"hk4e": False, "lead_hours": 36}, headers=auth)
            self.assertEqual(response.status_code, 200)
            response = client.get("/api/status?platform=skland", headers=auth)
            self.assertEqual(set(response.json["games"]), {"arknights", "endfield"})
            self.assertEqual(set(response.json["sources"]), {"arknights", "endfield"})
            self.assertEqual([row["game"] for row in response.json["releases"]], ["endfield"])
            self.assertEqual(response.json["settings"], {"arknights": False, "endfield": True, "email": True})
            self.assertEqual(response.json["lead_hours"], 36)
            self.assertEqual(client.get("/api/status?platform=unknown", headers=auth).status_code, 400)
            client.post(path, json={"hk4e": True}, headers=auth)
            response = client.post("/api/sync?platform=skland", json={}, headers=auth)
            self.assertEqual(response.status_code, 202)
            self.assertEqual(service.remaining, ["endfield"])
            service.tick(NOW)
            self.assertEqual(service.status()["sync_completed"], response.json["generation"])
            self.assertEqual(service.store.configuration(), (settings("hk4e", "endfield", email=True), 36))
