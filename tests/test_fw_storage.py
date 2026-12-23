import os
import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import plugin_storage as storage


class PrivateFilePublication(unittest.TestCase):
    def test_concurrent_first_creation_race_keeps_one_complete_value(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "master.key"
            barrier = threading.Barrier(2)
            lock = threading.Lock()
            generated = []

            def generate():
                with lock:
                    value = f"synthetic-key-{len(generated)}".encode("ascii") + b"-" * 32
                    generated.append(value)
                barrier.wait(timeout=10)
                return value

            with ThreadPoolExecutor(max_workers=2) as pool:
                values = list(pool.map(lambda _: storage.private_secret(path, generate, 128), range(2)))

            self.assertEqual(len(generated), 2)
            self.assertEqual(values[0], values[1])
            self.assertIn(values[0], generated)
            self.assertEqual(storage.private_secret(path, lambda: b"unexpected", 128), values[0])
            self.assertEqual(os.lstat(path).st_nlink, 1)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(os.lstat(path).st_mode), 0o600)
            self.assertEqual([child.name for child in Path(temp).iterdir()], ["master.key"])

    def test_restart_reads_original_value_without_regenerating(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "master.key"
            original = b"synthetic-persisted-private-value"
            self.assertEqual(storage.private_secret(path, lambda: original, 128), original)

            def regenerate():
                self.fail("existing private value was regenerated")

            self.assertEqual(storage.private_secret(path, regenerate, 128), original)
            self.assertEqual(os.lstat(path).st_nlink, 1)

    def test_external_hard_link_is_rejected_without_overwrite_or_recreation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "owned"
            root.mkdir()
            external = Path(temp) / "external"
            original = b"synthetic-external-private-value"
            external.write_bytes(original)
            path = root / "master.key"
            os.link(external, path)

            def regenerate():
                self.fail("hard-linked private value was regenerated")

            operations = (
                lambda: storage.private_secret(path, regenerate, 128),
                lambda: storage.write_private(path, b"replacement", replace=False),
                lambda: storage.safe_path(root, path),
                lambda: self._open_private(path),
            )
            for operation in operations:
                with self.subTest(operation=operation), self.assertRaises(ValueError):
                    operation()

            self.assertEqual(external.read_bytes(), original)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(os.lstat(external).st_nlink, 2)
            self.assertEqual(os.lstat(path).st_nlink, 2)
            self.assertEqual([child.name for child in root.iterdir()], ["master.key"])

    def test_exclusive_publication_never_exposes_multiple_links(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "master.key"
            rename = storage._rename_noreplace
            observations = []

            def observe(source, target):
                observations.append((os.lstat(source).st_nlink, os.path.lexists(target)))
                rename(source, target)
                observations.append((os.lstat(target).st_nlink, os.path.lexists(source)))

            with patch.object(storage, "_rename_noreplace", side_effect=observe), \
                    patch("os.link", side_effect=AssertionError("hard-link publication is forbidden")), \
                    patch("os.unlink", side_effect=AssertionError("unlink publication cleanup is forbidden")):
                storage.write_private(path, b"synthetic-complete-value", replace=False)

            self.assertEqual(observations, [(1, False), (1, False)])
            self.assertEqual(os.lstat(path).st_nlink, 1)
            self.assertEqual(storage.private_secret(path, lambda: b"unexpected", 128),
                             b"synthetic-complete-value")

    def test_exclusive_publication_refuses_existing_target(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "master.key"
            original = b"synthetic-existing-value"
            path.write_bytes(original)
            with self.assertRaises(FileExistsError):
                storage.write_private(path, b"replacement", replace=False)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(os.lstat(path).st_nlink, 1)
            self.assertEqual([child.name for child in Path(temp).iterdir()], ["master.key"])

    def _open_private(self, path):
        with storage.private_file(path):
            self.fail("hard-linked private file was opened")


if __name__ == "__main__":
    unittest.main()
