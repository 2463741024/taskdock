import hashlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

from app import create_app
from dock_manager import DockManager
from lan_access import set_password
from module_runtime import FRAMEWORK_VERSION, Hub
from scripts.audit_maintenance import snapshot
from scripts.build_layout_release import RELEASE_DIR
from scripts.offline_2_1_11 import RELEASE, TARGETS
from test_runtime import ROOT


class HistoricalOfflineRelease(unittest.TestCase):
    def test_real_archive_upgrades_only_the_clone_and_preserves_rollback(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory).resolve()
            archive, unpacked = tmp / "release.tar.gz", tmp / "release"
            original, candidate, evidence = tmp / "original", tmp / "candidate", tmp / "evidence"
            evidence.mkdir()

            def script(name, *args):
                return subprocess.run([sys.executable, "-B", str(name), *map(str, args)],
                                      check=True, capture_output=True, timeout=30).stdout

            if RELEASE == FRAMEWORK_VERSION:
                script(ROOT / "scripts/build_offline_2_1_11.py", "--output", archive)
            else:
                archive = RELEASE_DIR / f"taskdock-upgrade-{RELEASE}.tar.gz"
                if not archive.is_file():
                    self.skipTest(f"historical TaskDock {RELEASE} release archive is unavailable")
            with tarfile.open(archive) as bundle:
                self.assertFalse(any("captcha" in name or name.startswith("data/") for name in bundle.getnames()))
                bundle.extractall(unpacked, filter="data")
            hub = Hub(original, ROOT / "catalog")
            installed = {
                "automation-workspace": "1.3.2", "ai-checkin": "1.4.1", "mail-delivery": "1.3.3",
                "miyoushe-account": "1.1.2", "genshin-notes": "1.0.2",
            }
            try:
                for name, version in installed.items():
                    hub.install("local", name, version)
                manager = DockManager(hub)
                manager.bootstrap()
                manager.save_settings({"check": False, "startup_check": False, "theme": "dark"})
            finally:
                hub.close()
            set_password(original / "lan-password.hash", "synthetic-review-password")
            old_state = snapshot(original)
            old_hash = hashlib.sha256((original / "modules.sqlite3").read_bytes()).hexdigest()
            shutil.copytree(original, candidate)
            for action in ("snapshot", "apply", "verify"):
                result = script(unpacked / "scripts/offline_2_1_11.py", action, "--data", candidate,
                                "--catalog", unpacked / "catalog", "--backup", evidence)
                if action == "apply":
                    self.assertIn(b"OFFLINE_UPGRADE_VERIFIED", result)
            self.assertEqual({name: row["version"] for name, row in snapshot(candidate).items()},
                             {name: TARGETS.get(name, version) for name, version in installed.items()})
            self.assertEqual(snapshot(original), old_state)
            self.assertEqual(hashlib.sha256((original / "modules.sqlite3").read_bytes()).hexdigest(), old_hash)
            for volume in (candidate, original):
                app = create_app(volume, unpacked / "catalog", lan_host="192.0.2.1", background=False)
                try:
                    self.assertEqual(app.test_client().get("/health").status_code, 200)
                    self.assertEqual(app.test_client().get("/api/modules").status_code, 401)
                    self.assertEqual(set(app.extensions["taskdock"].installed()), set(installed))
                finally:
                    app.extensions["taskdock"].close()
