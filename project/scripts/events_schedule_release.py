"""Verify and stage the reviewed Genshin Events release."""
import hashlib
import json
import os
import shutil
import sys
import zipfile
from pathlib import Path

from retry_maintenance import main, snapshot
from module_runtime import decode_catalog, package_path

NAME = "genshin-events"
VERSION = os.environ.get("TASKDOCK_EVENTS_VERSION", "1.0.1")
PREVIOUS, DIGEST = {
    "1.0.1": ("1.0.0", "7ac18e6beb053a871b48ddbce2e72e1d895e3aef33da687cc66f7842b2e56ce8"),
    "1.0.3": ("1.0.1", "33f56a4b2aaba6bb411386af9a14e453da915e8bb17980dec0152f3c44cd9f14"),
}[VERSION]


def package(catalog):
    row = decode_catalog((catalog / "catalog.json").read_bytes())[(NAME, VERSION)]
    path = catalog / package_path(row)
    assert row["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest() == DIGEST
    return row, path


def merge(source, live):
    row, path = package(source)
    index = live / "catalog.json"
    contents = json.loads(index.read_text(encoding="utf-8"))
    existing = decode_catalog(index.read_bytes()).get((NAME, VERSION))
    assert existing is None or existing == row
    destination = live / package_path(row)
    assert not destination.exists() or destination.read_bytes() == path.read_bytes()
    if not destination.exists():
        shutil.copy2(path, destination)
    if existing is None:
        contents["modules"].append(row)
        staged = index.with_suffix(".events-staged.json")
        value = json.dumps(contents, ensure_ascii=False, indent=2) + "\n"
        decode_catalog(value)
        staged.write_text(value, encoding="utf-8")
        staged.chmod(index.stat().st_mode & 0o777)
        staged.replace(index)
    print("CATALOG_MERGED; historical entries retained")


def verify_files(source, data):
    _, path = package(source)
    root = data / "packages" / NAME / f"{VERSION}-{DIGEST[:16]}"
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            assert (root / name).read_bytes() == archive.read(name), name
        print("INSTALLED_FILES_VERIFIED", len(archive.namelist()))


if __name__ == "__main__":
    action = sys.argv[1]
    if action == "merge":
        merge(Path(sys.argv[2]), Path(sys.argv[3]))
    elif action == "files":
        verify_files(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        if action == "snapshot":
            before = snapshot(Path("/data"))
            assert len(before) == 11 and before[NAME]["version"] == PREVIOUS
        if action == "apply":
            package(Path("/catalog"))
        main({NAME: VERSION})
