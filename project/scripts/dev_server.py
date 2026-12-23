"""Run an isolated local UI preview without production credentials or tasks."""
import argparse
from contextlib import contextmanager
import io
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import create_app
from module_runtime import version_tuple


class DemoEvents:
    def __init__(self):
        self.now = int(time.time())
        self.extra = False

    def respond(self, request):
        path = request.url.path
        if path.endswith("getAnnList"):
            rows = [{"ann_id": 1, "title": "「风之旅」限时活动"},
                    {"ann_id": 2, "title": "「远行诗篇」活动"},
                    {"ann_id": 4, "title": "「版本旅程」活动"},
                    {"ann_id": 5, "title": "「长久之约」活动"},
                    {"ann_id": 6, "title": "「跨版本旅程」活动"}]
            if self.extra:
                rows.append({"ann_id": 3, "title": "新活动 <img src=x onerror=alert(1)>"})
            data = {"list": [{"type_id": 1, "list": rows}]}
        elif path.endswith("getAnnContent"):
            def date(offset):
                return datetime.fromtimestamp(self.now + offset, timezone(timedelta(hours=8))).strftime("%Y/%m/%d %H:%M")
            data = {"list": [
                {"ann_id": 1, "content": "〓活动时间〓" + date(-3600) + " ~ " + date(172800)},
                {"ann_id": 2, "content": "〓活动时间〓" + date(86400) + " ~ " + date(259200)},
                {"ann_id": 4, "content": "<p>〓活动时间〓</p><p>7.2版本期间持续开放</p>"},
                {"ann_id": 5, "content": "开放时间：7.0版本更新后永久开放"},
                {"ann_id": 6, "content": "活动持续时间：7.2版本更新后至7.x版本结束前"},
            ]}
        elif path.endswith("getNewsList"):
            data = {"list": [{"post": {"post_id": "99", "subject": "「星光旅途」网页活动",
                                       "created_at": self.now, "content": ""}}]}
        else:
            return httpx.Response(403)
        return httpx.Response(200, json={"retcode": 0, "data": data})


class DemoNewModules:
    def __init__(self):
        self.revision = 0

    def respond(self, request):
        path = request.url.path
        if path.endswith("grant"):
            return httpx.Response(200, json={"status": 0, "data": {"code": "demo-code"}})
        if path.endswith("generate_cred_by_code"):
            data = {"cred": "demo-cred", "token": "demo-signing-key"}
        elif path.endswith("auth/refresh"):
            data = {"token": "demo-signing-key"}
        elif path.endswith("teenager"):
            data = {"teenager": {"userId": "100001"}}
        elif path.endswith("binding"):
            data = {"list": [
                {"appCode": "arknights", "bindingList": [{"uid": "10001", "channelMasterId": "1", "nickName": "演示博士"}]},
                {"appCode": "endfield", "bindingList": [{"roles": [{"roleId": "20002", "serverId": "1", "nickname": "演示管理员"}]}]}]}
        elif path.endswith("attendance"):
            data = ({"awardIds": [{"id": "7"}], "resourceInfoMap": {"7": {"name": "折金票", "count": 3}}}
                    if "/endfield/" in path else {"awards": [{"resource": {"name": "合成玉"}, "count": 100}]})
        else:
            return httpx.Response(403)
        return httpx.Response(200, json={"code": 0, "data": data})

    def fetch(self, url):
        self.revision += 1
        return f'<main id="news"><p class="title">演示公告 {self.revision}</p></main>', "text/html"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--demo-account", action="store_true")
    parser.add_argument("--demo-events", action="store_true")
    parser.add_argument("--demo-new-modules", action="store_true")
    parser.add_argument("--demo-upgrade", action="store_true")
    parser.add_argument("--demo-game-updates", action="store_true")
    args = parser.parse_args()
    if args.demo_upgrade and not (args.demo and args.demo_new_modules):
        parser.error("--demo-upgrade requires --demo --demo-new-modules")
    if args.demo_account and not args.demo:
        parser.error("--demo-account requires --demo")
    if args.demo_events and not args.demo:
        parser.error("--demo-events requires --demo")
    if args.demo_new_modules and (not args.demo or args.demo_events):
        parser.error("--demo-new-modules requires --demo and cannot combine with --demo-events")
    if args.demo_game_updates and not args.demo:
        parser.error("--demo-game-updates requires --demo")
    fixture = DemoEvents() if args.demo_events else None
    if args.demo_new_modules:
        fixture = DemoNewModules()
    transport = httpx.MockTransport(fixture.respond) if fixture else None
    with tempfile.TemporaryDirectory(prefix="taskdock-preview-") as data:
        app = create_app(data, ROOT / "catalog", background=False, transport=transport, local_maintenance=True)
        hub = app.extensions["taskdock"]
        app.extensions["dock_manager"].save_settings({"check": False, "startup_check": False})
        if args.demo:
            sdk = hub.active["automation-workspace"].exports
            store = sdk["store"]
            store.save_settings({**store.settings(), "auto_sign": False, "auto_redeem": False})
            for name in ("miyoushe-account", "miyoushe-sign", "genshin-redeem", "ai-checkin", "mail-delivery"):
                rows = [row for row in hub.catalog() if row["id"] == name and row["source"] == "local"]
                latest = max(rows, key=lambda row: version_tuple(row["version"]))
                hub.install("local", name, latest["version"], latest["sha256"])
                hub.change(name, "start")
            if args.demo_account:
                hub.active["miyoushe-account"].exports["save_account"](
                    {"uid": "10000", "source": "cookie", "roles": []})
            if args.demo_events:
                rows = [row for row in hub.catalog()
                        if row["id"] == "genshin-events" and row["source"] == "local"]
                latest = max(rows, key=lambda row: version_tuple(row["version"]))
                hub.install("local", "genshin-events", latest["version"], latest["sha256"])
                hub.change("genshin-events", "start")
                service = hub.active["genshin-events"].wsgi.extensions["genshin_events"]
                service.store.save_settings({**service.store.settings(), "auto_sync": False})
                service.sync(force=True)
                fixture.extra = True
            if args.demo_new_modules:
                hub.webpage_fetcher = fixture
                for name in ("skland-account", "skland-sign", "webpage-monitor"):
                    archive = io.BytesIO()
                    folder = ROOT / "modules_src" / name
                    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as package:
                        for source in sorted(folder.rglob("*")):
                            if source.is_file() and source.suffix in (".py", ".json", ".html", ".css", ".js"):
                                package.writestr(source.relative_to(folder).as_posix(), source.read_bytes())
                    meta = hub.import_package(archive.getvalue())
                    hub.install("cache", name, meta["version"], meta["sha256"])
                    hub.change(name, "start")
            if args.demo_upgrade:
                @contextmanager
                def demo_connect():
                    class Client:
                        def roles(self, account):
                            return [("hk4e_cn", "cn_gf01", "123456789")]
                    yield Client()
                hub.active["miyoushe-account"].exports["save_account"](
                    {"uid": "10000", "source": "cookie", "roles": []})
                hub.active["miyoushe-account"].exports["save_account_note"]("10000", "演示主号")
                hub.active["miyoushe-account"].exports["connect"] = demo_connect
                for name in ("genshin-notes", "feed-subscriptions"):
                    rows = [row for row in hub.catalog() if row["id"] == name and row["source"] == "local"]
                    latest = max(rows, key=lambda row: version_tuple(row["version"]))
                    hub.install("local", name, latest["version"], latest["sha256"])
                    hub.change(name, "start")
                notes = hub.active["genshin-notes"].wsgi.extensions["genshin_notes"]
                notes.reader = lambda *args: (180, 200, 9600)
                feed_service = hub.active["feed-subscriptions"].wsgi.extensions["feed_subscriptions"]
                counter = [0]
                def read_demo_feed(url):
                    counter[0] += 1
                    n = counter[0]
                    return (f'<rss><channel><item><guid>{n}</guid><title>原神公告 {n}</title>'
                            f'<link>https://example.com/news/{n}</link></item></channel></rss>').encode()
                feed_service.reader = read_demo_feed
            if args.demo_game_updates:
                rows = [row for row in hub.catalog() if row["id"] == "game-updates" and row["source"] == "local"]
                latest = max(rows, key=lambda row: version_tuple(row["version"]))
                hub.install("local", "game-updates", latest["version"], latest["sha256"])
                hub.change("game-updates", "start")
                updates = hub.active["game-updates"].wsgi.extensions["game_updates"]
                now = int(time.time())
                class DemoUpdates:
                    def fetch(self, game):
                        return [dict(id=game + ":8.0", game=game, version="8.0",
                                     title="8.0版本更新说明", start=now + 60 * 3600,
                                     evidence="演示维护时间", official_id="1", published=now,
                                     url="https://ys.mihoyo.com/main/news",
                                     body="演示公告：更新维护时间已确认。")], ""
                updates.client = DemoUpdates()
        try:
            app.run(host="127.0.0.1", port=args.port, threaded=True, use_reloader=False)
        finally:
            hub.close()


if __name__ == "__main__":
    main()
