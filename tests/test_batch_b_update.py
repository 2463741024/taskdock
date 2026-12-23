import tempfile
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

from module_runtime import Addon, ModuleError
from test_runtime import WORKING, create_app, plugin_headers, release


class GroupUpdate(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "sample", "1.0.0", WORKING)
        release(root, "sample", "1.1.0", WORKING)
        for key in ("child", "extra"):
            release(root, key, "1.0.0", WORKING, requires=["sample"])
        app = create_app(root / "data", root)
        self.client = app.test_client()
        self.headers = plugin_headers(self.client)
        self.hub = hub = self.enterContext(closing(app.extensions["taskdock"]))
        for key in ("sample", "child", "extra"):
            hub.install("local", key, "1.0.0")
            if key != "extra":
                hub.change(key, "start")
        self.new = hub.manager.updates()[0]

    def job(self, **options):
        response = self.client.post("/api/modules", headers=self.headers,
                                    json=dict(self.new, action="install", background=True, **options))
        self.assertEqual(response.status_code, 202)
        for _ in range(100):
            job = self.client.get("/api/installations", headers=self.headers).json["job"]
            self.assertEqual(job["id"], response.json["job"])
            if job["state"] not in ("running", "cancelling"):
                return job
            self.hub.installations.thread.join(0.05)
        self.fail("installation did not finish")

    def test_group_prompt_and_commit(self):
        hub = self.hub
        hub.active["child"].update_guard = lambda _: nullcontext("")
        result = self.job()["result"]
        self.assertTrue(result["delayed"])
        self.assertTrue(result["can_stop_update"])
        self.assertEqual(result["reason_code"], "missing_update_guard")
        self.assertEqual(result["affected"], ["child", "sample"])
        self.assertIn("child、sample", result["reason"])
        self.assertEqual(UUID(result["confirmation"]).version, 4)
        events = []
        change, install = hub.change, hub.install

        def record_change(key, action):
            events.append((key, action))
            return change(key, action)

        def record_install(source, key, *args, **kwargs):
            events.append((key, "install"))
            return install(source, key, *args, **kwargs)

        hub.change, hub.install = record_change, record_install
        replay = self.job(stop_update=True, confirmation=result["confirmation"])
        self.assertEqual(replay["state"], "succeeded", replay.get("error"))
        self.assertFalse(replay["result"]["delayed"])
        self.assertEqual(events, [("child", "stop"), ("sample", "stop"), ("sample", "install"),
                                  ("sample", "start"), ("child", "start")])
        self.assertEqual(set(hub.active), {"sample", "child"})
        self.assertEqual(hub.installed()["sample"]["version"], "1.1.0")

    def test_new_dependent_invalidates_and_consumes_confirmation(self):
        hub = self.hub
        options = dict(stop_update=True, confirmation=self.job()["result"]["confirmation"])
        hub.change("extra", "start")
        original = dict(hub.active)
        failed = self.job(**options)
        self.assertEqual(failed["state"], "failed")
        self.assertIn("重新确认", failed["error"])
        self.assertTrue(all(hub.active[k] is v for k, v in original.items()))
        hub.change("extra", "stop")
        self.assertEqual(self.job(**options)["state"], "failed")
        self.assertEqual(hub.installed()["sample"]["version"], "1.0.0")

    def test_missing_child_guard_and_blockers(self):
        hub = self.hub
        hub.active["sample"].update_guard = lambda _: nullcontext("")
        result = self.job()["result"]
        self.assertEqual(result["affected"], ["child", "sample"])
        hub.manager.remember_origin("sample", "cache")
        self.assertEqual(self.job(stop_update=True, confirmation=result["confirmation"])["state"], "failed")
        hub.active["sample"].update_guard = lambda _: nullcontext("忙碌")
        self.assertNotIn("confirmation", self.job()["result"])
        hub.active["sample"].update_guard = lambda _: nullcontext("")
        hub.active["observer"] = Addon(update_guard_targets=("sample",))
        self.assertNotIn("confirmation", self.job()["result"])

    def test_failed_child_stop_releases_unattempted_target(self):
        hub = self.hub
        grant = self.job()["result"]["confirmation"]
        hub.active["child"].stop = Mock(side_effect=ModuleError("停止失败"))
        self.assertEqual(self.job(stop_update=True, confirmation=grant)["state"], "failed")
        self.assertEqual(hub.stopping, {"child"})
        self.assertEqual(hub.installed()["sample"]["version"], "1.0.0")
        hub.active["child"].stop = None


class BackgroundUpdate(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = create_app(root / "data", root)
        self.client = app.test_client()
        self.headers = plugin_headers(self.client)
        self.hub = hub = self.enterContext(closing(app.extensions["taskdock"]))
        old = dict(id="sample", title="sample", api=1, requires=[], version="1.0.0", sha256="a"*64)
        self.new = dict(old, source="local", version="1.1.0", sha256="b"*64)
        hub.active["sample"] = Addon()
        hub.installed = Mock(return_value={"sample": old})
        hub.catalog = Mock(return_value=[self.new])
        hub.resolve_package = Mock(return_value=self.new)
        hub.stage_package = Mock()
        hub.manager.remember_origin("sample", "local")
        hub.manager._commit_update = Mock(return_value=dict(delayed=False))

    def post(self, **options):
        return self.client.post("/api/modules", headers=self.headers,
                                json=dict(self.new, action="install", **options))

    def job(self, **options):
        response = self.post(background=True, **options)
        self.assertEqual(response.status_code, 202)
        self.hub.installations.thread.join(3)
        return self.hub.installations.snapshot()

    def test_first_install_rechecks_selection_after_reservation(self):
        installed = self.hub.installed.return_value
        for background in (False, True):
            self.hub.installed.side_effect = [{}, installed]
            if background:
                self.assertEqual(self.job()["state"], "failed")
            else:
                response = self.post()
                self.assertEqual(response.status_code, 400)
                self.assertIn("已安装", str(response.json))
            self.hub.stage_package.assert_not_called()
            self.hub.manager._commit_update.assert_not_called()
        self.hub.installed.side_effect = [{}, {"sample": self.new}]
        self.hub.verify_installation = Mock()
        self.assertEqual(self.post().status_code, 200)
        self.hub.verify_installation.assert_called_once()

    def test_background_replay_and_retry(self):
        result = self.job()["result"]
        self.assertEqual(result["reason_code"], "missing_update_guard")
        options = dict(stop_update=True, confirmation=result["confirmation"])
        self.assertFalse(self.job(**options)["result"]["delayed"])
        replay = self.job(**options)
        self.assertEqual(replay["state"], "failed")
        self.assertNotIn("stop_update", replay["request"])
        self.assertNotIn("confirmation", replay["request"])
        self.assertTrue(self.job()["result"]["delayed"])
        self.hub.manager._commit_update.assert_called_once()

    def test_sync_strict_and_automatic(self):
        for value in (1, "true", None, True):
            self.assertEqual(self.post(stop_update=value).status_code, 400)
        self.assertNotIn("confirmation", self.hub.manager.update(self.new, automatic=True))
        self.assertNotIn("confirmation", self.hub.manager.update(self.new, interactive=False))
        result = self.post().json
        self.assertFalse(self.post(stop_update=True, confirmation=result["confirmation"]).json["delayed"])
