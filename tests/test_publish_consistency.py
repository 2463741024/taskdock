import hashlib
import io
import json
import os
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts import check_publish_repo


VERSION = "9.9.9"
WORKSPACE = Path(__file__).resolve().parents[1]


def write_archive(path, files):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:gz") as archive:
        for name, raw in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(raw), 0o644
            archive.addfile(info, io.BytesIO(raw))


class PublishConsistency(unittest.TestCase):
    def fixture(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source, publish = root / "project", root / "publish-repo"
        critical = {
            "module_runtime.py": f'FRAMEWORK_VERSION = "{VERSION}"\n'.encode(),
            "app.py": b"# fixture app\n",
            "dock_manager.py": b"# fixture dock\n",
            "lan_access.py": b"# fixture access\n",
            "plugin_web.py": b"# fixture web\n",
            "plugin_storage.py": b"# fixture storage\n",
            "framework_releases.py": b"FRAMEWORK_RELEASES = []\n",
            "static/request.js": b"// fixture request\n",
            "static/resilience.js": b"// fixture resilience\n",
        }
        for name, raw in critical.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        extra_sources = {
            ".dockerignore": b".git\n.tmp\n",
            "Dockerfile": b"# fixture image\n",
            "Dockerfile.upgrade": b"# fixture upgrade image\n",
            "compose.yaml": b"services: {}\n",
            "requirements.txt": b"flask\n",
            "templates/index.html": b"<html>fixture</html>\n",
            "scripts/backup_volume.py": b"# fixture backup tool\n",
            "scripts/audit_maintenance.py": b"# fixture audit tool\n",
            "scripts/build_layout_release.py": b"# fixture layout tool\n",
        }
        for name, raw in extra_sources.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)

        folder = source / "modules_src" / "automation-workspace"
        folder.mkdir(parents=True)
        meta = {
            "id": "automation-workspace",
            "version": "1.0.0",
            "title": "自动化工作台",
            "api": 1,
            "framework": {"min": VERSION},
            "requires": [],
        }
        (folder / "module.json").write_text(json.dumps(meta), encoding="utf-8")
        (folder / "__init__.py").write_text("from module_runtime import Addon\n", encoding="utf-8")
        package = io.BytesIO()
        with zipfile.ZipFile(package, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(folder / "module.json", "module.json")
            archive.write(folder / "__init__.py", "__init__.py")
        raw = package.getvalue()
        row = dict(meta, sha256=hashlib.sha256(raw).hexdigest())
        catalog = {"modules": [row]}
        source_package = source / "catalog" / "packages" / "automation-workspace" / "1.0.0.zip"
        source_package.parent.mkdir(parents=True)
        source_package.write_bytes(raw)
        source_catalog = source / "catalog" / "catalog.json"
        source_catalog.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")

        publish_catalog = publish / "catalog.json"
        publish_package = publish / "packages" / "automation-workspace" / "1.0.0.zip"
        publish_package.parent.mkdir(parents=True)
        publish_catalog.parent.mkdir(parents=True, exist_ok=True)
        publish_catalog.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
        publish_package.write_bytes(raw)

        files = {name: raw for name, raw in {**critical, **extra_sources}.items()}
        normalized = list(check_publish_repo.decode_catalog(source_catalog.read_bytes()).values())
        catalog_bytes = (json.dumps({"modules": normalized}, ensure_ascii=False, indent=2) + "\n").encode()
        files["catalog/catalog.json"] = catalog_bytes
        files["bundled-catalog/catalog.json"] = catalog_bytes
        files["catalog/packages/automation-workspace/1.0.0.zip"] = raw
        files["bundled-catalog/packages/automation-workspace/1.0.0.zip"] = raw
        candidate = publish / "framework" / VERSION / f"taskdock-redeploy-{VERSION}.tar.gz"
        write_archive(candidate, files)
        checksum = hashlib.sha256(candidate.read_bytes()).hexdigest()
        (publish / "README.md").write_text(
            f"框架 `{VERSION}`：[部署包](framework/{VERSION}/taskdock-redeploy-{VERSION}.tar.gz)\n",
            encoding="utf-8",
        )
        (publish / "CHANGELOG.md").write_text(
            f"## {VERSION}\n\nSHA-256 `{checksum}`\n", encoding="utf-8")
        return source, publish, candidate, files

    def rewrite_candidate(self, publish, candidate, files):
        write_archive(candidate, files)
        checksum = hashlib.sha256(candidate.read_bytes()).hexdigest()
        (publish / "CHANGELOG.md").write_text(
            f"## {VERSION}\n\nSHA-256 `{checksum}`\n", encoding="utf-8")

    def test_consistent_fixture_passes(self):
        source, publish, _, _ = self.fixture()
        result = check_publish_repo.check(source, publish)
        self.assertEqual(result["framework"], VERSION)
        self.assertEqual(result["packages"], 1)

    def test_package_sha_drift_is_rejected(self):
        source, publish, _, _ = self.fixture()
        package = publish / "packages" / "automation-workspace" / "1.0.0.zip"
        package.write_bytes(package.read_bytes() + b"drift")
        with self.assertRaisesRegex(check_publish_repo.PublishConsistencyError, "SHA-256"):
            check_publish_repo.check(source, publish)

    def test_catalog_metadata_drift_is_rejected(self):
        source, publish, _, _ = self.fixture()
        catalog = json.loads((publish / "catalog.json").read_text(encoding="utf-8"))
        catalog["modules"][0]["framework"]["min"] = "9.9.8"
        (publish / "catalog.json").write_text(
            json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(check_publish_repo.PublishConsistencyError, "metadata"):
            check_publish_repo.check(source, publish)

    def test_framework_member_drift_is_rejected(self):
        source, publish, candidate, files = self.fixture()
        files["module_runtime.py"] = f'FRAMEWORK_VERSION = "{VERSION}"\n# stale\n'.encode()
        write_archive(candidate, files)
        checksum = hashlib.sha256(candidate.read_bytes()).hexdigest()
        (publish / "CHANGELOG.md").write_text(
            f"## {VERSION}\n\nSHA-256 `{checksum}`\n", encoding="utf-8")
        with self.assertRaisesRegex(check_publish_repo.PublishConsistencyError, "differs from source"):
            check_publish_repo.check(source, publish)

    def test_noncritical_framework_file_drift_is_rejected(self):
        for name in ("scripts/backup_volume.py", "templates/index.html", "Dockerfile"):
            with self.subTest(name=name):
                source, publish, candidate, files = self.fixture()
                files[name] = files[name] + b"# stale\n"
                self.rewrite_candidate(publish, candidate, files)
                with self.assertRaisesRegex(check_publish_repo.PublishConsistencyError,
                                            "differs from source"):
                    check_publish_repo.check(source, publish)

    def test_extra_framework_member_is_rejected(self):
        source, publish, candidate, files = self.fixture()
        files["stowaway.txt"] = b"unexpected payload\n"
        self.rewrite_candidate(publish, candidate, files)
        with self.assertRaisesRegex(check_publish_repo.PublishConsistencyError, "member set"):
            check_publish_repo.check(source, publish)

    def test_missing_framework_member_is_rejected(self):
        source, publish, candidate, files = self.fixture()
        del files["requirements.txt"]
        self.rewrite_candidate(publish, candidate, files)
        with self.assertRaisesRegex(check_publish_repo.PublishConsistencyError, "member set"):
            check_publish_repo.check(source, publish)

    def test_candidate_includes_captcha_source_without_model_weights(self):
        rows, files = check_publish_repo.candidate_files(WORKSPACE / "project")
        modules = {row["id"]: row for row in rows}
        self.assertFalse(check_publish_repo.RETIRED_MODULES.intersection(modules))
        captcha = modules["miyoushe-captcha"]
        self.assertEqual(captcha["version"], "1.1.9")
        with zipfile.ZipFile(io.BytesIO(files["catalog/" + check_publish_repo.package_path(captcha)])) as package:
            self.assertIn("module.json", package.namelist())
            self.assertFalse(any(name.lower().endswith(".onnx") for name in package.namelist()))
        for asset in captcha["runtime"]["assets"]:
            self.assertNotIn("catalog/assets/" + asset["sha256"], files)

    def test_unexpected_publish_tree_is_rejected(self):
        source, publish, _, _ = self.fixture()
        (publish / "project").mkdir()
        (publish / "project" / "app.py").write_text("source copy", encoding="utf-8")
        with self.assertRaisesRegex(check_publish_repo.PublishConsistencyError, "top-level"):
            check_publish_repo.check(source, publish)

    def test_unlisted_package_file_is_rejected(self):
        source, publish, _, _ = self.fixture()
        extra = publish / "packages" / "automation-workspace" / "1.0.1.zip"
        extra.write_bytes(b"unexpected")
        with self.assertRaisesRegex(check_publish_repo.PublishConsistencyError, "package files"):
            check_publish_repo.check(source, publish)

    @unittest.skipUnless(
        os.getenv("GITHUB_ACTIONS") != "true" or (WORKSPACE / "artifacts" / "publish-repo").exists(),
        "artifacts/publish-repo is not present in CI",
    )
    def test_current_publish_repository_is_consistent(self):
        result = check_publish_repo.check(WORKSPACE / "project",
                                          WORKSPACE / "artifacts" / "publish-repo")
        self.assertEqual(result["framework"], "2.8.10")
        self.assertEqual(result["packages"], 18)


if __name__ == "__main__":
    unittest.main()
