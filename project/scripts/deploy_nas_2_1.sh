#!/bin/sh
set -eu
cd /vol1/1000/Docker/TaskDock
test "$(cat /vol1/1000/Docker/taskdock-prepare-2.1.0.exit)" = 0
test "$(cat /vol1/1000/Docker/taskdock-linux-tests-2.1.0.exit)" = 0
old=taskdock-taskdock-1
backup=/vol1/1000/Docker/taskdock-data-before-2.1.0-20261127.tar.gz
test ! -e "$backup"
old_image=$(docker inspect --format '{{.Image}}' "$old")
docker tag "$old_image" taskdock:before-upgrade-2.1.0-20261127
docker stop -t 45 "$old"
umask 077
: > "$backup"
docker run --rm --network none --user 0 --volumes-from "$old":ro \
  -v "$backup":/backup.tar.gz --entrypoint tar "$old_image" -czf /backup.tar.gz -C /data .
tar -tzf "$backup" >/dev/null
echo DATA_BACKUP_OK
docker compose run --rm --no-deps --name taskdock-migrate \
  -v /vol1/1000/Docker/TaskDock/scripts/upgrade_installed.py:/app/scripts/upgrade_installed.py:ro \
  taskdock python /app/scripts/upgrade_installed.py --apply
docker compose up -d --no-build --pull never taskdock
for attempt in $(seq 1 30); do
  status=$(docker inspect --format '{{.State.Health.Status}}' taskdock)
  if [ "$status" = healthy ]; then
    echo DEPLOY_HEALTHY
    docker inspect --format '{{.Name}} {{.State.Status}} {{.State.Health.Status}}{{range .Mounts}}{{println .Name .Destination}}{{end}}' taskdock
    exit 0
  fi
  sleep 2
done
echo DEPLOY_HEALTH_TIMEOUT >&2
exit 1
