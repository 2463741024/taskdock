import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from dock_manager import DockManager
from module_runtime import Hub, ModuleError
from test_manager import GUARDED
from test_runtime import BROKEN, ROOT, release


class FrameworkRecoveryTests(unittest.TestCase):
    def test_deferred_automatic_update_tracks_current_catalog(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", GUARDED)
            release(root, "sample", "2.0.0", GUARDED)
            hub, manager = self.open_hub(root)
            hub.install("local", "sample", "1.0.0")
            hub.change("sample", "start")
            manager.save_settings({"check": False, "policies": {"sample": "auto"}})
            busy = root / "data/data/sample/busy"
            busy.touch()
            self.assertTrue(manager.update(manager.updates()[0], automatic=True)["delayed"])
            release(root, "sample", "3.0.0", GUARDED)
            index = root / "catalog.json"
            catalog = json.loads(index.read_text())
            catalog["modules"] = [row for row in catalog["modules"] if row["version"] != "2.0.0"]
            index.write_text(json.dumps(catalog))
            hub.refresh_local()
            busy.unlink()
            manager.tick()
            hub.installations.thread.join(8)
            self.assertEqual(hub.installed()["sample"]["version"], "3.0.0")
            self.assertEqual(manager.pending(), [])

    def open_hub(self, root):
        hub = Hub(root / "data", root)
        self.addCleanup(hub.close)
        return hub, DockManager(hub)

    def test_restart_recovers_interrupted_version_switch(self):
        child = """
import os, sys
from pathlib import Path
from dock_manager import DockManager
from module_runtime import Hub

root, phase = Path(sys.argv[1]), sys.argv[2]
hub = Hub(root / 'data', root)
manager = DockManager(hub)
hub.start_saved()
install = hub.install
change = hub.change
def interrupt_install(*args, **kwargs):
    if phase == 'before-install':
        os._exit(73)
    install(*args, **kwargs)
    if phase == 'after-install':
        os._exit(73)
def interrupt_change(name, action):
    change(name, action)
    if phase == 'during-restart' and name == 'base' and action == 'start':
        os._exit(73)
hub.install = interrupt_install
hub.change = interrupt_change
candidate = next(row for row in hub.catalog() if row['source'] == 'local' and row['version'] == '2.0.0')
manager.update(candidate)
"""
        for phase in ("before-install", "after-install", "during-restart"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                release(root, "base", "1.0.0", GUARDED)
                release(root, "base", "2.0.0", GUARDED)
                release(root, "child", "1.0.0", GUARDED, requires=["base"])
                release(root, "idle", "1.0.0", GUARDED, requires=["base"])
                hub, manager = self.open_hub(root)
                for name in ("base", "child", "idle"):
                    hub.install("local", name, "1.0.0")
                for name in ("base", "child"):
                    hub.change(name, "start")
                source = manager.save_source(dict(name="custom", repository="test/private"))
                manager.select_origin("base", source["id"])
                hub.close()

                result = subprocess.run([sys.executable, "-B", "-c", child, str(root), phase],
                                        cwd=ROOT, capture_output=True, timeout=20)
                self.assertEqual(result.returncode, 73, result.stderr)
                reopened, recovered = self.open_hub(root)
                reopened.start_saved()
                self.assertEqual(set(reopened.active), {"base", "child"})
                self.assertEqual(reopened.installed()["base"]["version"], "1.0.0")
                self.assertEqual(recovered.origins()["base"], source["id"])
                self.assertEqual(recovered.events()[0]["status"], "已回退")
                candidate = next(row for row in reopened.catalog() if row["source"] == "local"
                                 and row["id"] == "base" and row["version"] == "2.0.0")
                recovered.update(candidate)
                reopened.close()
                committed, _ = self.open_hub(root)
                committed.start_saved()
                self.assertEqual(set(committed.active), {"base", "child"})
                self.assertEqual(committed.installed()["base"]["version"], "2.0.0")
                committed.close()

    def test_delayed_or_failing_update_leaves_a_turn_for_other_plugins(self):
        for blocked in ("guard", "failure"):
            with self.subTest(blocked=blocked), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                for name in ("alpha", "bravo"):
                    release(root, name, "1.0.0", GUARDED)
                    release(root, name, "2.0.0", BROKEN if name == "alpha" and blocked == "failure" else GUARDED)
                hub, manager = self.open_hub(root)
                manager.save_settings(dict(check=False, policies={"alpha": "auto", "bravo": "auto"}))
                for name in ("alpha", "bravo"):
                    hub.install("local", name, "1.0.0")
                    hub.change(name, "start")
                if blocked == "guard":
                    (root / "data/data/alpha/busy").touch()
                manager.tick()
                hub.installations.thread.join(5)
                self.assertEqual(hub.installed()["alpha"]["version"], "1.0.0")
                self.assertEqual(hub.installations.snapshot()["state"], "succeeded" if blocked == "guard" else "failed")
                hub.close()
                reopened, manager = self.open_hub(root)
                reopened.start_saved()
                manager.tick()
                reopened.installations.thread.join(5)
                self.assertEqual(reopened.installed()["bravo"]["version"], "2.0.0")
                self.assertEqual(reopened.installed()["alpha"]["version"], "1.0.0")
                reopened.close()

    def test_remove_cleans_source_and_pending_and_repairs_old_references(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", GUARDED)
            hub, manager = self.open_hub(root)
            source = manager.save_source(dict(name="custom", repository="test/private"))
            hub.install("local", "sample", "1.0.0")
            manager.select_origin("sample", source["id"])
            manager.queue_update(dict(id="sample"), "busy")
            with self.assertRaises(ModuleError):
                manager.remove_source(source["id"])
            hub.change("sample", "remove")
            self.assertNotIn("sample", manager.origins())
            self.assertEqual(manager.pending(), [])
            manager.remove_source(source["id"])

            old = manager.save_source(dict(name="legacy", repository="test/legacy"))
            manager.remember_origin("already-removed", old["id"])
            hub.close()
            reopened, migrated = self.open_hub(root)
            self.assertNotIn("already-removed", migrated.origins())
            migrated.remove_source(old["id"])
            reopened.close()
