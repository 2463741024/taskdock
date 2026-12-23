#!/bin/sh
set -eu
umask 077
cd /vol1/1000/Docker/TaskDock
package=taskdock-upgrade-2.1.2-20261128.tar.gz
backup=/vol1/1000/Docker/taskdock-before-2.1.2-20261128
digest=${1:?Expected archive SHA256}
test "${#digest}" -eq 64
case "$digest" in *[!0-9a-f]*) exit 2;; esac
test ! -e "$backup"
printf '%s  %s\n' "$digest" "$package" | sha256sum -c -
mkdir -m 700 "$backup"
docker exec taskdock python -c '
import json, sqlite3
db = sqlite3.connect("file:/data/modules.sqlite3?mode=ro", uri=True)
print(json.dumps(dict(db.execute("SELECT id, running FROM modules"))))
' > "$backup/enabled-before.json"
docker inspect --format '{{.Image}}' taskdock > "$backup/image-id"
docker tag "$(cat "$backup/image-id")" taskdock:before-upgrade-2.1.2-20261128
tar --exclude='./taskdock-upgrade-*.tar.gz' -czf "$backup/source.tar.gz" .
tar -tzf "$backup/source.tar.gz" >/dev/null
cp -p compose.yaml "$backup/compose.yaml"
tar --exclude='./compose.yaml' -xzf "$package"
docker compose build taskdock
# Isolated Linux regression: no production data mount, no external network.
docker run --rm --network none --mount "type=bind,src=$PWD,dst=/source,readonly" \
    --workdir /source taskdock:local python -m unittest discover -s tests -v
docker compose stop --timeout 45 taskdock
tar -C /vol1/docker/volumes/taskdock_taskdock-data/_data -czf "$backup/data.tar.gz" .
tar -tzf "$backup/data.tar.gz" >/dev/null
echo DATA_BACKUP_VERIFIED
docker compose run --rm --no-deps --pull never -e PYTHONPATH=/app \
    -v "$PWD/scripts:/maintenance:ro" taskdock python /maintenance/upgrade_installed.py --apply
# No plugin tasks are started until the copied business data has been verified.
docker compose run --rm --no-deps --pull never -e PYTHONPATH=/app \
    -v "$PWD/scripts:/maintenance:ro" taskdock python /maintenance/migrate_plugin_data.py
docker compose up -d --no-build --pull never taskdock
attempt=0
while [ "$attempt" -lt 30 ]; do
    health=$(docker inspect --format '{{.State.Health.Status}}' taskdock)
    if [ "$health" = healthy ]; then break; fi
    test "$(docker inspect --format '{{.State.Running}}' taskdock)" = true
    attempt=$((attempt + 1))
    sleep 2
done
test "$health" = healthy
docker inspect --format '{{.Name}} {{.State.Status}}{{range .Mounts}}{{println .Name .Source .Destination}}{{end}}' taskdock
docker exec taskdock python -c 'import module_runtime; print("FRAMEWORK", module_runtime.FRAMEWORK_VERSION)'
docker exec -e "TASKDOCK_BEFORE=$(cat "$backup/enabled-before.json")" taskdock python -c '
import json, os, sqlite3
from urllib.request import urlopen
db = sqlite3.connect("file:/data/modules.sqlite3?mode=ro", uri=True)
before = json.loads(os.environ["TASKDOCK_BEFORE"])
assert dict(db.execute("SELECT id, running FROM modules")) == before, "Enabled plugins changed"
expected = {"automation-workspace": "1.2.1", "miyoushe-account": "1.1.0",
            "miyoushe-sign": "1.1.0", "genshin-redeem": "1.1.0",
            "ai-checkin": "1.1.0", "mail-delivery": "1.1.0"}
for name, manifest, enabled in db.execute("SELECT id, manifest, running FROM modules ORDER BY id"):
    version = json.loads(manifest)["version"]
    print("PLUGIN", name, version, "enabled", enabled)
    if name in expected:
        assert version == expected[name], name
print("HEALTH", urlopen("http://127.0.0.1:8080/health", timeout=5).read().decode())
'
echo DEPLOY_FINISHED
