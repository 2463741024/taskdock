import hashlib
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import plugin_environment
from installation_tasks import InstallationTasks, safe_log
from module_runtime import Hub, ModuleError, manifest
from plugin_environment import EnvironmentManager
from test_runtime import WORKING, create_app, plugin_headers, release
from scripts.upgrade_installed import upgrade


class Installations(unittest.TestCase):
    def test_offline_upgrade_checks_recovery_and_incompatible_pending_before_staging(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", WORKING)
            release(root, "sample", "1.1.0", WORKING)
            hub = Hub(root / "data", root)
            try:
                hub.install("local", "sample", "1.0.0")
                with closing(hub.db()) as db, db:
                    db.execute("CREATE TABLE dock_update_recovery (id TEXT)")
                    db.execute("INSERT INTO dock_update_recovery VALUES ('sample')")
                    db.execute("CREATE TABLE dock_pending (id TEXT, value TEXT)")
                with patch.object(hub, "stage_package") as stage:
                    for apply in (False, True):
                        with self.assertRaisesRegex(ModuleError, "未恢复"):
                            upgrade(hub, apply=apply)
                    stage.assert_not_called()
                with closing(hub.db()) as db, db:
                    db.execute("DELETE FROM dock_update_recovery")
                    db.execute("INSERT INTO dock_pending VALUES (?, ?)", ("sample", json.dumps({
                        "manual": True, "sha256": hub.installed()["sample"]["sha256"],
                    })))
                with self.assertRaisesRegex(ModuleError, "手动更新"):
                    upgrade(hub, apply=True)
                self.assertEqual(hub.installed()["sample"]["version"], "1.0.0")
                with closing(hub.db()) as db, db:
                    self.assertEqual(db.execute("SELECT id FROM dock_pending").fetchall(), [("sample",)])
                    db.execute("DELETE FROM dock_pending")
                upgrade(hub, apply=True)
                self.assertEqual(hub.installed()["sample"]["version"], "1.1.0")
            finally:
                hub.close()

    def test_unexpected_worker_exit_is_terminal_and_retryable(self):
        tasks = InstallationTasks()
        self.addCleanup(tasks.close)

        def leave():
            raise SystemExit("fixture private input")

        tasks.submit("sample", "1.0.0", leave)
        tasks.thread.join(2)
        self.assertEqual(tasks.snapshot()["state"], "failed")
        self.assertNotIn("fixture private input", tasks.snapshot()["error"])
        tasks.submit("sample", "1.0.0", lambda: {"ok": True})
        tasks.thread.join(2)
        self.assertEqual(tasks.snapshot()["state"], "succeeded")

    def test_cancellation_cannot_interrupt_commit(self):
        tasks = InstallationTasks()
        self.addCleanup(tasks.close)
        committing, cancelled = threading.Event(), threading.Event()

        def operation():
            tasks.begin_commit()
            committing.set()
            if not cancelled.wait(3):
                raise RuntimeError("test timed out")
            return tasks.cancellation_requested()

        ident = tasks.submit("sample", "1.0.0", operation)
        try:
            self.assertTrue(committing.wait(3))
            tasks.cancel(ident)
        finally:
            cancelled.set()
        tasks.thread.join(3)
        self.assertEqual(tasks.snapshot()["state"], "succeeded")
        self.assertIs(tasks.snapshot()["result"], False)
    def test_shutdown_waits_for_thread_registration_and_cancels_uncommitted_work(self):
        tasks = InstallationTasks()
        starting, release_start, closing_started, closed, finish = (threading.Event() for _ in range(5))
        errors = []
        committed = threading.Event()
        start = threading.Thread.start

        def hold_start(thread):
            if thread.name == "taskdock-install":
                starting.set()
                if not release_start.wait(5):
                    raise RuntimeError("fixture timed out")
            start(thread)

        def operation():
            finish.wait(5)
            tasks.phase("sample", "late progress")
            tasks.begin_commit()
            committed.set()

        def close_tasks():
            closing_started.set()
            try:
                tasks.close()
            except Exception as exc:
                errors.append(exc)
            finally:
                closed.set()

        submitter = threading.Thread(target=lambda: tasks.submit("sample", "1.0.0", operation))
        closer = threading.Thread(target=close_tasks)
        with patch.object(threading.Thread, "start", hold_start):
            submitter.start()
            try:
                self.assertTrue(starting.wait(2))
                closer.start()
                self.assertTrue(closing_started.wait(2))
                self.assertFalse(closed.wait(0.15))
                release_start.set()
                self.assertTrue(tasks.cancel_event.wait(2))
            finally:
                release_start.set()
                finish.set()
                submitter.join(5)
                if closer.ident is not None:
                    closer.join(5)
        self.assertEqual(errors, [])
        self.assertFalse(committed.is_set())
        self.assertTrue(closed.is_set())
        self.assertFalse(tasks.thread.is_alive())
        self.assertEqual(tasks.snapshot()["state"], "cancelled")
        with self.assertRaisesRegex(ValueError, "正在关闭"):
            tasks.submit("later", "1.0.0", operation)

    def test_thread_start_failure_does_not_leave_running_job(self):
        tasks = InstallationTasks()
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("fixture")):
            with self.assertRaisesRegex(ValueError, "无法启动"):
                tasks.submit("sample", "1.0.0", lambda: True)
        self.assertIsNone(tasks.snapshot())
        tasks.submit("sample", "1.0.0", lambda: True)
        tasks.thread.join(2)
        self.assertEqual(tasks.snapshot()["state"], "succeeded")
        tasks.close()

    def test_offline_upgrade_preserves_enabled_flags_without_starting_jobs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", WORKING)
            release(root, "sample", "1.1.0", WORKING)
            release(root, "other", "1.0.0", WORKING)
            hub = Hub(root / "data", root)
            try:
                hub.install("local", "sample", "1.0.0")
                with closing(hub.db()) as db, db:
                    db.execute("UPDATE modules SET running=1")
                upgrade(hub)
                self.assertEqual(hub.installed()["sample"]["version"], "1.0.0")
                upgrade(hub, apply=True)
                self.assertTrue(hub.installed()["sample"]["running"])
                self.assertEqual(hub.installed()["sample"]["version"], "1.1.0")
                self.assertFalse(hub.active)
                self.assertNotIn("other", hub.installed())
            finally:
                hub.close()
    def asset(self, root, content=b"model"):
        digest = hashlib.sha256(content).hexdigest()
        folder = root / "assets"
        folder.mkdir(exist_ok=True)
        (folder / digest).write_bytes(content)
        return dict(name="model.bin", size=len(content), sha256=digest)

    def installed_asset(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "sample", "1.0.0", WORKING, runtime={"assets": [self.asset(root)]})
        hub = self.enterContext(closing(Hub(root / "data", root)))
        hub.install("local", "sample", "1.0.0")
        meta = hub.installed()["sample"]
        return hub, meta, hub.environments.directory(meta) / "assets/model.bin"

    def test_asset_status_fingerprint_and_strict_tamper_check(self):
        hub, meta, path = self.installed_asset()
        env = hub.environments
        with patch.object(plugin_environment, "_asset_ready", wraps=plugin_environment._asset_ready) as check:
            self.assertTrue(env.ready_for_status(meta))
            self.assertTrue(env.ready_for_status(meta))
            self.assertEqual(check.call_count, 1)
            self.assertTrue(env.ready(meta))
            self.assertTrue(env.ready(meta))
            self.assertEqual(check.call_count, 3)
            stamp = path.stat().st_mtime_ns + 2_000_000_000
            os.utime(path, ns=(stamp, stamp))
            self.assertTrue(env.ready_for_status(meta))
            self.assertEqual(check.call_count, 4)
            replacement = path.with_suffix(".new")
            replacement.write_bytes(b"model")
            os.utime(replacement, ns=(stamp, stamp))
            replacement.replace(path)
            self.assertTrue(env.ready_for_status(meta))
            self.assertEqual(check.call_count, 5)
            path.write_bytes(b"wrong")
            os.utime(path, ns=(stamp, stamp))
            self.assertFalse(env.ready(meta))
            self.assertFalse(env.ready_for_status(meta))
            self.assertEqual(check.call_count, 7)
            path.write_bytes(b"model")
            os.utime(path, ns=(stamp, stamp))
            self.assertTrue(env.ready_for_status(meta))
            self.assertEqual(check.call_count, 8)
            meta["runtime"]["assets"][0]["sha256"] = "f" * 64
            (env.directory(meta) / "ready.json").write_text(json.dumps(env.signature(meta)))
            self.assertFalse(env.ready_for_status(meta))
            self.assertEqual(check.call_count, 9)

    def test_asset_read_error_and_change_during_hash_are_not_cached(self):
        hub, meta, path = self.installed_asset()
        env = hub.environments
        verify = plugin_environment._asset_ready

        def changed(fd, item):
            result = verify(fd, item)
            stamp = path.stat().st_mtime_ns + 2_000_000_000
            os.utime(path, ns=(stamp, stamp))
            return result

        for fault in (OSError("read failed"), changed):
            env.invalidate_assets("sample")
            with patch.object(plugin_environment, "_asset_ready", side_effect=fault):
                self.assertFalse(env.ready_for_status(meta))
            with patch.object(plugin_environment, "_asset_ready", wraps=verify) as check:
                self.assertTrue(env.ready_for_status(meta))
                check.assert_called_once()

    def test_asset_cache_separates_manager_plugin_and_version(self):
        hub, meta, path = self.installed_asset()
        env = hub.environments
        other = EnvironmentManager(hub.root, None, InstallationTasks())
        variants = [meta, dict(meta, id="other"), dict(meta, version="2.0.0")]
        for entry in variants[1:]:
            directory = env.directory(entry)
            (directory / "assets").mkdir(parents=True)
            (directory / "assets/model.bin").write_bytes(b"model")
            (directory / "ready.json").write_text(json.dumps(env.signature(entry)))
        with patch.object(plugin_environment, "_asset_ready", wraps=plugin_environment._asset_ready) as check:
            for entry in variants:
                self.assertTrue(env.ready_for_status(entry))
            self.assertTrue(other.ready_for_status(meta))
            self.assertEqual(check.call_count, 4)
            env.invalidate_assets("sample")
            for entry in variants:
                self.assertTrue(env.ready_for_status(entry))
            self.assertTrue(other.ready_for_status(meta))
            self.assertEqual(check.call_count, 6)

    def test_asset_status_without_reliable_identity_always_hashes(self):
        hub, meta, _ = self.installed_asset()
        stamp = plugin_environment._asset_stamp
        for index in (0, 1, 3):
            def incomplete(info):
                values = list(stamp(info))
                values[index] = None
                return tuple(values)

            with self.subTest(index=index), patch.object(plugin_environment, "_asset_stamp", incomplete), \
                    patch.object(plugin_environment, "_asset_ready", wraps=plugin_environment._asset_ready) as check:
                self.assertTrue(hub.environments.ready_for_status(meta))
                self.assertTrue(hub.environments.ready_for_status(meta))
                self.assertEqual(check.call_count, 2)

    def test_warm_asset_rejects_reparse_point_and_failed_lifecycle_discards_cache(self):
        hub, meta, path = self.installed_asset()
        env = hub.environments
        lstat = os.lstat

        def reparse(candidate, **kwargs):
            info = lstat(candidate, **kwargs)
            if Path(candidate) == path:
                return SimpleNamespace(st_mode=info.st_mode, st_nlink=info.st_nlink,
                                       st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return info

        self.assertTrue(env.ready_for_status(meta))
        with patch("os.lstat", side_effect=reparse):
            self.assertFalse(env.ready_for_status(meta))

        def fail(*args):
            self.assertTrue(env.ready_for_status(meta))
            raise OSError("fixture")

        with patch.object(env, "_prepare", side_effect=fail), self.assertRaises(OSError):
            env.prepare(meta, "local")
        with patch.object(plugin_environment, "_asset_ready", wraps=plugin_environment._asset_ready) as check:
            self.assertTrue(env.ready_for_status(meta))
            check.assert_called_once()
            with patch.object(plugin_environment, "_remove_tree", side_effect=fail), \
                    self.assertRaises(plugin_environment.EnvironmentError):
                env.remove("sample")
            self.assertTrue(env.ready_for_status(meta))
            self.assertEqual(check.call_count, 3)

    def test_runtime_rejects_unsafe_declarations(self):
        base = dict(id="sample", title="sample", version="1.0.0", api=1, requires=[])
        invalid = [{"python": [value]} for value in
                   ["--index-url=x", "https://example.com/x.whl", "../package", "name @ https://example.com"]]
        invalid += [{"node": {"package": "latest"}}, {"assets": [dict(name="../model", size=1, sha256="a" * 64)]}]
        for runtime in invalid:
            with self.subTest(runtime=runtime), self.assertRaises(ModuleError):
                manifest({**base, "runtime": runtime})

    def test_assets_install_context_repair_remove_preserves_data(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            asset = self.asset(root)
            code = WORKING.replace("context.data.joinpath('kept').touch()",
                                   "context.data.joinpath('kept').write_bytes(context.runtime_assets.joinpath('model.bin').read_bytes())")
            release(root, "sample", "1.0.0", code, runtime={"assets": [asset]})
            hub = Hub(root / "data", root)
            try:
                hub.install("local", "sample", "1.0.0")
                meta = hub.installed()["sample"]
                self.assertTrue(hub.environments.ready(meta))
                hub.change("sample", "start")
                hub.change("sample", "stop")
                (hub.environments.directory(meta) / "assets/model.bin").unlink()
                with self.assertRaisesRegex(ModuleError, "环境"):
                    hub.change("sample", "start")
                hub.stage_package(meta, "local")
                hub.change("sample", "start")
                hub.change("sample", "remove")
                self.assertFalse((root / "data/environments/sample").exists())
                self.assertEqual((root / "data/data/sample/kept").read_bytes(), b"model")
            finally:
                hub.close()

    def test_ready_rechecks_asset_sha_after_equal_length_tamper(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            asset = self.asset(root)
            release(root, "sample", "1.0.0", WORKING, runtime={"assets": [asset]})
            with closing(Hub(root / "data", root)) as hub:
                hub.install("local", "sample", "1.0.0")
                meta = hub.installed()["sample"]
                manager = hub.environments
                path = manager.directory(meta) / "assets/model.bin"
                self.assertTrue(manager.ready(meta))
                path.write_bytes(b"wrong")
                with patch.object(Path, "read_bytes", side_effect=AssertionError("stream assets")):
                    self.assertFalse(manager.ready(meta))
                with self.assertRaisesRegex(ModuleError, "环境"):
                    hub.change("sample", "start")
                hub.stage_package(meta, "local")
                self.assertTrue(manager.ready(meta))
                self.assertEqual(path.read_bytes(), b"model")

    def test_modules_checks_environment_outside_hub_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", WORKING, runtime={"assets": [self.asset(root)]})
            app = create_app(root / "data", root)
            with closing(app.extensions["taskdock"]) as hub:
                hub.install("local", "sample", "1.0.0")
                client = app.test_client()
                headers = plugin_headers(client)
                checks = []

                def ready(meta):
                    checks.append((meta["id"], hub.lock._is_owned()))
                    return False

                with patch.object(hub.environments, "ready_for_status", side_effect=ready):
                    response = client.get("/api/modules", headers=headers)
                self.assertEqual(checks, [("sample", False)])
                self.assertFalse(response.json["installed"][0]["environment_ready"])

    def test_matching_asset_link_is_not_ready_and_repair_keeps_source(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            asset = self.asset(root)
            source = root / "assets" / asset["sha256"]
            release(root, "sample", "1.0.0", WORKING, runtime={"assets": [asset]})
            with closing(Hub(root / "data", root)) as hub:
                hub.install("local", "sample", "1.0.0")
                meta = hub.installed()["sample"]
                manager = hub.environments
                path = manager.directory(meta) / "assets/model.bin"
                self.assertTrue(manager.ready_for_status(meta))
                path.unlink()
                try:
                    path.symlink_to(source)
                except OSError as exc:
                    if getattr(exc, "winerror", None) == 1314:
                        self.skipTest("file symlinks require Windows developer mode")
                    raise
                self.assertFalse(manager.ready(meta))
                self.assertFalse(manager.ready_for_status(meta))
                manager.prepare(meta, "local")
                self.assertTrue(manager.ready(meta))
                self.assertFalse(path.is_symlink())
                manager.remove("sample")
                self.assertEqual(source.read_bytes(), b"model")

    def test_invalid_asset_keeps_old_version(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            asset = self.asset(root)
            (root / "assets" / asset["sha256"]).write_bytes(b"wrong")
            release(root, "sample", "1.0.0", WORKING)
            release(root, "sample", "1.1.0", WORKING, runtime={"assets": [asset]})
            hub = Hub(root / "data", root)
            try:
                hub.install("local", "sample", "1.0.0")
                hub.change("sample", "start")
                with self.assertRaisesRegex(ModuleError, "校验"):
                    hub.install("local", "sample", "1.1.0")
                self.assertEqual(hub.installed()["sample"]["version"], "1.0.0")
                self.assertIn("sample", hub.active)
            finally:
                hub.close()

    def test_background_api_progress_cancel_and_retry(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", WORKING)
            app = create_app(root / "data", root)
            hub = app.extensions["taskdock"]
            client = app.test_client()
            headers = plugin_headers(client)
            entered, finish = threading.Event(), threading.Event()
            stage = hub.stage_package

            def slow(meta, source):
                hub.installations.phase(meta["id"], "下载资源")
                hub.installations.report(meta["id"], "token=private_test_value", completed=2, total=10)
                entered.set()
                finish.wait(5)
                hub.installations.check_cancelled()
                return stage(meta, source)

            hub.stage_package = slow
            payload = dict(action="install", id="sample", version="1.0.0", source="local", background=True)
            try:
                self.assertEqual(client.get("/api/installations").status_code, 403)
                response = client.post("/api/modules", headers=headers, json=payload)
                self.assertEqual(response.status_code, 202)
                self.assertTrue(entered.wait(2))
                job = client.get("/api/installations", headers=headers).json["job"]
                self.assertEqual((job["completed"], job["total"]), (2, 10))
                self.assertNotIn("private_test_value", str(job))
                self.assertEqual(client.post("/api/modules", headers=headers, json=payload).status_code, 400)
                client.post("/api/installations", headers=headers, json=dict(action="cancel", id=job["id"]))
                finish.set()
                hub.installations.thread.join(5)
                self.assertEqual(hub.installations.snapshot()["state"], "cancelled")
                self.assertNotIn("sample", hub.installed())
                hub.stage_package = stage
                response = client.post("/api/modules", headers=headers, json=job["request"])
                self.assertEqual(response.status_code, 202)
                hub.installations.thread.join(5)
                self.assertEqual(hub.installations.snapshot()["state"], "succeeded")
            finally:
                finish.set()
                hub.close()

    def test_dependency_output_is_streamed_and_log_is_bounded(self):
        tasks = InstallationTasks()
        with tempfile.TemporaryDirectory() as temp:
            manager = EnvironmentManager(temp, None, tasks)
            def operation():
                manager.run([sys.executable, "-c", "print('dependency installed', flush=True)"], Path(temp), "sample")
                for i in range(450):
                    tasks.report("sample", str(i))
                tasks.begin_commit()
                tasks.cancel(tasks.snapshot()["id"])
                self.assertFalse(tasks.cancel_event.is_set())
            tasks.submit("sample", "1.0.0", operation)
            tasks.thread.join(5)
            job = tasks.snapshot()
            self.assertEqual(job["state"], "succeeded")
            self.assertEqual(len(job["logs"]), 400)
            tasks.close()
        for value in ["Cookie: a=private; b=hidden", '"token": "private secret"', "Bearer private",
                      "https://user:private@example.com/path?key=private",
                      "Header\r\nToken: private\r\nContinuation ready"]:
            self.assertNotIn("private", safe_log(value))
        self.assertIn("Continuation ready", safe_log("Token: test-fixture\nContinuation ready"))

    def test_cancellation_terminates_dependency_process(self):
        tasks = InstallationTasks()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            marker = root / "started"
            manager = EnvironmentManager(temp, None, tasks)
            command = [sys.executable, "-c",
                       "from pathlib import Path; import time; Path('started').touch(); time.sleep(60)"]
            ident = tasks.submit("sample", "1.0.0", lambda: manager.run(command, root, "sample"))
            deadline = time.monotonic() + 5
            try:
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(marker.exists())
                tasks.cancel(ident)
                tasks.thread.join(5)
                self.assertFalse(tasks.thread.is_alive())
                self.assertEqual(tasks.snapshot()["state"], "cancelled")
            finally:
                tasks.close()
