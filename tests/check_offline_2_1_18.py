"""Exercise the framework archives and restored sessions on synthetic cold copies."""
import json
import shutil
import sqlite3
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path

from tests import PROJECT, WORKSPACE
from tests.check_offline_2_1_17 import RELEASES, command


INSTANCE = """
import json, re, sys
from pathlib import Path
from app import create_app
from lan_access import set_password
from module_runtime import FRAMEWORK_VERSION

state, catalog, phase, exchange = sys.argv[1:]
state, exchange = Path(state), Path(exchange)
app = create_app(state, catalog, lan_host="192.0.2.1", background=False)
hub = app.extensions["taskdock"]
try:
    if phase == "seed":
        set_password(state / "lan-password.hash", "isolated-fixture-passphrase")
    assert list(hub.installed()) == ["automation-workspace"]
    workbench = hub.installed()["automation-workspace"]
    assert (workbench["version"], workbench["running"]) == ("1.4.1", True)
    client = app.test_client()
    assert client.get("/health").json == {"ok": True, "degraded": False}
    assert client.get("/api/settings").status_code == 401
    if phase in ("seed", "upgrade", "rollback"):
        role = "remember" if FRAMEWORK_VERSION == "2.1.18" else "browser"
        form = client.get("/access/login")
        csrf = re.search(rb'name="csrf" value="([^"]+)"', form.data)[1].decode()
        reply = client.post("/access/login", data={
            "csrf": csrf, "password": "isolated-fixture-passphrase", "remember": "1",
        })
        assert reply.status_code == 302
        assert ("Expires=" in reply.headers["Set-Cookie"]) == (role == "remember")
        assert client.get("/plugins").status_code == 200
        if phase != "rollback":
            exchange.write_text(client.get_cookie("taskdock_session").value, encoding="utf-8")
    else:
        client.set_cookie("taskdock_session", exchange.read_text(encoding="utf-8"))
        assert client.get("/plugins").status_code == (200 if phase == "restart" else 302)
    print(json.dumps([FRAMEWORK_VERSION, workbench["version"], workbench["running"]]))
finally:
    hub.close()
"""


def check(source, state, phase, exchange, version):
    assert json.loads(command(source, "-c", INSTANCE, state, PROJECT / "catalog", phase, exchange)) == [
        version, "1.4.1", True,
    ]


def main():
    with tempfile.TemporaryDirectory(prefix="offline-2.1.18-", dir=WORKSPACE / "build") as directory:
        root = Path(directory)
        old, new = root / "old-app", root / "new-app"
        for version, target in (("2.1.17", old), ("2.1.18", new)):
            with tarfile.open(RELEASES / f"taskdock-upgrade-{version}.tar.gz") as archive:
                archive.extractall(target, filter="data")
        original, upgrade = root / "original", root / "upgrade"
        old_cookie, remembered = root / "old-cookie", root / "remembered"
        check(old, original, "seed", old_cookie, "2.1.17")
        location = Path("data", "automation-workspace", "fixture.sqlite")
        with closing(sqlite3.connect(original / location)) as db, db:
            db.execute("CREATE TABLE fixture (value TEXT)")
            db.execute("INSERT INTO fixture VALUES ('kept')")
        shutil.copytree(original, upgrade)
        check(new, upgrade, "legacy-cookie", old_cookie, "2.1.18")
        check(new, upgrade, "upgrade", remembered, "2.1.18")
        check(new, upgrade, "restart", remembered, "2.1.18")
        restored = root / "restored"
        shutil.copytree(upgrade, restored)
        (restored / "session.key").unlink()
        check(new, restored, "restored-key", remembered, "2.1.18")
        check(old, original, "rollback", remembered, "2.1.17")
        for state in (original, upgrade, restored):
            assert (state / location).read_bytes() == (original / location).read_bytes()
            for database in (*state.rglob("*.sqlite3"), state / location):
                with closing(sqlite3.connect(database)) as db:
                    assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
        print("OFFLINE_UPGRADE_ROLLBACK_OK framework=2.1.17/2.1.18/2.1.17 "
              "workbench=1.4.1 remembered_restart=accepted restored_key=invalidated")


if __name__ == "__main__":
    main()
