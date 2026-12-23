import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from module_runtime import Hub
from scripts import unified_maintenance as maintenance
from scripts import pages_maintenance
from scripts import retry_maintenance
from scripts import framework_maintenance
from test_runtime import ROOT


class UnifiedUpgrade(unittest.TestCase):
    def test_offline_upgrade_preserves_flags_config_and_unrelated_modules(self):
        self.exercise_upgrade(maintenance, "2.1.6")

    def test_offline_pages_upgrade_preserves_flags_config_and_unrelated_modules(self):
        self.exercise_upgrade(pages_maintenance, "2.1.7")

    def test_offline_retry_upgrade_preserves_flags_config_and_unrelated_modules(self):
        self.exercise_upgrade(retry_maintenance, "2.1.7")

    def test_offline_framework_upgrade_preserves_flags_config_and_unrelated_modules(self):
        self.exercise_upgrade(framework_maintenance, "2.1.8")

    def exercise_upgrade(self, maintenance, framework):
        old_versions = {"automation-workspace": "1.2.2", "miyoushe-sign": "1.1.1",
                        "ai-checkin": "1.1.0", "skland-sign": "1.0.0", "mail-delivery": "1.2.0",
                        "miyoushe-account": "1.1.0", "skland-account": "1.0.2"}
        if maintenance is framework_maintenance:
            old_versions.update({
                "automation-workspace": "1.2.7", "ai-checkin": "1.3.0",
                "skland-sign": "1.2.0", "mail-delivery": "1.3.2",
                "miyoushe-account": "1.1.1", "miyoushe-sign": "1.3.0",
                "skland-account": "1.0.3", "genshin-redeem": "1.1.0",
                "genshin-events": "1.0.3", "webpage-monitor": "1.0.0",
            })
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data, backup = root / "data", root / "backup"
            backup.mkdir()
            hub = Hub(data, ROOT / "catalog")
            try:
                for name in dict.fromkeys(("miyoushe-account", "skland-account", *old_versions)):
                    hub.install("local", name, old_versions[name])
                with closing(hub.db()) as db, db:
                    db.execute("UPDATE modules SET running=1 WHERE id<>'ai-checkin'")
            finally:
                hub.close()
            config = data / "data/skland-sign/state.sqlite3"
            config.parent.mkdir(parents=True)
            with closing(sqlite3.connect(config)) as db, db:
                db.execute("CREATE TABLE config (id INTEGER PRIMARY KEY,value TEXT)")
                db.execute("INSERT INTO config VALUES (1,?)", ('{"auto":false,"email":false}',))
            original = config.read_bytes()
            before = maintenance.snapshot(data)

            def run(action):
                args = ["maintenance", action, "--data", str(data), "--backup", str(backup),
                        "--catalog", str(ROOT / "catalog")]
                # Keep the historical deployment guard intact while testing its fixed release.
                with patch("sys.argv", args), patch.object(maintenance, "FRAMEWORK_VERSION", framework):
                    maintenance.main()

            run("snapshot")
            with patch.dict(os.environ, TASKDOCK_BEFORE=json.dumps(before)):
                run("apply")
            self.assertEqual(config.read_bytes(), original)
            run("verify")
            self.assertFalse(maintenance.snapshot(data)["ai-checkin"]["enabled"])
            with closing(sqlite3.connect(config)) as db, db:
                db.execute("UPDATE config SET value='changed' WHERE id=1")
            with self.assertRaisesRegex(AssertionError, "configuration changed"):
                run("verify")
