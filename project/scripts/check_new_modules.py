"""Build and verify only local artifacts, using fresh data and no real credentials."""
import hashlib
import json
import sys
import tempfile
import zipfile
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from module_runtime import Hub, decode_catalog, package_path
from scripts.build_catalog import build

NAMES = ("skland-account", "skland-sign", "webpage-monitor")
VERSIONS = dict(zip(NAMES, ("1.0.2", "1.0.0", "1.0.0")))


def main():
    index = ROOT / "catalog/catalog.json"
    before = decode_catalog(index.read_bytes())
    build()
    after = decode_catalog(index.read_bytes())
    assert all(after[key] == value for key, value in before.items()), "Existing catalog metadata changed"
    first = index.read_bytes()
    build()
    assert first == index.read_bytes(), "Catalog rebuild is not repeatable"
    for name in NAMES:
        meta = after[(name, VERSIONS[name])]
        package = ROOT / "catalog" / package_path(meta)
        assert hashlib.sha256(package.read_bytes()).hexdigest() == meta["sha256"]
        folder = ROOT / "modules_src" / name
        sources = {file.relative_to(folder).as_posix(): file.read_bytes()
                   for file in folder.rglob("*") if file.is_file()
                   and file.suffix in (".py", ".json", ".html", ".css", ".js")}
        with zipfile.ZipFile(package) as archive:
            assert set(archive.namelist()) == set(sources)
            assert all(archive.read(path) == value for path, value in sources.items())
        print(name, VERSIONS[name], package.stat().st_size, meta["sha256"])
    def deny_network(request):
        raise AssertionError("Unexpected network request")
    with tempfile.TemporaryDirectory(prefix="taskdock-new-packages-") as temp:
        hub = Hub(temp, ROOT / "catalog", transport=httpx.MockTransport(deny_network))
        try:
            for name in NAMES:
                hub.install("local", name, VERSIONS[name])
                hub.change(name, "start")
                assert hub.active[name].wsgi.test_client().get("/").status_code == 200
            assert hub.active["skland-account"].exports["accounts"]() == []
            assert not hub.active["skland-sign"].exports["status"]()["settings"]["auto"]
            assert hub.active["webpage-monitor"].exports["status"]()["monitors"] == []
        finally:
            hub.close()
        hub = Hub(temp, ROOT / "catalog", transport=httpx.MockTransport(deny_network))
        try:
            hub.start_saved()
            assert set(hub.active) == set(NAMES), hub.errors
        finally:
            hub.close()
    print("PASS local artifact integrity, historical catalog preservation, install/start/restart")


if __name__ == "__main__":
    main()
