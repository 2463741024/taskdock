#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
base=/vol1/1000/Docker
project=$base/TaskDock
compose_file=$project/compose.yaml
work=$(dirname "$(realpath "$0")")
old_image=sha256:2f4d6ee4c1c8ca1e595898f1a0f0fc317b43a9bf6b3806e9f215a8bd048a7d37
image=taskdock:2.1.13
old_volume=taskdock_taskdock-data-plugin-schedules-20261204
new_volume=taskdock_taskdock-data-ui-2.1.13
catalog=$base/.taskdock-plugin-schedules.K3RovtfN/runtime-catalog
probe=taskdock-ui-2-1-13-isolated

[[ $EUID == 0 && $work == "$base"/.taskdock-ui-2.1.13.* && $(stat -c '%u:%a' "$work") == 0:700 ]]
cd "$work"
exec 9<"$base"
flock -n 9

compose() {
    local path=$1
    shift
    docker compose -p taskdock --project-directory "$project" -f "$path" "$@"
}
verify_health() {
    local name=$1 version=$2
    for _ in {1..45}; do
        [[ $(docker inspect --format '{{.State.Health.Status}}' "$name") == healthy ]] && break
        [[ $(docker inspect --format '{{.State.Running}}' "$name") == true ]] || return 1
        sleep 1
    done
    [[ $(docker inspect --format '{{.State.Health.Status}} {{.RestartCount}}' "$name") == 'healthy 0' ]]
    docker exec "$name" python -B -c '
import json, sys
from urllib.error import HTTPError
from urllib.request import urlopen
from module_runtime import FRAMEWORK_VERSION
assert FRAMEWORK_VERSION == sys.argv[1]
assert json.load(urlopen("http://127.0.0.1:8080/health", timeout=5)) == {"ok": True, "degraded": False}
try:
    urlopen("http://127.0.0.1:8080/api/modules", timeout=5).close()
except HTTPError as error:
    assert error.code == 401
else:
    raise AssertionError("Authentication check failed")
' "$version"
}
replace_compose() {
    local temporary
    temporary=$(mktemp "$project/.taskdock-ui-compose.XXXXXXXX")
    cp --preserve=mode,ownership "$1" "$temporary"
    mv -T "$temporary" "$compose_file"
}
prepare() {
    [[ $(docker inspect --format '{{.Image}}' taskdock) == "$old_image" ]]
    [[ ! -e state && ${1:-} =~ ^[a-f0-9]{64}$ ]]
    printf '%s  payload.tar.gz\n' "$1" | sha256sum -c -
    mkdir context
    tar -xzf payload.tar.gz -C context --no-same-owner
    find context -type d -exec chmod 0755 {} +
    find context -type f -exec chmod 0644 {} +
    [[ $(docker image inspect --format '{{.Id}}' taskdock:2.1.12) == "$old_image" ]]
    docker build --pull=false --network=none --build-arg BASE=taskdock:2.1.12 -t "$image" context
    docker run --rm --network none --entrypoint sh "$image" -c \
        'sha256sum module_runtime.py framework_releases.py static/app.js static/app.css static/ui.css static/plugin-ui.css static/scrollbars.js templates/index.html' \
        > image.sha256
    (cd context && sha256sum -c "$work/image.sha256")
    install -d -m 0700 -o 10001 -g 10001 fixture
    docker run --rm -i --network none --entrypoint python \
        --mount type=bind,src="$work/fixture",dst=/data \
        --mount type=bind,src="$catalog",dst=/catalog,readonly "$image" -B - <<'PY'
from contextlib import closing
from dock_manager import DockManager
from lan_access import set_password
from module_runtime import Hub

with closing(Hub("/data", "/catalog")) as hub:
    manager = DockManager(hub)
    manager.set_value("initialized", True)
    manager.save_settings({"check": False, "startup_check": False})
    hub.install("local", "automation-workspace", "1.4.0")
    with closing(hub.db()) as db, db:
        db.execute("UPDATE modules SET running=1 WHERE id='automation-workspace'")
    set_password(hub.root / "lan-password.hash", "isolated-ui-fixture")
PY
    docker run -d --name "$probe" --network none -e TASKDOCK_LAN_HOST=192.0.2.20 \
        --mount type=bind,src="$work/fixture",dst=/data \
        --mount type=bind,src="$catalog",dst=/catalog,readonly "$image" >/dev/null
    verify_health "$probe" 2.1.13
    docker stop "$probe" >/dev/null
    docker rm "$probe" >/dev/null
    cp -a "$compose_file" previous-compose.yaml
    compose "$compose_file" config --format json > previous-compose.json
    python3 - "$old_volume" "$new_volume" "$catalog" "$image" <<'PY'
import json, sys
from pathlib import Path

old, new, catalog, image = sys.argv[1:]
config = json.loads(Path("previous-compose.json").read_bytes())
assert set(config["services"]) == {"taskdock"} and set(config["volumes"]) == {"taskdock-data"}
service = config["services"]["taskdock"]
assert service["image"] == "taskdock:2.1.12" and service["container_name"] == "taskdock"
mounts = {row["target"]: row for row in service["volumes"]}
assert set(mounts) == {"/data", "/catalog"} and mounts["/catalog"]["source"] == catalog
assert config["volumes"]["taskdock-data"]["name"] == old
service["image"] = image
config["volumes"]["taskdock-data"]["name"] = new
Path("candidate-compose.yaml").write_text(json.dumps(config, indent=2) + "\n")
PY
    compose "$work/candidate-compose.yaml" config -q
    printf 'PREPARED\n' > state
}
rollback() {
    case $(cat state) in SWITCHING|VERIFIED) ;; *) return 1 ;; esac
    if cmp -s "$compose_file" candidate-compose.yaml; then
        compose "$compose_file" stop -t 45 taskdock
        replace_compose previous-compose.yaml
    else
        cmp -s "$compose_file" previous-compose.yaml
    fi
    compose "$compose_file" up -d --no-build --pull never taskdock
    verify_health taskdock 2.1.12
    printf 'ROLLED_BACK\n' > state
}
switch() {
    [[ $(cat state) == PREPARED ]]
    cmp -s "$compose_file" previous-compose.yaml
    [[ $(docker inspect --format '{{.Image}}' taskdock) == "$old_image" ]]
    docker run --rm -i --pull never --network none --no-healthcheck --read-only --cap-drop ALL \
        --mount type=volume,src="$old_volume",dst=/data,readonly \
        --entrypoint python "$old_image" -B - 2.1.12 \
        < "$base/.taskdock-2.1.12.DrfeKeO2/schedule.py" > schedule-check.json
    ! docker volume inspect "$new_volume" >/dev/null 2>&1
    docker volume create "$new_volume" >/dev/null
    local source target
    source=$(docker volume inspect --format '{{.Mountpoint}}' "$old_volume")
    target=$(docker volume inspect --format '{{.Mountpoint}}' "$new_volume")
    [[ $source == /vol1/docker/volumes/"$old_volume"/_data && $target == /vol1/docker/volumes/"$new_volume"/_data ]]
    printf 'SWITCHING\n' > state
    compose "$compose_file" stop -t 45 taskdock
    [[ $(docker inspect --format '{{.State.ExitCode}}' taskdock) == 0 ]]
    [[ -z $(docker ps -q --filter "volume=$old_volume") && -z $(docker ps -q --filter "volume=$new_volume") ]]
    cp -a --reflink=auto "$source/." "$target/"
    diff -qr --no-dereference "$source" "$target" > cold-copy.diff
    sha256sum "$source/modules.sqlite3" > previous-db.sha256
    replace_compose candidate-compose.yaml
    compose "$compose_file" up -d --no-build --pull never taskdock
    verify_health taskdock 2.1.13
    [[ $(docker inspect --format '{{.Image}}' taskdock) == "$(docker image inspect --format '{{.Id}}' "$image")" ]]
    [[ $(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' taskdock) == "$new_volume" ]]
    sha256sum -c previous-db.sha256
    python3 - "$source" "$target" <<'PY'
import sqlite3, sys
from contextlib import closing
from pathlib import Path

old, new = map(Path, sys.argv[1:])
def versions(root):
    with closing(sqlite3.connect((root / "modules.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT id, manifest, running FROM modules ORDER BY id").fetchall()
assert versions(old) == versions(new)
databases = list(new.rglob("*.sqlite3"))
for path in databases:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA quick_check").fetchall() == [("ok",)], path.name
print("VERIFIED_PLUGINS", len(versions(new)), "DATABASES", len(databases))
PY
    printf 'VERIFIED\n' > state
}

case ${1:-} in
    prepare) prepare "${2:-}" ;;
    switch)
        trap 'code=$?; trap - ERR; if [[ $(cat state) == SWITCHING ]]; then rollback; fi; exit "$code"' ERR
        switch ;;
    rollback) rollback ;;
    *) exit 2 ;;
esac
