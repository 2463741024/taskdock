#!/bin/sh
set -eu
umask 077
cd /vol1/1000/Docker/TaskDock
digest=${1:?Expected archive SHA256}
version=${2:-1.0.1}
case "$version" in
    1.0.1) stage=$PWD/.upgrade-stage-events-20261201 ;;
    1.0.3) stage=$PWD/.upgrade-stage-events-1.0.3-20261201 ;;
    *) exit 2 ;;
esac
archive=taskdock-events-$version-20261201.tar.gz
backup=/vol1/1000/Docker/taskdock-before-genshin-events-$version-20261201
test "${#digest}" -eq 64
case "$digest" in *[!0-9a-f]*) exit 2;; esac
test ! -e "$backup"
test ! -e "$stage"
test "$(docker inspect --format '{{.State.Health.Status}}' taskdock)" = healthy
test "$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' taskdock)" = taskdock_taskdock-data
volume=$(docker volume inspect --format '{{.Mountpoint}}' taskdock_taskdock-data)
test "$volume" = /vol1/docker/volumes/taskdock_taskdock-data/_data
printf '%s  %s\n' "$digest" "$archive" | sha256sum -c -
image=$(docker inspect --format '{{.Image}}' taskdock)
mkdir -m 755 "$stage"
tar -C "$stage" -xzf "$archive"
chmod -R a+rX "$stage"
docker run --rm --network none --memory 512m --memory-swap 512m \
    --mount "type=bind,src=$stage,dst=/source,readonly" --workdir /source \
    "$image" python -m unittest discover -s tests -q

mkdir -m 700 "$backup"
trap 'code=$?; if [ "$code" -ne 0 ]; then echo "DEPLOY_FAILED; inspect service and backup: $backup" >&2; fi' 0
printf '%s\n' "$image" > "$backup/image-id"
cp -p compose.yaml "$backup/compose.yaml"
tar --exclude='./*.tar.gz' --exclude='./.upgrade-stage-*' -czf "$backup/source.tar.gz" .
tar -tzf "$backup/source.tar.gz" >/dev/null
docker compose stop --timeout 60 taskdock
test "$(docker inspect --format '{{.State.Running}}' taskdock)" = false
test "$(docker inspect --format '{{.State.ExitCode}}' taskdock)" = 0
test -z "$(docker ps -q --filter volume=taskdock_taskdock-data)"
tar -C "$volume" -czf "$backup/data.tar.gz" .
tar -tzf "$backup/data.tar.gz" >/dev/null
tar -C "$volume" -dzf "$backup/data.tar.gz"
echo DATA_BACKUP_VERIFIED

maintenance() {
    action=$1
    shift
    docker run --rm --network none --memory 256m --memory-swap 256m \
        -e "TASKDOCK_EVENTS_VERSION=$version" \
        --mount "type=bind,src=$stage,dst=/source,readonly" \
        --mount "type=bind,src=$stage/catalog,dst=/catalog,readonly" \
        "$@" "$image" python /source/scripts/events_schedule_release.py "$action"
}
maintenance snapshot --user 0:0 \
    --mount "type=volume,src=taskdock_taskdock-data,dst=/data,readonly" \
    --mount "type=bind,src=$backup,dst=/backup"
maintenance apply -e "TASKDOCK_BEFORE=$(cat "$backup/plugins-before.json")" \
    --mount "type=volume,src=taskdock_taskdock-data,dst=/data"
tar -C "$volume" -dzf "$backup/data.tar.gz" ./data
echo BUSINESS_DATA_UNCHANGED_BEFORE_START
maintenance verify --user 0:0 \
    --mount "type=volume,src=taskdock_taskdock-data,dst=/data,readonly" \
    --mount "type=bind,src=$backup,dst=/backup,readonly"
docker run --rm --network none --memory 256m --memory-swap 256m \
    -e "TASKDOCK_EVENTS_VERSION=$version" \
    --mount "type=bind,src=$stage,dst=/source,readonly" \
    --mount "type=volume,src=taskdock_taskdock-data,dst=/data,readonly" \
    "$image" python /source/scripts/events_schedule_release.py files /source/catalog /data
docker run --rm --network none --user 0:0 --memory 256m --memory-swap 256m \
    -e "TASKDOCK_EVENTS_VERSION=$version" \
    --mount "type=bind,src=$stage,dst=/source,readonly" \
    --mount "type=bind,src=$PWD/catalog,dst=/catalog" \
    "$image" python /source/scripts/events_schedule_release.py merge /source/catalog /catalog
cmp compose.yaml "$backup/compose.yaml"
docker compose start taskdock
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
