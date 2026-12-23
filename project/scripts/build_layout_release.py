"""Build the framework/layout upgrade, excluding runtime data and large assets."""
import hashlib
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT.parent if ROOT.name == "project" else ROOT
ARTIFACTS_DIR = WORKSPACE / "artifacts"
RELEASE_DIR = ARTIFACTS_DIR / "releases"
AI_BRIDGE = (WORKSPACE / "build" / "ai" / "bridge.mjs" if WORKSPACE != ROOT
             else ROOT / "modules_src" / "ai-checkin" / "bridge.mjs")


def source_path(name):
    path = Path(name)
    return (WORKSPACE if path.parts[0] in {"docs", "tests", "PROJECT_STATUS.md"} else ROOT) / path


def build(output, extra=()):
    output.parent.mkdir(parents=True, exist_ok=True)
    files = {file.name: file for file in ROOT.iterdir() if file.is_file()
             and file.suffix in (".py", ".txt", ".md")}
    if source_path("PROJECT_STATUS.md").is_file():
        files["PROJECT_STATUS.md"] = source_path("PROJECT_STATUS.md")
    files.update({name: ROOT / name for name in ("Dockerfile", ".dockerignore", "compose.yaml", *extra)})
    for name in ("scripts", "tests", "modules_src", "static", "templates", "docs",
                 "catalog", "bundled-catalog"):
        base = source_path(name)
        for file in base.rglob("*"):
            relative = file.relative_to(base)
            if (file.is_file() and not {"__pycache__", "assets"}.intersection(relative.parts)
                    and (name, relative.parts[0]) not in {("docs", "review"), ("tests", "output")}
                    and file.suffix in (".py", ".txt", ".md", ".json", ".zip", ".html",
                                        ".css", ".js", ".mjs", ".cjs", ".sh", ".svg", ".png", ".ico")):
                files[(Path(name) / relative).as_posix()] = file
    if AI_BRIDGE.is_file():
        files["modules_src/ai-checkin/bridge.mjs"] = AI_BRIDGE
    with tarfile.open(output, "w:gz") as archive:
        for name, file in sorted(files.items()):
            archive.add(file, arcname=name, recursive=False)
    print(output.name, output.stat().st_size, hashlib.sha256(output.read_bytes()).hexdigest())


def main():
    build(RELEASE_DIR / "taskdock-upgrade-2.1.4-20261129.tar.gz")


if __name__ == "__main__":
    main()
