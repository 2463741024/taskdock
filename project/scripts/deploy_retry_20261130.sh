#!/bin/sh
set -eu
umask 077
cd /vol1/1000/Docker/TaskDock
backup=/vol1/1000/Docker/taskdock-before-retry-20261130
stage=$PWD/.upgrade-stage-retry-20261130
digest=${1:?Expected archive SHA256}
test "${#digest}" -eq 64
case "$digest" in *[!0-9a-f]*) exit 2;; esac
test ! -e "$backup"
test ! -e "$stage"
test "$(docker inspect --format '{{.State.Running}}' taskdock)" = true
test "$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' taskdock)" = taskdock_taskdock-data
volume=$(docker volume inspect --format '{{.Mountpoint}}' taskdock_taskdock-data)
test "$volume" = /vol1/docker/volumes/taskdock_taskdock-data/_data
printf '%s  %s\n' "$digest" taskdock-retry-20261130.tar.gz | sha256sum -c -
mkdir -m 700 "$backup"
trap 'code=$?; if [ "$code" -ne 0 ]; then echo "DEPLOY_FAILED; inspect backup and service: $backup" >&2; fi' 0
image=$(docker inspect --format '{{.Image}}' taskdock)
printf '%s\n' "$image" > "$backup/image-id"
cp -p compose.yaml "$backup/compose.yaml"
tar --exclude='./*.tar.gz' --exclude='./.upgrade-stage-*' -czf "$backup/source.tar.gz" .
tar -tzf "$backup/source.tar.gz" >/dev/null
mkdir -m 755 "$stage"
tar -C "$stage" -xzf taskdock-retry-20261130.tar.gz
docker run --rm --network none --memory 512m --memory-swap 512m \
    --mount "type=bind,src=$stage,dst=/source,readonly" --workdir /source \
    "$image" python -m unittest discover -s tests -q
docker compose stop --timeout 60 taskdock
test "$(docker inspect --format '{{.State.Running}}' taskdock)" = false
test "$(docker inspect --format '{{.State.ExitCode}}' taskdock)" = 0
test -z "$(docker ps -q --filter volume=taskdock_taskdock-data)"
tar -C "$volume" -czf "$backup/data.tar.gz" .
tar -tzf "$backup/data.tar.gz" >/dev/null
tar -C "$volume" -dzf "$backup/data.tar.gz"
echo DATA_BACKUP_VERIFIED
docker run --rm --network none --user 0:0 --memory 256m --memory-swap 256m \
    --mount "type=volume,src=taskdock_taskdock-data,dst=/data,readonly" \
    --mount "type=bind,src=$stage,dst=/source,readonly" \
    --mount "type=bind,src=$backup,dst=/backup" --workdir /source \
    "$image" python scripts/retry_maintenance.py snapshot
# Retain the live Compose, image, and framework; only plugins are installed offline.
docker compose run --rm --no-deps --pull never -T -e PYTHONPATH=/app \
    -e "TASKDOCK_BEFORE=$(cat "$backup/plugins-before.json")" \
    --volume "$stage/scripts:/maintenance:ro" --volume "$stage/catalog:/catalog:ro" taskdock \
    python /maintenance/retry_maintenance.py apply
tar -C "$volume" -dzf "$backup/data.tar.gz" ./data
echo BUSINESS_DATA_UNCHANGED_BEFORE_START
cp -p "$stage/catalog/catalog.json" catalog/catalog.json
for id in automation-workspace miyoushe-sign miyoushe-account skland-sign skland-account ai-checkin; do
    cp -p "$stage/catalog/packages/$id/"*.zip "catalog/packages/$id/"
done
cmp compose.yaml "$backup/compose.yaml"
docker compose up -d --no-build --pull never taskdock
attempt=0
while [ "$attempt" -lt 60 ]; do
    health=$(docker inspect --format '{{.State.Health.Status}}' taskdock)
    if [ "$health" = healthy ]; then break; fi
    test "$(docker inspect --format '{{.State.Running}}' taskdock)" = true
    attempt=$((attempt + 1))
    sleep 2
done
test "$health" = healthy
test "$(docker inspect --format '{{.Image}}' taskdock)" = "$image"
docker run --rm --network none --user 0:0 --memory 256m --memory-swap 256m \
    --mount "type=volume,src=taskdock_taskdock-data,dst=/data,readonly" \
    --mount "type=bind,src=$stage/catalog,dst=/catalog,readonly" \
    --mount "type=bind,src=$stage,dst=/source,readonly" \
    --mount "type=bind,src=$backup,dst=/backup,readonly" --workdir /source \
    "$image" python scripts/retry_maintenance.py verify
docker exec taskdock python -c '
import json
from urllib.request import urlopen
from module_runtime import FRAMEWORK_VERSION
assert FRAMEWORK_VERSION == "2.1.7"
health = json.load(urlopen("http://127.0.0.1:8080/health", timeout=5))
assert health["ok"] and not health["degraded"]
print("FRAMEWORK", FRAMEWORK_VERSION, "HEALTH", json.dumps(health))
'
docker inspect --format '{{.Name}} {{.State.Status}} {{.State.Health.Status}} restarts={{.RestartCount}}' taskdock
echo DEPLOY_FINISHED
