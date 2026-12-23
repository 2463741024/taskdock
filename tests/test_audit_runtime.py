import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

from dock_manager import DockManager
from installation_tasks import InstallationTasks
from module_runtime import Hub, MAX_ARCHIVE, MAX_CATALOG_BYTES, ModuleError, read_limited
from plugin_environment import EnvironmentError, EnvironmentManager
from test_runtime import WORKING, release


class RuntimeAudit(unittest.TestCase):
    def test_local_reader_never_requests_unbounded_content(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "large"
            path.write_bytes(b"x" * 20)
            with path.open("rb") as source, patch("module_runtime.open", create=True) as reader:
                stream = reader.return_value.__enter__.return_value
                stream.read.side_effect = source.read
                with self.assertRaisesRegex(ModuleError, "大小"):
                    read_limited(path, 10)
                stream.read.assert_called_once_with(11)

    def test_oversized_local_package_keeps_existing_selection(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", WORKING)
            oversized = release(root, "sample", "2.0.0", WORKING)
            oversized.write_bytes(b"x" * (MAX_ARCHIVE + 1))
            hub = Hub(root / "data", root)
            try:
                hub.install("local", "sample", "1.0.0")
                with self.assertRaisesRegex(ModuleError, "大小"):
                    hub.install("local", "sample", "2.0.0")
                self.assertEqual(hub.installed()["sample"]["version"], "1.0.0")
            finally:
                hub.close()

    @unittest.skipUnless(os.name == "nt" or hasattr(os, "waitid"),
                         "descendant cleanup after parent exit needs Windows jobs or waitid")
    def test_exited_dependency_command_cleans_descendants(self):
        child = (
            "from pathlib import Path\n"
            "import time\n"
            "Path('child.ready').touch()\n"
            "deadline = time.monotonic() + 10\n"
            "while not Path('continue').exists():\n"
            "    if time.monotonic() >= deadline:\n"
            "        raise SystemExit(1)\n"
            "    time.sleep(0.01)\n"
            "Path('child.finished').touch()\n"
        )
        parent = (
            "from pathlib import Path\n"
            "import os, subprocess, sys, time\n"
            "stream = None if sys.argv[2] == 'True' else subprocess.DEVNULL\n"
            "subprocess.Popen([sys.executable, '-c', sys.argv[1]], stdout=stream, stderr=stream, "
            "creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)\n"
            "deadline = time.monotonic() + 5\n"
            "while not Path('child.ready').exists():\n"
            "    if time.monotonic() >= deadline:\n"
            "        raise SystemExit(1)\n"
            "    time.sleep(0.01)\n"
            "print('dependency complete', flush=True)\n"
        )

        for inherit_output in (True, False):
            with self.subTest(inherit_output=inherit_output), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                tasks = MagicMock(spec=InstallationTasks)
                manager = EnvironmentManager(root, None, tasks)
                failures = []
                command = [sys.executable, "-c", parent, child, str(inherit_output)]

                def run():
                    try:
                        manager.run(command, root, "sample")
                    except Exception as exc:
                        failures.append(exc)

                worker = threading.Thread(target=run, daemon=True)
                worker.start()
                try:
                    worker.join(6)
                    self.assertFalse(worker.is_alive(), "descendant blocked command cleanup")
                    self.assertEqual(failures, [])
                    self.assertTrue((root / "child.ready").exists())
                    tasks.report.assert_called_once_with("sample", "dependency complete")
                    (root / "continue").touch()
                    time.sleep(0.4)
                    self.assertFalse((root / "child.finished").exists(), "descendant outlived dependency command")
                finally:
                    (root / "continue").touch()
                    worker.join(6)

    @unittest.skipUnless(os.name == "nt", "Windows job assignment failure")
    def test_windows_job_assignment_failure_keeps_dependency_from_starting(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = EnvironmentManager(root, None, InstallationTasks())
            command = [sys.executable, "-c", "from pathlib import Path; Path('started').touch()"]
            with patch("plugin_environment._WindowsJob.assign", side_effect=OSError("job refused")):
                with self.assertRaisesRegex(EnvironmentError, "无法隔离"):
                    manager.run(command, root, "sample")
            self.assertFalse((root / "started").exists())

    def test_oversized_local_catalog_preserves_last_good_entries(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", WORKING)
            hub = Hub(root / "data", root)
            try:
                before = dict(hub.local)
                (root / "catalog.json").write_bytes(b"x" * (MAX_CATALOG_BYTES + 1))
                hub.refresh_local()
                self.assertEqual(hub.local, before)
                self.assertIn("local", hub.catalog_errors)
            finally:
                hub.close()

    def test_failed_origin_commit_restores_selected_and_running_version(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", WORKING)
            release(root, "sample", "2.0.0", WORKING.replace("version one", "version two"))
            hub = Hub(root / "data", root)
            manager = DockManager(hub)
            try:
                hub.install("local", "sample", "1.0.0")
                hub.change("sample", "start")
                with closing(hub.db()) as db, db:
                    db.execute("""CREATE TRIGGER fail_origin BEFORE INSERT ON dock_origins
                                  BEGIN SELECT RAISE(FAIL, 'synthetic write failure'); END""")
                with self.assertRaises(sqlite3.IntegrityError):
                    hub.install("local", "sample", "2.0.0")
                self.assertEqual(hub.installed()["sample"]["version"], "1.0.0")
                self.assertEqual(manager.origins()["sample"], "local")
                with hub.active["sample"].wsgi.test_client().get("/") as response:
                    self.assertEqual(response.data, b"version one")
            finally:
                hub.close()

    def test_failed_origin_commit_does_not_leave_a_fresh_install_selected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release(root, "sample", "1.0.0", WORKING)
            hub = Hub(root / "data", root)
            DockManager(hub)
            try:
                with closing(hub.db()) as db, db:
                    db.execute("""CREATE TRIGGER fail_origin BEFORE INSERT ON dock_origins
                                  BEGIN SELECT RAISE(FAIL, 'synthetic write failure'); END""")
                with self.assertRaises(sqlite3.IntegrityError):
                    hub.install("local", "sample", "1.0.0")
                self.assertNotIn("sample", hub.installed())
            finally:
                hub.close()


if __name__ == "__main__":
    unittest.main()
