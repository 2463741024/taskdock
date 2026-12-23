"""Move release archives into per-plugin directories without changing their bytes."""
import argparse
import hashlib
import json
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from module_runtime import decode_catalog, legacy_package_path, manifest, package_path


def organize(root, *, git=False, apply=False):
    root = Path(root).resolve()
    entries = decode_catalog((root / "catalog.json").read_bytes())
    moves = []
    for source in sorted((root / "packages").glob("*.zip")):
        with zipfile.ZipFile(source) as archive:
            meta = manifest(json.loads(archive.read("module.json")))
        if source.relative_to(root).as_posix() != legacy_package_path(meta):
            raise ValueError(f"Archive name differs from manifest: {source.name}")
        destination = root / package_path(meta)
        if destination.exists():
            raise ValueError(f"Both layouts exist: {source.name}")
        moves.append((source, destination))
    planned = {destination: source for source, destination in moves}
    for meta in entries.values():
        path = root / package_path(meta)
        source = planned.get(path, path)
        if hashlib.sha256(source.read_bytes()).hexdigest() != meta["sha256"]:
            raise ValueError(f"Archive hash differs: {source.relative_to(root)}")
    for source, destination in moves:
        if apply:
            destination.parent.mkdir(parents=True, exist_ok=True)
            if git:
                subprocess.run(["git", "mv", "--", source.relative_to(root).as_posix(),
                                destination.relative_to(root).as_posix()], cwd=root, check=True)
            else:
                source.rename(destination)
        print(source.relative_to(root).as_posix(), "->", destination.relative_to(root).as_posix())
    print("APPLIED" if apply else "PREVIEW", len(moves), "moves;", len(entries), "catalog hashes verified")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--git", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    organize(args.root, git=args.git, apply=args.apply)
