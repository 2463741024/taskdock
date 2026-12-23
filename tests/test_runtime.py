import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

import plugin_environment
from app import create_app as framework_app
from module_runtime import Addon, Context, Hub, ModuleError, REPOSITORY, package_path, version_tuple
from scripts import build_catalog


from tests import PROJECT as ROOT


def create_app(*args, **kwargs):
    kwargs.setdefault("local_maintenance", not kwargs.get("lan_host"))
    kwargs.setdefault("background", False)
    kwargs.setdefault("bootstrap", False)
    return framework_app(*args, **kwargs)


def release(root, name, version, code, *, requires=(), constraints=None, extra=None, files=None, runtime=None,
            schedule=None):
    index = root / "catalog.json"
    modules = json.loads(index.read_text())["modules"] if index.exists() else []
    metadata = {"id": name, "version": version, "title": name, "api": 1, "requires": list(requires)}
    if runtime:
        metadata["runtime"] = runtime
    if constraints:
        metadata["requires_versions"] = constraints
    if schedule:
        metadata["schedule"] = schedule
    path = root / package_path(metadata)
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("module.json", json.dumps(metadata))
        archive.writestr("__init__.py", code)
        if extra:
            archive.writestr(extra, "ignored")
        for filename, content in (files or {}).items():
            archive.writestr(filename, content)
    modules.append(dict(metadata, sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
    index.write_text(json.dumps({"modules": modules}))
    return path


WORKING = """
from flask import Flask
from module_runtime import Addon
def create(context):
    context.data.joinpath('kept').touch()
    app = Flask(__name__)
    app.add_url_rule('/', view_func=lambda: 'version one')
    return Addon(wsgi=app)
"""
BROKEN = "def create(context):\n    raise RuntimeError('broken')\n"


def plugin_headers(client):
    with client.get("/plugins") as home:
        token = re.search(rb'name="taskdock-token" content="([^"]+)"', home.data)[1].decode()
    return {"X-TaskDock-Token": token}


class BatchBLockOrder(unittest.TestCase):
    def test_stale_records_never_open_database(self):
        addon, marker = object(), object()
        hub = SimpleNamespace(lock=threading.RLock(), active={"x": addon}, _latest_call={"x": marker})
        for instance, completion in [(object(), marker), (addon, object())]:
            Hub._record_call(hub, "x", instance, completion, 1, "ok", "run")

    def test_lock_held_from_connect_through_commit(self):
        from unittest.mock import MagicMock
        addon, marker = object(), object()
        db = MagicMock()
        hub = SimpleNamespace(lock=threading.Lock(), active={"x": addon}, _latest_call={"x": marker})
        def check(*args):
            self.assertTrue(hub.lock.locked())
        db.__exit__.side_effect = check
        hub.db = lambda: check() or db
        Hub._record_call(hub, "x", addon, marker, 1, "ok", "run")
        self.assertFalse(hub.lock.locked())
        self.assertEqual([c.args[0] for c in db.execute.call_args_list[:2]],
                         ["PRAGMA busy_timeout=0", "BEGIN IMMEDIATE"])


@patch.dict("module_runtime.MINIMUM_START_VERSIONS", clear=True)
class Modules(unittest.TestCase):
    def test_warm_status_never_authorizes_install_update_prepare_or_start(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        digest = hashlib.sha256(b"model").hexdigest()
        (root / "assets").mkdir()
        (root / "assets" / digest).write_bytes(b"model")
        runtime = dict(assets=[dict(name="model.bin", size=5, sha256=digest)])
        release(root, "sample", "1.0.0", WORKING, runtime=runtime)
        app = create_app(root / "data", root)
        hub = self.enterContext(closing(app.extensions["taskdock"]))
        manager = app.extensions["dock_manager"]
        hub.install("local", "sample", "1.0.0")
        meta = hub.installed()["sample"]
        env = hub.environments
        path = env.directory(meta) / "assets/model.bin"
        for operation in (lambda: hub.install("local", "sample", "1.0.0"),
                          lambda: manager.update(dict(meta, source="local")),
                          lambda: env.prepare(meta, "local"),
                          lambda: hub.repair_package(meta, "local"),
                          lambda: hub.change("sample", "start")):
            self.assertTrue(env.ready_for_status(meta))
            with patch.object(plugin_environment, "_asset_ready", wraps=plugin_environment._asset_ready) as check:
                operation()
                check.assert_called_once()
        hub.deactivate("sample")
        self.assertTrue(env.ready_for_status(meta))
        stamp = path.stat().st_mtime_ns
        path.write_bytes(b"wrong")
        os.utime(path, ns=(stamp, stamp))
        hub.start_saved()
        self.assertNotIn("sample", hub.active)
        self.assertFalse(env.ready_for_status(meta))
        with self.assertRaisesRegex(ModuleError, "环境"):
            hub.install("local", "sample", "1.0.0")
        with self.assertRaisesRegex(ModuleError, "环境"):
            manager.update(dict(meta, source="local"))

    def test_explicit_repair_only_replaces_stopped_tree_from_verified_bytes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "repair", "1.0.0", WORKING)
        with closing(Hub(root / "data", root)) as hub:
            hub.install("local", "repair", "1.0.0")
            meta = hub.installed()["repair"]
            hub.change("repair", "start")
            folder = hub.location(meta)
            (folder / "__pycache__").mkdir()
            (folder / "__pycache__/extra.pyc").touch()
            with self.assertRaises(ModuleError):
                hub.repair_package(meta, "local")
            hub.change("repair", "stop")
            with self.assertRaises(ModuleError):
                hub.change("repair", "start")
            hub.repair_package(meta, "local")
            self.assertFalse((folder / "__pycache__").exists())
            self.assertNotIn("repair", hub.active)
            hub.change("repair", "start")

    def test_migration_rejects_missing_bridge_before_skipping(self):
        from scripts.migrate_plugin_data import migrate
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "ai-checkin", "1.0.0", WORKING, files={"bridge.mjs": "// old"})
        with closing(Hub(root / "data", root)) as hub:
            hub.install("local", "ai-checkin", "1.0.0")
            (hub.location(hub.installed()["ai-checkin"]) / "bridge.mjs").unlink()
            with self.assertRaises(ModuleError):
                migrate(hub)

    def test_run_record_failure_releases_call_without_disclosing_error(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with closing(Hub(root / "data", root)) as hub:
            hub.active["example"] = addon = Addon()
            send = hub.track_call("example", addon, lambda: "sent", "send")
            with patch.object(hub, "db", side_effect=ValueError("sensitive")), self.assertLogs(level="WARNING") as logs:
                self.assertEqual(send(), "sent")
            self.assertNotIn("sensitive", str(logs.output))
            self.assertNotIn("example", hub.calls)

    def test_cached_plugin_tamper_rejected_on_restart(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        marker = root / "entry-ran"
        code = f"from pathlib import Path\nPath({str(marker)!r}).touch()\n" + WORKING
        for name in ("damaged", "healthy"):
            release(root, name, "1.0.0", code if name == "damaged" else WORKING)
        with closing(Hub(root / "data", root)) as hub:
            for name in ("damaged", "healthy"):
                hub.install("local", name, "1.0.0")
                hub.change(name, "start")
            self.assertTrue(marker.exists())
            marker.unlink()
            path = hub.location(hub.installed()["damaged"]) / "__init__.py"
            path.write_bytes(path.read_bytes().replace(b"version one", b"version two"))
        with closing(Hub(root / "data", root)) as hub, patch.object(
                hub, "github_file", side_effect=AssertionError("offline")):
            hub.start_saved()
            self.assertFalse(marker.exists())
            self.assertEqual(set(hub.active), {"healthy"})
            self.assertFalse(hub.installed()["damaged"]["running"])
            self.assertIn("damaged", hub.errors)

    def test_cached_tree_revalidated_for_stage_commit_install_and_migration(self):
        from scripts.migrate_plugin_data import migrate
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        name = "mail-delivery"
        release(root, name, "1.0.0", WORKING, files={"part.py": "value = 1\n"})
        hub = Hub(root / "data", root)
        self.addCleanup(hub.close)
        hub.install("local", name, "1.0.0")
        meta = hub.installed()[name]
        package = hub.location(meta)
        (package / "part.py").unlink()
        for operation in (lambda: hub.stage_package(meta, "local"),
                          lambda: hub.install("local", name, "1.0.0"),
                          lambda: hub._commit_package("local", name, "1.0.0", meta),
                          lambda: migrate(hub)):
            with self.subTest(operation=operation), self.assertRaises(ModuleError):
                operation()

    def test_cached_original_backfill_requires_full_digest_and_is_offline(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = release(root, "sample", "1.0.0", WORKING)
        hub = Hub(root / "data", root)
        self.addCleanup(hub.close)
        hub.install("local", "sample", "1.0.0")
        meta = hub.installed()["sample"]
        archive = hub.location(meta).parent / "archives" / (meta["sha256"] + ".zip")
        self.assertEqual(archive.read_bytes(), path.read_bytes())
        archive.unlink()
        with patch.object(hub, "github_file", side_effect=AssertionError("offline")):
            hub.change("sample", "start")
            hub.change("sample", "stop")
            self.assertEqual(archive.read_bytes(), path.read_bytes())
            path.write_bytes(b"different")
            archive.write_bytes(b"different")
            with self.assertRaises(ModuleError):
                hub.change("sample", "start")
            archive.unlink()
            with self.assertRaisesRegex(ModuleError, "重新导入"):
                hub.change("sample", "start")

    def test_plugin_import_never_uses_unverified_bytecode_or_late_source(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "lazy", "1.0.0", """
from module_runtime import Addon
def create(context):
    def read():
        from .part import value
        return value
    return Addon(exports={"read":read})
""", files={"part.py": "value=1"})
        hub = Hub(root / "data", root)
        self.addCleanup(hub.close)
        hub.install("local", "lazy", "1.0.0")
        folder = hub.location(hub.installed()["lazy"])
        with patch.object(sys, "dont_write_bytecode", False):
            hub.change("lazy", "start")
            (folder / "part.py").write_bytes(b"value=2")
            self.assertEqual(hub.active["lazy"].exports["read"](), 1)
            self.assertFalse((folder / "__pycache__").exists())
        hub.change("lazy", "stop")
        (folder / "part.py").write_bytes(b"value=1")
        (folder / "__pycache__").mkdir(exist_ok=True)
        (folder / "__pycache__/entry.pyc").touch()
        with self.assertRaises(ModuleError):
            hub.change("lazy", "start")

    def test_fetch_asset_rejects_destination_outside_environment(self):
        from plugin_environment import EnvironmentError
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        hub = Hub(root / "data", root)
        self.addCleanup(hub.close)
        digest = hashlib.sha256(b"abc").hexdigest()
        (root / "assets").mkdir()
        (root / "assets" / digest).write_bytes(b"abc")
        with self.assertRaises(EnvironmentError):
            hub.fetch_asset(dict(sha256=digest, size=3), root / "outside", "local")
        self.assertFalse((root / "outside").exists())

    def test_package_hardlink_and_token_reparse_are_not_trusted(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "sample", "1.0.0", WORKING)
        hub = Hub(root / "data", root)
        self.addCleanup(hub.close)
        hub.install("local", "sample", "1.0.0")
        entry = hub.location(hub.installed()["sample"]) / "__init__.py"
        os.link(entry, root / "linked.py")
        with self.assertRaises(ModuleError):
            hub.change("sample", "start")
        token = hub.token_file
        token.touch()
        original = os.lstat

        def reparse(path, *args, **kwargs):
            info = original(path, *args, **kwargs)
            if Path(path) == token:
                return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400, st_nlink=1)
            return info

        with patch("os.lstat", side_effect=reparse):
            with self.assertRaises(ModuleError):
                hub.save_token("")
            with self.assertRaises(ModuleError):
                hub.github_request("catalog.json", "github")
        self.assertEqual(token.stat().st_size, 0)

    def test_restore_disables_cyclic_modules_and_leaves_unrelated_plugin_running(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        hub = Hub(root / "data", root)
        self.addCleanup(hub.close)
        for name in ("alpha", "beta", "other"):
            release(root, name, "1.0.0", WORKING)
        hub.refresh_local()
        for name in ("alpha", "beta", "other"):
            hub.install("local", name, "1.0.0")
        with closing(hub.db()) as db, db:
            for name, requires in (("alpha", ["beta"]), ("beta", ["alpha"]), ("other", [])):
                raw = db.execute("SELECT manifest FROM modules WHERE id=?", (name,)).fetchone()[0]
                db.execute("UPDATE modules SET running=1, manifest=? WHERE id=?",
                           (json.dumps({**json.loads(raw), "requires": requires}), name))
        hub.start_saved()
        self.assertEqual(set(hub.active), {"other"})
        self.assertFalse(hub.installed()["alpha"]["running"])
        self.assertFalse(hub.installed()["beta"]["running"])
        self.assertIn("循环依赖", hub.errors["alpha"])

    def test_uninstall_reinstall_retains_plugin_data_but_clears_host_summary(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "sample", "1.0.0", WORKING)
        hub = Hub(root / "data", root)
        self.addCleanup(hub.close)
        hub.install("local", "sample", "1.0.0")
        hub.change("sample", "start")
        stored = hub.root / "data" / "sample" / "fixture.txt"
        stored.write_text("synthetic business record", encoding="utf-8")
        with closing(hub.db()) as db, db:
            db.execute("INSERT INTO module_last_run VALUES ('sample', 1, 'ok', 'run')")
        hub.change("sample", "remove")
        hub.install("local", "sample", "1.0.0")
        self.assertNotIn("sample", hub.last_runs())
        self.assertEqual(stored.read_text(encoding="utf-8"), "synthetic business record")

    def test_stop_timeout_blocks_new_work_and_allows_stop_retry(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "sample", "1.0.0", WORKING)
        hub = Hub(root / "data", root)
        self.addCleanup(hub.close)
        hub.install("local", "sample", "1.0.0")
        hub.change("sample", "start")
        with patch.object(hub.idle, "wait_for", return_value=False):
            with self.assertRaisesRegex(ModuleError, "重试停止"):
                hub.change("sample", "stop")
        self.assertIsNone(hub.running_addon("sample"))
        self.assertTrue(hub.installed()["sample"]["running"])
        hub.change("sample", "stop")
        self.assertFalse(hub.installed()["sample"]["running"])
    def test_rollback_reload_dependencies_and_preserve_data(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", WORKING)
            release(root, "sample", "2.0.0", BROKEN)
            release(root, "submodule", "1.0.0", WORKING, requires=("sample",))
            hub = Hub(root / "data", root)
            with self.assertRaisesRegex(ModuleError, "安装依赖"):
                hub.install("local", "submodule", "1.0.0")
            hub.install("local", "sample", "1.0.0")
            hub.change("sample", "start")
            with self.assertRaisesRegex(ModuleError, "启动失败"):
                hub.install("local", "sample", "2.0.0")
            self.assertEqual(hub.installed()["sample"]["version"], "1.0.0")
            self.assertIn("sample", hub.active)
            hub.close()

            hub = Hub(root / "data", root)
            hub.start_saved()
            hub.install("local", "submodule", "1.0.0")
            hub.change("submodule", "start")
            with self.assertRaisesRegex(ModuleError, "停止依赖"):
                hub.change("sample", "stop")
            with self.assertRaisesRegex(ModuleError, "卸载依赖"):
                hub.change("sample", "remove")
            hub.change("submodule", "remove")
            hub.change("sample", "remove")
            self.assertTrue((root / "data/data/sample/kept").is_file())
            self.assertEqual(hub.installed(), {})

    def test_remote_catalog_integrity_and_zip_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = release(root, "sample", "1.0.0", WORKING)
            release(root, "bad-path", "1.0.0", WORKING, extra="../escape.py")
            hits = []

            def upstream(request):
                self.assertEqual(request.url.host, "api.github.com")
                self.assertTrue(request.url.path.startswith(f"/repos/{REPOSITORY}/contents/"))
                self.assertEqual(request.headers["Authorization"], "Bearer fake_test_token")
                path = request.url.path.split("/contents/")[1]
                hits.append(path)
                return httpx.Response(200, content=(root / path).read_bytes())

            hub = Hub(root / "data", root / "empty", transport=httpx.MockTransport(upstream))
            hub.save_token("fake_test_token")
            self.assertNotIn(b"fake_test_token", hub.token_file.read_bytes())
            hub.refresh_remote()
            initial = package.read_bytes()
            package.write_bytes(initial + b"tamper")
            with self.assertRaisesRegex(ModuleError, "SHA-256"):
                hub.install("github", "sample", "1.0.0")
            package.write_bytes(initial)
            with self.assertRaisesRegex(ModuleError, "非法路径"):
                hub.install("github", "bad-path", "1.0.0")
            self.assertFalse((root / "escape.py").exists())
            hub.install("github", "sample", "1.0.0")
            self.assertIn("packages/sample/1.0.0.zip", hits)

    def test_framework_empty_then_workbench_routes(self):
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(temp, ROOT / "catalog")
            hub = app.extensions["taskdock"]
            try:
                client = app.test_client()
                home = client.get("/plugins")
                self.assertEqual(home.status_code, 200)
                self.assertIn(b"TaskDock", home.data)
                token = re.search(rb'name="taskdock-token" content="([^"]+)"', home.data)[1].decode()
                self.assertEqual(client.get("/api/modules").status_code, 403)
                headers = {"X-TaskDock-Token": token}
                status = client.get("/api/modules", headers=headers).json
                self.assertEqual(status["installed"], [])
                latest = {}
                for item in sorted(status["catalog"], key=lambda value: version_tuple(value["version"])):
                    if not item.get("retired"):
                        latest[item["id"]] = item
                self.assertEqual(set(latest), {
                    "automation-workspace", "miyoushe-account", "miyoushe-sign",
                    "genshin-redeem", "ai-checkin", "mail-delivery", "miyoushe-captcha",
                    "genshin-events", "skland-account", "skland-sign", "webpage-monitor",
                    "genshin-notes", "feed-subscriptions", "game-updates", "ai-summarizer",
                    "service-monitor", "starrail-codes", "codex-reset-watch"})
                self.assertEqual(latest["automation-workspace"]["version"], "1.4.19")
                self.assertEqual(latest["miyoushe-sign"]["version"], "1.3.10")
                self.assertEqual(latest["miyoushe-captcha"]["version"], "1.1.7")
                self.assertEqual(latest["genshin-notes"]["version"], "1.1.6")
                self.assertEqual(latest["codex-reset-watch"]["version"], "1.0.0")
                self.assertIn("description", latest["miyoushe-captcha"])
                for item in sorted(latest.values(), key=lambda value: bool(value["requires"])):
                    idx = item["id"]
                    if idx in {"miyoushe-captcha", "genshin-events", "codex-reset-watch"}:
                        continue  # Dedicated tests isolate inference runtimes and public-source polling.
                    response = client.post("/api/modules", headers=headers, json={
                        "action": "install", "id": idx, "version": item["version"], "source": "local",
                    })
                    self.assertEqual(response.status_code, 200, (idx, response.json))
                for item in sorted(latest.values(), key=lambda value: bool(value["requires"])):
                    idx = item["id"]
                    if idx in {"miyoushe-captcha", "genshin-events", "codex-reset-watch"}:
                        continue
                    self.assertEqual(client.post("/api/modules", headers=headers, json={
                        "action": "start", "id": idx,
                    }).status_code, 200)
                with client.get("/m/automation-workspace/") as workspace:
                    self.assertIn(b"/m/automation-workspace/static/app.js", workspace.data)
                    token = re.search(rb'name="local-token" content="([^"]+)"', workspace.data)[1].decode()
                with client.get("/m/automation-workspace/api/status") as expired:
                    self.assertEqual(expired.status_code, 403)
                    self.assertEqual(expired.json["code"], "plugin_session_expired")
                with client.get("/m/automation-workspace/api/status", headers={"X-Local-Token": token}) as response:
                    self.assertTrue(response.json["features"]["miyoushe-sign"])
                    self.assertTrue(response.json["features"]["genshin-redeem"])
                    self.assertNotIn("code-discovery", response.json["features"])
                    before = response.json["settings"]
                hub.active["miyoushe-account"].exports["save_account"]({
                    "uid": "10000", "source": "cookie",
                    "roles": [["hk4e_cn", "cn_gf01", "12341746"]],
                    "stoken": "synthetic-private-value",
                })
                public = client.get("/m/automation-workspace/api/status",
                                    headers={"X-Local-Token": token}).json["accounts"][0]
                self.assertEqual(public["roles"], [{"game": "原神", "region": "cn_gf01", "tail": "1746"}])
                self.assertEqual(set(public), {"uid", "source", "note", "roles"})
                endpoint = "/m/automation-workspace/api/settings"
                auth = {"X-Local-Token": token}
                self.assertEqual(client.post(endpoint, headers=auth,
                    json={"scan_minutes": 45, "scan_at": "18:30", "auto_redeem": False,
                          "github_codes": True}).status_code, 200)
                self.assertEqual(client.post(endpoint, headers=auth,
                    json={"sign_at": "10:15", "sign_jitter_minutes": 15,
                          "auto_sign": False, "timezone": "Asia/Taipei"}).status_code, 200)
                saved = client.get("/m/automation-workspace/api/status", headers=auth).json["settings"]
                self.assertEqual(saved["scan_minutes"], 45)
                self.assertEqual(saved["scan_at"], "18:30")
                self.assertTrue(saved["github_codes"])
                self.assertEqual(saved["sign_at"], "10:15")
                scan = hub.active["genshin-redeem"].exports["scan_schedule_config_v1"]()
                sign = hub.active["miyoushe-sign"].exports["sign_schedule_config_v1"]()
                self.assertEqual(scan["scan_at"], "18:30")
                self.assertEqual(sign["sign_at"], "10:15")
                self.assertEqual(sign["timezone"], "Asia/Taipei")
                self.assertEqual(scan["timezone"], "Asia/Taipei")
                for invalid in ({}, {"unknown": True}, {"sign_at": "25:00"}, {"scan_minutes": 1},
                                {"scan_at": "24:00"}, {"scan_at": "09:00:00"}, {"scan_at": None}):
                    self.assertEqual(client.post(endpoint, headers=auth, json=invalid).status_code, 400)
                self.assertEqual(client.post(endpoint, headers=auth, json=before).status_code, 200)
            finally:
                hub.close()

    def test_lan_setup_port_and_login_protect_framework_and_workbench(self):
        with tempfile.TemporaryDirectory() as temp:
            host = "http://192.168.5.7:8081"
            lan = {"base_url": host, "environ_overrides": {"SERVER_PORT": "8080"}}
            setup = {"base_url": "http://127.0.0.1:8082",
                     "environ_overrides": {"SERVER_PORT": "8082", "REMOTE_ADDR": "127.0.0.1"}}
            app = create_app(temp, ROOT / "catalog", lan_host="192.168.5.7", allow_setup=True)
            hub = app.extensions["taskdock"]
            client = app.test_client()
            mount = "/m/automation-workspace/"
            example = "test-only-passphrase"

            def csrf(response):
                return re.search(rb'name="csrf"\s+value="([^"]+)"', response.data)[1].decode()

            try:
                hub.install("local", "automation-workspace", "1.0.4")
                hub.change("automation-workspace", "start")
                self.assertEqual(client.get("/health", **lan).status_code, 200)
                self.assertEqual(client.get("/access/setup", **lan).status_code, 404)
                self.assertEqual(client.get("/access/setup", base_url="http://127.0.0.1:8082",
                                            environ_overrides={"SERVER_PORT": "8080"}).status_code, 404)
                self.assertEqual(client.get("/access/login", **lan).status_code, 503)
                self.assertEqual(client.get("/api/modules", **lan).json["code"], "password_required")
                self.assertEqual(client.get(mount + "api/status", **lan).status_code, 503)
                token = csrf(client.get("/access/setup", **setup))
                self.assertEqual(client.post("/access/setup", data={"csrf": token, "password": example,
                                            "confirm": example}, **setup).status_code, 302)
                self.assertEqual(client.get("/access/setup", **setup).status_code, 302)
                access = Path(temp) / "lan-password.hash"
                self.assertNotIn(example, access.read_text(encoding="utf-8"))
                token = csrf(client.get("/access/login", **lan))
                self.assertEqual(client.post("/access/login", data={"csrf": token,
                                            "password": "wrong-test-passphrase"}, **lan).status_code, 401)
                self.assertEqual(client.post("/access/login", data={"csrf": token,
                                            "password": example}, **lan).status_code, 302)
                page = client.get("/plugins", **lan)
                self.assertEqual(page.status_code, 200)
                api_token = re.search(rb'name="taskdock-token" content="([^"]+)"', page.data)[1].decode()
                self.assertEqual(client.get("/api/modules", headers={"X-TaskDock-Token": api_token},
                                            **lan).status_code, 200)
                with client.get(mount, **lan) as workspace:
                    self.assertEqual(workspace.status_code, 200)
                self.assertEqual(client.get("/plugins", base_url="http://example.test").status_code, 400)
                self.assertIn(b'id="password-form"', page.data)
                endpoint = "/api/access/password"
                new_password = "replacement-test-passphrase"
                payload = dict(current_password=example, new_password=new_password,
                               confirm_password=new_password)
                headers = {"X-TaskDock-Token": api_token}
                original_hash = access.read_text(encoding="utf-8")
                self.assertEqual(client.post(endpoint, json=payload, **lan).status_code, 403)
                for invalid, status in [
                    (None, 400),
                    (dict(payload, current_password=[]), 400),
                    (dict(payload, current_password="wrong-test-passphrase"), 401),
                    (dict(payload, new_password="short", confirm_password="short"), 400),
                    (dict(payload, new_password="x" * 129, confirm_password="x" * 129), 400),
                    (dict(payload, confirm_password="different-test-passphrase"), 400),
                    (dict(payload, new_password=example, confirm_password=example), 400),
                ]:
                    self.assertEqual(client.post(endpoint, headers=headers, json=invalid,
                                                 **lan).status_code, status)
                    self.assertEqual(access.read_text(encoding="utf-8"), original_hash)
                with patch("lan_access.os.replace", side_effect=OSError("test write failure")):
                    self.assertEqual(client.post(endpoint, headers=headers, json=payload,
                                                 **lan).status_code, 503)
                self.assertEqual(access.read_text(encoding="utf-8"), original_hash)
                other = app.test_client()
                other_csrf = csrf(other.get("/access/login", **lan))
                self.assertEqual(other.post("/access/login", data={"csrf": other_csrf,
                                 "password": example}, **lan).status_code, 302)
                other_headers = {"X-TaskDock-Token": re.search(
                    rb'name="taskdock-token" content="([^"]+)"',
                    other.get("/plugins", **lan).data)[1].decode()}
                changed = client.post(endpoint, headers=headers, json=payload, **lan)
                self.assertEqual(changed.status_code, 200)
                self.assertEqual(changed.json, {"ok": True})
                self.assertNotEqual(access.read_text(encoding="utf-8"), original_hash)
                self.assertNotIn(new_password, access.read_text(encoding="utf-8"))
                self.assertEqual(client.get("/api/modules", headers=headers, **lan).status_code, 200)
                self.assertEqual(other.get("/api/modules", headers=other_headers, **lan).status_code, 401)
                self.assertEqual(other.get(mount + "api/status", **lan).status_code, 401)
                self.assertEqual(other.get("/plugins", **lan).status_code, 302)
                self.assertEqual(other.get("/access/login", **lan).status_code, 200)
                self.assertEqual(client.post("/access/logout", data={"csrf": csrf(page)}, **lan).status_code, 302)
                self.assertEqual(client.get("/api/modules", **lan).status_code, 401)
                self.assertEqual(client.post(endpoint, headers=headers, json=payload, **lan).status_code, 401)
                token = csrf(client.get("/access/login", **lan))
                self.assertEqual(client.post("/access/login", data={"csrf": token,
                                            "password": example}, **lan).status_code, 401)
                self.assertEqual(client.post("/access/login", data={"csrf": token,
                                            "password": new_password}, **lan).status_code, 302)
                client.get("/", **lan)
                with client.session_transaction(base_url=host) as signed_in:
                    headers = {"X-TaskDock-Token": signed_in["token"]}
                wrong = dict(payload, current_password="wrong-test-passphrase")
                for _ in range(8):
                    self.assertEqual(client.post(endpoint, headers=headers, json=wrong,
                                                 **lan).status_code, 401)
                self.assertEqual(client.post(endpoint, headers=headers,
                                             json=dict(payload, current_password=new_password),
                                             **lan).status_code, 429)
            finally:
                hub.close()

    def test_daily_sign_jitter_waits_for_stable_due_time_and_preserves_legacy_settings(self):
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(temp, ROOT / "catalog")
            hub = app.extensions["taskdock"]
            prefix = "/m/automation-workspace/"
            client = app.test_client()
            try:
                hub.install("local", "automation-workspace", "1.0.4")
                hub.change("automation-workspace", "start")
                addon = hub.active["automation-workspace"]
                store, tasks = addon.wsgi.extensions["workspace"]
                with client.get(prefix) as response:
                    token = re.search(rb'name="local-token" content="([^"]+)"', response.data)[1].decode()
                headers = {"X-Local-Token": token}
                settings = store.settings()
                self.assertEqual(settings["sign_jitter_minutes"], 30)
                self.assertEqual(client.post(prefix + "api/settings", headers=headers,
                    json=dict(settings, sign_jitter_minutes=31)).status_code, 400)
                self.assertEqual(client.post(prefix + "api/settings", headers=headers,
                    json=dict(settings, sign_jitter_minutes=17)).status_code, 200)
                legacy = dict(settings)
                legacy.pop("sign_jitter_minutes")
                self.assertEqual(client.post(prefix + "api/settings", headers=headers, json=legacy).status_code, 200)
                self.assertEqual(store.settings()["sign_jitter_minutes"], 17)
                with store.connection() as db:
                    payload = db.execute("SELECT value FROM settings WHERE key='schedule'").fetchone()[0]
                self.assertNotIn("sign_jitter_minutes", json.loads(payload))

                day = date(2026, 11, 27)
                baseline = tasks.sign_due(dict(settings, sign_jitter_minutes=0), day)
                self.assertEqual((baseline.hour, baseline.minute, baseline.second), (9, 30, 0))
                due = tasks.sign_due(settings, day)
                self.assertGreaterEqual(due, baseline)
                self.assertLessEqual(due, baseline + timedelta(minutes=30))
                reopened = type(tasks)(type(store)(store.path.parent), None, None)
                self.assertEqual(reopened.sign_due(settings, day), due)
                self.assertEqual(tasks.sign_due(dict(settings, sign_at="23:59"), day).date(), day)
                with client.get(prefix + "api/status", headers=headers) as response:
                    self.assertRegex(response.json["sign_scheduled_at"], r"^09:(?:[3-4]\d):[0-5]\d$")

                checks = []
                addons = {"miyoushe-account": {"active": True},
                          "miyoushe-sign": {"check": lambda _tasks, value, **_: checks.append(value)}}
                virtual_store = SimpleNamespace(device=store.device, settings=lambda: settings,
                                                accounts=lambda: [{"uid": "123"}])
                simulated = type(tasks)(virtual_store, None, addons.get)
                simulated.launch = lambda job: (job(), True)[1]
                task_module = sys.modules[type(tasks).__module__]

                def tick(moment):
                    class Clock(datetime):
                        @classmethod
                        def now(cls, tz=None):
                            return moment

                    stop = threading.Event()
                    with patch.object(task_module, "datetime", Clock):
                        simulated.schedule(SimpleNamespace(is_set=stop.is_set, wait=lambda _: stop.set()))

                tick(due - timedelta(seconds=1))
                self.assertEqual(checks, [])
                tick(due)
                self.assertEqual(checks, [day.isoformat()])
            finally:
                hub.close()

    def test_genshin_scan_saves_public_codes_and_redeems_without_consuming_other_games(self):
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(temp, ROOT / "catalog")
            hub = app.extensions["taskdock"]
            client = app.test_client()
            framework_headers = plugin_headers(client)

            def install(name, version, status=200):
                response = client.post("/api/modules", headers=framework_headers, json={
                    "action": "install", "source": "local", "id": name, "version": version,
                })
                self.assertEqual(response.status_code, status, response.json)

            def start(name):
                response = client.post("/api/modules", headers=framework_headers, json={"action": "start", "id": name})
                self.assertEqual(response.status_code, 200, response.json)

            try:
                install("automation-workspace", "1.0.1")
                install("genshin-redeem", "1.0.0", status=400)
                install("automation-workspace", "1.0.2")
                start("automation-workspace")
                addon = hub.active["automation-workspace"]
                store, tasks = addon.wsgi.extensions["workspace"]
                api = addon.exports["api"]
                store.save_settings(dict(store.settings(), auto_redeem=False, auto_sign=False, github_codes=True))
                now = int(time.time())
                genshin, other = "hk4e_cn", "hkrpg_cn"
                account = {"uid": "10000", "source": "cookie"}
                role = (genshin, "cn_gf01", "20000")
                store.stage_code_update({genshin: [api.CollectedCode("OLDGENSHIN", "miyoushe")],
                                         other: [api.CollectedCode("OTHERGAME", "miyoushe")]}, now)
                existing_batch = store.pending_code_updates()[0][0]
                store.set_redeemed(account, role, "OLDGENSHIN", 0)
                official, attempts = [], []

                class Upstream:
                    def live_codes(self, game, ref):
                        official.append(game.name)
                        return [api.CollectedCode("NEWGENSHIN", "miyoushe", ref + 3600)]

                    def genshin_feed_codes(self, _):
                        raise api.APIError("GitHub 补充码表", "模拟断线")

                    def roles(self, _):
                        return [role, (other, "prod_gf_cn", "30000")]

                    def redeem(self, entered_account, entered_role, code):
                        attempts.append((entered_account["uid"], entered_role, code))
                        return -2003 if code == "MANUALCODE" else 0

                @contextmanager
                def mock_connect():
                    yield Upstream()

                tasks.connect = mock_connect
                install("genshin-redeem", "1.0.0")
                start("genshin-redeem")
                namespace = sys.modules[hub.namespaces["genshin-redeem"]]
                namespace.time = SimpleNamespace(sleep=lambda _: None)
                mount = "/m/automation-workspace/"
                with client.get(mount) as page:
                    token = re.search(rb'name="local-token" content="([^"]+)"', page.data)[1].decode()
                headers = {"X-Local-Token": token}

                def run(path, payload):
                    with client.post(mount + path, headers=headers, json=payload) as response:
                        self.assertEqual(response.status_code, 202, response.json)
                    self.assertTrue(tasks.lock.acquire(timeout=3))
                    tasks.lock.release()

                run("api/tasks", {"job": "scan"})
                self.assertEqual(official, ["原神"])
                self.assertEqual(attempts, [])
                self.assertEqual(len(store.pending_code_updates(genshin)), 2)
                self.assertTrue(any(row[1] == "NEWGENSHIN" and row[2] == "miyoushe" for row in store.saved_codes()))
                self.assertTrue(any("模拟断线" in message for _, message in store.recent()))
                store.save_account(account)
                install("miyoushe-account", "1.0.0")
                start("miyoushe-account")
                run("api/tasks", {"job": "scan"})
                run("api/tasks", {"job": "scan"})
                self.assertEqual(attempts, [(account["uid"], role, "NEWGENSHIN")])
                self.assertEqual(store.pending_code_updates(), [(existing_batch, {other: ["OTHERGAME"]})])
                self.assertTrue(any(row[1] == "OTHERGAME" for row in store.saved_codes()))

                reports = []
                while entry := store.claim_code_mail(now):
                    batch, report = entry
                    reports.append(report)
                    store.finish_code_mail(batch)
                self.assertEqual(len(reports), 2)
                self.assertTrue(any("OLDGENSHIN" in report and "已有记录" in report for report in reports))
                self.assertTrue(any("NEWGENSHIN" in report and "兑换成功" in report for report in reports))
                self.assertTrue(all("OTHERGAME" not in report for report in reports))

                with client.post(mount + "api/redeem", headers=headers, json={
                    "uid": account["uid"], "biz": other, "codes": "MANUALCODE",
                }) as response:
                    self.assertEqual(response.status_code, 400)
                run("api/redeem", {"uid": account["uid"], "codes": "MANUALCODE"})
                self.assertEqual(attempts[-1], (account["uid"], role, "MANUALCODE"))
                self.assertTrue(any("无效的兑换码" in message for _, message in store.recent()))
            finally:
                hub.close()

    def test_verification_contract_retries_once_with_game_proof_only(self):
        source = ROOT / "modules_src" / "miyoushe-account" / "miyoushe.py"
        spec = importlib.util.spec_from_file_location("checkin_test_client", source)
        api = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = api
        spec.loader.exec_module(api)
        calls = []
        calls_to_provider = []

        def upstream(request):
            calls.append(request)
            if len(calls) == 1:
                return httpx.Response(200, json={"retcode": 1034,
                    "data": {"gt": "test-gt", "challenge": "server", "private": "excluded"}})
            return httpx.Response(200, json={"retcode": 0, "data": {"success": 1}})

        def provider(value):
            calls_to_provider.append(value)
            return {"challenge": "checked", "validate": "test", "Cookie": "ignored"}

        with httpx.Client(transport=httpx.MockTransport(upstream)) as http:
            client = api.Client({}, http)
            args = ("test", "https://bbs-api.miyoushe.com/synthetic", {"Cookie": "test-cookie"}, "{}")
            result = client.sign_request(*args, verify=provider, kind="game", game="hk4e_cn")
            self.assertEqual(result["retcode"], 0)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[-1].headers["Cookie"], "test-cookie")
            self.assertEqual(calls[-1].headers["x-rpc-challenge"], "checked")
            self.assertEqual(calls[-1].headers["x-rpc-validate"], "test")
            self.assertEqual(calls[-1].headers["x-rpc-seccode"], "test|jordan")
            self.assertTrue(calls[-1].headers["DS"])
            self.assertEqual(calls_to_provider, [
                {"api": 1, "kind": "game", "game": "hk4e_cn", "gt": "test-gt", "challenge": "server"}
            ])
            client.sign_request(*args, verify=lambda _: {"challenge": "bad\r\nvalue"},
                                kind="community", game="bbs_cn")
            self.assertGreaterEqual(len(calls), 3)

    def test_community_verification_refreshes_and_submits_challenge(self):
        source = ROOT / "modules_src" / "miyoushe-account" / "miyoushe.py"
        spec = importlib.util.spec_from_file_location("checkin_test_community", source)
        api = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = api
        spec.loader.exec_module(api)
        calls = []
        provider_input = []

        def upstream(request):
            calls.append(request)
            path = request.url.path
            if path.endswith("/apihub/app/api/signIn"):
                if sum(item.url.path.endswith("/apihub/app/api/signIn") for item in calls) == 1:
                    return httpx.Response(200, json={"retcode": 1034, "data": {}})
                return httpx.Response(200, json={"retcode": 0, "data": {"success": 1}})
            if path.endswith("/misc/api/createVerification"):
                self.assertEqual(request.url.params["is_high"], "true")
                return httpx.Response(200, json={
                    "retcode": 0, "data": {"gt": "community-gt", "challenge": "community-challenge"},
                })
            if path.endswith("/misc/api/verifyVerification"):
                body = json.loads(request.content)
                self.assertEqual(body, {
                    "geetest_challenge": "solved-challenge",
                    "geetest_seccode": "solved-validate|jordan",
                    "geetest_validate": "solved-validate",
                })
                return httpx.Response(200, json={"retcode": 0, "data": {"challenge": "verified-challenge"}})
            self.fail(f"unexpected request {path}")

        def provider(value):
            provider_input.append(value)
            return {"challenge": "solved-challenge", "validate": "solved-validate"}

        headers = {"Cookie": "test-cookie", "DS": "old"}
        with httpx.Client(transport=httpx.MockTransport(upstream)) as http:
            client = api.Client({}, http)
            result = client.sign_request(
                "米游币打卡", "https://bbs-api.miyoushe.com/apihub/app/api/signIn",
                headers, "{}", verify=provider, kind="community", game="bbs_cn",
            )
        self.assertEqual(result["retcode"], 0)
        self.assertEqual(provider_input, [{
            "api": 1, "kind": "community", "game": "bbs_cn",
            "gt": "community-gt", "challenge": "community-challenge",
        }])
        self.assertEqual(calls[-1].headers["Cookie"], "test-cookie")
        self.assertEqual(calls[-1].headers["x-rpc-challenge"], "verified-challenge")
        self.assertNotIn("x-rpc-validate", calls[-1].headers)
        self.assertNotIn("x-rpc-seccode", calls[-1].headers)
        self.assertNotEqual(calls[-1].headers["DS"], "old")

    def test_conflicting_verification_capabilities_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            hub = Hub(temp, temp)
            key = "miyoushe.sign-verification.v1"
            provider = Addon(capabilities={key: lambda challenge: None})
            hub.active.update(a=provider, b=provider)
            with self.assertRaisesRegex(ModuleError, "多个提供者"):
                Context(Path(temp), Path(temp), hub, ()).optional(key)

    def test_captcha_plugin_records_sanitized_success_and_opens_circuit(self):
        source = ROOT / "modules_src/miyoushe-captcha/service.py"
        spec = importlib.util.spec_from_file_location("captcha_plugin_test", source)
        api = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = api
        spec.loader.exec_module(api)

        class Engine:
            endpoint = "http://captcha.test"
            token = "engine-secret"

            def __init__(self, directory):
                self.model_dir = directory

            def auth_headers(self):
                return {
                    "Authorization": f"Bearer {self.token}",
                    "Accept": "application/json",
                }

            def running(self):
                return True

            def stop(self):
                return None

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = api.Store(root / "data")
            engine = Engine(root)
            solver = api.Solver(store, engine)
            real_client = httpx.AsyncClient
            seen = []

            def success_client(*_args, **kwargs):
                def upstream(request):
                    seen.append(request)
                    return httpx.Response(200, json={
                        "ok": True,
                        "proof": {
                            "challenge": "solved-challenge",
                            "validate": "solved-validate",
                        },
                    })

                return real_client(
                    transport=httpx.MockTransport(upstream),
                    timeout=kwargs.get("timeout"),
                )

            with patch.object(api.httpx, "AsyncClient", success_client):
                proof = solver.solve({
                    "api": 1, "kind": "game", "game": "hk4e_cn",
                    "gt": "challenge-id", "challenge": "challenge-value",
                })
            self.assertEqual(proof, {
                "challenge": "solved-challenge",
                "validate": "solved-validate",
            })
            self.assertEqual(seen[0].headers["Authorization"], "Bearer engine-secret")
            state_text = (root / "data/state.json").read_text(encoding="utf-8")
            self.assertNotIn("solved-validate", state_text)
            self.assertNotIn("challenge-value", state_text)

            calls = []

            def failed_client(*_args, **kwargs):
                def upstream(request):
                    calls.append(request)
                    return httpx.Response(503, json={"ok": False})

                return real_client(transport=httpx.MockTransport(upstream),
                                   timeout=kwargs.get("timeout"))

            with patch.object(api.httpx, "AsyncClient", failed_client):
                for _ in range(3):
                    with self.assertRaises(api.SolveError):
                        solver.solve({
                            "api": 1, "kind": "community", "game": "bbs_cn",
                            "gt": "challenge-id", "challenge": "challenge-value",
                        })
                with self.assertRaisesRegex(api.SolveError, "熔断"):
                    solver.solve({
                        "api": 1, "kind": "community", "game": "bbs_cn",
                        "gt": "challenge-id", "challenge": "challenge-value",
                    })
            self.assertEqual(len(calls), 3)

    def test_captcha_engine_process_starts_only_on_plugin_activation(self):
        source = ROOT / "modules_src/miyoushe-captcha/service.py"
        spec = importlib.util.spec_from_file_location("captcha_process_test", source)
        api = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = api
        spec.loader.exec_module(api)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            engine_dir = root / "engine"
            model_dir = root / "models"
            engine_dir.mkdir()
            model_dir.mkdir()
            (engine_dir / "main.py").write_text("""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
import os

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"ok": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *_args):
        pass

HTTPServer(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()
""", encoding="utf-8")
            engine = api.EngineProcess(engine_dir, model_dir, 90, 4)
            with patch.object(api, "RUNTIME", sys.executable), \
                    patch.object(engine, "_wait_ready", return_value=True):
                engine.start(90, 4)
                try:
                    self.assertTrue(engine.running())
                finally:
                    engine.stop()
            self.assertFalse(engine.running())

    def test_offline_cache_rollback_after_restart_with_broken_local_catalog(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", WORKING)
            release(root, "sample", "2.0.0", WORKING.replace("version one", "version two"))
            local = root / "local"
            local.mkdir()
            (local / "catalog.json").write_text("{", encoding="utf-8")
            hits = []

            def upstream(request):
                path = request.url.path.split("/contents/")[1]
                hits.append(path)
                return httpx.Response(200, content=(root / path).read_bytes())

            hub = Hub(root / "data", local, transport=httpx.MockTransport(upstream))
            hub.refresh_remote()
            hub.install("github", "sample", "1.0.0")
            hub.change("sample", "start")
            hub.install("github", "sample", "2.0.0")
            hub.close()
            online_hits = len(hits)

            def offline(request):
                hits.append(request.url.path)
                raise httpx.ConnectError("offline", request=request)

            app = create_app(root / "data", local, transport=httpx.MockTransport(offline))
            restarted = app.extensions["taskdock"]
            client = app.test_client()
            headers = plugin_headers(client)
            try:
                with client.get("/m/sample/") as page:
                    self.assertEqual(page.data, b"version two")
                self.assertTrue(client.get("/health").json["degraded"])
                status = client.get("/api/modules", headers=headers).json
                self.assertIn("local", status["catalog_errors"])
                old = next(row for row in status["catalog"]
                           if row["source"] == "cache" and row["version"] == "1.0.0")
                response = client.post("/api/modules", headers=headers, json={
                    "action": "install", "source": "cache", "id": "sample", "version": "1.0.0",
                    "sha256": old["sha256"],
                })
                self.assertEqual(response.status_code, 200, response.json)
                self.assertTrue(response.json["delayed"])
                restarted.change("sample", "stop")
                response = client.post("/api/modules", headers=headers, json={
                    "action": "install", "source": "cache", "id": "sample", "version": "1.0.0",
                    "sha256": old["sha256"],
                })
                self.assertEqual(response.status_code, 200, response.json)
                restarted.change("sample", "start")
                with client.get("/m/sample/") as page:
                    self.assertEqual(page.data, b"version one")
                self.assertEqual(len(hits), online_hits)
                (local / "catalog.json").write_text('{"modules":[]}', encoding="utf-8")
                response = client.post("/api/modules", headers=headers, json={"action": "refresh-local"})
                self.assertEqual(response.status_code, 200)
                self.assertFalse(client.get("/health").json["degraded"])
            finally:
                restarted.close()

    def test_dependency_bounds_apply_to_new_install_and_switch(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.2.0", WORKING)
            release(root, "sample", "1.10.0", WORKING)
            release(root, "sample", "2.0.0", WORKING)
            release(root, "consumer", "1.0.0", WORKING, requires=("sample",),
                    constraints={"sample": {"min": "1.3.0", "max": "2.0.0"}})
            hub = Hub(root / "data", root)
            try:
                hub.install("local", "sample", "1.2.0")
                with self.assertRaisesRegex(ModuleError, "1.3.0"):
                    hub.install("local", "consumer", "1.0.0")
                hub.install("local", "sample", "1.10.0")
                hub.install("local", "consumer", "1.0.0")
                with self.assertRaisesRegex(ModuleError, "2.0.0"):
                    hub.install("local", "sample", "2.0.0")
                with self.assertRaisesRegex(ModuleError, "1.3.0"):
                    hub.install("cache", "sample", "1.2.0")
                self.assertEqual(hub.installed()["sample"]["version"], "1.10.0")
            finally:
                hub.close()

    def test_stop_resets_submodule_state(self):
        code = """
from module_runtime import Addon
from . import helper
def create(context):
    helper.count += 1
    return Addon(exports={"count": helper.count})
"""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", code, files={"helper.py": "count = 0\n"})
            hub = Hub(root / "data", root)
            try:
                hub.install("local", "sample", "1.0.0")
                for _ in range(2):
                    hub.change("sample", "start")
                    self.assertEqual(hub.active["sample"].exports["count"], 1)
                    namespace = hub.namespaces["sample"]
                    hub.change("sample", "stop")
                    self.assertNotIn(namespace + ".helper", sys.modules)
            finally:
                hub.close()

    def test_workbench_stop_drains_active_job_and_status_remains_responsive(self):
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(temp, ROOT / "catalog")
            hub = app.extensions["taskdock"]
            begin, finish = threading.Event(), threading.Event()
            failures = []
            stopper = None

            def work():
                begin.set()
                finish.wait(5)

            def stop():
                try:
                    hub.change("automation-workspace", "stop")
                except Exception as exc:
                    failures.append(exc)

            try:
                hub.install("local", "automation-workspace", "1.0.1")
                hub.change("automation-workspace", "start")
                _, tasks = hub.active["automation-workspace"].wsgi.extensions["workspace"]
                self.assertTrue(tasks.launch(work))
                self.assertTrue(begin.wait(2))
                stopper = threading.Thread(target=stop)
                stopper.start()
                self.assertTrue(tasks.stopping.wait(2))
                client = app.test_client()
                state = client.get("/api/modules", headers=plugin_headers(client)).json["installed"][0]
                self.assertTrue(state["stopping"])
                self.assertFalse(state["view"])
                self.assertTrue(stopper.is_alive())
                finish.set()
                stopper.join(3)
                self.assertFalse(stopper.is_alive())
                self.assertFalse(failures)
                self.assertFalse(tasks.launch(lambda: None))
                hub.change("automation-workspace", "start")
                self.assertIsNot(hub.active["automation-workspace"].wsgi.extensions["workspace"][1], tasks)
            finally:
                finish.set()
                if stopper:
                    stopper.join(3)
                hub.close()

    def assert_module_unavailable(self, client, hub, state):
        counts = dict(hub.requests)
        for path in ("api", "api/", "api/status"):
            for method in ("GET", "POST", "DELETE"):
                with self.subTest(state=state, path=path, method=method):
                    with client.open("/m/sample/" + path, method=method,
                                     headers={"Accept": "text/html"}) as response:
                        self.assertEqual(response.status_code, 503)
                        self.assertEqual(response.json["code"], "plugin_unavailable")
                        self.assertTrue(response.json["error"])
                        self.assertNotIn("Location", response.headers)
        for path, headers in (("", {}), ("api-guide", {"Sec-Fetch-Mode": "navigate"})):
            with client.get("/m/sample/" + path, headers=headers) as page:
                self.assertEqual(page.status_code, 302)
                self.assertEqual(page.location, "/")
        for method, path, headers in (("POST", "", {}), ("DELETE", "item", {}),
                                      ("GET", "static/app.js", {}), ("GET", "", {"Sec-Fetch-Mode": "cors"}),
                                      ("HEAD", "api/status", {}), ("OPTIONS", "api/status", {})):
            with self.subTest(state=state, path=path, method=method):
                self.assertEqual(client.open("/m/sample/" + path, method=method, headers=headers).status_code, 503)
        denied = client.post("/m/sample/api/status", headers={"Origin": "https://other.test"})
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn("code", denied.json)
        self.assertEqual(hub.requests, counts)

    def test_stop_does_not_close_plugin_while_streaming_response_is_live(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            code = """
from flask import Flask, Response, request
from module_runtime import Addon
from threading import Event
def create(context):
    app = Flask(__name__)
    stopping, closed = Event(), Event()
    @app.route("/api/status", methods=["GET", "POST", "DELETE"])
    def status():
        return {"method": request.method, "mount": request.script_root,
                "requests": context.hub.requests["sample"]}
    @app.get("/")
    def view():
        def stream():
            yield "first "
            yield "second"
        return Response(stream())
    return Addon(wsgi=app, exports={"stopping": stopping, "closed": closed},
                 quiesce=stopping.set, stop=closed.set)
"""
            release(root, "sample", "1.0.0", code)
            app = create_app(root / "data", root)
            hub = app.extensions["taskdock"]
            client = app.test_client()
            self.assert_module_unavailable(client, hub, "missing")
            hub.install("local", "sample", "1.0.0")
            hub.change("sample", "start")
            exports = hub.active["sample"].exports
            for method in ("GET", "POST", "DELETE"):
                with client.open("/m/sample/api/status", method=method) as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json, {"method": method, "mount": "/m/sample", "requests": 1})
                self.assertNotIn("sample", hub.requests)
            self.assertEqual(client.options("/m/sample/api/status").status_code, 200)
            self.assertNotIn("sample", hub.requests)
            page = client.get("/m/sample/", buffered=False)
            stopper = threading.Thread(target=hub.change, args=("sample", "stop"))
            try:
                stopper.start()
                self.assertTrue(exports["stopping"].wait(2))
                self.assertFalse(exports["closed"].is_set())
                self.assertEqual(hub.requests.get("sample"), 1)
                self.assert_module_unavailable(client, hub, "stopping")
                self.assertEqual(page.data, b"first second")
                stopper.join(3)
                self.assertTrue(exports["closed"].is_set())
                self.assertFalse(stopper.is_alive())
                self.assertNotIn("sample", hub.requests)
                self.assert_module_unavailable(client, hub, "stopped")
            finally:
                page.close()
                if stopper.ident is not None:
                    stopper.join(3)
                hub.close()

    def test_history_codes_preserve_metadata_without_redeeming(self):
        with tempfile.TemporaryDirectory() as temp:
            hub = Hub(temp, ROOT / "catalog")
            try:
                hub.install("local", "automation-workspace", "1.0.8")
                hub.change("automation-workspace", "start")
                workspace = hub.active["automation-workspace"]
                store, tasks = workspace.wsgi.extensions["workspace"]
                store.save_settings(dict(store.settings(), auto_sign=False, auto_redeem=False))
                api = workspace.exports["api"]
                now = int(time.time())
                rows = [dict(title="History", content="Reward", time="2020-01-01 12:00",
                             valid="2020-01-02", codes=["OLDCODE", "OLDCODE2"]),
                        dict(title="国际服", valid="2020-01-02", codes=["GLOBALCODE"])]
                requests = []
                def upstream(request):
                    requests.append(request.url)
                    return httpx.Response(200, json=rows)
                @contextmanager
                def connect():
                    with httpx.Client(transport=httpx.MockTransport(upstream)) as http:
                        yield api.Client(store.device, http)
                with connect() as client:
                    self.assertEqual(client.genshin_feed_codes(now), [])
                tasks.connect = connect
                hub.install("local", "genshin-redeem", "1.0.2")
                hub.change("genshin-redeem", "start")
                for _ in range(2):
                    hub.active["genshin-redeem"].exports["history"](tasks)
                saved = store.saved_codes()
                self.assertEqual(len(saved), 2)
                self.assertTrue(all(row[5:7] == ("History", "Reward") for row in saved))
                self.assertTrue(all(row[4] < now and row[7] for row in saved))
                self.assertEqual(store.redeemable_codes("hk4e_cn", now), [])
                self.assertEqual(store.pending_code_updates(), [])
                self.assertEqual(len(requests), 3)
            finally:
                hub.close()

    def test_saved_codes_retry_after_source_disappears_and_survive_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            hub = Hub(temp, ROOT / "catalog")
            try:
                hub.install("local", "automation-workspace", "1.0.7")
                hub.change("automation-workspace", "start")
                workspace = hub.active["automation-workspace"]
                store, tasks = workspace.wsgi.extensions["workspace"]
                api = workspace.exports["api"]
                store.save_settings(dict(store.settings(), auto_sign=False, auto_redeem=False))
                hub.install("local", "genshin-redeem", "1.0.1")
                hub.change("genshin-redeem", "start")
                now = int(time.time())
                account = {"uid": "10000", "source": "cookie"}
                role = ("hk4e_cn", "cn_gf01", "20000")
                state = {"first": True, "attempts": []}
                class Upstream:
                    def live_codes(self, game, ref):
                        if state["first"]:
                            return [api.CollectedCode("RETRYCODE", "miyoushe", now + 3600),
                                    api.CollectedCode("EXPIREDCODE", "miyoushe", now - 1)]
                        return []
                    def roles(self, account):
                        if state["first"]:
                            raise api.APIError("roles", "temporary failure")
                        return [role]
                    def redeem(self, account, role, code):
                        state["attempts"].append(code)
                        return 0
                @contextmanager
                def connect():
                    yield Upstream()
                tasks.connect = connect
                hub.active["genshin-redeem"].exports["scan"](tasks, [account], now)
                self.assertEqual(store.pending_code_updates(), [])
                self.assertEqual(state["attempts"], [])
                hub.change("genshin-redeem", "stop")
                hub.change("automation-workspace", "stop")
                hub.change("automation-workspace", "start")
                hub.change("genshin-redeem", "start")
                store, tasks = hub.active["automation-workspace"].wsgi.extensions["workspace"]
                tasks.connect = connect
                state["first"] = False
                namespace = sys.modules[hub.namespaces["genshin-redeem"]]
                with patch.object(namespace.time, "sleep"):
                    for _ in range(2):
                        hub.active["genshin-redeem"].exports["scan"](tasks, [account], now + 1)
                self.assertEqual(state["attempts"], ["RETRYCODE"])
                self.assertEqual(store.redemption_result(account, role, "RETRYCODE"), 0)
            finally:
                hub.close()

    def test_telemetry_busy_does_not_delay_stop_or_replace_business_result(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "sample", "1.0.0", """
from threading import Event
from module_runtime import Addon
def create(context):
    closed = Event()
    def run():
        return 42
    def send(error):
        raise error
    return Addon(exports=dict(run=run, send=send, closed=closed), stop=closed.set)
""")
        hub = self.enterContext(closing(Hub(root / "data", root)))
        hub.install("local", "sample", "1.0.0")
        hub.change("sample", "start")
        exports = hub.active["sample"].exports
        results, errors = [], []
        failure = ValueError("business error")
        completed = threading.Event()

        def call():
            try:
                results.append(exports["run"]())
                exports["send"](failure)
            except Exception as exc:
                errors.append(exc)
            finally:
                completed.set()

        def stop():
            try:
                hub.change("sample", "stop")
            except Exception as exc:
                errors.append(exc)

        caller, stopper = threading.Thread(target=call), threading.Thread(target=stop)
        with closing(hub.db()) as writer:
            writer.execute("BEGIN IMMEDIATE")
            try:
                caller.start()
                self.assertTrue(completed.wait(2))
                self.assertEqual(hub.calls, {})
                stopper.start()
                self.assertTrue(exports["closed"].wait(2))
            finally:
                writer.rollback()
                caller.join(3)
                if stopper.ident:
                    stopper.join(3)
        self.assertFalse(caller.is_alive() or stopper.is_alive())
        self.assertEqual(results, [42])
        self.assertEqual(errors, [failure])
        self.assertNotIn("sample", hub.last_runs())

    def test_telemetry_db_lock_does_not_hold_call_lease_or_delay_stop(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "sample", "1.0.0", """
import threading
from module_runtime import Addon

def create(context):
    done = threading.Event()
    stopped = threading.Event()

    def run():
        done.set()

    return Addon(
        exports={"run": run, "done": done, "stopped": stopped},
        stop=stopped.set,
    )
""")
        hub = Hub(root / "data", root)
        self.addCleanup(hub.close)
        hub.install("local", "sample", "1.0.0")
        hub.change("sample", "start")
        exports = hub.active["sample"].exports

        holder = hub.db()
        holder.execute("BEGIN IMMEDIATE")
        caller_errors, stop_errors = [], []
        stopper = None

        def call():
            try:
                exports["run"]()
            except BaseException as exc:
                caller_errors.append(exc)

        def stop():
            try:
                hub.change("sample", "stop")
            except BaseException as exc:
                stop_errors.append(exc)

        caller = threading.Thread(target=call)
        try:
            caller.start()
            self.assertTrue(exports["done"].wait(2))
            time.sleep(0.05)

            deadline = time.monotonic() + 1
            while "sample" in hub.calls and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertNotIn(
                "sample", hub.calls,
                "telemetry lock wait must not keep hub.calls counted",
            )

            stopper = threading.Thread(target=stop)
            stopper.start()
            self.assertTrue(
                exports["stopped"].wait(1),
                "concurrent stop waited on telemetry instead of the call lease",
            )
        finally:
            holder.rollback()
            holder.close()
            if stopper is not None:
                stopper.join(3)
            caller.join(3)

        self.assertFalse(caller.is_alive())
        self.assertFalse(stopper.is_alive())
        self.assertEqual(caller_errors, [])
        self.assertEqual(stop_errors, [])

    def test_late_telemetry_cannot_overwrite_newer_call_or_resurrect_removed_plugin(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "sample", "1.0.0", WORKING)
        hub = self.enterContext(closing(Hub(root / "data", root)))
        hub.install("local", "sample", "1.0.0")
        hub.change("sample", "start")
        addon = hub.active["sample"]
        run = hub.track_call("sample", addon, lambda: True, "run")
        send = hub.track_call("sample", addon, lambda: True, "send")
        original = hub._record_call
        for action in ("newer", "remove"):
            entered, resume = threading.Event(), threading.Event()

            def delayed(*args):
                if args[-1] == "run":
                    entered.set()
                    resume.wait(5)
                original(*args)

            with patch.object(hub, "_record_call", delayed):
                caller = threading.Thread(target=run)
                caller.start()
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertEqual(hub.calls, {})
                    if action == "newer":
                        self.assertTrue(send())
                    else:
                        hub.change("sample", "remove")
                finally:
                    resume.set()
                    caller.join(3)
                self.assertFalse(caller.is_alive())
                if action == "newer":
                    self.assertEqual(hub.last_runs()["sample"]["operation"], "send")
                else:
                    self.assertNotIn("sample", hub.last_runs())

    def test_stop_drains_export_calls_and_rejects_stale_references(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", """
import threading
from module_runtime import Addon
def create(context):
    entered, finish, stopping, closed = (threading.Event() for _ in range(4))
    def run():
        entered.set()
        finish.wait(3)
    def fail():
        raise ValueError('expected')
    return Addon(exports=dict(run=run, fail=fail, error=ValueError, entered=entered,
                              finish=finish, stopping=stopping, closed=closed),
                 quiesce=stopping.set, stop=closed.set)
""")
            hub = Hub(root / "data", root)
            hub.install("local", "sample", "1.0.0")
            hub.change("sample", "start")
            exports = hub.active["sample"].exports
            self.assertIs(exports["error"], ValueError)
            with self.assertRaises(ValueError):
                exports["fail"]()
            self.assertEqual(hub.calls, {})
            caller = threading.Thread(target=exports["run"])
            errors = []
            def stop():
                try:
                    hub.change("sample", "stop")
                except Exception as exc:
                    errors.append(exc)
            stopper = threading.Thread(target=stop)
            try:
                caller.start()
                self.assertTrue(exports["entered"].wait(2))
                stopper.start()
                self.assertTrue(exports["stopping"].wait(2))
                self.assertFalse(exports["closed"].is_set())
                with self.assertRaises(ModuleError):
                    exports["run"]()
                exports["finish"].set()
                caller.join(3)
                stopper.join(3)
                self.assertFalse(caller.is_alive())
                self.assertFalse(stopper.is_alive())
                self.assertEqual(errors, [])
                self.assertTrue(exports["closed"].is_set())
                hub.change("sample", "start")
                with self.assertRaises(ModuleError):
                    exports["run"]()
            finally:
                exports["finish"].set()
                caller.join(3)
                if stopper.ident is not None:
                    stopper.join(3)
                hub.close()

    def test_source_only_revision_never_becomes_an_installable_package(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(build_catalog, "ROOT", Path(temp)):
            root = Path(temp)
            plugin = root / "modules_src/local-only"
            plugin.mkdir(parents=True)
            meta = dict(id=plugin.name, version="1.1.7", title="local", api=1, requires=[], nav_rank=90)
            (plugin / "module.json").write_text(json.dumps(meta), encoding="utf-8")
            with patch.object(build_catalog, "SOURCE_ONLY", {plugin.name}), \
                    patch.object(build_catalog, "package_sources", side_effect=AssertionError):
                build_catalog.build()
            index = json.loads((root / "catalog/catalog.json").read_bytes())
            self.assertEqual(index["local_sources"], [meta])
            self.assertEqual(index["modules"], [])
            self.assertFalse((root / "catalog/packages" / plugin.name).exists())

    def test_build_rejects_changed_package_without_overwriting_published_files(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(build_catalog, "ROOT", Path(temp)):
            root = Path(temp)
            plugin = root / "modules_src/sample"
            plugin.mkdir(parents=True)
            metadata = {"id": "sample", "version": "1.0.0", "title": "sample", "api": 1, "requires": []}
            (plugin / "module.json").write_text(json.dumps(metadata), encoding="utf-8")
            source = plugin / "__init__.py"
            source.write_text(WORKING, encoding="utf-8")
            build_catalog.build()
            catalog = root / "catalog/catalog.json"
            original_catalog = catalog.read_bytes()
            archive = root / "catalog/packages/sample/1.0.0.zip"
            original_package = archive.read_bytes()
            source.write_text(WORKING.replace("version one", "version two"), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "递增"):
                build_catalog.build()
            self.assertEqual(catalog.read_bytes(), original_catalog)
            self.assertEqual(archive.read_bytes(), original_package)
            (plugin / "module.json").write_text(json.dumps(dict(metadata, version="1.0.1")), encoding="utf-8")
            build_catalog.build()
            self.assertTrue((archive.parent / "1.0.1.zip").is_file())
            self.assertEqual(archive.read_bytes(), original_package)

    def test_optional_capability_drains_and_rejects_stale_callback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "provider", "1.0.0", """
from threading import Event
from module_runtime import Addon
def create(context):
    entered, finish, stopping = Event(), Event(), Event()
    def report():
        entered.set()
        finish.wait(5)
        return "done"
    return Addon(exports=dict(entered=entered, finish=finish, stopping=stopping),
                 capabilities={"report.v1": report}, quiesce=stopping.set)
""")
            hub = Hub(root / "data", root)
            hub.install("local", "provider", "1.0.0")
            hub.change("provider", "start")
            addon = hub.active["provider"]
            callback = Context(root, root, hub, ()).optional("report.v1")
            worker = threading.Thread(target=callback)
            stopper = threading.Thread(target=hub.change, args=("provider", "stop"))
            try:
                worker.start()
                self.assertTrue(addon.exports["entered"].wait(2))
                stopper.start()
                self.assertTrue(addon.exports["stopping"].wait(2))
                self.assertTrue(stopper.is_alive())
                with self.assertRaises(ModuleError):
                    callback()
                addon.exports["finish"].set()
                worker.join(3)
                stopper.join(3)
                self.assertFalse(worker.is_alive())
                self.assertFalse(stopper.is_alive())
                hub.change("provider", "start")
                with self.assertRaises(ModuleError):
                    callback()
            finally:
                addon.exports["finish"].set()
                worker.join(3)
                if stopper.ident:
                    stopper.join(3)
                hub.close()

    @unittest.skipUnless(shutil.which("node"), "Node runtime required for the AI bridge")
    def test_ai_bridge_timeout_and_close_interrupts_inflight_call(self):
        source = ROOT / "modules_src/ai-checkin/credit_bridge.py"
        spec = importlib.util.spec_from_file_location("test_credit_bridge", source)
        api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(api)
        with tempfile.TemporaryDirectory() as temp:
            script = Path(temp) / "bridge.mjs"
            script.write_text("""
import {createInterface} from "node:readline";
import {writeFileSync} from "node:fs";
createInterface({input:process.stdin}).on("line", (line) => {
  if (JSON.parse(line).command === "status") console.log('{"result":"ready"}');
  else writeFileSync(new URL("./entered", import.meta.url), "");
});
""", encoding="utf-8")
            bridge = api.CreditBridge(temp, script, reply_timeout=0.5)
            try:
                self.assertEqual(bridge.call("status"), "ready")
                with self.assertRaisesRegex(api.CreditError, "响应超时"):
                    bridge.call("hang")
                self.assertIsNone(bridge.process)
                self.assertEqual(bridge.call("status"), "ready")
                started = Path(temp) / "entered"
                started.unlink()
                bridge.reply_timeout = 30
                errors = []

                def call():
                    try:
                        bridge.call("hang")
                    except api.CreditError as exc:
                        errors.append(exc)

                caller = threading.Thread(target=call)
                caller.start()
                for _ in range(200):
                    if started.exists():
                        break
                    threading.Event().wait(0.01)
                self.assertTrue(started.exists())
                old_process = bridge.process
                bridge.close()
                caller.join(2)
                self.assertFalse(caller.is_alive())
                self.assertTrue(errors)
                self.assertIsNotNone(old_process.poll())
                with self.assertRaisesRegex(api.CreditError, "正在停止"):
                    bridge.call("status")
            finally:
                bridge.close()
