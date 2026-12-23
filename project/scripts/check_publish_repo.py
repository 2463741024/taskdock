"""Verify that source release artifacts and the publish repository are in sync."""
import argparse
import hashlib
import io
import json
import re
import sys
import tarfile
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT.parent
sys.path.insert(0, str(ROOT))

from module_runtime import (MAX_ARCHIVE, RETIRED_MODULES, decode_catalog, manifest,
                            package_path, version_tuple)
from scripts.build_catalog import SOURCE_ONLY, package_sources
from scripts.build_redeploy_candidate import candidate_files


DEFAULT_PUBLISH = WORKSPACE / "artifacts" / "publish-repo"
EXCLUDED = SOURCE_ONLY | RETIRED_MODULES
TOP_LEVEL = {
    ".git", ".gitignore", "CHANGELOG.md", "README.md", "PLUGIN_DEVELOPMENT.md",
    "catalog.json", "docs", "framework", "packages",
}
FORBIDDEN_SUFFIXES = {".sqlite", ".sqlite3", ".db", ".key", ".pem", ".p12", ".log"}


class PublishConsistencyError(RuntimeError):
    pass


def fail(message):
    raise PublishConsistencyError(message)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def framework_version(source):
    path = source / "module_runtime.py"
    if not path.is_file():
        fail("framework module_runtime.py is missing")
    found = re.findall(r'^FRAMEWORK_VERSION = "([0-9]+\.[0-9]+\.[0-9]+)"$',
                       path.read_text(encoding="utf-8"), re.M)
    if len(found) != 1:
        fail("framework version declaration is missing or ambiguous")
    return found[0]


def source_modules(source):
    root = source / "modules_src"
    if not root.is_dir():
        fail("modules_src is missing")
    modules = {}
    for path in sorted(root.glob("*/module.json")):
        meta = manifest(json.loads(path.read_text(encoding="utf-8")))
        if path.parent.name != meta["id"]:
            fail(f"module directory differs from manifest id: {path.parent.name}")
        if meta["id"] in EXCLUDED:
            continue
        modules[meta["id"]] = meta
    if not modules:
        fail("no distributable source modules found")
    return modules


def source_catalog(source):
    path = source / "catalog" / "catalog.json"
    if not path.is_file():
        fail("source catalog is missing")
    return decode_catalog(path.read_bytes())


def verified_package(package, folder, entry):
    if not package.is_file():
        fail(f"source package is missing: {package}")
    raw = package.read_bytes()
    if len(raw) > MAX_ARCHIVE:
        fail(f"source package exceeds the archive limit: {folder.name}")
    if digest(raw) != entry["sha256"]:
        fail(f"source package SHA-256 differs from catalog: {folder.name}")
    expected = package_sources(folder)
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            names = archive.namelist()
            if len(names) != len(set(names)) or set(names) != set(expected):
                fail(f"source package member list differs from source: {folder.name}")
            for name, path in expected.items():
                if archive.read(name) != path.read_bytes():
                    fail(f"source package differs from source: {folder.name}/{name}")
    except zipfile.BadZipFile as exc:
        raise PublishConsistencyError(
            f"source package is not a valid ZIP: {folder.name}") from exc
    return raw


def check_boundary(publish):
    for child in publish.iterdir():
        if child.name not in TOP_LEVEL:
            fail(f"unexpected top-level entry in publish repository: {child.name}")
    docs = publish / "docs"
    if docs.exists():
        for child in docs.iterdir():
            if child.is_dir() and child.name != "plugins":
                fail(f"unexpected docs directory in publish repository: {child.name}")


def check_publish_packages(publish, rows):
    expected = {}
    for key, entry in rows.items():
        path = publish / package_path(entry)
        if not path.is_file():
            fail(f"published package is missing: {path.relative_to(publish)}")
        raw = path.read_bytes()
        if len(raw) > MAX_ARCHIVE or digest(raw) != entry["sha256"]:
            fail(f"published package SHA-256 differs from catalog: {path.relative_to(publish)}")
        expected[path.resolve()] = raw
    package_root = publish / "packages"
    actual = {path.resolve() for path in package_root.rglob("*") if path.is_file()} \
        if package_root.exists() else set()
    if actual != set(expected):
        missing = sorted(path.name for path in set(expected) - actual)
        extra = sorted(path.name for path in actual - set(expected))
        fail(f"published package files differ from catalog: missing={missing[:3]} extra={extra[:3]}")
    return expected


def read_framework_archive(path):
    if not path.is_file():
        fail(f"framework archive is missing: {path}")
    raw = path.read_bytes()
    members = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
            for part in archive.getmembers():
                name = PurePosixPath(part.name)
                if (not part.isfile() or name.is_absolute() or ".." in name.parts
                        or str(name) != part.name):
                    fail(f"framework archive contains an unsafe member: {part.name}")
                text = str(name)
                if (FORBIDDEN_SUFFIXES & {name.suffix.lower()} or ".git" in name.parts
                        or "__pycache__" in name.parts or text == "catalog.token"):
                    fail(f"framework archive contains a forbidden member: {text}")
                if name in members:
                    fail(f"framework archive contains a duplicate member: {text}")
                stream = archive.extractfile(part)
                if stream is None:
                    fail(f"framework archive member is unreadable: {text}")
                members[name] = stream.read()
    except (tarfile.TarError, OSError) as exc:
        raise PublishConsistencyError("framework archive is not a valid tar.gz file") from exc
    return raw, members


def check_framework(publish, source, version):
    candidate = publish / "framework" / version / f"taskdock-redeploy-{version}.tar.gz"
    raw, members = read_framework_archive(candidate)
    # Compare against the builder's own packaging rules: the full member set and
    # every source/static file byte-for-byte, not just a handful of critical files.
    _, expected_files = candidate_files(source)
    expected = {}
    for name, payload in expected_files.items():
        if isinstance(payload, Path):
            if not payload.is_file():
                fail(f"framework source file is missing: {name}")
            payload = payload.read_bytes()
        expected[PurePosixPath(name)] = payload
    if set(members) != set(expected):
        missing = sorted(str(part) for part in set(expected) - set(members))
        extra = sorted(str(part) for part in set(members) - set(expected))
        fail(f"framework archive member set differs from build rules: "
             f"missing={missing[:3]} extra={extra[:3]}")
    for name, payload in expected.items():
        if members[name] != payload:
            fail(f"framework archive differs from source: {name}")

    readme = (publish / "README.md").read_text(encoding="utf-8") \
        if (publish / "README.md").is_file() else ""
    link = f"framework/{version}/taskdock-redeploy-{version}.tar.gz"
    if version not in readme or link not in readme:
        fail("publish README does not reference the current framework archive")
    changelog = (publish / "CHANGELOG.md").read_text(encoding="utf-8") \
        if (publish / "CHANGELOG.md").is_file() else ""
    checksum = digest(raw)
    if version not in changelog or checksum not in changelog:
        fail("publish CHANGELOG does not contain the current framework version and SHA-256")
    return checksum


def check(source=ROOT, publish=DEFAULT_PUBLISH):
    source, publish = Path(source).resolve(), Path(publish).resolve()
    if not source.is_dir() or not publish.is_dir():
        fail("source or publish repository directory is missing")
    version = framework_version(source)
    modules = source_modules(source)
    rows = source_catalog(source)
    source_packages = {}
    for ident, meta in modules.items():
        key = (ident, meta["version"])
        entry = rows.get(key)
        if entry is None:
            fail(f"current source module is absent from the local catalog: {ident} {meta['version']}")
        if manifest(entry) != meta:
            fail(f"source catalog metadata differs from module manifest: {ident}")
        source_packages[key] = verified_package(
            source / "catalog" / package_path(entry), source / "modules_src" / ident, entry)

    publish_path = publish / "catalog.json"
    if not publish_path.is_file():
        fail("publish catalog.json is missing")
    publish_rows = decode_catalog(publish_path.read_bytes())
    check_boundary(publish)
    published_packages = check_publish_packages(publish, publish_rows)

    latest = {}
    for entry in publish_rows.values():
        current = latest.get(entry["id"])
        if not current or version_tuple(entry["version"]) > version_tuple(current["version"]):
            latest[entry["id"]] = entry
    for ident, meta in modules.items():
        entry = latest.get(ident)
        key = (ident, meta["version"])
        if entry is None or entry["version"] != meta["version"]:
            fail(f"publish catalog version differs for {ident}: "
                 f"{entry['version'] if entry else 'missing'} != {meta['version']}")
        if manifest(entry) != meta:
            fail(f"publish catalog metadata differs from source manifest: {ident}")
        package = (publish / package_path(entry)).resolve()
        if published_packages[package] != source_packages[key]:
            fail(f"published package differs from current source package: {ident} {meta['version']}")

    checksum = check_framework(publish, source, version)
    return {
        "framework": version,
        "packages": len(modules),
        "catalog_rows": len(publish_rows),
        "sha256": checksum,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--publish", type=Path, default=DEFAULT_PUBLISH)
    args = parser.parse_args()
    try:
        result = check(args.source, args.publish)
    except PublishConsistencyError as exc:
        print(f"FAIL publish consistency: {exc}", file=sys.stderr)
        return 1
    print("PASS publish consistency | framework {framework} | packages {packages} "
          "| catalog rows {catalog_rows} | sha256 {sha256}".format(**result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
