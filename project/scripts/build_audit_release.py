"""Build the reviewed 2.1.10 archive without the optional private solver."""
import argparse
import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path

from build_layout_release import AI_BRIDGE, RELEASE_DIR, ROOT, source_path

sys.path.insert(0, str(ROOT))
from module_runtime import FRAMEWORK_VERSION, decode_catalog, package_path


RELEASE = "taskdock-upgrade-2.1.10-20261202.tar.gz"
PRIVATE = "miyoushe-captcha"
SUFFIXES = {".py", ".txt", ".md", ".json", ".zip", ".html", ".css", ".js",
            ".mjs", ".cjs", ".sh", ".svg", ".png", ".ico"}
DIRECTORIES = ("scripts", "tests", "modules_src", "static", "templates", "docs", "bundled-catalog")
LICENSES = ("static/vendor/LICENSE", "docs/ui-preview-assets/LICENSE")


def member_name(file):
    base = ROOT if file.is_relative_to(ROOT) else ROOT.parent
    relative = file.relative_to(base)
    if file.is_symlink() or file.resolve() != file:
        raise ValueError(f"Unexpected link: {relative.as_posix()}")
    return relative.as_posix()


def build(output):
    if FRAMEWORK_VERSION != "2.1.10":
        raise ValueError("Run this historical packager from the reviewed 2.1.10 tree")
    catalog = ROOT / "catalog"
    index = json.loads((catalog / "catalog.json").read_text(encoding="utf-8"))
    index["modules"] = [row for row in index["modules"] if row["id"] != PRIVATE]
    files = {file for file in ROOT.iterdir() if file.is_file()
             and file.suffix in {".py", ".txt", ".md"} and "captcha" not in file.name}
    files.update(source_path(name) for name in (".dockerignore", "Dockerfile", "Dockerfile.upgrade", "compose.yaml",
                                          "PROJECT_STATUS.md",
                                          *LICENSES))
    files.add(ROOT / "scripts/Dockerfile.audit-pip")
    for name in DIRECTORIES:
        base = source_path(name)
        for file in base.rglob("*"):
            parts = file.relative_to(base).parts
            if (file.is_file() and file.suffix in SUFFIXES
                    and (name, parts[0]) not in {("docs", "review"), ("tests", "output")}
                    and not any(part in {"assets", "__pycache__", PRIVATE}
                                or part == PRIVATE + ".md" for part in parts)):
                files.add(file)

    for row in index["modules"]:
        path = Path(package_path(row))
        file = catalog / path
        if hashlib.sha256(file.read_bytes()).hexdigest() != row["sha256"]:
            raise ValueError(f"Package hash differs: {path.as_posix()}")
        files.add(file)

    names = [(member_name(file), file) for file in sorted(files)]
    if AI_BRIDGE.is_file() and AI_BRIDGE not in files:
        names.append(("modules_src/ai-checkin/bridge.mjs", AI_BRIDGE))
    contents = (json.dumps(index, ensure_ascii=False, indent=2) + "\n").encode()
    decode_catalog(contents)
    with tarfile.open(output, "x:gz") as archive:
        member = tarfile.TarInfo("catalog/catalog.json")
        member.mode = 0o644
        member.size = len(contents)
        archive.addfile(member, io.BytesIO(contents))
        for name, file in names:
            archive.add(file, arcname=name, recursive=False)
    print(output.name, output.stat().st_size, hashlib.sha256(output.read_bytes()).hexdigest())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=RELEASE_DIR / RELEASE)
    output = parser.parse_args().output
    output.parent.mkdir(parents=True, exist_ok=True)
    build(output)
