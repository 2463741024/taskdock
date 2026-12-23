import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

import httpx

from module_runtime import Hub, ModuleError, legacy_package_path, package_path
from scripts.organize_packages import organize
from scripts.build_redeploy_candidate import verified_package
from test_runtime import WORKING, release


class PackageLayout(unittest.TestCase):
    def test_candidate_rejects_indexed_package_with_stale_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "example"
            folder.mkdir()
            entry = folder / "__init__.py"
            entry.write_bytes(b"ORIGINAL = True\n")
            package = root / "example.zip"
            with zipfile.ZipFile(package, "w") as bundle:
                bundle.write(entry, entry.name)
            digest = hashlib.sha256(package.read_bytes()).hexdigest()
            self.assertEqual(verified_package(package, folder, digest), package.read_bytes())
            entry.write_bytes(b"ORIGINAL = False\n")
            with self.assertRaisesRegex(ValueError, "differs from source"):
                verified_package(package, folder, digest)

    def test_paths_reject_unvalidated_components(self):
        for key, version in (("../sample", "1.0.0"), ("sample", "../1.0.0"),
                             ("sample/x", "1.0.0"), ("sample", "https://example.com")):
            with self.subTest(key=key, version=version), self.assertRaises(ModuleError):
                package_path({"id": key, "version": version})

    def test_remote_fallback_only_for_missing_file(self):
        for status in (404, 401, 403, 429, 500, 200):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                package = release(root, "sample", "1.0.0", WORKING)
                paths = []
                raw = package.read_bytes()
                def upstream(request):
                    path = request.url.path.split("/contents/")[1]
                    paths.append(path)
                    if path == "catalog.json":
                        return httpx.Response(200, content=(root / path).read_bytes())
                    if path == "packages/sample/1.0.0.zip":
                        return httpx.Response(status, content=b"invalid" if status == 200 else b"")
                    return httpx.Response(200, content=raw)
                hub = Hub(root / "data", root / "empty", transport=httpx.MockTransport(upstream))
                try:
                    hub.refresh_remote()
                    if status == 404:
                        hub.install("github", "sample", "1.0.0")
                        hub.change("sample", "start")
                        self.assertIn("sample", hub.active)
                    else:
                        with self.assertRaises(ModuleError):
                            hub.install("github", "sample", "1.0.0")
                    self.assertEqual("packages/sample-1.0.0.zip" in paths, status == 404)
                finally:
                    hub.close()

    def test_local_and_bundled_legacy_install(self):
        for source in ("local", "bundled"):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                package = release(root, "sample", "1.0.0", WORKING)
                meta = json.loads((root / "catalog.json").read_text())["modules"][0]
                package.rename(root / legacy_package_path(meta))
                hub = Hub(root / "data", root)
                if source == "bundled":
                    hub.bundled_root, hub.bundled = root, hub.local
                try:
                    hub.install(source, "sample", "1.0.0")
                    self.assertEqual(hub.installed()["sample"]["sha256"], meta["sha256"])
                finally:
                    hub.close()

    def test_local_invalid_new_file_does_not_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = release(root, "sample", "1.0.0", WORKING)
            meta = json.loads((root / "catalog.json").read_text())["modules"][0]
            (root / legacy_package_path(meta)).write_bytes(package.read_bytes())
            package.write_bytes(b"tampered")
            hub = Hub(root / "data", root)
            try:
                with self.assertRaisesRegex(ModuleError, "SHA-256"):
                    hub.install("local", "sample", "1.0.0")
            finally:
                hub.close()

    def test_organize_retains_catalog_bytes_and_all_versions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            original = {}
            for name, version in (("sample", "1.0.0"), ("sample", "1.0.1"), ("another", "1.0.0")):
                package = release(root, name, version, WORKING)
                original[name, version] = hashlib.sha256(package.read_bytes()).hexdigest()
                package.rename(root / legacy_package_path({"id": name, "version": version}))
            catalog = (root / "catalog.json").read_bytes()
            organize(root, apply=True)
            organize(root, apply=True)
            self.assertEqual((root / "catalog.json").read_bytes(), catalog)
            self.assertFalse(list((root / "packages").glob("*.zip")))
            for (name, version), digest in original.items():
                path = root / package_path({"id": name, "version": version})
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)

    def test_organize_checks_all_hashes_before_moving(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = release(root, "sample", "1.0.0", WORKING)
            meta = json.loads((root / "catalog.json").read_text())["modules"][0]
            old = root / legacy_package_path(meta)
            package.rename(old)
            old.write_bytes(old.read_bytes() + b"tamper")
            with self.assertRaisesRegex(ValueError, "hash"):
                organize(root, apply=True)
            self.assertTrue(old.exists())
            self.assertFalse(package.exists())
import hashlib
