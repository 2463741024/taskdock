"""Exercise the built patch and rollback on cold copies of synthetic Windows state."""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path

from tests import PROJECT, WORKSPACE
from scripts.build_offline_2_1_17 import BASELINE, TARGETS
from module_runtime import package_path

RELEASES = WORKSPACE / "artifacts" / "releases"
BASELINE_VERSIONS = {**BASELINE, "miyoushe-account": "1.1.2"}

OPEN_INSTANCE = """
import json, sys
from app import create_app
from module_runtime import FRAMEWORK_VERSION

data, catalog, phase = sys.argv[1:]
app = create_app(data, catalog, bootstrap=False, background=False, local_maintenance=True)
hub = app.extensions['taskdock']
try:
    if phase == 'seed':
        pending = dict((meta['id'], meta) for meta in hub.local.values())
        while pending:
            ready = [meta for meta in pending.values() if not pending.keys() & set(meta['requires'])]
            assert ready
            for meta in ready:
                hub.install('local', meta['id'], meta['version'])
                del pending[meta['id']]
        hub.change('mail-delivery', 'start')
        hub.active['mail-delivery'].exports['save_mail']({
            'host': 'smtp.example.invalid', 'sender': 'from@example.invalid',
            'recipients': ['first@example.invalid', 'second@example.invalid'],
            'port': 465, 'security': 'tls', 'enabled': False,
        })
    with app.test_client() as client:
        assert client.get('/health').json == {'ok': True, 'degraded': False}
        assert client.get('/plugins').status_code == 200
    mail = hub.active['mail-delivery'].exports['mail']()
    assert mail['host'] == 'smtp.example.invalid' and len(mail['recipients']) == 2 and not mail['enabled']
    print(json.dumps([FRAMEWORK_VERSION, {key: [meta['version'], meta['running']]
                     for key, meta in hub.installed().items()}]))
finally:
    hub.close()
"""


def command(source, *args):
    return subprocess.check_output([sys.executable, "-B", *map(str, args)], cwd=source,
                                   text=True, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"})


def inspect(source, state, catalog, phase, framework, versions):
    code = OPEN_INSTANCE if framework != "2.1.16" else OPEN_INSTANCE.replace(", local_maintenance=True", "")
    actual = json.loads(command(source, "-c", code, state, catalog, phase))
    assert actual == [framework, {key: [version, key == "mail-delivery"] for key, version in versions.items()}], actual


def probe_business_data(state):
    for name in BASELINE_VERSIONS:
        with closing(sqlite3.connect(state / "data" / name / "synthetic.sqlite")) as db:
            assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
            assert db.execute("SELECT value FROM fixture").fetchone() == (name,)
    for file in state.rglob("*.db"):
        with closing(sqlite3.connect(file)) as db:
            assert db.execute("PRAGMA quick_check").fetchone() == ("ok",), file.name


def main():
    with tempfile.TemporaryDirectory(prefix="offline-2.1.17-", dir=WORKSPACE / "build") as tmp:
        root = Path(tmp)
        old, new, baseline_catalog = root / "old", root / "new", root / "baseline-catalog"
        shutil.copytree(WORKSPACE / "artifacts" / "reviews" / "TaskDock-2.1.16-Gemini", old)
        for archive, target in (("taskdock-upgrade-2.1.16.tar.gz", old),
                                ("taskdock-upgrade-2.1.17.tar.gz", new)):
            with tarfile.open(RELEASES / archive) as release:
                release.extractall(target, filter="data")
        catalog = PROJECT / "catalog"
        rows = json.loads((catalog / "catalog.json").read_text(encoding="utf-8"))["modules"]
        baseline_rows = [row for row in rows if BASELINE_VERSIONS.get(row["id"]) == row["version"]]
        assert len(baseline_rows) == len(BASELINE_VERSIONS)
        for row in baseline_rows:
            relative = package_path(row)
            target = baseline_catalog / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(catalog / relative, target)
            assert hashlib.sha256(target.read_bytes()).hexdigest() == row["sha256"]
        (baseline_catalog / "catalog.json").write_text(json.dumps({"modules": baseline_rows}), encoding="utf-8")

        original, upgrade, rollback = root / "original", root / "upgrade", root / "rollback"
        inspect(old, original, baseline_catalog, "seed", "2.1.16", BASELINE_VERSIONS)
        for name in BASELINE_VERSIONS:
            folder = original / "data" / name
            folder.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(folder / "synthetic.sqlite")) as db, db:
                db.execute("CREATE TABLE fixture (value TEXT)")
                db.execute("INSERT INTO fixture VALUES (?)", (name,))
        shutil.copytree(original, upgrade)
        shutil.copytree(original, rollback)
        for flags in ([], ["--apply"]):
            command(new, "scripts/upgrade_installed.py", "--data", upgrade, "--catalog", new / "catalog", *flags)
        inspect(new, upgrade, new / "catalog", "upgrade", "2.1.17", {**BASELINE_VERSIONS, **TARGETS})
        probe_business_data(upgrade)
        inspect(old, rollback, baseline_catalog, "rollback", "2.1.16", BASELINE_VERSIONS)
        probe_business_data(rollback)
        for name in BASELINE_VERSIONS:
            relative = Path("data") / name / "synthetic.sqlite"
            assert (original / relative).read_bytes() == (upgrade / relative).read_bytes()
            assert (original / relative).read_bytes() == (rollback / relative).read_bytes()
        print("OFFLINE_UPGRADE_ROLLBACK_OK framework=2.1.16/2.1.17/2.1.16 plugins=9 business_db=9 mail_config=retained")


if __name__ == "__main__":
    main()
