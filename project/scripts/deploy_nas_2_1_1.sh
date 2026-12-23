#!/bin/sh
set -eu
umask 077
cd /vol1/1000/Docker/TaskDock
package=taskdock-upgrade-2.1.1-20261128.tar.gz
backup=/vol1/1000/Docker/taskdock-before-2.1.1-20261128
test ! -e "$backup"
echo '3ba612acd0350d2fc47b084f7819656e683f08d20216aa02eddd14720d969ff6  taskdock-upgrade-2.1.1-20261128.tar.gz' | sha256sum -c -
mkdir -m 700 "$backup"
docker inspect --format '{{.Image}}' taskdock > "$backup/image-id"
docker tag "$(cat "$backup/image-id")" taskdock:before-upgrade-2.1.1-20261128
tar --exclude='./taskdock-upgrade-*.tar.gz' -czf "$backup/source.tar.gz" .
tar -tzf "$backup/source.tar.gz" >/dev/null
cp -p compose.yaml "$backup/compose.yaml"
tar --exclude='./compose.yaml' -xzf "$package"
docker compose build taskdock
docker compose stop taskdock
tar -C /vol1/docker/volumes/taskdock_taskdock-data/_data -czf "$backup/data.tar.gz" .
tar -tzf "$backup/data.tar.gz" >/dev/null
docker compose run --rm --no-deps --pull never -e PYTHONPATH=/app -v "$PWD/scripts:/maintenance:ro" taskdock python /maintenance/upgrade_installed.py --apply
docker compose up -d --no-build --pull never taskdock
docker inspect --format '{{.Name}} {{.State.Status}} {{.State.Health.Status}}{{range .Mounts}}{{println .Name .Source .Destination}}{{end}}' taskdock
docker exec taskdock python -c 'import module_runtime; print("FRAMEWORK", module_runtime.FRAMEWORK_VERSION)'
echo DEPLOY_FINISHED
