import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from test_skland import load_plugin, headers
from monitor_rules import PatternTimeout

load_plugin("feed-subscriptions", "test_feed_plugin")
from test_feed_plugin.feeds import parse, public_url, fetch
from test_feed_plugin.storage import Store, TZ
from test_feed_plugin.service import Service
from test_feed_plugin.app import create_app

BASE = "https://example.com/feed.xml"


def rss(title="新公告", key="1"):
    return f"<rss><channel><item><title>{title}</title><guid>{key}</guid><link>https://example.com/{key}</link></item></channel></rss>".encode()


def config(**extra):
    return dict(name="测试源", url=BASE, words=["公告"], minutes=60, enabled=False, **extra)


class Feeds(unittest.TestCase):
    def test_regex_timeout_preserves_progress_and_retries_the_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            store.save(config())
            store.record(store.feeds()[0], {"old": ("公告", "")}, 10)
            entries = {"slow": ("慢公告", ""), "normal": ("正常公告", "")}

            def accepts(title):
                if title == "慢公告":
                    raise PatternTimeout("timeout")
                return True

            with patch("test_feed_plugin.storage.matcher", return_value=accepts):
                store.record(store.feeds()[0], entries, 20)
            self.assertIn("1 条标题正则匹配超时", store.feeds()[0]["error"])
            self.assertEqual([row["title"] for row in store.records()["entries"]], ["正常公告"])
            store.record(store.feeds()[0], entries, 30)
            self.assertEqual(store.feeds()[0]["error"], "")
            self.assertEqual([row["title"] for row in store.records()["entries"]], ["慢公告", "正常公告"])

    def test_import_export_and_advanced_title_filter(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Service(SimpleNamespace(data=Path(directory), hub=SimpleNamespace(), optional=lambda _: None))
            client = create_app(service).test_client()
            auth = headers(client)
            response = client.post("/api/import", json={"format": "urls", "text": f"{BASE}\n{BASE}"}, headers=auth)
            self.assertEqual((response.json["added"], response.json["skipped"]), (1, 1))
            feed = service.store.feeds()[0]
            self.assertFalse(feed["enabled"])
            opml = client.get("/api/export/opml", headers=auth).get_data(as_text=True)
            response = client.post("/api/import", json={"format": "opml", "text": opml}, headers=auth)
            self.assertEqual((response.json["added"], response.json["skipped"]), (0, 1))
            old = service.store.feeds()
            response = client.post("/api/import", json={
                "format": "urls", "text": "https://example.com/second\nhttp://example.com/third"}, headers=auth)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(service.store.feeds(), old)
            service.store.save(config(id=feed["id"], exclude=["广告"], pattern=r"20\d\d"))
            row = service.store.feeds()[0]
            service.store.record(row, {"base": ("公告 2026", "")}, 100)
            row = service.store.feeds()[0]
            service.store.record(row, {"1": ("公告 2027", ""), "2": ("广告公告 2027", ""),
                                       "3": ("公告未定", "")}, 200)
            self.assertEqual([entry["title"] for entry in service.store.records()["entries"]], ["公告 2027"])

    def test_rss_atom_and_escaped_titles(self):
        self.assertEqual(next(iter(parse(rss("&lt;script&gt;公告"), BASE).values()))[0], "<script>公告")
        atom = b'<feed xmlns="http://www.w3.org/2005/Atom" xml:base="https://example.com/news/"><entry><id>a</id><title>New</title><link href="1"/></entry></feed>'
        self.assertEqual(next(iter(parse(atom, BASE).values()))[1], "https://example.com/news/1")
        for raw in (b"<a/>", b"broken", b'<!DOCTYPE rss [<!ENTITY x "boom">]><rss><channel/></rss>',
                    b"<rss>" + b"<a>" * 50 + b"</a>"*50 + b"</rss>", b"x"*1_000_001):
            with self.subTest(raw=raw[:30]), self.assertRaises(ValueError):
                parse(raw, BASE)

    def test_ssrf_urls_and_dns_rebinding_guard(self):
        for url in ("http://example.com/rss", "https://127.0.0.1/", "https://192.168.5.7/",
                    "https://example.com:8080/", "https://user:pw@example.com/", "https://localhost/",
                    "https://[::1]/", "https://example.com/#x"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                public_url(url)
        with patch("test_feed_plugin.feeds.socket.getaddrinfo", return_value=[(2,1,6,"",("127.0.0.1",443))]):
            with self.assertRaisesRegex(ValueError,"非公网"):
                fetch(BASE)

    def test_baseline_dedupe_filter_digest_and_indeterminate_send(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            def mail(*args):
                calls.append(args)
                raise TimeoutError()
            service = Service(SimpleNamespace(data=Path(directory), optional=lambda _: mail), reader=lambda _: rss())
            ident = service.store.save(config())
            service.queued=ident
            now=int(datetime(2026,12,1,10,tzinfo=TZ).timestamp())
            service.tick(now)
            self.assertEqual(service.store.records()["entries"], [])
            service.reader=lambda _: rss(key="2")
            service.queued=ident
            service.tick(now+60)
            service.queued=ident
            service.tick(now+120)
            self.assertEqual(len(service.store.records()["entries"]),1)
            service.reader=lambda _: rss(title="other",key="3")
            service.queued=ident
            service.tick(now+180)
            self.assertEqual(len(service.store.records()["entries"]),1)
            service.store.email(True)
            at=int(datetime(2026,12,1,20,tzinfo=TZ).timestamp())
            service.tick(at)
            service.tick(at+10)
            self.assertEqual(len(calls),1)
            self.assertEqual(service.store.records()["digests"][0]["mail"],"待核实")
            service.store.remove(ident)
            self.assertEqual(service.store.records()["entries"], [])

    def test_api_editor_save_sync_remove_and_csrf(self):
        with tempfile.TemporaryDirectory() as directory:
            service=Service(SimpleNamespace(data=Path(directory),hub=SimpleNamespace(),optional=lambda _:None), reader=lambda _:rss())
            client=create_app(service).test_client()
            self.assertEqual(client.post("/api/save",json=config()).status_code,403)
            auth=headers(client)
            self.assertEqual(client.get("/").status_code,200)
            self.assertEqual(client.post("/api/save",json=config(),headers=auth).status_code,200)
            ident=service.store.feeds()[0]["id"]
            self.assertEqual(client.post("/api/save",json={**config(),"id":ident,"name":"编辑后"},headers=auth).status_code,200)
            self.assertEqual(client.post("/api/sync",json={"id":ident},headers=auth).status_code,202)
            service.tick()
            self.assertEqual(client.post("/api/remove",json={"id":ident},headers=auth).status_code,200)
            self.assertEqual(service.store.feeds(),[])
