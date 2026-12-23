import hashlib
import json
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import httpx

import plugin_environment
from dock_manager import DockManager
from module_runtime import (Hub, ModuleError, MAX_CATALOG_BYTES, MAX_CATALOG_ROWS,
                            decode_catalog)
from test_manager import GUARDED
from test_runtime import WORKING, create_app, plugin_headers, release


class FrameworkFixes(unittest.TestCase):
    def test_inflight_status_cannot_repopulate_after_repair_update_or_removal(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        digest = hashlib.sha256(b"model").hexdigest()
        (root / "assets").mkdir()
        (root / "assets" / digest).write_bytes(b"model")
        runtime = dict(assets=[dict(name="model.bin", size=5, sha256=digest)])
        for version in ("1.0.0", "2.0.0"):
            release(root, "sample", version, WORKING, runtime=runtime)
        hub = self.enterContext(closing(Hub(root / "data", root)))
        manager = DockManager(hub)
        hub.install("local", "sample", "1.0.0")
        env = hub.environments
        verify = plugin_environment._asset_ready
        for operation in ("repair", "update", "remove"):
            meta = hub.installed()["sample"]
            env.invalidate_assets("sample")
            entered, resume = threading.Event(), threading.Event()
            results = []

            def delayed(*args):
                if threading.current_thread() is worker:
                    entered.set()
                    if not resume.wait(5):
                        raise TimeoutError()
                return original(*args)

            # On Windows removal needs all descriptors closed; pause before opening.
            target, method = ((env, "_check_asset") if operation == "remove"
                              else (plugin_environment, "_asset_ready"))
            original = getattr(target, method)
            worker = threading.Thread(target=lambda: results.append(env.ready_for_status(meta)))
            with self.subTest(operation=operation), patch.object(target, method, delayed):
                worker.start()
                try:
                    self.assertTrue(entered.wait(3))
                    if operation == "repair":
                        hub.repair_package(meta, "local")
                    elif operation == "update":
                        manager.update(manager.updates()[0])
                    else:
                        hub.change("sample", "remove")
                        hub.install("local", "sample", meta["version"])
                finally:
                    resume.set()
                    worker.join(5)
                self.assertEqual(results, [True])
                with patch.object(plugin_environment, "_asset_ready", wraps=verify) as check:
                    self.assertTrue(env.ready_for_status(meta))
                    check.assert_called_once()

    def fixture(self, root):
        release(root, "sample", "1.0.0", GUARDED)
        release(root, "sample", "2.0.0", GUARDED)
        hub = Hub(root / "data", root)
        self.addCleanup(hub.close)
        manager = DockManager(hub)
        hub.install("local", "sample", "1.0.0")
        manager.save_settings(dict(check=False, policies={"sample": "auto"}))
        return hub, manager, manager.updates()[0]

    def test_slow_install_and_update_do_not_block_unrelated_lifecycle(self):
        for action in ("install", "update"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                hub, manager, candidate = self.fixture(root)
                release(root, "other", "1.0.0", WORKING)
                hub.refresh_local()
                hub.install("local", "other", "1.0.0")
                hub.change("other", "start")
                entered, finish = threading.Event(), threading.Event()
                errors = []
                original = hub.environments.prepare

                def slow(*args):
                    entered.set()
                    if not finish.wait(5):
                        raise RuntimeError("test preparation timed out")
                    return original(*args)

                def work():
                    try:
                        if action == "install":
                            hub.install("local", "sample", "2.0.0")
                        else:
                            manager.update(candidate)
                    except Exception as exc:
                        errors.append(exc)

                with patch.object(hub.environments, "prepare", side_effect=slow):
                    worker = threading.Thread(target=work)
                    worker.start()
                    try:
                        self.assertTrue(entered.wait(2))
                        acquired = hub.operations.acquire(timeout=0.5)
                        self.assertTrue(acquired)
                        if acquired:
                            hub.operations.release()
                        hub.change("other", "stop")
                        self.assertNotIn("other", hub.active)
                        with self.assertRaisesRegex(ModuleError, "准备"):
                            hub.change("sample", "remove")
                        with self.assertRaisesRegex(ModuleError, "准备"):
                            hub.install("local", "sample", "1.0.0")
                    finally:
                        finish.set()
                        worker.join(5)
                self.assertFalse(worker.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(hub.installed()["sample"]["version"], "2.0.0")
                self.assertEqual(hub.preparing, {})
                hub.close()

    def test_preparation_rechecks_catalog_before_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub, manager, candidate = self.fixture(Path(tmp))
            original = hub.stage_package

            def changed(meta, source):
                original(meta, source)
                with hub.lock:
                    hub.local[("sample", "2.0.0")] = dict(meta, sha256="f" * 64)

            with patch.object(hub, "stage_package", side_effect=changed):
                with self.assertRaises(ModuleError):
                    manager.update(candidate)
            self.assertEqual(hub.installed()["sample"]["version"], "1.0.0")
            self.assertEqual(hub.preparing, {})

    def test_background_environment_repair_releases_lifecycle_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            release(root, "sample", "1.0.0", WORKING)
            release(root, "other", "1.0.0", WORKING)
            app = create_app(root / "data", root)
            hub = app.extensions["taskdock"]
            self.addCleanup(hub.close)
            for name in ("sample", "other"):
                hub.install("local", name, "1.0.0")
            hub.change("other", "start")
            entered, finish = threading.Event(), threading.Event()
            original = hub.environments.prepare

            def slow(*args):
                entered.set()
                finish.wait(5)
                return original(*args)

            with patch.object(hub.environments, "prepare", side_effect=slow):
                client = app.test_client()
                response = client.post("/api/modules", headers=plugin_headers(client),
                                       json=dict(action="prepare", id="sample", background=True))
                try:
                    self.assertEqual(response.status_code, 202)
                    self.assertTrue(entered.wait(2))
                    acquired = hub.operations.acquire(timeout=0.5)
                    self.assertTrue(acquired)
                    if acquired:
                        hub.operations.release()
                    hub.change("other", "stop")
                    with self.assertRaises(ModuleError):
                        hub.change("sample", "start")
                finally:
                    finish.set()
                    hub.installations.thread.join(5)
            self.assertEqual(hub.installations.snapshot()["state"], "succeeded")

    def test_automatic_failure_backoff_persists_and_candidate_change_resets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hub, manager, candidate = self.fixture(root)
            with patch.object(manager, "update", side_effect=ModuleError("token=private-value")) as update:
                manager.tick()
                hub.installations.thread.join(5)
                manager.tick()
                self.assertEqual(update.call_count, 1)
                with closing(hub.db()) as db:
                    row = db.execute("SELECT failures,retry_at,reason FROM dock_update_backoff").fetchone()
                self.assertEqual(row[0], 1)
                self.assertNotIn("private-value", row[2])
            reopened = DockManager(hub)
            self.assertFalse(reopened.retry_ready(candidate))
            with patch("dock_manager.time.time", return_value=row[1] + 1):
                self.assertTrue(reopened.retry_ready(candidate))
            self.assertTrue(reopened.retry_ready(dict(candidate, sha256="f" * 64)))
            self.assertTrue(reopened.retry_ready(candidate))

    def test_backoff_is_bounded_manual_bypasses_and_success_clears(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub, manager, candidate = self.fixture(Path(tmp))
            for delay in (900, 3600, 21600, 86400, 86400):
                with patch("dock_manager.time.time", return_value=1000):
                    manager.failed_update(candidate, "network")
                with closing(hub.db()) as db:
                    self.assertEqual(db.execute("SELECT retry_at FROM dock_update_backoff").fetchone()[0],
                                     1000 + delay)
            manager.queue_update(dict(candidate, manual=True), "manual retry")
            manager.tick()
            hub.installations.thread.join(5)
            self.assertEqual(hub.installed()["sample"]["version"], "2.0.0")
            with closing(hub.db()) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM dock_update_backoff").fetchone()[0], 0)

    def test_task_guard_delay_is_not_an_update_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hub, manager, _ = self.fixture(root)
            hub.change("sample", "start")
            (root / "data/data/sample/busy").touch()
            manager.tick()
            hub.installations.thread.join(5)
            self.assertTrue(hub.installations.snapshot()["result"]["delayed"])
            with closing(hub.db()) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM dock_update_backoff").fetchone()[0], 0)

    def test_cancelled_automatic_update_does_not_create_failure_backoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub, manager, _ = self.fixture(Path(tmp))
            entered, finish = threading.Event(), threading.Event()

            def cancelled(*args, **kwargs):
                entered.set()
                finish.wait(5)
                hub.installations.check_cancelled()

            with patch.object(manager, "update", side_effect=cancelled):
                manager.tick()
                try:
                    self.assertTrue(entered.wait(2))
                    hub.installations.cancel(hub.installations.snapshot()["id"])
                finally:
                    finish.set()
                    hub.installations.thread.join(5)
            self.assertEqual(hub.installations.snapshot()["state"], "cancelled")
            with closing(hub.db()) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM dock_update_backoff").fetchone()[0], 0)

    def test_catalog_history_and_bounds(self):
        def contents(count):
            return json.dumps({"modules": [
                dict(id="sample", title="sample", version=f"1.0.{index}", api=1,
                     requires=[], sha256="a" * 64) for index in range(count)]}).encode()

        self.assertEqual(len(decode_catalog(contents(121))), 121)
        self.assertEqual(len(decode_catalog(contents(MAX_CATALOG_ROWS))), MAX_CATALOG_ROWS)
        with self.assertRaises(ModuleError):
            decode_catalog(contents(MAX_CATALOG_ROWS + 1))
        with self.assertRaises(ModuleError):
            decode_catalog(b'{"modules":[]}' + b" " * MAX_CATALOG_BYTES)
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub(Path(tmp) / "data", tmp)
            self.addCleanup(hub.close)
            raw = contents(MAX_CATALOG_ROWS)
            self.assertGreater(len(raw), 700_000)
            hub.transport = httpx.MockTransport(lambda request: httpx.Response(200, content=raw))
            hub.refresh_remote()
            self.assertEqual(len(hub.remote), MAX_CATALOG_ROWS)
            hub.transport = httpx.MockTransport(lambda request: httpx.Response(
                200, content=b" " * (MAX_CATALOG_BYTES + 1)))
            with self.assertRaises(ModuleError):
                hub.github_file("catalog.json")
