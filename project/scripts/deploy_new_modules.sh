#!/bin/sh
set -eu
umask 077
cd /vol1/1000/Docker/TaskDock
package=taskdock-new-modules-20261129.tar.gz
backup=/vol1/1000/Docker/taskdock-before-new-modules-20261129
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
trap 'code=$?; if [ "$code" -ne 0 ]; then echo "DEPLOY_FAILED; inspect backup and service before continuing: $backup" >&2; fi' 0
docker inspect --format '{{.Image}}' taskdock > "$backup/image-id"
image=$(cat "$backup/image-id")
docker tag "$image" taskdock:before-new-modules-20261129
tar --exclude='./taskdock-*.tar.gz' -czf "$backup/source.tar.gz" .
tar -tzf "$backup/source.tar.gz" >/dev/null
cp -p compose.yaml "$backup/compose.yaml"
tar -xzf "$package"
docker run --rm --network none --user 0 --mount "type=bind,src=$PWD/catalog,dst=/catalog" \
    --mount "type=bind,src=$PWD,dst=/maintenance,readonly" "$image" \
    python /maintenance/scripts/new_modules_maintenance.py merge
# Test without production data before interrupting the service.
docker run --rm --network none --mount "type=bind,src=$PWD,dst=/source,readonly" \
    --workdir /source "$image" python -m unittest discover -s tests -q
docker compose stop --timeout 60 taskdock
test "$(docker inspect --format '{{.State.Running}}' taskdock)" = false
test "$(docker inspect --format '{{.State.ExitCode}}' taskdock)" = 0
test -z "$(docker ps -q --filter volume=taskdock_taskdock-data)"
tar -C "$volume" -czf "$backup/data.tar.gz" .
tar -tzf "$backup/data.tar.gz" >/dev/null
tar -C "$volume" -dzf "$backup/data.tar.gz"
echo DATA_BACKUP_VERIFIED
docker run --rm --network none --user 0 --mount "type=volume,src=taskdock_taskdock-data,dst=/data,readonly" \
    --mount "type=bind,src=$PWD,dst=/maintenance,readonly" \
    --mount "type=bind,src=$backup,dst=/backup" "$image" \
    python /maintenance/scripts/new_modules_maintenance.py inspect
chmod 644 "$backup/plugins-before.json" "$backup/business-before.json"
docker run --rm --network none --mount "type=volume,src=taskdock_taskdock-data,dst=/data" \
    --mount "type=bind,src=$PWD/catalog,dst=/catalog,readonly" \
    --mount "type=bind,src=$PWD,dst=/maintenance,readonly" \
    --mount "type=bind,src=$backup/plugins-before.json,dst=/backup/plugins-before.json,readonly" \
    --mount "type=bind,src=$backup/business-before.json,dst=/backup/business-before.json,readonly" "$image" \
    python /maintenance/scripts/new_modules_maintenance.py apply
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
sleep 8
docker run --rm --network none --user 0 --mount "type=volume,src=taskdock_taskdock-data,dst=/data,readonly" \
    --mount "type=bind,src=$PWD,dst=/maintenance,readonly" \
    --mount "type=bind,src=$backup,dst=/backup,readonly" "$image" \
    python /maintenance/scripts/new_modules_maintenance.py verify
docker run --rm --mount "type=bind,src=$PWD,dst=/maintenance,readonly" "$image" \
    python /maintenance/scripts/new_modules_maintenance.py probe
docker exec taskdock python -c 'import json; from urllib.request import urlopen; value=json.load(urlopen("http://127.0.0.1:8080/health",timeout=5)); assert value["ok"] and not value["degraded"]; print("HEALTH",json.dumps(value))'
test "$(docker inspect --format '{{.Image}}' taskdock)" = "$image"
test "$(docker inspect --format '{{.RestartCount}}' taskdock)" = 0
docker inspect --format '{{.Name}} {{.State.Status}} {{.State.Health.Status}}' taskdock
echo DEPLOY_FINISHED
