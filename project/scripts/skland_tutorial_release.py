"""Build, install and verify only the reviewed skland-account 1.0.2 update."""
import argparse
import hashlib
import io
import json
import shutil
import sqlite3
import sys
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, "/app")
sys.path.insert(0, str(ROOT))
from module_runtime import Hub, decode_catalog, local_package, package_path
from events_maintenance import snapshot
from new_modules_maintenance import business_files
from upgrade_installed import upgrade
from build_layout_release import RELEASE_DIR, source_path

NAME, VERSION = "skland-account", "1.0.2"
DIGEST = "a907d8e27a11d6e3d78db57efd3f080010a9ade1ba81f55058d9ab3e197e0c93"


def verify(before, after):
    assert set(before) == set(after) and NAME in before
    for name, item in before.items():
        expected = dict(item, version=VERSION, sha256=DIGEST) if name == NAME else item
        assert after[name] == expected, "Unexpected plugin change: " + name


def bundle():
    rows = decode_catalog((ROOT / "catalog/catalog.json").read_bytes())
    row = rows[(NAME, VERSION)]
    assert row["sha256"] == DIGEST
    folders = [f"modules_src/{NAME}", "tests"]
    files = {source_path(path) for path in (
        "scripts/skland_tutorial_release.py", "scripts/deploy_skland_account_1_0_2.sh",
        "docs/plugins/skland-account.md", "docs/upgrade-skland-account-1.0.2.md",
        "README.md", "PROJECT_STATUS.md")}
    for folder in folders:
        base = source_path(folder)
        files.update(file for file in base.rglob("*") if file.is_file()
                     and "output" not in file.relative_to(base).parts
                     and file.suffix in (".py", ".json", ".html", ".css", ".js"))
    output = RELEASE_DIR / "taskdock-skland-account-1.0.2-20261129.tar.gz"
    output.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(output, "w:gz") as archive:
        for file in sorted(files):
            base = ROOT if file.is_relative_to(ROOT) else ROOT.parent
            archive.add(file, arcname=file.relative_to(base), recursive=False)
        raw = (json.dumps({"modules": [row]}, ensure_ascii=False, indent=2) + "\n").encode()
        info = tarfile.TarInfo("release-skland-tutorial/catalog.json")
        info.size = len(raw)
        archive.addfile(info, io.BytesIO(raw))
        package = ROOT / "catalog" / package_path(row)
        assert hashlib.sha256(package.read_bytes()).hexdigest() == DIGEST
        archive.add(package, arcname="release-skland-tutorial/" + package_path(row), recursive=False)
    print(output.name, output.stat().st_size, hashlib.sha256(output.read_bytes()).hexdigest())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("bundle", "smoke", "snapshot", "apply", "merge", "verify"))
    parser.add_argument("--data", type=Path, default=Path("/data"))
    parser.add_argument("--catalog", type=Path, default=Path("/catalog"))
    parser.add_argument("--release", type=Path, default=ROOT / "release-skland-tutorial")
    parser.add_argument("--backup", type=Path, default=Path("/backup"))
    args = parser.parse_args()
    if args.action == "bundle":
        bundle()
        return
    rows = decode_catalog((args.release / "catalog.json").read_bytes())
    assert set(rows) == {(NAME, VERSION)} and rows[(NAME, VERSION)]["sha256"] == DIGEST
    package = local_package(args.release, rows[(NAME, VERSION)])
    assert hashlib.sha256(package.read_bytes()).hexdigest() == DIGEST
    if args.action == "smoke":
        with tempfile.TemporaryDirectory() as temp:
            hub = Hub(temp, args.release)
            try:
                hub.install("local", NAME, VERSION, DIGEST)
                hub.change(NAME, "start")
                page = hub.active[NAME].wsgi.test_client().get("/")
                assert page.status_code == 200 and b'id="token-guide"' in page.data
                assert b"data.content" in page.data
                assert hub.active[NAME].exports["accounts"]() == []
            finally:
                hub.close()
        print("PACKAGE_SMOKE_VERIFIED")
        return
    if args.action == "snapshot":
        before = snapshot(args.data)
        assert before[NAME]["version"] == "1.0.1", "Unexpected installed version"
        (args.backup / "plugins-before.json").write_text(json.dumps(before), encoding="utf-8")
        (args.backup / "business-before.json").write_text(
            json.dumps(business_files(args.data, before)), encoding="utf-8")
        print("SNAPSHOT", len(before), "plugins")
        return
    if args.action == "merge":
        current = json.loads((args.catalog / "catalog.json").read_text(encoding="utf-8"))
        row = rows[(NAME, VERSION)]
        old = {(entry["id"], entry["version"]): entry for entry in current["modules"]}
        assert (NAME, VERSION) not in old or old[(NAME, VERSION)] == row
        destination = args.catalog / package_path(row)
        destination.parent.mkdir(parents=True, exist_ok=True)
        assert not destination.exists() or destination.read_bytes() == package.read_bytes()
        if not destination.exists():
            shutil.copy2(package, destination)
        if (NAME, VERSION) not in old:
            current["modules"].append(row)
        contents = json.dumps(current, ensure_ascii=False, indent=2) + "\n"
        decode_catalog(contents)
        temporary = args.catalog / "catalog.skland-tutorial-staged.json"
        temporary.write_text(contents, encoding="utf-8")
        temporary.replace(args.catalog / "catalog.json")
        print("CATALOG_MERGED; HISTORICAL_ENTRIES_RETAINED")
        return
    before = json.loads((args.backup / "plugins-before.json").read_text())
    if args.action == "apply":
        assert snapshot(args.data) == before, "State changed after backup"
        hub = Hub(args.data, args.release)
        try:
            upgrade(hub, apply=True)
        finally:
            hub.close()
        verify(before, snapshot(args.data))
        assert business_files(args.data, before) == json.loads(
            (args.backup / "business-before.json").read_text()), "Business files changed"
        print("ONLY_ACCOUNT_UPDATED; ALL_BUSINESS_FILES_UNCHANGED")
        return
    verify(before, snapshot(args.data))
    for file in (args.data / "data").rglob("*"):
        if file.is_file() and file.suffix in (".sqlite3", ".db"):
            with closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], file.name
    print("PLUGIN_STATES_AND_DATABASES_VERIFIED", len(before))


if __name__ == "__main__":
    main()
