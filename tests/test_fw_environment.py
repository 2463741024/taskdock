import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import plugin_environment
from dependency_sources import defaults, registry
from installation_tasks import InstallationTasks
from plugin_environment import EnvironmentError, EnvironmentManager


class PythonEnvironmentFallback(unittest.TestCase):
    def setUp(self):
        self.meta = {
            "id": "sample",
            "version": "1.0.0",
            "sha256": "a" * 64,
            "runtime": {"python": ["example==1.0.0"]},
        }
        self.settings = defaults()
        self.settings["python"]["source"] = "tsinghua"
        self.selected = registry("python", self.settings["python"])
        self.official = registry("python", defaults()["python"])

    @staticmethod
    def _is_venv(command):
        return len(command) > 3 and command[1:4] == ["-I", "-m", "venv"]

    @staticmethod
    def _pip_url(command):
        return command[command.index("--index-url") + 1]

    @staticmethod
    def _create_entry(manager, directory):
        entry = manager.python(directory)
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.touch()

    def test_selected_mirror_residue_is_removed_before_clean_official_rebuild(self):
        with tempfile.TemporaryDirectory() as data:
            manager = EnvironmentManager(data, None, InstallationTasks(), sources=lambda: self.settings)
            directory = manager.directory(self.meta)
            residue = directory / "python" / "residue.txt"
            pip_urls = []
            venv_attempts = 0

            def run(command, cwd, name):
                nonlocal venv_attempts
                if self._is_venv(command):
                    venv_attempts += 1
                    self.assertFalse((directory / "python").exists())
                    self.assertFalse(residue.exists())
                    self._create_entry(manager, directory)
                    return
                url = self._pip_url(command)
                pip_urls.append(url)
                self.assertFalse((directory / "ready.json").exists())
                if url == self.selected:
                    residue.write_text("partial install", encoding="ascii")
                    raise EnvironmentError("mirror failed")
                self.assertFalse(residue.exists())
                self.assertTrue(manager.python(directory).is_file())

            with patch.object(manager, "run", side_effect=run):
                manager.prepare(self.meta, "local")

            self.assertEqual(pip_urls, [self.selected, self.official])
            self.assertEqual(venv_attempts, 2)
            self.assertFalse(residue.exists())
            self.assertTrue((directory / "ready.json").is_file())
            self.assertTrue(manager.ready(self.meta))

    def test_python_cleanup_failure_stops_fallback_without_ready(self):
        with tempfile.TemporaryDirectory() as data:
            manager = EnvironmentManager(data, None, InstallationTasks(), sources=lambda: self.settings)
            directory = manager.directory(self.meta)
            run_calls = []
            original_remove_tree = plugin_environment._remove_tree

            def remove_tree(root, target):
                if Path(target) == directory / "python":
                    raise OSError("locked")
                return original_remove_tree(root, target)

            def run(command, cwd, name):
                if self._is_venv(command):
                    run_calls.append("venv")
                    self._create_entry(manager, directory)
                    return
                run_calls.append(self._pip_url(command))
                raise EnvironmentError("mirror failed")

            with patch.object(plugin_environment, "_remove_tree", side_effect=remove_tree), \
                    patch.object(manager, "run", side_effect=run):
                with self.assertRaisesRegex(EnvironmentError, "清理失败"):
                    manager.prepare(self.meta, "local")

            self.assertEqual(run_calls, ["venv", self.selected])
            self.assertFalse((directory / "ready.json").exists())
            self.assertFalse(manager.ready(self.meta))
            self.assertEqual(manager.snapshot()["sample"], "环境准备失败")

    def test_unsafe_entry_cancellation_and_process_cleanup_do_not_try_another_source(self):
        for failure in (None, ValueError("cancelled"),
                        plugin_environment._TerminalEnvironmentError("process cleanup failed")):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as data:
                manager = EnvironmentManager(data, None, InstallationTasks(), sources=lambda: self.settings)
                directory = manager.directory(self.meta)

                def run(command, cwd, name):
                    if failure is not None:
                        raise failure
                    # A directory in place of the interpreter is never a valid entry.
                    manager.python(directory).mkdir(parents=True)

                with patch.object(manager, "run", side_effect=run) as attempt:
                    with self.assertRaises(ValueError):
                        manager.prepare(self.meta, "local")
                attempt.assert_called_once()
                self.assertFalse((directory / "ready.json").exists())

    def test_both_mirrors_fail_once_without_writing_ready(self):
        with tempfile.TemporaryDirectory() as data:
            manager = EnvironmentManager(data, None, InstallationTasks(), sources=lambda: self.settings)
            directory = manager.directory(self.meta)
            pip_urls = []
            venv_attempts = 0

            def run(command, cwd, name):
                nonlocal venv_attempts
                if self._is_venv(command):
                    venv_attempts += 1
                    self.assertFalse((directory / "python").exists())
                    self._create_entry(manager, directory)
                    return
                url = self._pip_url(command)
                pip_urls.append(url)
                self.assertFalse((directory / "ready.json").exists())
                (directory / "python" / "partial.txt").write_text(url, encoding="ascii")
                raise EnvironmentError("mirror failed")

            with patch.object(manager, "run", side_effect=run):
                with self.assertRaisesRegex(EnvironmentError, "mirror failed"):
                    manager.prepare(self.meta, "local")

            self.assertEqual(pip_urls, [self.selected, self.official])
            self.assertEqual(venv_attempts, 2)
            self.assertFalse((directory / "ready.json").exists())
            self.assertFalse(manager.ready(self.meta))
            self.assertEqual(manager.snapshot()["sample"], "环境准备失败")


if __name__ == "__main__":
    unittest.main()
