"""Bundle a fresh-deployment candidate with the current maintained plugin versions."""
import argparse
import hashlib
import io
import json
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from module_runtime import FRAMEWORK_VERSION, RETIRED_MODULES, check_framework, decode_catalog, package_path
from scripts.build_catalog import SOURCE_ONLY, package_sources, packaged_assets, verify_asset


def verified_package(package, folder, digest):
    payload = package.read_bytes()
    if hashlib.sha256(payload).hexdigest() != digest:
        raise ValueError(f"Plugin package checksum mismatch: {folder.name}")
    sources = package_sources(folder)
    with zipfile.ZipFile(io.BytesIO(payload)) as bundle:
        if (sorted(bundle.namelist()) != sorted(sources)
                or any(bundle.read(name) != path.read_bytes() for name, path in sources.items())):
            raise ValueError(f"Plugin package differs from source: {folder.name}; rebuild the catalog")
    return payload


def candidate_files(root=ROOT):
    """Collect the exact archive member set defined by the packaging rules."""
    catalog = root / "catalog"
    index = decode_catalog((catalog / "catalog.json").read_bytes())
    rows, files = [], {}
    for manifest_path in sorted((root / "modules_src").glob("*/module.json")):
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        ident = manifest["id"]
        if ident in RETIRED_MODULES or ident in SOURCE_ONLY or manifest.get("retired"):
            continue
        row = index[(ident, manifest["version"])]
        member = package_path(row)
        package = catalog / member
        files[f"catalog/{member}"] = verified_package(package, manifest_path.parent, row["sha256"])
        for asset in packaged_assets(row):
            member = f"assets/{asset['sha256']}"
            if not verify_asset(catalog / member, asset):
                raise ValueError(f"Plugin asset checksum mismatch: {ident}")
            files[f"catalog/{member}"] = catalog / member
        rows.append(row)
    workspace = next(row for row in rows if row["id"] == "automation-workspace")
    member = package_path(workspace)
    files[f"bundled-catalog/{member}"] = files[f"catalog/{member}"]

    for path in root.glob("*.py"):
        files[path.name] = path
    for name in (".dockerignore", "Dockerfile", "Dockerfile.upgrade", "compose.yaml", "requirements.txt"):
        files[name] = root / name
    for directory in ("static", "templates"):
        for path in (root / directory).rglob("*"):
            if path.is_file():
                files[path.relative_to(root).as_posix()] = path
    for name in ("backup_volume.py", "audit_maintenance.py", "build_layout_release.py"):
        files[f"scripts/{name}"] = root / "scripts" / name
    for catalog_name, entries in (("catalog", rows), ("bundled-catalog", [workspace])):
        files[f"{catalog_name}/catalog.json"] = (
            json.dumps({"modules": entries}, ensure_ascii=False, indent=2) + "\n").encode()
    return rows, files


def build(output):
    rows, files = candidate_files()
    for row in rows:
        check_framework(row)
    with tarfile.open(output, "x:gz", compresslevel=6) as archive:
        for name, payload in sorted(files.items()):
            if isinstance(payload, Path):
                archive.add(payload, arcname=name, recursive=False)
            else:
                info = tarfile.TarInfo(name)
                info.size, info.mode = len(payload), 0o644
                archive.addfile(info, io.BytesIO(payload))
    return len(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    count = build(args.output)
    with args.output.open("rb") as artifact:
        print(FRAMEWORK_VERSION, count, hashlib.file_digest(artifact, "sha256").hexdigest())
