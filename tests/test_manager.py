import json
import sys
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from dock_manager import DockManager
from module_runtime import Addon, Hub, ModuleError, UpdateReservation
from test_runtime import ROOT, WORKING, BROKEN, create_app, release, plugin_headers


GUARDED = '''
from contextlib import contextmanager
from module_runtime import Addon
def create(context):
    @contextmanager
    def guard(minutes):
        yield "即将执行任务" if (context.data / "busy").exists() else ""
    return Addon(update_guard=guard)
'''


class BatchBStopUpdate(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.hub = hub = self.enterContext(closing(Hub(root / "data", root)))
        self.manager = DockManager(hub)
        old = dict(id="sample", version="1.0.0", api=1, title="sample", requires=[], sha256="a"*64)
        self.new = dict(old, version="1.1.0", source="local", sha256="b"*64)
        hub.installed = Mock(return_value={"sample": old})
        hub.active["sample"] = Addon()
        hub.resolve_package = Mock(side_effect=lambda source, *_: old if source == "cache" else self.new)
        hub.stage_package = Mock()
        hub.verify_package = Mock()
        hub.install = Mock()
        self.manager.remember_origin("sample", "local")
        self.change = hub.change

        def change(name, action):
            if action == "stop":
                return self.change(name, action)
            hub.active[name] = Addon()
            with closing(hub.db()) as db, db:
                db.execute("UPDATE modules SET running=1 WHERE id=?", (name,))
        hub.change = Mock(side_effect=change)

    def prompt(self):
        result = self.manager.update(self.new)
        self.assertTrue(result["can_stop_update"])
        self.assertEqual(result["affected"], ["sample"])
        self.assertNotIn("confirmation", self.manager.pending()[0])
        return result["confirmation"]

    def test_one_shot_and_concurrent(self):
        grant = self.prompt()
        entered, resume = threading.Event(), threading.Event()
        self.hub.stage_package.side_effect = lambda *_: (entered.set(), resume.wait(3))
        results = []
        worker = threading.Thread(target=lambda: results.append(self.manager.update(self.new, confirmation=grant)))
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            with self.assertRaises(ModuleError):
                self.manager.update(self.new, confirmation=grant)
        finally:
            resume.set()
            worker.join(3)
        self.assertEqual(results, [{"delayed": False}])
        with self.assertRaises(ModuleError):
            self.manager.update(self.new, confirmation=grant)
        self.hub.install.assert_called_once()

    def test_missing_guard_wait_survives_restart_and_501_ticks(self):
        self.manager.save_settings({"check": False, "policies": {"sample": "auto"}})
        self.manager.event("framework", "成功", "older event")
        self.prompt()
        self.prompt()
        pending = self.manager.pending()[0]
        self.assertTrue(pending["paused"])
        self.assertIsNone(pending["next_retry_at"])
        self.assertEqual(pending["reason_code"], "missing_update_guard")
        reopened = DockManager(self.hub)
        with patch.object(reopened, "updates", return_value=[self.new]), \
                patch.object(reopened, "settings", return_value=reopened.settings()), \
                patch.object(reopened, "get_value", return_value=""), \
                patch.object(self.hub.installations, "submit") as submit:
            for _ in range(501):
                reopened.tick()
            submit.assert_not_called()
        self.assertEqual(reopened.pending(), [pending])
        self.assertEqual([e["status"] for e in reopened.events()], ["已延迟", "成功"])
        self.hub.stage_package.assert_not_called()
        self.hub.verify_package.assert_not_called()

    def test_automatic_wait_deduplicates_and_releases_on_new_digest(self):
        self.manager.save_settings({"check": False, "policies": {"sample": "auto"}})
        with closing(self.hub.db()) as db, db:
            db.execute("INSERT INTO modules VALUES ('sample', ?, ?, 1)",
                       (json.dumps(self.hub.installed()["sample"]), "a"*64))
        self.hub.catalog = Mock(return_value=[self.new])
        self.manager.tick()
        self.hub.installations.thread.join(5)
        job = self.hub.installations.snapshot()
        self.assertEqual(job["phase"], "已延迟")
        self.assertIn("等待人工处理", job["logs"][-1]["text"])
        self.assertTrue(job["result"]["delayed"])
        manager = DockManager(self.hub)
        manager.tick()
        self.assertEqual(self.hub.installations.snapshot()["id"], job["id"])
        self.hub.stage_package.assert_not_called()
        self.new = dict(self.new, sha256="c"*64)
        self.hub.catalog.return_value = [self.new]
        manager.tick()
        self.hub.installations.thread.join(5)
        self.assertEqual(manager.pending()[0]["sha256"], "c"*64)
        self.assertEqual(len(manager.events()), 2)
        self.hub.verify_package.assert_not_called()

    def test_legacy_missing_guard_is_paused_without_replay(self):
        with closing(self.hub.db()) as db, db:
            db.execute("INSERT INTO dock_pending VALUES (?,?,?)", (
                "sample", json.dumps(dict(self.new, manual=True)), "缺少定时任务保护接口：sample"))
        manager = DockManager(self.hub)
        manager.save_settings({"check": False})
        manager.tick()
        row = manager.pending()[0]
        self.assertTrue(row["generation"])
        self.assertTrue(row["paused"])
        self.assertEqual(row["reason_code"], "missing_update_guard")
        self.assertIsNone(self.hub.installations.snapshot())
        self.hub.stage_package.assert_not_called()

    def test_cancelled_version_not_resubmitted_by_auto_policy_after_restart(self):
        self.manager.save_settings({"check": False, "policies": {"sample": "auto"}})
        self.prompt()
        self.manager.cancel_pending("sample")
        manager = DockManager(self.hub)
        manager.remember_origin("sample", "local")
        self.hub.catalog = Mock(return_value=[self.new])
        manager.tick()
        self.assertIsNone(self.hub.installations.snapshot())
        self.assertEqual(manager.pending(), [])
        self.new = dict(self.new, sha256="c"*64)
        self.hub.catalog.return_value = [self.new]
        manager.tick()
        self.hub.installations.thread.join(5)
        self.assertEqual(manager.pending()[0]["sha256"], self.new["sha256"])

    def test_busy_delay_is_bounded_and_separate_from_failure_backoff(self):
        self.manager.save_settings({"check": False})
        self.hub.active["sample"].update_guard = lambda _: nullcontext("busy")
        self.manager.queue_update(dict(self.new, manual=True), "queued")
        now = 1000
        for index, delay in enumerate((60, 300, 900, 3600, 3600), 1):
            with patch("dock_manager.time.time", return_value=now):
                self.manager.tick()
                self.hub.installations.thread.join(5)
                row = self.manager.pending()[0]
                self.assertEqual(row["next_retry_at"], now + delay)
                self.manager.tick()
                self.assertEqual(self.hub.stage_package.call_count, index)
            now += delay
        self.assertEqual(len(self.manager.events()), 1)
        with closing(self.hub.db()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM dock_update_backoff").fetchone()[0], 0)
        self.hub.requests["sample"] = 1
        self.manager.update(self.new)
        self.hub.requests.clear()
        self.assertEqual(len(self.manager.events()), 2)
        self.assertEqual(self.hub.stage_package.call_count, 5)

    def test_cancel_or_replace_during_claim_stage_guard_and_verification(self):
        self.manager.save_settings({"check": False})
        real_update = self.manager.update
        for step in ("claimed", "stage", "guard_blocked", "guard_clear", "verify"):
            with self.subTest(step=step):
                candidate = dict(self.new, manual=True)
                self.manager.queue_update(candidate, "original")
                generation = self.manager.pending()[0]["generation"]
                entered, resume = threading.Event(), threading.Event()

                def block(*args, **kwargs):
                    entered.set()
                    if not resume.wait(8):
                        raise RuntimeError("test timeout")

                def update(*args, **kwargs):
                    if step == "claimed":
                        block()
                    return real_update(*args, **kwargs)

                @contextmanager
                def guard(_):
                    if step.startswith("guard"):
                        block()
                    yield "busy" if step == "guard_blocked" else ""

                self.hub.active["sample"].update_guard = guard
                self.hub.stage_package.side_effect = block if step == "stage" else None
                self.hub.verify_package.side_effect = block if step == "verify" else None
                with patch.object(self.manager, "update", side_effect=update):
                    self.manager.tick()
                    try:
                        self.assertTrue(entered.wait(5))
                        self.manager.cancel_pending("sample")
                        self.assertEqual(self.manager.pending(), [])
                        if step != "guard_blocked":
                            self.manager.queue_update(candidate, "replacement")
                            self.assertNotEqual(generation, self.manager.pending()[0]["generation"])
                        expected = self.manager.pending()
                    finally:
                        resume.set()
                        self.hub.installations.thread.join(5)
                self.assertEqual(self.hub.installations.snapshot()["state"], "cancelled")
                self.assertEqual(self.manager.pending(), expected)
                self.assertEqual(self.manager.events(), [])
                self.hub.change.assert_not_called()
                self.hub.install.assert_not_called()

    def test_cancel_after_commit_is_rejected_and_completion_keeps_new_request(self):
        self.manager.save_settings({"check": False})
        self.hub.active["sample"].update_guard = lambda _: nullcontext("")
        candidate = dict(self.new, manual=True)
        self.manager.queue_update(candidate, "original")
        entered, resume = threading.Event(), threading.Event()
        self.hub.install.side_effect = lambda *args, **kwargs: (entered.set(), resume.wait(8))
        self.manager.tick()
        try:
            self.assertTrue(entered.wait(5))
            with self.assertRaisesRegex(ModuleError, "提交"):
                self.manager.cancel_pending("sample")
            self.manager.queue_update(candidate, "replacement")
            expected = self.manager.pending()
        finally:
            resume.set()
            self.hub.installations.thread.join(5)
        self.assertEqual(self.hub.installations.snapshot()["result"], {"delayed": False})
        self.assertEqual(self.manager.pending(), expected)
        self.hub.install.assert_called_once()

    def test_optional_provider_update_observes_capability_guard(self):
        observer = Addon(update_guard_targets=("capability:verify.v1",),
                         update_guard=lambda _: nullcontext("验证中"))
        self.hub.active["observer"] = observer
        provider = self.hub.active["sample"]
        provider.capabilities["verify.v2"] = True
        self.assertNotIn(("observer", observer), self.manager.update_protection(self.new, False)[2])
        provider.capabilities["verify.v1"] = True
        result = self.manager.update(self.new)
        self.assertTrue(result["delayed"])
        self.assertIn("验证中", result["reason"])
        self.hub.install.assert_not_called()

    def test_blockers_and_identity(self):
        grant = self.prompt()
        self.hub.active["sample"] = Addon()
        with self.assertRaises(ModuleError):
            self.manager.update(self.new, confirmation=grant)
        for key in ("version", "source", "sha256"):
            with self.assertRaises(ModuleError):
                self.manager.update(dict(self.new, **{key: "changed"}), confirmation=self.prompt())
        self.hub.active["observer"] = Addon(update_guard_targets=("sample",),
                                            update_guard=lambda _: nullcontext("忙碌"))
        self.assertNotIn("can_stop_update", self.manager.update(self.new))
        self.hub.active["observer"].update_guard = lambda _: nullcontext("")
        grant = self.prompt()
        self.hub.calls["sample"] = 1
        with self.assertRaises(ModuleError):
            self.manager.update(self.new, confirmation=grant)
        self.hub.calls.clear()
        self.hub.install.assert_not_called()

    def test_stop_failure_does_not_reinstall(self):
        self.hub.active["sample"].stop = Mock(side_effect=ModuleError("停止失败"))
        with self.assertRaisesRegex(ModuleError, "停止失败"):
            self.manager.update(self.new, confirmation=self.prompt())
        self.hub.install.assert_not_called()
        self.assertIn("sample", self.hub.stopping)
        self.hub.active["sample"].stop = None

    def test_long_stage_after_confirmation_restores_running_module(self):
        with patch("dock_manager.time.monotonic", return_value=10) as clock:
            grant = self.prompt()
            clock.return_value = 129
            self.hub.stage_package.side_effect = lambda *_: setattr(clock, "return_value", 300)
            result = self.manager.update(self.new, confirmation=grant)
        self.assertFalse(result["delayed"])
        self.hub.install.assert_called_once()
        self.assertEqual([call.args for call in self.hub.change.call_args_list],
                         [("sample", "stop"), ("sample", "start")])
        self.assertIn("sample", self.hub.active)

    def test_expired_confirmation_is_removed_before_staging(self):
        with patch("dock_manager.time.monotonic", return_value=10) as clock:
            grant = self.prompt()
            clock.return_value = 131
            with self.assertRaisesRegex(ModuleError, "已失效"):
                self.manager.update(self.new, confirmation=grant)
            self.assertNotIn("sample", self.manager.stop_confirmations)
            with self.assertRaises(ModuleError):
                self.manager.update(self.new, confirmation=grant)
        self.hub.stage_package.assert_not_called()
        self.hub.change.assert_not_called()

    def test_failed_stage_cannot_replay_confirmation(self):
        grant = self.prompt()
        self.hub.stage_package.side_effect = ModuleError("准备失败")
        with self.assertRaisesRegex(ModuleError, "准备失败"):
            self.manager.update(self.new, confirmation=grant)
        self.hub.stage_package.side_effect = None
        with self.assertRaisesRegex(ModuleError, "已失效"):
            self.manager.update(self.new, confirmation=grant)
        self.hub.stage_package.assert_called_once()
        self.hub.install.assert_not_called()

    def test_unapproved_dependent_started_during_stage_blocks_stop(self):
        installed = self.hub.installed.return_value
        installed["child"] = dict(installed["sample"], id="child", requires=["sample"])
        grant = self.prompt()
        self.hub.stage_package.side_effect = lambda *_: self.hub.active.update(child=Addon())
        with self.assertRaisesRegex(ModuleError, "已失效"):
            self.manager.update(self.new, confirmation=grant)
        self.assertEqual(set(self.hub.active), {"sample", "child"})
        self.hub.change.assert_not_called()
        self.hub.install.assert_not_called()

    def test_late_blocker_before_stop(self):
        self.hub.verify_package.side_effect = lambda _: self.hub.requests.update(sample=1)
        with self.assertRaises(ModuleError):
            self.manager.update(self.new, confirmation=self.prompt())
        self.hub.requests.clear()
        self.hub.change.assert_not_called()
        self.hub.install.assert_not_called()

    def test_new_start_failure_restores_running_old_version(self):
        with closing(self.hub.db()) as db, db:
            db.execute("DELETE FROM dock_origins WHERE id='sample'")
            db.execute("INSERT INTO modules VALUES ('sample', ?, ?, 1)",
                       (json.dumps(self.hub.installed()["sample"]), "a"*64))
        def install(source, name, *args, **kwargs):
            if source != "cache":
                self.manager.remember_origin(name, source)
        self.hub.install.side_effect = install
        change = self.hub.change.side_effect
        def fail_first_start(name, action):
            if action == "start" and self.hub.install.call_count == 1:
                raise ModuleError("启动失败")
            change(name, action)
        self.hub.change.side_effect = fail_first_start
        with self.assertRaisesRegex(ModuleError, "启动失败"):
            self.manager.update(self.new, confirmation=self.prompt())
        self.assertIn("sample", self.hub.active)
        self.assertEqual(self.hub.install.call_args.args[:3], ("cache", "sample", "1.0.0"))
        self.assertEqual(self.manager.events()[0]["status"], "已回退")
        self.assertNotIn("sample", self.manager.origins())
        self.assertTrue(self.manager.pending()[0]["paused"])

    def test_install_failure_restores_or_reports_manual_recovery(self):
        for failure in (None, ModuleError("回退失败")):
            self.hub.install.side_effect = [ModuleError("安装失败"), failure]
            with self.assertRaisesRegex(ModuleError, "人工处理" if failure else "安装失败"):
                self.manager.update(self.new, confirmation=self.prompt())
            self.assertEqual(self.hub.install.call_args.args[0], "cache")
            if not failure:
                self.assertIn("sample", self.hub.active)
                self.assertEqual(self.manager.origins()["sample"], "local")


class ManagerTests(unittest.TestCase):
    def test_failed_rollback_stop_preserves_live_selection_and_journal(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "sample", "1.0.0", GUARDED)
        release(root, "sample", "1.1.0", GUARDED)
        release(root, "child", "1.0.0", GUARDED, requires=["sample"])
        hub, manager = self.fixture(root)
        for key in ("sample", "child"):
            hub.install("local", key, "1.0.0")
            hub.change(key, "start")
        old = hub.installed()["sample"]["sha256"]
        candidate = manager.updates()[0]
        change = hub.change

        def fail_child(key, action):
            if (key, action) == ("child", "start"):
                hub.active["sample"].stop = Mock(side_effect=ModuleError("停止超时"))
                raise ModuleError("依赖启动失败")
            return change(key, action)

        with patch.object(hub, "change", side_effect=fail_child), self.assertRaisesRegex(ModuleError, "人工处理"):
            manager.update(candidate)
        self.assertIn("sample", hub.stopping)
        self.assertEqual(hub.installed()["sample"]["sha256"], candidate["sha256"])
        self.assertFalse(hub.installed()["child"]["running"])
        self.assertIn("人工处理", hub.errors["child"])
        for operation in (lambda: manager.update(candidate), lambda: hub.change("child", "remove"),
                          lambda: hub.change("child", "start")):
            with self.assertRaisesRegex(ModuleError, "回退未完成"):
                operation()
        with closing(hub.db()) as db:
            saved = dict(db.execute("SELECT id,digest FROM dock_update_recovery"))
            self.assertEqual(set(saved), {"child", "sample"})
            self.assertEqual(saved["sample"], old)
        hub.active["sample"].stop = None
        hub.change("sample", "stop")
        hub.close()
        restored, _ = self.fixture(root)
        restored.start_saved()
        self.assertEqual(restored.installed()["sample"]["sha256"], old)
        self.assertEqual(set(restored.active), {"child", "sample"})

    def test_updates_lazy_catalog_snapshot_preserves_selection(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        hub, manager = self.fixture(root)
        installed = {key: dict(version="1.0.0") for key in ("one", "two", "disabled", "unknown")}
        rows = [dict(id="one", source="local", version="1.1.0"),
                dict(id="two", source="bundled", version="1.0.1"),
                dict(id="one", source="local", version="1.10.0"),
                dict(id="one", source="local", version="2.0.0", retired=True),
                dict(id="one", source="bundled", version="3.0.0"),
                dict(id="disabled", source="off", version="2.0.0"),
                dict(id="unknown", source="local", version="2.0.0")]
        original = [dict(row) for row in rows]
        with patch.object(hub, "installed", return_value=installed), \
                patch.object(manager, "origins", return_value={}) as origins, \
                patch.object(manager, "sources", return_value=[dict(id="off", enabled=False)]), \
                patch.object(hub, "catalog", return_value=rows) as scan:
            self.assertEqual(manager.updates(), [])
            origins.return_value = dict(one="local", two="bundled", disabled="off")
            self.assertEqual(manager.updates(catalog=[]), [])
            expected = [original[2], original[1]]
            self.assertEqual(manager.updates(catalog=rows), expected)
            scan.assert_not_called()
            self.assertEqual(manager.updates(), expected)
            scan.assert_called_once_with()
            self.assertEqual(rows, original)

    def test_tampered_same_digest_or_rollback_blocks_update_before_stop(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for version in ("1.0.0", "1.0.1"):
            release(root, "sample", version, GUARDED)
        hub, manager = self.fixture(root)
        hub.install("local", "sample", "1.0.0")
        hub.change("sample", "start")
        original = hub.active["sample"]
        current = hub.installed()["sample"]
        (hub.location(current) / "unexpected.py").touch()
        for candidate in (dict(current, source="local"), manager.updates()[0]):
            with self.subTest(version=candidate["version"]), patch.object(hub, "_deactivate") as stop:
                with self.assertRaises(ModuleError):
                    manager.update(candidate)
                stop.assert_not_called()
                self.assertIs(hub.running_addon("sample"), original)

    def test_update_download_holds_reservation_but_no_mutex(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "sample", "1.0.0", GUARDED)
        raw = release(root, "sample", "1.0.1", GUARDED).read_bytes()
        hub, manager = self.fixture(root)
        hub.install("local", "sample", "1.0.0")
        hub.remote = hub.local.copy()
        candidate = dict(hub.remote[("sample", "1.0.1")], source="github")

        def fetch(*_):
            self.assertFalse(manager.update_lock.locked())
            self.assertFalse(hub.operations._is_owned())
            self.assertFalse(hub.lock._is_owned())
            with self.assertRaises(ModuleError):
                manager.update(candidate)
            return raw

        with patch.object(hub, "github_file", side_effect=fetch):
            self.assertFalse(manager.update(candidate)["delayed"])

    def test_rollback_rechecks_old_tree_after_failed_activation(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "sample", "1.0.0", GUARDED)
        release(root, "sample", "1.0.1", BROKEN)
        hub, manager = self.fixture(root)
        hub.install("local", "sample", "1.0.0")
        hub.change("sample", "start")
        entry = hub.location(hub.installed()["sample"]) / "__init__.py"
        marker = root / "untrusted"
        activate = hub._activate

        def activate_and_damage_previous(meta):
            if meta["version"] == "1.0.1":
                entry.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n" + GUARDED,
                                 encoding="utf-8")
            return activate(meta)

        with patch.object(hub, "_activate", side_effect=activate_and_damage_previous), \
                patch.object(hub, "github_file", side_effect=AssertionError("offline")):
            with self.assertRaises(ModuleError):
                manager.update(manager.updates()[0])
            self.assertFalse(marker.exists())
            self.assertNotIn("sample", hub.active)
            self.assertEqual(manager.events()[0]["status"], "需要处理")
            hub.start_saved()
            self.assertFalse(marker.exists())
            self.assertFalse(hub.installed()["sample"]["running"])

    def test_monitor_mail_defers_provider_update_without_partial_stop(self):
        from scripts.build_catalog import package_sources
        from test_service_monitor import ALLOWLIST, settings
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("mail-delivery", "service-monitor"):
            files = {key: path.read_bytes() for key, path in package_sources(ROOT / "modules_src" / name).items()
                     if key != "module.json"}
            release(root, name, "1.0.0", files.pop("__init__.py"), files=files)
        release(root, "mail-delivery", "1.0.1", GUARDED)
        hub, manager = self.fixture(root)
        entered, resume = threading.Event(), threading.Event()

        def smtp(*_):
            entered.set()
            resume.wait(5)

        with patch.dict("os.environ", TASKDOCK_SERVICE_MONITOR_TARGETS=ALLOWLIST):
            for name in ("mail-delivery", "service-monitor"):
                hub.install("local", name, "1.0.0")
                hub.change(name, "start")
        provider = hub.active["mail-delivery"]
        mail = sys.modules[hub.namespaces["mail-delivery"]]
        monitor = hub.active["service-monitor"]
        service = monitor.stop.__self__
        service.check_endpoint = lambda *_: ("timeout", None, None)
        candidate = manager.updates()[0]
        with patch.object(mail.Store, "mail", return_value={"host": "fixture"}), \
                patch.object(mail.notifications, "send_mail", side_effect=smtp):
            service.change("save", settings(enabled=True, email=True))
            try:
                self.assertTrue(entered.wait(2))
                self.assertIn("mail-delivery", monitor.update_guard_targets)
                with patch.object(hub, "_deactivate") as stop:
                    self.assertTrue(manager.update(candidate)["delayed"])
                    stop.assert_not_called()
                self.assertIs(hub.running_addon("mail-delivery"), provider)
                self.assertFalse(hub.stopping)
            finally:
                resume.set()
                if service.mail_worker:
                    service.mail_worker.join(2)
        self.assertFalse(manager.update(candidate)["delayed"])
        self.assertIsNot(hub.running_addon("mail-delivery"), provider)

    def test_retired_plugins_cannot_be_uploaded_installed_or_restored(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ("code-discovery", "code-redemption"):
                release(root, name, "1.0.0", WORKING)
            hub, manager = self.fixture(root)
            for name in ("code-discovery", "code-redemption"):
                row = hub.local[(name, "1.0.0")]
                with self.assertRaisesRegex(ModuleError, "已退役"):
                    hub.import_package((root / "packages" / name / "1.0.0.zip").read_bytes())
                with self.assertRaisesRegex(ModuleError, "已退役"):
                    hub.install("local", name, "1.0.0")
                with closing(hub.db()) as db, db:
                    db.execute("INSERT INTO modules VALUES (?, ?, ?, 1)", (name, json.dumps(row), row["sha256"]))
            self.assertEqual(set(manager.compatibility_check()), {"code-discovery", "code-redemption"})
            self.assertTrue(all(not row["running"] for row in hub.installed().values()))
    def test_update_preserves_enabled_flag_when_plugin_has_not_been_restored(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", GUARDED)
            release(root, "sample", "1.1.0", GUARDED)
            hub, manager = self.fixture(root)
            hub.install("local", "sample", "1.0.0")
            with closing(hub.db()) as db, db:
                db.execute("UPDATE modules SET running=1 WHERE id='sample'")
            manager.save_settings({"restore": False})
            self.assertFalse(manager.update(manager.updates()[0])["delayed"])
            self.assertEqual(hub.installed()["sample"]["version"], "1.1.0")
            self.assertTrue(hub.installed()["sample"]["running"])
            self.assertNotIn("sample", hub.active)
            hub.start_saved()
            self.assertIn("sample", hub.active)

    def fixture(self, folder):
        hub = Hub(folder / "data", folder)
        manager = DockManager(hub)
        self.addCleanup(hub.close)
        return hub, manager

    def test_invalid_and_disabled_remote_sources_leave_cache_available(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "sample", "1.0.0", WORKING)
        hub, manager = self.fixture(root)
        hub.install("local", "sample", "1.0.0")
        for bad in ([], {}, 0, None, "invalid"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ModuleError, "ID"):
                manager.source(bad)
            with self.assertRaisesRegex(ModuleError, "ID"):
                manager.select_origin("sample", bad)
            with self.assertRaisesRegex(ModuleError, "ID"):
                manager.save_source({"id": bad})
        with self.assertRaisesRegex(ModuleError, "仓库"):
            manager.save_source(dict(name="test", repository="test/.."))
        source = manager.save_source(dict(name="test", repository="test/plugins", enabled=False))
        with self.assertRaisesRegex(ModuleError, "停用"):
            hub.resolve_package(source["id"], "sample", "1.0.0")
        self.assertEqual(hub.resolve_package("cache", "sample", "1.0.0")["version"], "1.0.0")

    def test_first_install_and_manual_uninstall_not_reinstalled(self):
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(temp, ROOT / "catalog", bootstrap=True)
            hub = app.extensions["taskdock"]
            self.assertEqual(set(hub.installed()), {"automation-workspace"})
            self.assertIn("automation-workspace", hub.active)
            self.assertEqual(app.extensions["dock_manager"].origins()["automation-workspace"], "github")
            hub.change("automation-workspace", "remove")
            hub.close()
            app = create_app(temp, ROOT / "catalog", bootstrap=True)
            try:
                self.assertEqual(app.extensions["taskdock"].installed(), {})
            finally:
                app.extensions["taskdock"].close()

    def test_first_install_falls_back_when_newer_local_archive_is_damaged(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "automation-workspace", "9.0.0", WORKING).write_bytes(b"broken archive")
            app = create_app(root / "data", root, bootstrap=True)
            hub = app.extensions["taskdock"]
            try:
                self.assertIn("automation-workspace", hub.active)
                self.assertNotEqual(hub.installed()["automation-workspace"]["version"], "9.0.0")
                self.assertEqual(app.test_client().get("/health").status_code, 200)
                self.assertTrue(any(row["status"] == "失败" for row in hub.manager.events()))
            finally:
                hub.close()

    def test_failed_bootstrap_keeps_management_available(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(Hub, "stage_package",
                                                                 side_effect=ModuleError("package unavailable")):
            app = create_app(temp, ROOT / "catalog", bootstrap=True)
            hub = app.extensions["taskdock"]
            try:
                self.assertFalse(hub.installed())
                self.assertFalse(hub.manager.get_value("initialized"))
                self.assertEqual(app.test_client().get("/health").status_code, 200)
                self.assertEqual(app.test_client().get("/").status_code, 200)
            finally:
                hub.close()

    def test_first_install_stops_candidate_if_recording_start_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "automation-workspace", "9.0.0", """
from module_runtime import Addon
def create(context):
    return Addon(stop=lambda: (context.data / 'stopped-candidate').touch())
""")
            hub, manager = self.fixture(root)
            try:
                with closing(hub.db()) as db, db:
                    db.execute("""
                        CREATE TRIGGER fail_candidate_start BEFORE UPDATE OF running ON modules
                        WHEN NEW.running=1 AND json_extract(NEW.manifest, '$.version')='9.0.0'
                        BEGIN SELECT RAISE(ABORT, 'test: failed to record running state'); END
                    """)
                activate = hub.activate
                failed_namespaces = []

                def capture(meta):
                    activate(meta)
                    if meta["version"] == "9.0.0":
                        failed_namespaces.append(hub.namespaces[meta["id"]])

                with patch.object(hub, "activate", side_effect=capture):
                    manager.bootstrap()
                self.assertEqual(len(failed_namespaces), 1)
                self.assertNotIn(failed_namespaces[0], sys.modules)
                self.assertTrue((hub.root / "data" / "automation-workspace" / "stopped-candidate").is_file())
                workbench = hub.installed()["automation-workspace"]
                self.assertNotEqual(workbench["version"], "9.0.0")
                self.assertTrue(workbench["running"])
                self.assertEqual(set(hub.active), {"automation-workspace"})
            finally:
                hub.close()

    def test_dependency_plan_recheck_and_transitive_stop(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "base", "1.0.0", WORKING)
            release(root, "middle", "1.0.0", WORKING, requires=["base"])
            release(root, "leaf", "1.0.0", WORKING, requires=["middle", "base"])
            hub, manager = self.fixture(root)
            for key in ["base", "middle", "leaf"]:
                hub.install("local", key, "1.0.0")
            plan = manager.plan("leaf", "start")
            self.assertEqual([row["id"] for row in plan], ["base", "middle", "leaf"])
            hub.change("base", "start")
            with self.assertRaisesRegex(ModuleError, "重新确认"):
                manager.change_group("leaf", "start", plan)
            manager.change_group("leaf", "start", manager.plan("leaf", "start"))
            plan = manager.plan("base", "stop")
            self.assertEqual([row["id"] for row in plan], ["leaf", "middle", "base"])
            manager.change_group("base", "stop", plan)
            self.assertFalse(hub.active)
            hub.close()

    def test_deferred_update_retry_cancel_and_policy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", GUARDED)
            release(root, "sample", "1.1.0", GUARDED)
            hub, manager = self.fixture(root)
            manager.save_settings({"check": False})
            hub.install("local", "sample", "1.0.0")
            hub.change("sample", "start")
            busy = root / "data/data/sample/busy"
            busy.touch()
            candidate = manager.updates()[0]
            self.assertTrue(manager.update(candidate, automatic=True)["delayed"])
            self.assertEqual(len(manager.pending()), 1)
            busy.unlink()
            manager.tick()
            self.assertEqual(hub.installed()["sample"]["version"], "1.0.0")
            manager.save_settings({"policies": {"sample": "auto"}})
            with patch("dock_manager.time.time", return_value=manager.pending()[0]["next_retry_at"]):
                manager.tick()
            hub.installations.thread.join(5)
            self.assertEqual(hub.installed()["sample"]["version"], "1.1.0")
            self.assertIn("sample", hub.active)
            self.assertEqual(manager.pending(), [])
            hub.close()

    def test_update_failure_restores_dependents_and_origin(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", GUARDED)
            release(root, "sample", "1.1.0", BROKEN)
            release(root, "child", "1.0.0", GUARDED, requires=["sample"])
            hub, manager = self.fixture(root)
            for key in ["sample", "child"]:
                hub.install("local", key, "1.0.0")
                hub.change(key, "start")
            with self.assertRaises(ModuleError):
                manager.update(manager.updates()[0])
            self.assertEqual(hub.installed()["sample"]["version"], "1.0.0")
            self.assertEqual(set(hub.active), {"sample", "child"})
            self.assertEqual(manager.origins()["sample"], "local")
            self.assertEqual(manager.events()[0]["status"], "已回退")
            hub.close()

    def test_manual_deferred_failure_is_paused_until_explicit_retry(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", GUARDED)
            release(root, "sample", "1.1.0", BROKEN)
            hub, manager = self.fixture(root)
            manager.save_settings({"check": False, "policies": {"sample": "auto"}})
            hub.install("local", "sample", "1.0.0")
            hub.change("sample", "start")
            busy = root / "data/data/sample/busy"
            busy.touch()
            candidate = manager.updates()[0]
            self.assertTrue(manager.update(candidate)["delayed"])
            busy.unlink()
            with patch("dock_manager.time.time", return_value=manager.pending()[0]["next_retry_at"]):
                manager.tick()
            hub.installations.thread.join(5)
            self.assertEqual(hub.installations.snapshot()["state"], "failed")
            original = hub.active["sample"]
            manager = DockManager(hub)
            self.assertTrue(manager.pending()[0]["paused"])
            manager.tick()
            self.assertIs(hub.active["sample"], original)
            busy.touch()
            self.assertTrue(manager.update(candidate)["delayed"])
            self.assertFalse(manager.pending()[0].get("paused"))
            hub.close()

    def test_invalid_graph_does_not_restart_running_group(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "base", "1.0.0", GUARDED)
            release(root, "child", "1.0.0", GUARDED, requires=["base"])
            release(root, "base", "1.1.0", GUARDED, requires=["child"])
            hub, manager = self.fixture(root)
            for name in ("base", "child"):
                hub.install("local", name, "1.0.0")
                hub.change(name, "start")
            base, child = hub.active["base"], hub.active["child"]
            with self.assertRaisesRegex(ModuleError, "循环依赖"):
                manager.update(manager.updates()[0])
            self.assertIs(hub.active["base"], base)
            self.assertIs(hub.active["child"], child)
            hub.close()

    def test_slow_update_guard_does_not_hold_lifecycle_lock(self):
        from contextlib import contextmanager

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", GUARDED)
            release(root, "sample", "1.1.0", GUARDED)
            release(root, "unrelated", "1.0.0", WORKING)
            hub, manager = self.fixture(root)
            for name in ("sample", "unrelated"):
                hub.install("local", name, "1.0.0")
                hub.change(name, "start")
            entered, resume, stopped = threading.Event(), threading.Event(), threading.Event()

            @contextmanager
            def guard(_minutes):
                entered.set()
                resume.wait(5)
                yield ""

            hub.active["sample"].update_guard = guard
            candidate = manager.updates()[0]
            hub.installations.submit("sample", candidate["version"], lambda: manager.update(candidate))
            worker = threading.Thread(target=lambda: (hub.change("unrelated", "stop"), stopped.set()))
            try:
                self.assertTrue(entered.wait(3))
                worker.start()
                self.assertTrue(stopped.wait(2))
            finally:
                resume.set()
                if worker.ident is not None:
                    worker.join(5)
                hub.installations.thread.join(5)
            self.assertEqual(hub.installations.snapshot()["state"], "succeeded")
            self.assertEqual(hub.installed()["sample"]["version"], "1.1.0")
            hub.close()

    def test_declared_optional_guard_defers_update_if_provider_restarts(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "sample", "1.0.0", GUARDED)
        release(root, "sample", "1.1.0", GUARDED)
        release(root, "observer", "1.0.0", GUARDED.replace(
            "update_guard=guard", "update_guard=guard, update_guard_targets=('sample',)"))
        hub, manager = self.fixture(root)
        for name in ("sample", "observer"):
            hub.install("local", name, "1.0.0")
            hub.change(name, "start")
        original = hub.active["observer"]
        entered, resume = threading.Event(), threading.Event()

        @contextmanager
        def paused(_minutes):
            entered.set()
            resume.wait(5)
            yield ""

        original.update_guard = paused
        candidate = manager.updates()[0]
        hub.installations.submit("sample", candidate["version"], lambda: manager.update(candidate))
        try:
            self.assertTrue(entered.wait(3))
            hub.change("observer", "stop")
            hub.change("observer", "start")
        finally:
            resume.set()
            hub.installations.thread.join(5)
        self.assertIsNot(hub.active["observer"], original)
        self.assertTrue(hub.installations.snapshot()["result"]["delayed"])
        self.assertEqual(hub.installed()["sample"]["version"], "1.0.0")

    def test_native_reservation_blocks_business_entry_and_releases_on_guard_error(self):
        def unknown(_):
            raise RuntimeError("fixture unavailable")

        gate = UpdateReservation(unknown)
        def probe():
            with gate.guard(10) as reason:
                self.assertTrue(reason)

        gate.wrap(probe)()
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            with gate.guard(10):
                self.fail("guard error unexpectedly allowed update")
        gate.reason = lambda _: ""
        with gate.guard(10) as reason:
            self.assertFalse(reason)
            with self.assertRaises(ModuleError):
                gate.wrap(lambda: None)()
        self.assertEqual(gate.wrap(lambda: 42)(), 42)

    def test_multiple_sources_no_credential_echo_and_origin_pinning(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", GUARDED)
            release(root, "sample", "1.1.0", GUARDED)
            hub, manager = self.fixture(root)
            source = manager.save_source(dict(name="测试源", repository="test/plugins", token="test_only_token"))
            self.assertTrue(source["has_token"])
            self.assertNotIn("test_only_token", json.dumps(manager.sources()))
            seen = []
            def upstream(request):
                seen.append((request.url.path, request.headers.get("Authorization")))
                return httpx.Response(200, content=(root / "catalog.json").read_bytes())
            hub.transport = httpx.MockTransport(upstream)
            manager.refresh()
            self.assertTrue(any("/test/plugins/" in path and auth == "Bearer test_only_token" for path, auth in seen))
            hub.install("local", "sample", "1.0.0")
            self.assertEqual(manager.updates()[0]["source"], "local")
            manager.select_origin("sample", source["id"])
            self.assertEqual(manager.updates()[0]["source"], source["id"])
            with self.assertRaises(ModuleError):
                manager.remove_source(source["id"])
            manager.save_source({**source, "enabled": False})
            self.assertEqual(manager.updates(), [])
            manager.select_origin("sample", "local")
            manager.remove_source(source["id"])
            hub.close()

    def test_compatibility_disables_module_and_consumers(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", GUARDED)
            release(root, "sample", "1.1.0", GUARDED)
            release(root, "child", "1.0.0", GUARDED, requires=["sample"])
            hub, manager = self.fixture(root)
            for key in ["sample", "child"]:
                hub.install("local", key, "1.0.0")
            with closing(hub.db()) as db, db:
                meta = hub.installed()["sample"]
                meta["framework"] = {"max": "2.0.0"}
                db.execute("UPDATE modules SET manifest=?,running=1 WHERE id='sample'", (json.dumps(meta),))
                db.execute("UPDATE modules SET running=1 WHERE id='child'")
            disabled = manager.compatibility_check()
            self.assertEqual(set(disabled), {"sample", "child"})
            hub.start_saved()
            self.assertFalse(hub.active)
            self.assertFalse(any(row["running"] for row in hub.installed().values()))
            self.assertIn("升级", hub.errors["sample"])
            manager.update(manager.updates()[0])
            self.assertNotIn("sample", hub.errors)
            self.assertNotIn("sample", hub.active)
            hub.close()

    def test_startup_checks_immediately_and_can_be_disabled(self):
        with tempfile.TemporaryDirectory() as temp:
            hub, manager = self.fixture(Path(temp))
            checked = threading.Event()
            with patch.object(manager, "refresh", side_effect=checked.set):
                manager.start()
                self.assertTrue(checked.wait(2))
                manager.close()
            hub.close()

    def test_api_auth_settings_and_group_confirmation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "base", "1.0.0", WORKING)
            release(root, "child", "1.0.0", WORKING, requires=["base"])
            app = create_app(root / "data", root, background=False, bootstrap=False)
            hub = app.extensions["taskdock"]
            client = app.test_client()
            headers = plugin_headers(client)
            try:
                for route in ["settings", "sources", "about", "modules"]:
                    self.assertEqual(client.get("/api/" + route).status_code, 403)
                self.assertEqual(client.post("/api/settings", headers=headers, json={"theme":"dark"}).json["theme"], "dark")
                self.assertEqual(client.post("/api/settings", headers=headers, json={"guard":0}).status_code, 400)
                for key in ["base", "child"]:
                    hub.install("local", key, "1.0.0")
                self.assertEqual(client.post("/api/modules", headers=headers, json={"id":"child","action":"start"}).status_code, 400)
                plan = client.post("/api/plan", headers=headers, json={"id":"child","action":"start"}).json["plan"]
                self.assertEqual(client.post("/api/modules", headers=headers, json={"id":"child","action":"start","plan":plan}).status_code, 200)
                self.assertEqual(set(hub.active), {"base", "child"})
            finally:
                hub.close()

    def test_workspace_guard_reserves_scheduler_without_blocking_shutdown(self):
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(temp, ROOT / "catalog", bootstrap=True)
            hub = app.extensions["taskdock"]
            try:
                addon = hub.active["automation-workspace"]
                store, tasks = addon.wsgi.extensions["workspace"]
                store.save_settings({**store.settings(), "auto_sign": False, "auto_redeem": False})
                tasks.next_due = float("inf")
                tasks.schedule_signature = tasks.schedule_config()
                # Initialization can briefly own the scheduler lock.
                self.assertTrue(tasks.scheduler_lock.acquire(timeout=3))
                tasks.scheduler_lock.release()
                with addon.update_guard(10) as reason:
                    self.assertFalse(reason)
                    self.assertFalse(tasks.launch(lambda: None))
                with tasks.scheduler_lock, addon.update_guard(10) as reason:
                    self.assertTrue(reason)
                with addon.update_guard(10) as reason:
                    self.assertFalse(reason)
                    hub.change("automation-workspace", "stop")
                self.assertFalse(tasks.maintenance.is_set())
            finally:
                hub.close()

    def test_conflicting_capability_is_disabled_during_startup(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            code = "from module_runtime import Addon\ndef create(context):\n    return Addon(capabilities={'test.unique.v1': {}})\n"
            release(root, "first", "1.0.0", code)
            release(root, "second", "1.0.0", code)
            hub, manager = self.fixture(root)
            for name in ["first", "second"]:
                hub.install("local", name, "1.0.0")
            with closing(hub.db()) as db, db:
                db.execute("UPDATE modules SET running=1")
            hub.start_saved()
            self.assertEqual(len(hub.active), 1)
            stopped = next(name for name in ["first", "second"] if name not in hub.active)
            self.assertFalse(hub.installed()[stopped]["running"])
            self.assertIn("冲突", hub.errors[stopped])
            hub.close()

    def test_fixed_policy_does_not_cancel_explicit_deferred_request(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", GUARDED)
            release(root, "sample", "1.1.0", GUARDED)
            hub, manager = self.fixture(root)
            manager.save_settings({"check": False, "policies": {"sample": "fixed"}})
            hub.install("local", "sample", "1.0.0")
            hub.change("sample", "start")
            busy = root / "data/data/sample/busy"
            busy.touch()
            candidate = {**manager.updates()[0], "manual": True}
            manager.update(candidate)
            busy.unlink()
            with patch("dock_manager.time.time", return_value=manager.pending()[0]["next_retry_at"]):
                manager.tick()
            hub.installations.thread.join(5)
            self.assertEqual(hub.installed()["sample"]["version"], "1.1.0")
            hub.close()

    def test_remote_check_does_not_hold_lifecycle_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            hub, manager = self.fixture(Path(temp))
            entered, finish = threading.Event(), threading.Event()
            def slow_source(*args):
                entered.set()
                finish.wait(3)
                return b'{"modules":[]}'
            with patch.object(hub, "github_file", side_effect=slow_source):
                worker = threading.Thread(target=manager.refresh)
                worker.start()
                try:
                    self.assertTrue(entered.wait(2))
                    acquired = hub.operations.acquire(blocking=False)
                    if acquired:
                        hub.operations.release()
                    self.assertTrue(acquired)
                finally:
                    finish.set()
                    worker.join(3)
                self.assertFalse(worker.is_alive())
            hub.close()
