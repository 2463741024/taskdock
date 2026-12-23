#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

base=/vol1/1000/Docker
project=$base/TaskDock
compose_file=$project/compose.yaml
work=$(dirname "$(realpath -- "$0")")
old_release=$base/.taskdock-2.1.12.DrfeKeO2
old_catalog=$old_release/runtime-catalog
catalog=$work/runtime-catalog
release=$work/release
old_volume=taskdock_taskdock-data-2.1.12
new_volume=taskdock_taskdock-data-mail-recipients-20261204
image=sha256:2f4d6ee4c1c8ca1e595898f1a0f0fc317b43a9bf6b3806e9f215a8bd048a7d37
fixture_name=taskdock-mail-recipients-isolated

[[ $EUID == 0 && $work == "$base"/.taskdock-mail-recipients.* && $(stat -c '%u:%a' "$work") == 0:700 ]]
exec 9<"$base"
flock -n 9
cd "$work"

compose() {
    local file=$1
    shift
    docker compose -p taskdock --project-directory "$project" -f "$file" "$@"
}
volume_dir() {
    local path
    path=$(docker volume inspect --format '{{.Mountpoint}}' "$1")
    [[ $path == /vol1/docker/volumes/"$1"/_data && $(realpath "$path") == "$path" ]] || return 1
    printf '%s\n' "$path"
}
no_writer() { [[ -z $(docker ps -q --filter "volume=$1") ]]; }
instance() {
    docker inspect --format '{{json .}}' taskdock | python3 -c '
import json, sys
row = json.load(sys.stdin)
image, volume, catalog = sys.argv[1:]
mounts = {m["Destination"]: m for m in row["Mounts"]}
assert row["Image"] == image and row["State"]["Running"] and row["Config"]["User"] == "10001:10001"
assert set(mounts) == {"/data", "/catalog"}
assert mounts["/data"]["Name"] == volume and mounts["/data"]["RW"]
assert mounts["/catalog"]["Source"] == catalog and not mounts["/catalog"]["RW"]
assert row["HostConfig"]["PortBindings"] == {"8080/tcp": [{"HostIp": "192.168.5.7", "HostPort": "8081"}]}
' "$image" "$1" "$2"
}
health() {
    local name=$1 status
    for _ in {1..45}; do
        status=$(docker inspect --format '{{.State.Health.Status}}' "$name")
        if [[ $status == healthy ]]; then break; fi
        [[ $(docker inspect --format '{{.State.Running}}' "$name") == true ]] || return 1
        sleep 1
    done
    [[ $status == healthy && $(docker inspect --format '{{.RestartCount}}' "$name") == 0 ]] || return 1
    docker exec "$name" python -B -c '
import json
from urllib.error import HTTPError
from urllib.request import urlopen
from module_runtime import FRAMEWORK_VERSION
assert FRAMEWORK_VERSION == "2.1.12"
with urlopen("http://127.0.0.1:8080/health", timeout=5) as response:
    assert json.load(response) == {"ok": True, "degraded": False}
try:
    urlopen("http://127.0.0.1:8080/api/modules", timeout=5).close()
except HTTPError as error:
    assert error.code == 401
else:
    raise AssertionError("Unexpected unauthenticated access")
'
    printf 'HEALTH_AND_AUTH_VERIFIED %s\n' "$name"
}
maintain() {
    local action=$1 data=$2 evidence=$3
    docker run --rm --pull never --network none --no-healthcheck --cap-drop ALL --memory 512m \
        -e PYTHONPATH=/app \
        --mount type=bind,src="$data",dst=/data \
        --mount type=bind,src="$release",dst=/release,readonly \
        --mount type=bind,src="$release/catalog",dst=/catalog,readonly \
        --mount type=bind,src="$evidence",dst=/backup \
        --entrypoint python "$image" -B /release/scripts/offline_mail_recipients.py "$action" \
        --data /data --catalog /catalog --backup /backup
}
replace_compose() {
    local temp
    temp=$(mktemp "$project/.taskdock-compose-mail.XXXXXXXX")
    cp --preserve=mode,ownership -- "$1" "$temp"
    mv -T -- "$temp" "$compose_file"
}
prepare() {
    instance "$old_volume" "$old_catalog"
    [[ ! -e $release && ! -e $catalog && ${1:-} =~ ^[a-f0-9]{64}$ ]]
    printf '%s  payload.tar.gz\n' "$1" | sha256sum -c -
    install -d -m 0755 "$release"
    tar -xzf payload.tar.gz -C "$release" --no-same-owner --no-same-permissions
    find "$release" -type d -exec chmod 0755 {} +
    find "$release" -type f -exec chmod 0644 {} +
    cp -a -- "$compose_file" previous-compose.yaml
    cp -a --reflink=auto -- "$old_catalog" "$catalog"
    python3 - "$release/catalog" "$catalog" <<'PY'
import hashlib, json, shutil, sys
from pathlib import Path

source, target = map(Path, sys.argv[1:])
index = target / "catalog.json"
assert index.resolve() == index
old = json.loads(index.read_bytes())
known = {(row["id"], row["version"]): row for row in old["modules"]}
new = json.loads((source / index.name).read_bytes())["modules"]
assert len(new) == 4 and {row["id"] for row in new} == {
    "automation-workspace", "mail-delivery", "game-updates", "genshin-events"}
for row in new:
    key = row["id"], row["version"]
    relative = Path("packages", key[0], key[1] + ".zip")
    src, dest = source / relative, target / relative
    assert src.resolve() == src and dest.resolve() == dest
    assert hashlib.sha256(src.read_bytes()).hexdigest() == row["sha256"]
    if dest.exists():
        assert src.read_bytes() == dest.read_bytes()
    else:
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        dest.parent.chmod(0o755)
        shutil.copy2(src, dest)
    if key in known:
        assert known[key] == row
    else:
        old["modules"].append(row)
index.write_text(json.dumps(old, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print("RUNTIME_CATALOG_VERIFIED", len(known), len(old["modules"]))
PY
    compose "$compose_file" config --format json > previous-compose.json
    python3 - "$old_catalog" "$catalog" "$old_volume" "$new_volume" <<'PY'
import json, sys
from pathlib import Path

old_catalog, catalog, old_volume, new_volume = sys.argv[1:]
config = json.loads(Path("previous-compose.json").read_bytes())
assert set(config["services"]) == {"taskdock"} and set(config["volumes"]) == {"taskdock-data"}
service = config["services"]["taskdock"]
assert service["image"] == "taskdock:2.1.12"
mounts = {entry["target"]: entry for entry in service["volumes"]}
assert set(mounts) == {"/data", "/catalog"}
assert mounts["/catalog"]["source"] == old_catalog and mounts["/catalog"]["read_only"]
assert config["volumes"]["taskdock-data"]["name"] == old_volume
mounts["/catalog"]["source"] = catalog
config["volumes"]["taskdock-data"] = {"name": new_volume, "external": True}
Path("candidate-compose.yaml").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
PY
    compose "$work/candidate-compose.yaml" config --format json > candidate-compose.json
    python3 - "$catalog" "$new_volume" <<'PY'
import json, sys
from pathlib import Path

catalog, volume = sys.argv[1:]
old, current = (json.loads(Path(f"{key}-compose.json").read_bytes()) for key in ("previous", "candidate"))
old["volumes"]["taskdock-data"] = {"name": volume, "external": True}
next(row for row in old["services"]["taskdock"]["volumes"] if row["target"] == "/catalog")["source"] = catalog
assert old == current
PY
    printf 'PREPARED\n' > state
}
rehearse() {
    [[ $(cat state) == PREPARED ]]
    instance "$old_volume" "$old_catalog"
    ! docker inspect "$fixture_name" >/dev/null 2>&1
    local fixture
    fixture=$(mktemp -d "$work/fixture.XXXXXXXX")
    install -d -m 0700 -o 10001 -g 10001 "$fixture/original" "$fixture/new" "$fixture/evidence"
    docker run --rm -i --network none --pull never --cap-drop ALL --memory 512m \
        --mount type=bind,src="$fixture/original",dst=/data \
        --mount type=bind,src="$old_catalog",dst=/catalog,readonly \
        --entrypoint python "$image" -B - <<'PY'
from contextlib import closing
from dock_manager import DockManager
from lan_access import set_password
from module_runtime import Hub

with closing(Hub("/data", "/catalog")) as hub:
    manager = DockManager(hub)
    manager.set_value("initialized", True)
    manager.save_settings({"check": False, "startup_check": False})
    for name, version in (("automation-workspace", "1.3.4"), ("mail-delivery", "1.3.4"),
                          ("game-updates", "1.0.3"), ("genshin-events", "1.0.5")):
        hub.install("local", name, version)
    with closing(hub.db()) as db, db:
        db.execute("UPDATE modules SET running=1 WHERE id!='genshin-events'")
    set_password(hub.root / "lan-password.hash", "synthetic-review-instance")
PY
    cp -a --reflink=auto -- "$fixture/original/." "$fixture/new/"
    sha256sum "$fixture/original/modules.sqlite3" > "$fixture/original.sha256"
    for action in snapshot apply verify; do maintain "$action" "$fixture/new" "$fixture/evidence"; done
    local branch
    for branch in new original; do
        docker run -d --pull never --network none --name "$fixture_name" --init --memory 512m \
            -e TASKDOCK_LAN_HOST=192.0.2.20 --mount type=bind,src="$fixture/$branch",dst=/data \
            --mount type=bind,src="$catalog",dst=/catalog,readonly "$image" >/dev/null
        health "$fixture_name"
        if [[ $branch == new ]]; then maintain verify "$fixture/new" "$fixture/evidence"; fi
        docker stop -t 45 "$fixture_name" >/dev/null
        [[ $(docker inspect --format '{{.State.ExitCode}}' "$fixture_name") == 0 ]]
        docker rm "$fixture_name" >/dev/null
    done
    sha256sum -c "$fixture/original.sha256"
    printf 'REHEARSED\n' > state
}
schedule() {
    local status=0
    docker run --rm -i --pull never --network none --no-healthcheck --read-only --cap-drop ALL \
        --mount type=volume,src="$old_volume",dst=/data,readonly \
        --entrypoint python "$image" -B - 2.1.12 < "$old_release/schedule.py" > schedule-check.json || status=$?
    python3 -c '
import json
from pathlib import Path
s = json.loads(Path("schedule-check.json").read_bytes())
print("SCHEDULE_CHECK", s["guard_minutes"], s["scheduled_or_persistent_blockers"], s["routine_poll_inside_window"])
'
    return "$status"
}
verify() {
    cmp -s "$compose_file" candidate-compose.yaml
    instance "$new_volume" "$catalog"
    health taskdock
    maintain verify "$(volume_dir "$new_volume")" "$work/evidence"
    no_writer "$old_volume"
    sha256sum -c original-db.sha256
    printf 'VERIFIED\n' > state
}
rollback() {
    case $(cat state) in SWITCHING|VERIFIED) ;; *) return 1 ;; esac
    if cmp -s "$compose_file" candidate-compose.yaml; then
        compose "$compose_file" stop -t 45 taskdock
        no_writer "$new_volume"
        replace_compose previous-compose.yaml
    else
        cmp -s "$compose_file" previous-compose.yaml
    fi
    [[ ! -f original-db.sha256 ]] || sha256sum -c original-db.sha256
    compose "$compose_file" up -d --no-build --pull never taskdock
    instance "$old_volume" "$old_catalog"
    health taskdock
    printf 'ROLLED_BACK\n' > state
}
switch() {
    [[ $(cat state) == REHEARSED ]]
    cmp -s "$compose_file" previous-compose.yaml
    instance "$old_volume" "$old_catalog"
    ! docker volume inspect "$new_volume" >/dev/null 2>&1
    schedule
    docker volume create --label taskdock.release=mail-recipients-20261204 "$new_volume" >/dev/null
    local old new
    old=$(volume_dir "$old_volume")
    new=$(volume_dir "$new_volume")
    install -d -m 0700 -o 10001 -g 10001 "$work/evidence"
    printf 'SWITCHING\n' > state
    compose "$compose_file" stop -t 45 taskdock
    [[ $(docker inspect --format '{{.State.ExitCode}}' taskdock) == 0 ]]
    no_writer "$old_volume"
    no_writer "$new_volume"
    cp -a --reflink=auto -- "$old/." "$new/"
    diff -qr --no-dereference "$old" "$new" > cold-copy.diff
    sha256sum "$old/modules.sqlite3" > original-db.sha256
    maintain snapshot "$new" "$work/evidence"
    python3 - <<'PY'
import json
from pathlib import Path

saved = json.loads(Path("evidence/offline-mail-recipients-before.json").read_bytes())
expected = {"automation-workspace": "1.3.7", "mail-delivery": "1.3.8",
            "game-updates": "1.0.5", "genshin-events": "1.0.8"}
assert {key: value["version"] for key, value in saved["targets"].items()} == expected
PY
    for action in apply verify; do maintain "$action" "$new" "$work/evidence"; done
    replace_compose candidate-compose.yaml
    compose "$compose_file" up -d --no-build --pull never taskdock
    verify
}

case ${1:-} in
    prepare) prepare "${2:-}" ;;
    rehearse|schedule|verify|rollback) "$1" ;;
    switch)
        trap 'rc=$?; trap - ERR; set +e;
              if [[ $(cat state) == SWITCHING ]]; then
                  ( set -e; rollback )
                  if (( $? )); then echo "ROLLBACK FAILED" >&2; fi
              fi
              exit "$rc"' ERR
        switch ;;
    *) exit 2 ;;
esac
