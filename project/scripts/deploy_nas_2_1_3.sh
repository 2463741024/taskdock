#!/bin/sh
set -eu
umask 077
cd /vol1/1000/Docker/TaskDock
package=taskdock-upgrade-2.1.3-20261128.tar.gz
backup=/vol1/1000/Docker/taskdock-before-2.1.3-20261128
digest=${1:?Expected archive SHA256}
test "${#digest}" -eq 64
case "$digest" in *[!0-9a-f]*) exit 2;; esac
test ! -e "$backup"
test "$(docker inspect --format '{{.State.Running}}' taskdock)" = true
test "$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' taskdock)" = taskdock_taskdock-data
volume=$(docker volume inspect --format '{{.Mountpoint}}' taskdock_taskdock-data)
test "$volume" = /vol1/docker/volumes/taskdock_taskdock-data/_data
printf '%s  %s\n' "$digest" "$package" | sha256sum -c -
mkdir -m 700 "$backup"
trap 'code=$?; if [ "$code" -ne 0 ]; then echo "DEPLOY_FAILED: inspect backup and container before resuming: $backup" >&2; fi' 0
docker inspect --format '{{.Image}}' taskdock > "$backup/image-id"
docker tag "$(cat "$backup/image-id")" taskdock:before-upgrade-2.1.3-20261128
tar --exclude='./taskdock-upgrade-*.tar.gz' -czf "$backup/source.tar.gz" .
tar -tzf "$backup/source.tar.gz" >/dev/null
cp -p compose.yaml "$backup/compose.yaml"
tar --exclude='./compose.yaml' -xzf "$package"
docker compose build taskdock
# Run Linux regression without the production volume or external network.
docker run --rm --network none --mount "type=bind,src=$PWD,dst=/source,readonly" \
    --workdir /source taskdock:local python -m unittest discover -s tests -v
docker compose stop --timeout 45 taskdock
test "$(docker inspect --format '{{.State.Running}}' taskdock)" = false
test "$(docker inspect --format '{{.State.ExitCode}}' taskdock)" = 0
test -z "$(docker ps -q --filter volume=taskdock_taskdock-data)"
tar -C "$volume" -czf "$backup/data.tar.gz" .
tar -tzf "$backup/data.tar.gz" >/dev/null
echo DATA_BACKUP_VERIFIED
docker compose run --rm --no-deps --pull never -T taskdock python -c '
import json, sqlite3
db = sqlite3.connect("file:/data/modules.sqlite3?mode=ro", uri=True)
print(json.dumps({name: {"version": json.loads(meta)["version"], "enabled": enabled}
                  for name, meta, enabled in db.execute("SELECT id, manifest, running FROM modules")}))
' > "$backup/plugins-before.json"
docker compose run --rm --no-deps --pull never -T -e PYTHONPATH=/app \
    -v "$PWD/scripts:/maintenance:ro" taskdock python /maintenance/upgrade_installed.py --apply
# Already-split business data must remain byte-identical before plugins start.
tar -C "$volume" -dzf "$backup/data.tar.gz" ./data
echo BUSINESS_DATA_UNCHANGED
docker compose run --rm --no-deps --pull never -T \
    -e "TASKDOCK_BEFORE=$(cat "$backup/plugins-before.json")" taskdock python -c '
import json, os, sqlite3
from contextlib import closing
expected = {"automation-workspace": "1.2.2", "miyoushe-sign": "1.1.1", "mail-delivery": "1.1.1"}
before = json.loads(os.environ["TASKDOCK_BEFORE"])
with closing(sqlite3.connect("file:/data/modules.sqlite3?mode=ro", uri=True)) as db:
    after = {name: {"version": json.loads(meta)["version"], "enabled": enabled}
             for name, meta, enabled in db.execute("SELECT id, manifest, running FROM modules")}
assert set(after) == set(before), "Installed plugin set changed"
for name, item in after.items():
    assert item["enabled"] == before[name]["enabled"], "Enabled plugin set changed"
    assert item["version"] == expected.get(name, before[name]["version"]), "Unexpected plugin version"
print("PLUGIN_STATE_VERIFIED", len(after))
'
docker compose up -d --no-build --pull never taskdock
attempt=0
while [ "$attempt" -lt 45 ]; do
    health=$(docker inspect --format '{{.State.Health.Status}}' taskdock)
    if [ "$health" = healthy ]; then break; fi
    test "$(docker inspect --format '{{.State.Running}}' taskdock)" = true
    attempt=$((attempt + 1))
    sleep 2
done
test "$health" = healthy
docker exec taskdock python -c '
import json, sqlite3
from contextlib import closing
from pathlib import Path
from urllib.request import urlopen
import module_runtime
assert module_runtime.FRAMEWORK_VERSION == "2.1.3"
print("FRAMEWORK", module_runtime.FRAMEWORK_VERSION)
for path in Path("/data/data").rglob("*"):
    if path.is_file() and path.suffix in (".sqlite3", ".db"):
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "Database integrity failed"
        print("DATABASE_OK", path.relative_to("/data/data"))
with closing(sqlite3.connect("file:/data/modules.sqlite3?mode=ro", uri=True)) as db:
    for name, meta, enabled in db.execute("SELECT id, manifest, running FROM modules ORDER BY id"):
        print("PLUGIN", name, json.loads(meta)["version"], "enabled", enabled)
health = json.load(urlopen("http://127.0.0.1:8080/health", timeout=5))
assert health["ok"] and not health["degraded"], "Application degraded"
print("HEALTH", json.dumps(health))
'
test "$(docker inspect --format '{{.RestartCount}}' taskdock)" = 0
docker inspect --format '{{.Name}} {{.State.Status}} {{.State.Health.Status}}{{range .Mounts}}{{println .Name .Source .Destination}}{{end}}' taskdock
echo DEPLOY_FINISHED
