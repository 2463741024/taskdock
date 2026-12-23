import hashlib
import io
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, call, patch

from module_runtime import ModuleError, REPOSITORY
from test_runtime import create_app, plugin_headers
from test_upload import package


class GitHubSourceAndUpload(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = create_app(self.root / "data", self.root / "catalog")
        self.hub = app.extensions["taskdock"]
        self.addCleanup(self.hub.close)
        self.manager = self.hub.manager
        self.client = app.test_client()
        self.headers = plugin_headers(self.client)

    def upload(self, raw):
        response = self.client.post("/api/packages/upload", headers=self.headers,
                                    data={"file": (io.BytesIO(raw), "sample.zip")})
        response.request.input_stream.close()
        return response

    def install_local_record(self, name):
        meta = self.hub.import_package(package(id=name))
        self.hub.install("cache", name, meta["version"], meta["sha256"])
        self.manager.remember_origin(name, "local")

    def test_only_matching_active_github_entries_migrate(self):
        for name in ("sample", "private-only", "retired-example"):
            self.install_local_record(name)
        self.manager.migrate_origins()
        self.assertEqual(set(self.manager.origins().values()), {"local"})
        rows = [dict(id=name, title=name, api=1, version="1.1.0", requires=[], sha256="a" * 64,
                     retired=name == "retired-example") for name in ("sample", "retired-example")]
        with patch.object(self.hub, "github_file", return_value=json.dumps({"modules": rows}).encode()):
            self.manager.refresh()
        self.assertEqual(self.manager.origins(), {"sample": "github", "private-only": "local",
                                                 "retired-example": "local"})
        self.assertEqual([(row["id"], row["source"]) for row in self.manager.updates()], [("sample", "github")])

    def test_failed_refresh_keeps_old_catalog_out_of_automatic_updates(self):
        self.install_local_record("sample")
        row = dict(id="sample", title="sample", api=1, version="1.1.0", requires=[], sha256="a" * 64)
        catalog = json.dumps({"modules": [row]}).encode()
        with patch.object(self.hub, "github_file", side_effect=[catalog, b"invalid", catalog]):
            self.manager.refresh()
            self.assertEqual(len(self.manager.updates()), 1)
            self.manager.refresh()
            self.assertIn("github", self.hub.catalog_errors)
            self.assertTrue(self.hub.remote)
            self.assertEqual(self.manager.updates(), [])
            self.manager.refresh()
            self.assertEqual(len(self.manager.updates()), 1)

    def test_explicit_local_pin_survives_refresh_until_switch_or_removal(self):
        self.install_local_record("sample")
        self.hub.remote = {("sample", "1.0.0"): {"id": "sample"}}
        self.manager.select_origin("sample", "local")
        self.manager.migrate_origins()
        self.assertEqual(self.manager.origins()["sample"], "local")
        self.assertEqual(self.manager.get_value("explicit_local_origins"), ["sample"])
        self.manager.select_origin("sample", "github")
        self.assertEqual(self.manager.get_value("explicit_local_origins"), [])
        self.manager.select_origin("sample", "local")
        self.hub.change("sample", "remove")
        self.assertEqual(self.manager.get_value("explicit_local_origins"), [])

    def test_disabled_github_never_migrates_a_local_origin(self):
        self.install_local_record("sample")
        self.manager.save_source({**self.manager.source("github"), "enabled": False})
        self.hub.remote = {("sample", "1.1.0"): {"id": "sample"}}
        self.manager.migrate_origins()
        self.assertEqual(self.manager.origins()["sample"], "local")

    def test_missing_origin_does_not_bypass_explicit_local_pin(self):
        self.install_local_record("sample")
        self.manager.select_origin("sample", "local")
        meta = self.hub.installed()["sample"]
        self.hub.remote = {("sample", meta["version"]): meta}
        with closing(self.hub.db()) as db, db:
            db.execute("DELETE FROM dock_origins WHERE id='sample'")
        self.manager.migrate_origins()
        self.assertNotIn("sample", self.manager.origins())
        self.assertEqual(self.manager.get_value("explicit_local_origins"), ["sample"])

    def test_refresh_and_status_do_not_open_database_under_hub_lock(self):
        db = self.hub.db

        def unlocked_db():
            self.assertFalse(self.hub.lock._is_owned())
            return db()

        with patch.object(self.hub, "db", side_effect=unlocked_db), \
                patch.object(self.hub, "read_remote_catalog", return_value={}):
            self.manager.refresh()
            self.hub.refresh_remote()
            for endpoint in ("/api/modules", "/api/about"):
                self.assertEqual(self.client.get(endpoint, headers=self.headers).status_code, 200)

    def test_concurrent_success_writes_preserve_both_sources(self):
        extra = self.manager.save_source(dict(name="fixture", repository="test/plugins"))
        start = threading.Barrier(2)
        save = self.manager.set_value

        def serialized_save(key, value):
            self.assertTrue(self.hub.operations._is_owned())
            self.assertFalse(self.hub.lock._is_owned())
            save(key, value)

        def record(ident):
            start.wait(timeout=5)
            self.manager.record_source_success(ident)

        with patch.object(self.manager, "set_value", side_effect=serialized_save), \
                ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(record, ("github", extra["id"])))
        self.assertEqual(set(self.manager.source_last_ok), {"github", extra["id"]})
        self.assertEqual(self.manager.get_value("source_last_ok"), self.manager.source_last_ok)

    def test_github_request_revalidates(self):
        _, headers, _ = self.hub.github_request("catalog.json", "github")
        self.assertEqual(headers["Cache-Control"], "no-cache")

    def test_source_status_distinguishes_checks_from_success_and_recovers(self):
        catalog = b'{"modules":[]}'
        with patch.object(self.hub, "github_file", return_value=catalog), patch("dock_manager.time.time", return_value=100):
            self.manager.refresh()
        status = self.manager.source_status()
        self.assertEqual(status["default_repository"], REPOSITORY)
        self.assertEqual(status["sources"][0]["last_ok_at"], 100)
        self.assertFalse(status["sources"][0]["degraded"])
        with patch.object(self.hub, "github_file", side_effect=ModuleError("GitHub HTTP 503")), \
                patch("dock_manager.time.time", return_value=200):
            self.manager.refresh()
        for endpoint in ("/api/modules", "/api/about"):
            status = self.client.get(endpoint, headers=self.headers).json["source_status"]
            self.assertEqual(status["last_check"], 200)
            source = status["sources"][0]
            self.assertEqual(source["last_ok_at"], 100)
            self.assertTrue(source["degraded"])
            self.assertIn("503", source["error"])
            self.assertNotIn("credential", source)
            self.assertNotIn("token", source)
        with patch.object(self.hub, "github_file", return_value=b"invalid"), self.assertRaises(ModuleError):
            self.hub.refresh_remote()
        self.assertIn("格式错误", self.hub.catalog_errors["github"])
        self.assertEqual(self.manager.get_value("source_last_ok"), {"github": 100})
        with patch.object(self.hub, "github_file", return_value=catalog), patch("dock_manager.time.time", return_value=300):
            self.hub.refresh_remote()
        self.assertFalse(self.manager.source_status()["sources"][0]["degraded"])
        self.assertEqual(self.manager.get_value("source_last_ok"), {"github": 300})
        second = create_app(self.root / "data", self.root / "catalog").extensions["taskdock"]
        self.addCleanup(second.close)
        self.assertEqual(second.manager.source_status()["sources"][0]["last_ok_at"], 300)

    def test_upload_magic_and_numeric_version_relations(self):
        response = self.upload(b"invalid prefix" + package())
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json["error"], "插件包不是有效的 ZIP 文件")
        self.assertEqual(self.hub.cached_versions(), [])
        initial = self.upload(package(version="1.9.0"))
        self.assertEqual(initial.status_code, 201)
        self.assertEqual(initial.json["relation"], "install")
        self.assertIsNone(initial.json["installed_version"])
        meta = initial.json["package"]
        self.hub.install("cache", meta["id"], meta["version"], meta["sha256"])
        for version, relation in (("1.10.0", "upgrade"), ("1.9.0", "reinstall"), ("1.8.0", "downgrade")):
            with self.subTest(version=version):
                result = self.upload(package(version=version)).json
                self.assertEqual(result["installed_version"], "1.9.0")
                self.assertEqual(result["relation"], relation)
                self.assertEqual(result["package"]["version"], version)

    def submit(self, **payload):
        response = self.client.post("/api/modules", headers=self.headers, json={**payload, "background": True})
        self.assertEqual(response.status_code, 202)
        self.hub.installations.thread.join(5)
        job = self.hub.installations.snapshot()
        self.assertEqual(job["id"], response.json["job"])
        self.assertEqual(job["state"], "succeeded", job.get("error"))
        return job["result"]

    def test_prepare_without_origin_prefers_enabled_github(self):
        self.submit(action="install", **self.upload(package()).json["package"])
        with patch.object(self.hub, "repair_package") as repair:
            self.submit(action="prepare", id="upload-example")
            self.assertEqual(repair.call_args.args[1], "github")
            self.manager.save_source({**self.manager.source("github"), "enabled": False})
            self.submit(action="prepare", id="upload-example")
            self.assertEqual(repair.call_args.args[1], "local")

    def test_uploaded_update_stops_only_after_confirmation_then_restores_and_verifies(self):
        name = "upload-example"
        self.submit(action="install", **self.upload(package()).json["package"])
        self.hub.change(name, "start")
        old = self.hub.active[name]
        raw = package(version="1.1.0")
        candidate = self.upload(raw).json["package"]
        calls = Mock()
        with patch.object(self.hub, "change", wraps=self.hub.change) as change, \
                patch.object(self.hub, "install", wraps=self.hub.install) as install:
            calls.attach_mock(change, "change")
            calls.attach_mock(install, "install")
            prompt = self.submit(action="install", **candidate)
            self.assertTrue(prompt["can_stop_update"])
            self.assertEqual(prompt["reason_code"], "missing_update_guard")
            self.assertEqual(prompt["affected"], [name])
            self.assertEqual(calls.mock_calls, [])
            self.assertIs(self.hub.active[name], old)
            result = self.submit(action="install", stop_update=True, confirmation=prompt["confirmation"], **candidate)
            self.assertFalse(result["delayed"])
        digest = hashlib.sha256(raw).hexdigest()
        self.assertEqual(calls.mock_calls, [call.change(name, "stop"),
                                           call.install("cache", name, "1.1.0", digest, prepared=True),
                                           call.change(name, "start")])
        current = self.hub.installed()[name]
        self.assertEqual(current["version"], "1.1.0")
        self.assertEqual(current["sha256"], digest)
        self.assertTrue(current["running"])
        self.assertIsNot(self.hub.active[name], old)
        self.hub.verify_installation(current)
