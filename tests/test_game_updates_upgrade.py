import json
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from module_runtime import Hub
from dock_manager import DockManager
from scripts import game_updates_maintenance as maintenance
from test_runtime import ROOT


class GameReminderUpgrade(unittest.TestCase):
    def test_offline_addition_preserves_existing_install_and_business_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data, backup = root / "data", root / "backup"
            backup.mkdir()
            hub = Hub(data, ROOT / "catalog")
            hub.install("local", "miyoushe-account", "1.1.1")
            DockManager(hub)
            with closing(hub.db()) as db, db:
                db.execute("UPDATE modules SET running=1")
            hub.close()
            sentinel = data / "data/miyoushe-account/example.txt"
            sentinel.parent.mkdir(parents=True)
            sentinel.write_text("synthetic-business-data")
            before = maintenance.snapshot(data)

            def run(action):
                # The historical deployment tool deliberately requires its original image.
                with patch.object(maintenance, "FRAMEWORK_VERSION", "2.1.9"), patch(
                        "sys.argv", ["maintenance", action, "--data", str(data), "--backup",
                                     str(backup), "--catalog", str(ROOT / "catalog")]):
                    maintenance.main()

            run("snapshot")
            with patch.dict(os.environ, TASKDOCK_BEFORE=json.dumps(before)):
                run("apply")
            hub = Hub(data, ROOT / "catalog")
            manager = DockManager(hub)
            self.assertEqual(manager.origins()["game-updates"], "github")
            hub.close()
            run("verify")
            self.assertEqual(sentinel.read_text(), "synthetic-business-data")
            self.assertEqual(maintenance.snapshot(data)["miyoushe-account"], before["miyoushe-account"])
            self.assertTrue(maintenance.snapshot(data)["game-updates"]["enabled"])
            with self.assertRaisesRegex(AssertionError, "already installed"):
                run("snapshot")
            hub = Hub(data, ROOT / "catalog")
            manager = DockManager(hub)
            manager.remember_origin("miyoushe-account", "unexpected-origin")
            hub.close()
            with self.assertRaisesRegex(AssertionError, "dock_origins"):
                run("verify")
