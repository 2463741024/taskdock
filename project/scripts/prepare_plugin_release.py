"""Validate and stage the reviewed plugin release into a Git checkout."""
import argparse
import hashlib
import json
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from module_runtime import Hub, check_dependency_versions, check_framework, decode_catalog, manifest, package_path, version_tuple

TARGETS = {
    "automation-workspace": "1.2.4",
    "miyoushe-sign": "1.2.0",
    "ai-checkin": "1.2.0",
    "skland-sign": "1.1.2",
    "mail-delivery": "1.3.2",
}
SUFFIXES = {".py", ".json", ".html", ".css", ".js", ".mjs", ".txt"}


def prepare(repository, targets=None):
    targets = TARGETS if targets is None else targets
    repository = Path(repository).resolve()
    if not (repository / ".git").is_dir():
        raise ValueError("Destination must be an existing repository checkout")
    source = ROOT / "catalog"
    entries = json.loads((source / "catalog.json").read_text(encoding="utf-8"))["modules"]
    selected = {row["id"]: row for row in entries if targets.get(row["id"]) == row["version"]}
    if set(selected) != set(targets):
        raise ValueError("A reviewed package is missing")
    original = json.loads((repository / "catalog.json").read_text(encoding="utf-8"))
    remote = {(row["id"], row["version"]): row for row in original["modules"]}
    installed = {}
    for row in original["modules"] + list(selected.values()):
        previous = installed.get(row["id"])
        if not previous or version_tuple(row["version"]) > version_tuple(previous["version"]):
            installed[row["id"]] = row
    with tempfile.TemporaryDirectory(prefix="taskdock-release-") as temporary:
        for name, item in selected.items():
            check_framework(item)
            # Unchanged dependencies remain in the release catalog.
            check_dependency_versions(item, installed)
            path = source / package_path(item)
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != item["sha256"]:
                raise ValueError(f"Package hash differs: {name}")
            Hub.extract(Path(temporary) / name, raw, manifest(item))
            with zipfile.ZipFile(path) as archive:
                files = {file.relative_to(ROOT / "modules_src" / name).as_posix(): file
                         for file in (ROOT / "modules_src" / name).rglob("*")
                         if file.is_file() and file.suffix in SUFFIXES}
                if name == "ai-checkin":
                    files.pop("credit_bridge.py", None)
                if set(archive.namelist()) != set(files):
                    raise ValueError(f"Package source file list differs: {name}")
                if any(archive.read(member) != file.read_bytes() for member, file in files.items()):
                    raise ValueError(f"Package source differs: {name}")
            key = name, item["version"]
            if key in remote and remote[key]["sha256"] != item["sha256"]:
                raise ValueError(f"Refusing to replace a published version: {name}")
            destination = repository / package_path(item)
            if destination.exists() and destination.read_bytes() != raw:
                raise ValueError(f"Refusing to replace an existing archive: {name}")
            print(name, item["version"], "source/hash/manifest/dependencies verified")

    # Keep all remote historical entries and their metadata unchanged.
    merged = dict(original)
    merged["modules"] = original["modules"] + [
        row for name, row in selected.items() if (name, row["version"]) not in remote]
    contents = json.dumps(merged, ensure_ascii=False, indent=2) + "\n"
    decode_catalog(contents)
    for item in selected.values():
        destination = repository / package_path(item)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / package_path(item), destination)
    (repository / "catalog.json").write_text(contents, encoding="utf-8")
    print("STAGED", len(selected), "reviewed packages; historical metadata retained")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", type=Path)
    parser.add_argument("--target", action="append", metavar="ID=VERSION")
    args = parser.parse_args()
    targets = None
    if args.target:
        if any(value.count("=") != 1 for value in args.target):
            parser.error("--target requires ID=VERSION")
        targets = dict(value.split("=", 1) for value in args.target)
    prepare(args.repository, targets)
