"""Read-only verification of installed retry code against the release catalog."""
import hashlib
import json
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path

from retry_maintenance import TARGETS


def main():
    data, catalog = Path("/data"), Path("/catalog")
    entries = {(row["id"], row["version"]): row for row in json.loads(
        (catalog / "catalog.json").read_text())["modules"]}
    with closing(sqlite3.connect((data / "modules.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        installed = {name: json.loads(meta) for name, meta in db.execute("SELECT id,manifest FROM modules")}
    count = 0
    for name, version in TARGETS.items():
        row = entries[(name, version)]
        assert installed[name]["version"] == version, name
        package = catalog / "packages" / name / (version + ".zip")
        assert hashlib.sha256(package.read_bytes()).hexdigest() == row["sha256"], name
        directory = data / "packages" / name / f"{version}-{row['sha256'][:16]}"
        with zipfile.ZipFile(package) as archive:
            for member in archive.namelist():
                assert (directory / member).read_bytes() == archive.read(member), (name, member)
                count += 1
        print(name, version, "INSTALLED_CODE_VERIFIED")
    print("VERIFIED_FILES", count)


if __name__ == "__main__":
    main()
