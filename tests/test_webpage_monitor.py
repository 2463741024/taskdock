import hashlib
import ipaddress
import json
import socket
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from module_runtime import ModuleError

from test_skland import load_plugin, headers
load_plugin("webpage-monitor", "test_webpage_monitor_plugin")
from test_webpage_monitor_plugin.fetch import Document, Fetcher, extract, selector_parts, url_value
from test_webpage_monitor_plugin.storage import Store, validate
from test_webpage_monitor_plugin.service import Service
from test_webpage_monitor_plugin.app import create_app


def config(**values):
    return {**dict(name="公告监控", url="https://example.com/", mode="text", selector="",
                   interval=60, enabled=False, email=False), **values}


class Fixture:
    def __init__(self):
        self.body, self.kind, self.calls, self.error = "<p>第一版</p>", "text/html", [], ""

    def fetch(self, url):
        self.calls.append(url)
        if self.error:
            raise ValueError(self.error)
        return self.body, self.kind


def context(directory, mail=None):
    return SimpleNamespace(data=Path(directory), hub=SimpleNamespace(),
                           optional=lambda name: mail if name == "notification.mail.v1" else None)


class Parsing(unittest.TestCase):
    def test_dynamic_regions_and_threshold_notices(self):
        body = '<main><p>公告</p><time class="tick">10:12</time></main>'
        self.assertEqual(extract(body, "text/html", "css", "main", [".tick"]), "公告")
        with tempfile.TemporaryDirectory() as directory:
            messages = []
            fixture = Fixture()
            fixture.kind = "application/json"
            service = Service(context(directory, lambda *args: messages.append(args) or "sent"), fixture)
            ident = service.store.save(config(mode="json", selector="count", email=True,
                                              threshold={"op": "above", "value": 10}))
            for at, count in enumerate((8, 11, 12, 10, 13), 1):
                fixture.body = json.dumps({"count": count})
                service.check(ident, now=at)
            self.assertEqual(len(messages), 2)
            self.assertEqual([row["state"] for row in service.store.history()],
                             ["changed", "changed", "unchanged", "changed", "baseline"])

    def test_html_visible_text_css_subset_and_whitespace(self):
        body = ('<head><title>hidden</title></head><main id="news"><h2 class="title big" data-x="yes">'
                'a &amp; <b>b</b></h2><script>hidden</script><style>hidden</style></main><footer>other</footer>')
        self.assertEqual(extract(body, "text/html", "text", ""), "a & b other")
        self.assertEqual(extract(body, "text/html", "css", '#news h2.title[data-x="yes"]'), "a & b")
        self.assertEqual(extract("<div>a<span>b</span></div>", "text/html", "css", "*"), "a b")
        self.assertEqual(extract("a\r\n b\t c", "text/plain", "text", ""), "a b c")
        with self.assertRaisesRegex(ValueError, "未找到"):
            extract(body, "text/html", "css", ".missing")
        for selector in ("a > b", "h2:first-child", "a, b", "a[attr", "", "a" * 201):
            with self.subTest(selector=selector), self.assertRaises(ValueError):
                selector_parts(selector)
        with self.assertRaises(ValueError):
            extract("<div>" * 101, "text/html", "text", "")
        with self.assertRaises(ValueError):
            extract("<script>nothing visible</script>", "text/html", "text", "")

    def test_json_path_array_and_stable_key_order(self):
        body = '{"data":{"items":[{"b":2,"a":1}]}}'
        self.assertEqual(extract(body, "application/json", "json", "data.items.0"), '{"a":1,"b":2}')
        for selector in ("missing", "data.items.2", "data.items.x"):
            with self.assertRaises(ValueError):
                extract(body, "application/json", "json", selector)
        with self.assertRaises(ValueError):
            extract("[]", "application/json", "text", "")
        with self.assertRaises(ValueError):
            extract("invalid", "text/plain", "json", "")


class PublicFetch(unittest.TestCase):
    def test_rejects_credentials_nonstandard_ports_and_private_literals(self):
        for url in ("file:///etc/passwd", "http://localhost/", "http://127.0.0.1/",
                    "http://10.1.1.1/", "https://192.168.5.7/", "http://169.254.169.254/",
                    "http://[::1]/", "http://[::ffff:8.8.8.8]/", "http://user:pass@example.com/",
                    "http://example.com:8081/", "http://example.com/#fragment",
                    "http://example.com\\@127.0.0.1/", "http://example.com/\r\nheader",
                    "http://example.internal/", "http://example.local/"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                url_value(url)
        self.assertEqual(url_value("https://example.com"), "https://example.com/")

    def test_rejects_dns_with_any_private_address_before_connecting(self):
        for address in ("127.0.0.1", "10.0.0.1", "169.254.1.1", "224.1.1.1", "::1",
                        "64:ff9b::a00:1", "2002:0a00:0001::", "ff02::1"):
            answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
                       (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]
            with self.subTest(address=address), patch("test_webpage_monitor_plugin.fetch.socket.getaddrinfo", return_value=answers), \
                    patch("test_webpage_monitor_plugin.fetch.socket.socket") as sock:
                with self.assertRaises(ValueError):
                    Fetcher().fetch("https://example.com/")
                sock.assert_not_called()

    def fetch_with_response(self, response, url="https://example.com/"):
        dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
        sock, conn, tls = MagicMock(), MagicMock(), MagicMock()
        conn.getresponse.return_value = response
        tls.wrap_socket.return_value = sock
        with patch("test_webpage_monitor_plugin.fetch.socket.getaddrinfo", return_value=dns) as resolve, \
                patch("test_webpage_monitor_plugin.fetch.socket.socket", return_value=sock), \
                patch("test_webpage_monitor_plugin.fetch.http.client.HTTPConnection", return_value=conn), \
                patch("public_fetch.ssl.create_default_context", return_value=tls):
            result = Fetcher().fetch(url)
            resolve.assert_called_once()
            sock.connect.assert_called_once_with(("8.8.8.8", 443))
            tls.wrap_socket.assert_called_once_with(sock, server_hostname="example.com")
            conn.close.assert_called_once()
            return result

    def response(self, status=200, body=b"hello", **headers):
        response = MagicMock(status=status)
        response.getheader.side_effect = lambda name, default=None: headers.get(name, default)
        response.read1.side_effect = [body, b""]
        return response

    def test_pinned_connection_tls_hostname_and_bounded_response(self):
        response = self.response(**{"Content-Type": "text/plain; charset=utf-8"})
        self.assertEqual(self.fetch_with_response(response), ("hello", "text/plain; charset=utf-8"))
        for response in (
            self.response(status=302, **{"Location": "http://127.0.0.1/"}),
            self.response(status=403), self.response(**{"Content-Type": "application/octet-stream"}),
            self.response(**{"Content-Type": "text/html", "Content-Length": "1000001"}),
            self.response(**{"Content-Type": "text/html", "Content-Length": "100"}),
            self.response(**{"Content-Type": "text/html", "Content-Encoding": "gzip"}),
            self.response(body=b"x" * 1_000_001, **{"Content-Type": "text/plain"}),
        ):
            with self.subTest(response=response), self.assertRaises(ValueError):
                self.fetch_with_response(response)

    def test_common_charset_aliases_are_normalized_without_allowing_binary_transforms(self):
        for charset, body, expected in (("utf8", "公告".encode(), "公告"),
                                        ('"latin1"', b"caf\xe9", "café"),
                                        ("cp1252", b"\x80", "€")):
            kind = f"text/plain; charset={charset}"
            self.assertEqual(self.fetch_with_response(self.response(body=body, **{"Content-Type": kind})),
                             (expected, kind))
        for charset in ("base64_codec", "unknown", "utf8+invalid"):
            with self.subTest(charset=charset), self.assertRaisesRegex(ValueError, "编码"):
                self.fetch_with_response(self.response(**{"Content-Type": f"text/plain; charset={charset}"}))


class MonitorFlow(unittest.TestCase):
    def test_short_interval_poll_yields_update_window_without_losing_schedule(self):
        with tempfile.TemporaryDirectory() as temp:
            fixture = Fixture()
            service = Service(context(temp), fixture)
            ident = service.store.save(config(interval=5, enabled=True))
            before = service.store.monitors()[0]["next_at"]
            with service.update_guard(10) as reason:
                self.assertEqual(reason, "")
                self.assertTrue(service.maintenance.is_set())
                self.assertFalse(service.check(now=before + 1, scheduled=True))
                self.assertEqual(fixture.calls, [])
                self.assertEqual(service.store.monitors()[0]["next_at"], before)
            self.assertFalse(service.maintenance.is_set())
            self.assertTrue(service.check(now=before + 1, scheduled=True))
            self.assertEqual(len(fixture.calls), 1)
            self.assertEqual(service.store.history()[0]["state"], "baseline")

    def test_legacy_hashes_survive_opt_in_bounded_comparison_and_purge(self):
        with tempfile.TemporaryDirectory() as temp:
            fixture, messages = Fixture(), []
            service = Service(context(temp, lambda _, body: messages.append(body) or "sent"), fixture)
            original = config(mode="css", selector="p", email=True)
            ident = service.store.save(original)
            with service.store.connection() as db:
                db.execute("UPDATE monitor SET config=? WHERE id=?", (json.dumps(original), ident))
            service.check(ident, now=10)
            self.assertFalse(service.store.monitors()[0]["save_text"])
            service.store.save({**original, "save_text": True}, ident)
            service.check(ident, now=11)
            self.assertEqual(service.store.history()[0]["state"], "unchanged")
            fixture.body = "<p>&lt;img src=x&gt;" + "内" * 1300 + "不可留存</p><aside>区域外</aside>"
            service.check(ident, now=12)
            diff = service.store.history()[0]["diff"]
            self.assertEqual(diff["before"], "第一版")
            self.assertIn("<img src=x>", diff["after"])
            self.assertLessEqual(len(diff["after"]), 122)
            self.assertNotIn("<img", messages[-1])
            service.store.save({**original, "save_text": True, "email_diff": True}, ident)
            fixture.body = fixture.body.replace("不可留存", "不可留存二")
            service.check(ident, now=13)
            self.assertIn("片段之外", messages[-1])
            fixture.body = fixture.body.replace("src=x", "src=y")
            service.check(ident, now=14)
            self.assertIn("变更后：<img src=y>", messages[-1])
            self.assertNotIn("区域外", messages[-1])
            with service.store.connection() as db:
                before, after = db.execute("SELECT previous,current FROM snippet").fetchone()
                self.assertEqual((len(before), len(after)), (1024, 1024))
                self.assertNotIn("不可留存", before + after)
            self.assertEqual(sum("diff" in r for r in service.store.history()), 1)
            service.store.save(original, ident)
            with service.store.connection() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM snippet").fetchone()[0], 0)
            self.assertNotIn("<img", json.dumps(Service(context(temp), fixture).status(), ensure_ascii=False))
            service.check(ident, now=15)
            self.assertEqual(service.store.history()[0]["state"], "unchanged")

    def test_invalid_snapshot_settings(self):
        for extra in ({"save_text": True}, {"mode": "json", "save_text": True}, {"email_diff": True},
                      {"mode": "css", "selector": "p", "save_text": True, "email_diff": True},
                      {"save_text": 1}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                validate(config(**extra))

    def test_baseline_unchanged_change_restart_and_mail_absence(self):
        with tempfile.TemporaryDirectory() as temp:
            fixture = Fixture()
            service = Service(context(temp), fixture)
            ident = service.store.save(config(email=True))
            service.check(ident, now=1000)
            self.assertEqual(service.store.history()[0]["state"], "baseline")
            self.assertEqual(service.store.history()[0]["mail"], "")
            service.check(ident, now=1001)
            self.assertEqual(service.store.history()[0]["state"], "unchanged")
            fixture.body = "<p>第二版</p>"
            service.check(ident, now=1002)
            self.assertEqual(service.store.history()[0]["state"], "changed")
            self.assertEqual(service.store.history()[0]["mail"], "unavailable")
            service = Service(context(temp), fixture)
            service.check(ident, now=1003)
            self.assertEqual(service.store.history()[0]["state"], "unchanged")
            self.assertNotIn("第二版", json.dumps(service.status(), ensure_ascii=False))

    def test_failures_preserve_baseline_backoff_then_recover(self):
        with tempfile.TemporaryDirectory() as temp:
            fixture = Fixture()
            service = Service(context(temp), fixture)
            ident = service.store.save(config(enabled=True))
            service.check(ident, now=1000)
            fixture.error = "CSS 区域未找到，原基线保留"
            service.check(ident, now=1001)
            self.assertTrue(service.store.monitors()[0]["baseline"])
            self.assertEqual(service.store.monitors()[0]["next_at"], 1001 + 7200)
            service.check(now=1002)
            self.assertEqual(len(fixture.calls), 2)
            service.check(ident, now=1003)
            self.assertEqual(service.store.monitors()[0]["next_at"], 1003 + 14400)
            fixture.error = ""
            service.check(ident, now=1004)
            self.assertEqual(service.store.history()[0]["state"], "unchanged")
            self.assertEqual(service.store.monitors()[0]["failures"], 0)
            self.assertEqual(service.store.monitors()[0]["error"], "")

    def test_configuration_edit_reset_does_not_send_false_change(self):
        with tempfile.TemporaryDirectory() as temp:
            service = Service(context(temp), Fixture())
            ident = service.store.save(config())
            service.check(ident, now=1000)
            service.store.save(config(name="新名称", interval=30), ident)
            self.assertTrue(service.store.monitors()[0]["baseline"])
            service.store.save(config(url="https://example.com/new"), ident)
            self.assertFalse(service.store.monitors()[0]["baseline"])
            service.check(ident, now=1001)
            self.assertEqual(service.store.history()[0]["state"], "baseline")
            service.store.remove(ident)
            self.assertEqual(service.status()["monitors"], [])
            self.assertEqual(service.status()["history"], [])

    def test_email_success_disabled_uncertain_and_no_replay(self):
        for result in ("sent", "disabled", "exception"):
            with self.subTest(result=result), tempfile.TemporaryDirectory() as temp:
                calls = []
                def mail(subject, content):
                    calls.append(content)
                    if result == "exception":
                        raise TimeoutError("sensitive")
                    return result
                fixture = Fixture()
                service = Service(context(temp, mail), fixture)
                ident = service.store.save(config(email=True))
                service.check(ident, now=1)
                fixture.body = "<p>changed</p>"
                service.check(ident, now=2)
                service.check(ident, now=3)
                self.assertEqual(len(calls), 1)
                self.assertEqual(service.store.history()[1]["mail"], "uncertain" if result == "exception" else result)
                self.assertNotIn("changed", calls[0])

    def test_settings_validation_counts_and_history_retention(self):
        for change in (dict(interval=True), dict(interval=4), dict(enabled=1), dict(mode="browser"),
                       dict(name="\u202ename"), dict(selector="bad"), dict(mode="json", selector="a..b"),
                       dict(mode="css", selector="a > b")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate(config(**change))
        with tempfile.TemporaryDirectory() as temp:
            store = Store(temp)
            for index in range(30):
                store.save(config(name=str(index)))
            with self.assertRaises(ValueError):
                store.save(config())
            ident = store.monitors()[0]["id"]
            with store.connection() as db:
                db.executemany("INSERT INTO history (monitor,at,state,detail) VALUES (?,?,'unchanged','')",
                               [(ident, index) for index in range(1100)])
                store.prune(db)
                self.assertEqual(db.execute("SELECT count(*) FROM history").fetchone()[0], 1000)

    def test_ui_api_validation_crud_and_pending_task_protection(self):
        with tempfile.TemporaryDirectory() as temp:
            service = Service(context(temp), Fixture())
            client = create_app(service).test_client()
            self.assertEqual(client.get("/api/status").status_code, 403)
            auth = headers(client)
            for payload in ([], {}, {"id": [], "config": config()}, {"config": config(url="http://127.0.0.1/")}):
                self.assertEqual(client.post("/api/save", json=payload, headers=auth).status_code, 400)
            self.assertEqual(client.post("/api/save", json={"config": config()}, headers=auth).status_code, 200)
            ident = service.store.monitors()[0]["id"]
            self.assertEqual(client.post("/api/check", json={"id": ident}, headers=auth).status_code, 202)
            with service.update_guard(10) as reason:
                self.assertIn("排队", reason)
                self.assertFalse(service.check(scheduled=True))
                self.assertEqual(service.requested, ident)
            service.check(scheduled=True)
            self.assertIsNone(service.requested)
            self.assertEqual(service.store.history()[0]["state"], "baseline")
            self.assertEqual(client.post("/api/remove", json={"id": ident}, headers=auth).status_code, 200)
            service.stop()

    def test_auto_disabled_thread_stops_without_fetch_and_data_remains(self):
        with tempfile.TemporaryDirectory() as temp:
            fixture = Fixture()
            service = Service(context(temp), fixture)
            service.store.save(config())
            service.start()
            service.wake.set()
            service.stop()
            self.assertEqual(fixture.calls, [])
            self.assertFalse(service.worker.is_alive())
            self.assertEqual(len(Store(temp).monitors()), 1)

    def test_running_task_blocks_changes_and_upgrade_then_stops(self):
        import threading
        with tempfile.TemporaryDirectory() as temp:
            entered, release = threading.Event(), threading.Event()
            fixture = Fixture()
            def fetch(url):
                entered.set()
                release.wait(5)
                return "fixture", "text/plain"
            fixture.fetch = fetch
            service = Service(context(temp), fixture)
            ident = service.store.save(config())
            worker = threading.Thread(target=lambda: service.check(ident))
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                with service.update_guard(10) as reason:
                    self.assertIn("正在执行", reason)
                with self.assertRaises(ModuleError):
                    service.change("remove", None, ident)
                service.quiesce()
            finally:
                release.set()
                worker.join(2)
                service.stop()
            self.assertFalse(worker.is_alive())


if __name__ == "__main__":
    unittest.main()
