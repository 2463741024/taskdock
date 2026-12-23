#!/bin/sh
set -eu
umask 077
cd /vol1/1000/Docker/TaskDock
package=taskdock-upgrade-2.1.9-20261202.tar.gz
backup=/vol1/1000/Docker/taskdock-before-2.1.9-20261202
stage=$PWD/.upgrade-stage-2.1.9
digest=${1:?Expected archive SHA256}
test "${#digest}" -eq 64
case "$digest" in *[!0-9a-f]*) exit 2;; esac
test "$(docker inspect --format '{{.State.Running}}' taskdock)" = true
test "$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' taskdock)" = taskdock_taskdock-data
volume=$(docker volume inspect --format '{{.Mountpoint}}' taskdock_taskdock-data)
test "$volume" = /vol1/docker/volumes/taskdock_taskdock-data/_data
printf '%s  %s\n' "$digest" "$package" | sha256sum -c -
image=$(docker inspect --format '{{.Image}}' taskdock)
case "${2:-}" in
    "")
        test ! -e "$backup"
        test ! -e "$stage"
        mkdir -m 700 "$backup"
        printf '%s\n' "$image" > "$backup/image-id"
        docker tag "$image" taskdock:before-upgrade-2.1.9-20261202
        cp -p compose.yaml "$backup/compose.yaml"
        tar --exclude='./*.tar.gz' --exclude='./.upgrade-stage-*' -czf "$backup/source.tar.gz" .
        tar -tzf "$backup/source.tar.gz" >/dev/null
        mkdir -m 755 "$stage"
        tar -C "$stage" -xzf "$package"
        ;;
    --resume-before-stop)
        test -d "$backup"
        test -d "$stage"
        test ! -e "$backup/data.tar.gz"
        test "$(cat "$backup/image-id")" = "$image"
        test "$(docker image inspect --format '{{.Id}}' taskdock:before-upgrade-2.1.9-20261202)" = "$image"
        cmp compose.yaml "$backup/compose.yaml"
        tar -tzf "$backup/source.tar.gz" >/dev/null
        tar -C "$stage" -xzf "$package"
        ;;
    *) exit 2 ;;
esac
trap 'code=$?; if [ "$code" -ne 0 ]; then echo "DEPLOY_FAILED; inspect $backup before resuming" >&2; fi' 0
cmp requirements.txt "$stage/requirements.txt"
docker build --pull=false --network=none \
    --build-arg RUNTIME_IMAGE=taskdock:before-upgrade-2.1.9-20261202 -f "$stage/Dockerfile.upgrade" \
    -t taskdock:upgrade-2.1.9 "$stage"
docker run --rm --network none --memory 512m --memory-swap 512m \
    --mount "type=bind,src=$stage,dst=/source,readonly" --workdir /source \
    taskdock:upgrade-2.1.9 python -m unittest discover -s tests -q
docker compose stop --timeout 60 taskdock
test "$(docker inspect --format '{{.State.Running}}' taskdock)" = false
test "$(docker inspect --format '{{.State.ExitCode}}' taskdock)" = 0
test -z "$(docker ps -q --filter volume=taskdock_taskdock-data)"
tar -C "$volume" -czf "$backup/data.tar.gz" .
tar -tzf "$backup/data.tar.gz" >/dev/null
tar -C "$volume" -dzf "$backup/data.tar.gz"
echo DATA_BACKUP_VERIFIED
tar --exclude='./compose.yaml' --exclude='compose.yaml' -xzf "$package"
cmp compose.yaml "$backup/compose.yaml"
docker tag taskdock:upgrade-2.1.9 taskdock:local
docker run --rm --network none --user 0:0 --memory 256m --memory-swap 256m \
    --mount "type=volume,src=taskdock_taskdock-data,dst=/data,readonly" \
    --mount "type=bind,src=$PWD,dst=/source,readonly" \
    --mount "type=bind,src=$backup,dst=/backup" --workdir /source \
    taskdock:local python scripts/game_updates_maintenance.py snapshot
docker run --rm --network none --memory 256m --memory-swap 256m \
    -e "TASKDOCK_BEFORE=$(cat "$backup/plugins-before.json")" \
    --mount "type=volume,src=taskdock_taskdock-data,dst=/data" \
    --mount "type=bind,src=$PWD,dst=/source,readonly" \
    --mount "type=bind,src=$PWD/catalog,dst=/catalog,readonly" --workdir /source \
    taskdock:local python scripts/game_updates_maintenance.py apply
tar -C "$volume" -dzf "$backup/data.tar.gz" ./data
echo BUSINESS_DATA_UNCHANGED_BEFORE_START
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
docker run --rm --network none --user 0:0 --memory 256m --memory-swap 256m \
    --mount "type=volume,src=taskdock_taskdock-data,dst=/data,readonly" \
    --mount "type=bind,src=$PWD/catalog,dst=/catalog,readonly" \
    --mount "type=bind,src=$PWD,dst=/source,readonly" \
    --mount "type=bind,src=$backup,dst=/backup,readonly" --workdir /source \
    taskdock:local python scripts/game_updates_maintenance.py verify
docker exec taskdock python -c '
import json
from urllib.request import urlopen
from module_runtime import FRAMEWORK_VERSION
assert FRAMEWORK_VERSION == "2.1.9"
health = json.load(urlopen("http://127.0.0.1:8080/health", timeout=5))
assert health["ok"] and not health["degraded"]
print("FRAMEWORK", FRAMEWORK_VERSION, "HEALTH", json.dumps(health))
'
test "$(docker inspect --format '{{.RestartCount}}' taskdock)" = 0
docker inspect --format '{{.Name}} {{.State.Status}} {{.State.Health.Status}} {{.Image}}' taskdock
echo DEPLOY_FINISHED
