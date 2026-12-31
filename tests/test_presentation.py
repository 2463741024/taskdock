import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import plugin_environment
from module_runtime import FRAMEWORK_VERSION, Hub
from test_runtime import ROOT, WORKING, create_app, plugin_headers, release


class PresentationTests(unittest.TestCase):
    def test_ui_navigation_rank_and_sign_overview_contract(self):
        static = ROOT / "static"
        modules = {p.stem: p.read_text(encoding="utf-8") for p in (static / "console").glob("*.js")}
        app_source = "\n".join([(static / "app.js").read_text(encoding="utf-8"), *modules.values()])
        metadata = modules["metadata"]
        rank_start = metadata.index("const MODULE_RANK = Object.freeze({")
        rank_end = metadata.index("});", rank_start)
        rank_source = metadata[rank_start:rank_end]
        ordered = (
            "miyoushe-account", "automation-workspace", "miyoushe-sign",
            "genshin-redeem", "starrail-codes", "game-updates",
            "genshin-events", "genshin-notes",
            "skland-account", "skland-sign", "ai-checkin", "mail-delivery",
        )
        positions = [rank_source.index(f'"{name}":') for name in ordered]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn("miyoushe-captcha", app_source)
        self.assertIn('"starrail-codes": "miyoushe"', metadata)
        self.assertNotIn("const sorted = [...tiles].sort", app_source)
        self.assertIn(
            "group.append(label, customLabel, address, fallbackLabel, check);",
            modules["settings"],
        )

        home = (ROOT / "templates/index.html").read_text(encoding="utf-8")
        self.assertNotIn('data-route="stats"', home)
        self.assertIn('data-route="ai" hidden><i data-lucide="sparkles"></i>AI 签到工具', home)

        workbench = (ROOT / "modules_src/automation-workspace/templates/index.html").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("<h2>立即执行</h2>", workbench)
        sign_card = workbench.split(
            '<section data-page="sign" data-workbench-view="daily" class="page-overview" hidden>',
            1,
        )[1].split("</section>", 1)[0]
        self.assertIn('data-job="sign"', sign_card)
        self.assertIn('id="sign-accounts"', sign_card)

        for module, title in (
            ("ai-checkin", "AI 签到工具"),
            ("miyoushe-captcha", "米游社人机验证"),
        ):
            meta = json.loads(
                (ROOT / "modules_src" / module / "module.json").read_text(encoding="utf-8")
            )
            self.assertEqual(meta["title"], title)

    def test_poll_and_manual_check_each_use_one_catalog(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("first", "second"):
            for version in ("1.0.0", "1.0.1"):
                release(root, name, version, WORKING)
        app = create_app(root / "data", root)
        hub = app.extensions["taskdock"]
        self.addCleanup(hub.close)
        for name in ("first", "second"):
            hub.install("local", name, "1.0.0")
        client = app.test_client()
        headers = plugin_headers(client)
        with patch.object(hub, "catalog", wraps=hub.catalog) as catalog, \
                patch.object(hub, "cached_versions", wraps=hub.cached_versions) as versions, \
                patch.object(app.extensions["dock_manager"], "refresh"):
            poll = client.get("/api/modules", headers=headers)
            catalog.assert_called_once_with()
            versions.assert_called_once_with()
            self.assertEqual(len(poll.json["updates"]), 2)
            manual = client.post("/api/updates", headers=headers, json={"action": "check"})
            self.assertEqual(manual.json["updates"], poll.json["updates"])
            self.assertEqual((catalog.call_count, versions.call_count), (2, 2))

    def test_conditional_poll_tracks_lifecycle_and_rechecks_assets(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        digest = hashlib.sha256(b"model").hexdigest()
        (root / "assets").mkdir()
        (root / "assets" / digest).write_bytes(b"model")
        runtime = dict(assets=[dict(name="model.bin", size=5, sha256=digest)])
        release(root, "sample", "1.0.0", WORKING, runtime=runtime)
        app = create_app(root / "data", root)
        hub, manager = app.extensions["taskdock"], app.extensions["dock_manager"]
        self.addCleanup(hub.close)
        client = app.test_client()
        headers = plugin_headers(client)

        def changed():
            response = client.get("/api/modules", headers=headers)
            self.assertEqual(response.status_code, 200)
            headers["If-None-Match"] = response.headers["ETag"]
            return response.json

        changed()
        hub.install("local", "sample", "1.0.0")
        with patch.object(plugin_environment, "_asset_ready", wraps=plugin_environment._asset_ready) as check:
            self.assertTrue(changed()["installed"][0]["environment_ready"])
            cached = client.get("/api/modules", headers=headers)
            self.assertEqual((cached.status_code, cached.data), (304, b""))
            self.assertEqual(check.call_count, 1)
        hub.change("sample", "start")
        self.assertTrue(changed()["installed"][0]["active"])
        hub.track_call("sample", hub.active["sample"], lambda: None, "check")()
        self.assertEqual(changed()["installed"][0]["last_run"]["operation"], "check")
        hub.change("sample", "stop")
        self.assertFalse(changed()["installed"][0]["active"])
        manager.remember_origin("sample", "bundled")
        self.assertEqual(changed()["origins"]["sample"], "bundled")
        meta = hub.installed()["sample"]
        manager.queue_update(meta, "pending")
        self.assertTrue(changed()["pending"])
        path = hub.environments.directory(meta) / "assets/model.bin"
        path.unlink()
        self.assertFalse(changed()["installed"][0]["environment_ready"])
        path.write_bytes(b"model")
        self.assertTrue(changed()["installed"][0]["environment_ready"])
        path.write_bytes(b"truncated")
        self.assertFalse(changed()["installed"][0]["environment_ready"])

    def test_module_polling_uses_etag_and_refreshes_after_state_change(self):
        with tempfile.TemporaryDirectory() as data:
            app = create_app(data, ROOT / "catalog")
            hub = app.extensions["taskdock"]
            self.addCleanup(hub.close)
            client = app.test_client()
            headers = plugin_headers(client)
            first = client.get("/api/modules", headers=headers)
            cached = {**headers, "If-None-Match": first.headers["ETag"]}
            unchanged = client.get("/api/modules", headers=cached)
            self.assertEqual(unchanged.status_code, 304)
            self.assertEqual(unchanged.data, b"")
            hub.catalog_errors["local"] = "fixture"
            changed = client.get("/api/modules", headers=cached)
            self.assertEqual(changed.status_code, 200)
            self.assertTrue(changed.json["degraded"])
            self.assertNotEqual(changed.headers["ETag"], first.headers["ETag"])

    def test_releases_are_framework_notes_not_plugin_events(self):
        with tempfile.TemporaryDirectory() as data:
            app = create_app(data, ROOT / "catalog", background=False, bootstrap=False)
            hub = app.extensions["taskdock"]
            try:
                app.extensions["dock_manager"].event("sample", "停止", "plugin-only-event")
                client = app.test_client()
                result = client.get("/api/about", headers=plugin_headers(client)).json
                self.assertEqual(result["releases"][0]["version"], FRAMEWORK_VERSION)
                self.assertTrue(all(row["changes"] for row in result["releases"]))
                self.assertNotIn("plugin-only-event", str(result["releases"]))
            finally:
                hub.close()

    def test_last_business_call_persists_and_polling_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", '''
from module_runtime import Addon
def create(context):
    def check(fail=False):
        if fail:
            raise ValueError("private error must not be stored")
    return Addon(exports={"check": check, "call": lambda command: None,
                          "status": lambda: None, "masked": lambda: None})
''')
            hub = Hub(root / "data", root)
            try:
                hub.install("local", "sample", "1.0.0")
                hub.change("sample", "start")
                api = hub.active["sample"].exports
                api["status"]()
                api["masked"]()
                self.assertEqual(hub.last_runs(), {})
                api["check"]()
                completed = hub.last_runs()["sample"]
                self.assertEqual(completed["status"], "调用完成")
                api["call"]("status")
                self.assertEqual(hub.last_runs()["sample"], completed)
                with self.assertRaises(ValueError):
                    api["check"](True)
                self.assertEqual(hub.last_runs()["sample"]["status"], "调用异常")
                self.assertNotIn("private", str(hub.last_runs()))
                hub.change("sample", "stop")
                self.assertEqual(hub.last_runs()["sample"]["status"], "调用异常")
            finally:
                hub.close()
            reopened = Hub(root / "data", root)
            try:
                self.assertEqual(reopened.last_runs()["sample"]["status"], "调用异常")
            finally:
                reopened.close()
