import hashlib
import json
import sys
import tempfile
import zipfile
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from module_runtime import Hub, MAX_ARCHIVE, decode_catalog, manifest, package_path, version_tuple

SOURCE_ONLY = set()


def same_contents(first, second):
    with zipfile.ZipFile(first) as existing, zipfile.ZipFile(second) as staged:
        filenames = existing.namelist()
        return (sorted(filenames) == sorted(staged.namelist())
                and all(existing.read(name) == staged.read(name) for name in filenames))


def package_sources(folder):
    files = {file.relative_to(folder).as_posix(): file for file in folder.rglob("*")
             if file.suffix in {".py", ".json", ".html", ".css", ".js", ".mjs", ".txt"}
             and file.is_file()}
    if folder.name == "ai-checkin":
        files.pop("credit_bridge.py", None)
    return files


def packaged_assets(entry):
    for asset in entry.get("runtime", {}).get("assets", []):
        # Model weights are provisioned separately; keep their checksums in the manifest.
        if entry["id"] == "miyoushe-captcha" and asset["name"].lower().endswith(".onnx"):
            continue
        yield asset


def verify_asset(resource, asset):
    if not resource.is_file() or resource.stat().st_size != asset["size"]:
        return False
    with resource.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == asset["sha256"]


def build():
    catalog = ROOT / "catalog"
    (catalog / "packages").mkdir(parents=True, exist_ok=True)
    lock = catalog / ".build-lock"
    try:
        lock.mkdir()
    except FileExistsError as exc:
        raise ValueError("已有打包进程；确认其已退出后可移除 catalog/.build-lock 再重试") from exc
    try:
        build_locked(catalog)
        bundled = ROOT / "bundled-catalog"
        (bundled / "packages").mkdir(parents=True, exist_ok=True)
        rows = [row for row in decode_catalog((catalog / "catalog.json").read_bytes()).values()
                if row["id"] == "automation-workspace"]
        if rows:
            latest = max(rows, key=lambda row: version_tuple(row["version"]))
            (bundled / package_path(latest)).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(catalog / package_path(latest), bundled / package_path(latest))
            (bundled / "catalog.json").write_text(
                json.dumps({"modules": [latest]}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    finally:
        lock.rmdir()


def build_locked(catalog):
    index = catalog / "catalog.json"
    releases = decode_catalog(index.read_bytes()) if index.is_file() else {}
    with tempfile.TemporaryDirectory(dir=catalog) as tmp:
        stage = Path(tmp)
        packages = {}
        local_sources = []
        for folder in sorted((ROOT / "modules_src").iterdir()):
            if not (folder / "module.json").is_file():
                continue
            raw_entry = json.loads((folder / "module.json").read_text(encoding="utf-8"))
            entry = manifest(raw_entry)
            if folder.name != entry["id"]:
                raise ValueError("模块目录必须与 ID 一致")
            if entry["id"] in SOURCE_ONLY:
                # Keep source revisions separate from installable, SHA-256 backed releases.
                local_sources.append(entry)
                continue
            for asset in packaged_assets(entry):
                resource = catalog / "assets" / asset["sha256"]
                if not verify_asset(resource, asset):
                    raise ValueError(f"{entry['id']} 资源缺失或校验失败：{asset['name']}")
            path = catalog / package_path(entry)
            staged = stage / package_path(entry)
            staged.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(staged, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
                for name, file in sorted(package_sources(folder).items()):
                    info = zipfile.ZipInfo(name)
                    info.compress_type = zipfile.ZIP_DEFLATED
                    archive.writestr(info, file.read_bytes())
            raw = staged.read_bytes()
            if len(raw) > MAX_ARCHIVE:
                raise ValueError(f"{path.name} 超过包体积限制")
            key = (entry["id"], entry["version"])
            digest = hashlib.sha256(raw).hexdigest()
            previous = releases.get(key)
            if previous:
                if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == previous["sha256"]:
                    if digest != previous["sha256"] and not same_contents(path, staged):
                        raise ValueError(f"{path.name} 内容已变更，请递增模块版本")
                    continue
                if digest != previous["sha256"]:
                    raise ValueError(f"{path.name} 原安装包缺失或损坏，无法以不同内容重建已发布版本")
            else:
                release = dict(entry, sha256=digest)
                description = raw_entry.get("description")
                older = [row for row in releases.values() if row["id"] == entry["id"]
                         and row.get("description")
                         and version_tuple(row["version"]) < version_tuple(entry["version"])]
                if isinstance(description, str) and 0 < len(description.strip()) <= 240:
                    release["description"] = description.strip()
                elif older:
                    release["description"] = max(older, key=lambda row: version_tuple(row["version"]))["description"]
                releases[key] = release
            Hub.extract(staged.parent / (path.stem + "-check"), raw, entry)
            packages[staged] = path

        result = {"modules": list(releases.values())}
        if local_sources:
            result["local_sources"] = local_sources
        contents = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
        decode_catalog(contents)
        staged_index = stage / index.name
        staged_index.write_text(contents, encoding="utf-8")
        for staged, path in packages.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            staged.replace(path)
        staged_index.replace(index)


if __name__ == "__main__":
    build()
