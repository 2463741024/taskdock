"""Build the reviewed source and offline plugin bundle; never include runtime data."""
import hashlib
import io
import json
import tarfile
import sys
from pathlib import Path
from build_layout_release import RELEASE_DIR, source_path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from module_runtime import package_path
TARGETS = {"skland-account": "1.0.1", "skland-sign": "1.0.0", "webpage-monitor": "1.0.0"}


def main():
    rows = [row for row in json.loads((ROOT / "catalog/catalog.json").read_text(encoding="utf-8"))["modules"]
            if TARGETS.get(row["id"]) == row["version"]]
    assert len(rows) == len(TARGETS)
    folders = [*(f"modules_src/{name}" for name in TARGETS), "tests", "docs/plugins"]
    names = ["README.md", "PROJECT_STATUS.md", "docs/new-modules-1.0.0.md",
             "docs/upgrade-new-modules-20261129.md", "scripts/new_modules_maintenance.py",
             "scripts/deploy_new_modules.sh", "scripts/check_new_modules.py"]
    files = {source_path(name) for name in names}
    for folder in folders:
        base = source_path(folder)
        files.update(file for file in base.rglob("*") if file.is_file()
                     and "output" not in file.relative_to(base).parts
                     and file.suffix in (".py", ".json", ".js", ".css", ".html", ".md"))
    output = RELEASE_DIR / "taskdock-new-modules-20261129.tar.gz"
    output.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(output, "w:gz") as archive:
        for file in sorted(files):
            base = ROOT if file.is_relative_to(ROOT) else ROOT.parent
            archive.add(file, arcname=file.relative_to(base), recursive=False)
        raw = (json.dumps({"modules": rows}, ensure_ascii=False, indent=2) + "\n").encode()
        info = tarfile.TarInfo("release/catalog.json")
        info.size = len(raw)
        archive.addfile(info, io.BytesIO(raw))
        for row in rows:
            name = package_path(row)
            source = ROOT / "catalog" / name
            assert hashlib.sha256(source.read_bytes()).hexdigest() == row["sha256"]
            archive.add(source, arcname="release/" + name, recursive=False)
    print(output.name, output.stat().st_size, hashlib.sha256(output.read_bytes()).hexdigest())


if __name__ == "__main__":
    main()
