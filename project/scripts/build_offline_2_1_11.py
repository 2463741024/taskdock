"""Build the allowlisted TaskDock 2.1.11 offline upgrade archive."""
import argparse
import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from module_runtime import FRAMEWORK_VERSION, MAX_CATALOG_BYTES, decode_catalog, package_path, read_limited
from scripts.audit_maintenance import reviewed_package
from scripts.build_layout_release import source_path
from scripts.offline_2_1_11 import RELEASE, TARGETS


FILES = {
    ".dockerignore", "Dockerfile", "Dockerfile.upgrade", "compose.yaml", "requirements.txt",
    "app.py", "lan_access.py", "module_runtime.py", "dock_manager.py", "plugin_environment.py",
    "installation_tasks.py", "framework_releases.py", "dependency_sources.py", "plugin_storage.py",
    "task_timeline.py", "scripts/audit_maintenance.py",
}


def build(output, *, release=RELEASE, targets=TARGETS, maintenance=None):
    if FRAMEWORK_VERSION != release:
        raise ValueError("Offline packager does not match the current framework version")
    catalog = ROOT / "catalog"
    entries = decode_catalog(read_limited(catalog / "catalog.json", MAX_CATALOG_BYTES))
    selected = [entries[name, version] for name, version in targets.items()]
    bundled = ROOT / "bundled-catalog"
    bundled_entries = decode_catalog(read_limited(bundled / "catalog.json", MAX_CATALOG_BYTES))
    workbench = next(iter(bundled_entries), None)
    if (len(bundled_entries) != 1 or workbench[0] != "automation-workspace"
            or bundled_entries[workbench] != entries.get(workbench)
            or ("automation-workspace" in targets and workbench[1] != targets["automation-workspace"])):
        raise ValueError("Bundled workbench does not match the current offline release")
    label = release.replace(".", "_")
    if maintenance is None:
        maintenance = {f"scripts/offline_{label}.py", f"docs/offline-{release}.md"}
    files = FILES | {"bundled-catalog/catalog.json"} | maintenance
    for base, items in ((catalog, selected), (bundled, bundled_entries.values())):
        for meta in items:
            if meta.get("retired") or meta.get("runtime"):
                raise ValueError(f"Unexpected offline package: {meta['id']}")
            reviewed_package(base, meta)
            files.add(f"{base.name}/{package_path(meta)}")
    for directory in ("static", "templates"):
        files.update(file.relative_to(ROOT).as_posix() for file in (ROOT / directory).rglob("*")
                     if file.is_file() and (file.suffix in {".css", ".html", ".ico", ".js", ".png", ".svg"}
                                            or file.name == "LICENSE"))
    for name in files:
        file = source_path(name)
        if not file.is_file() or file.resolve() != file:
            raise ValueError(f"Missing or linked release file: {name}")
    payload = (json.dumps({"modules": selected}, ensure_ascii=False, indent=2) + "\n").encode()
    with tarfile.open(output, "x:gz") as archive:
        index = tarfile.TarInfo("catalog/catalog.json")
        index.mode = 0o644
        index.size = len(payload)
        if targets:
            archive.addfile(index, io.BytesIO(payload))
        for name in sorted(files):
            archive.add(source_path(name), arcname=name, recursive=False)
    with output.open("rb") as archive:
        print(output.name, output.stat().st_size, hashlib.file_digest(archive, "sha256").hexdigest())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    build(parser.parse_args().output)
