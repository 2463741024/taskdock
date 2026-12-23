#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

base=/vol1/1000/Docker
project=$base/TaskDock
work=$(dirname "$(realpath -- "$0")")
release=$work/release
runtime_catalog=$work/runtime-catalog
compose_file=$project/compose.yaml
old_volume=taskdock_taskdock-data
new_volume=taskdock_taskdock-data-2.1.11
old_image=taskdock:before-upgrade-2.1.11-20261203
new_image=taskdock:2.1.11
expected_old=sha256:c2436e9eb9325c1e06010806894b7cd9e6b21dc5aec2ed3cffd328881bf33830
expected_new=sha256:0e3941f9ad902f47e4d21bb3011f2f812c3f9cb428fea92aa4486ff3a2ad945c
archive_sha=4d3824c39eb34e84ed1b4e08e751af7a97a72d6d8eb54c347d8d8bce49627150
smoke=taskdock-2.1.11-isolated
phase=arguments

fail() { printf '%s\n' "$*" >&2; exit 1; }
trap 'rc=$?; if ((rc)); then printf "STOPPED_AT %s; inspect %s before recovery.\n" "$phase" "$work" >&2; fi' EXIT
[[ $EUID == 0 && $work == "$base"/.taskdock-2.1.11.* && $(stat -c '%u:%a' "$work") == 0:700 ]] ||
    fail "Use a dedicated root-owned transport directory."
exec 9<"$base"
flock -n 9 || fail "Another TaskDock maintenance operation holds the lock."
cd "$work"

compose() {
    local file=$1
    shift
    docker compose -p taskdock --project-directory "$project" -f "$file" "$@"
}
image_id() { docker image inspect --format '{{.Id}}' "$1"; }
volume_dir() {
    local value
    value=$(docker volume inspect --format '{{.Mountpoint}}' "$1")
    [[ $value == /vol1/docker/volumes/"$1"/_data && $(realpath "$value") == "$value" ]] || return 1
    printf '%s\n' "$value"
}
instance() {
    local image=$1 volume=$2 catalog=$3
    docker inspect taskdock | python3 -c '
import json, sys
row, = json.load(sys.stdin)
image, volume, catalog = sys.argv[1:]
mounts = {m["Destination"]: m for m in row["Mounts"]}
assert row["Image"] == image and row["State"]["Running"]
assert set(mounts) == {"/data", "/catalog"}
assert mounts["/data"]["Name"] == volume and mounts["/data"]["RW"]
assert mounts["/catalog"]["Source"] == catalog and not mounts["/catalog"]["RW"]
assert row["HostConfig"]["PortBindings"] == {"8080/tcp": [{"HostIp": "192.168.5.7", "HostPort": "8081"}]}
' "$image" "$volume" "$catalog"
}
http_ready() {
    local name=$1 release_version=$2
    local cmd='
import json
from urllib.error import HTTPError
from urllib.request import urlopen
from module_runtime import FRAMEWORK_VERSION
import sys
assert FRAMEWORK_VERSION == sys.argv[1]
with urlopen("http://127.0.0.1:8080/health", timeout=3) as response:
    assert json.load(response) == {"ok": True, "degraded": False}
try:
    urlopen("http://127.0.0.1:8080/api/modules", timeout=3).close()
except HTTPError as error:
    assert error.code == 401, error.code
else:
    raise AssertionError("The API unexpectedly accepted unauthenticated access")
'
    for _ in {1..45}; do
        if docker exec "$name" python -B -c "$cmd" "$release_version" >/dev/null 2>&1; then
            printf 'HTTP_VERIFIED %s %s\n' "$name" "$release_version"
            return
        fi
        sleep 1
    done
    docker exec "$name" python -B -c "$cmd" "$release_version"
}
maintain() {
    local action=$1 data=$2 evidence=$3
    docker run --rm --pull never --network none --no-healthcheck --cap-drop ALL \
        --mount type=bind,src="$data",dst=/data \
        --mount type=bind,src="$release",dst=/release,readonly \
        --mount type=bind,src="$release/catalog",dst=/catalog,readonly \
        --mount type=bind,src="$evidence",dst=/backup \
        --entrypoint python "$expected_new" -B /release/scripts/offline_2_1_11.py "$action" \
        --data /data --catalog /catalog --backup /backup
}
nothing_writes() {
    [[ -z $(docker ps -q --filter "volume=$1") ]] || fail "A container still has the data volume open: $1"
}
replace_compose() {
    local src=$1 tmp
    tmp=$(mktemp "$project/.taskdock-compose-2.1.11.XXXXXXXX")
    cp --preserve=mode,ownership -- "$src" "$tmp"
    mv -T -- "$tmp" "$compose_file"
}
schedule() {
    docker run --rm -i --pull never --network none --no-healthcheck --read-only --cap-drop ALL \
        --mount type=volume,src="$old_volume",dst=/data,readonly \
        --entrypoint python "$expected_old" -B - < "$work/schedule.py"
}

prepare() {
    phase=prepare
    instance "$expected_old" "$old_volume" "$project/catalog"
    [[ $(image_id "$new_image") == "$expected_new" ]] || fail "Candidate image ID differs."
    printf '%s  %s\n' "$archive_sha" taskdock-upgrade-2.1.11.tar.gz | sha256sum -c -
    [[ ! -e $work/previous-compose.yaml && ! -e $runtime_catalog ]] || fail "Preparation already attempted."
    cp -a -- "$compose_file" "$work/previous-compose.yaml"
    cp -a -- "$project/catalog" "$runtime_catalog"
    python3 - "$release/catalog" "$runtime_catalog" <<'PY'
import hashlib
import json
import shutil
import sys
from pathlib import Path

release, dest = map(Path, sys.argv[1:])
assert dest.resolve() == dest
index = dest / "catalog.json"
assert index.resolve() == index
original = json.loads(index.read_text(encoding="utf-8"))
new = json.loads((release / index.name).read_text(encoding="utf-8"))["modules"]
known = {(item["id"], item["version"]): item for item in original["modules"]}
assert len(new) == 4
for row in new:
    key = row["id"], row["version"]
    path = Path("packages", key[0], key[1] + ".zip")
    source, target = release / path, dest / path
    assert source.resolve() == source and target.resolve() == target
    assert hashlib.sha256(source.read_bytes()).hexdigest() == row["sha256"]
    if target.exists():
        assert target.read_bytes() == source.read_bytes()
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    if key in known:
        assert known[key] == row
    else:
        original["modules"].append(row)
index.write_text(json.dumps(original, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print("LOCAL_CATALOG_MERGED", len(known), len(original["modules"]))
PY
    if docker image inspect "$old_image" >/dev/null 2>&1; then
        [[ $(image_id "$old_image") == "$expected_old" ]] || fail "Rollback tag is occupied."
    else
        docker image tag "$expected_old" "$old_image"
    fi
    cat > "$work/changes.yaml" <<YAML
services:
  taskdock:
    image: $new_image
    pull_policy: never
    build:
      context: $release
      dockerfile: Dockerfile.upgrade
      args:
        RUNTIME_IMAGE: $old_image
      network: none
    volumes:
      - $runtime_catalog:/catalog:ro
volumes:
  taskdock-data:
    name: $new_volume
    external: true
YAML
    compose "$compose_file" config --format json > "$work/previous-compose.json"
    docker compose -p taskdock --project-directory "$project" -f "$compose_file" -f "$work/changes.yaml" \
        config > "$work/candidate-compose.yaml"
    compose "$work/candidate-compose.yaml" config --format json > "$work/candidate-compose.json"
    python3 - "$runtime_catalog" "$new_volume" <<'PY'
import json
import sys
from pathlib import Path

old, new = (json.loads(Path(f"{name}-compose.json").read_text()) for name in ("previous", "candidate"))
catalog, volume = sys.argv[1:]
assert new.pop("volumes") == {"taskdock-data": {"name": volume, "external": True}}
old.pop("volumes")
left, right = old["services"]["taskdock"], new["services"]["taskdock"]
assert right["image"] == "taskdock:2.1.11" and right["pull_policy"] == "never"
expected = {**left["volumes"][1], "source": catalog}
assert right["volumes"] == [left["volumes"][0], expected]
assert right["build"]["dockerfile"] == "Dockerfile.upgrade" and right["build"]["network"] == "none"
for key in ("image", "pull_policy", "build", "volumes"):
    del left[key], right[key]
assert old == new, "Compose would change additional service settings"
print("COMPOSE_EQUIVALENCE_VERIFIED")
PY
    rehearse
}

rehearse() {
    phase=isolated
    instance "$expected_old" "$old_volume" "$project/catalog"
    [[ -f $work/previous-compose.yaml && -f $work/candidate-compose.yaml && -d $runtime_catalog ]]
    [[ $(realpath "$release") == "$release" ]]
    find "$release" -type d -exec chmod 0755 {} +
    find "$release" -type f -exec chmod 0644 {} +
    docker inspect "$smoke" >/dev/null 2>&1 && fail "Isolated instance name is occupied."
    local fixture
    fixture=$(mktemp -d "$work/fixture.XXXXXXXX")
    install -d -m 0700 -o 10001 -g 10001 "$fixture/original" "$fixture/clone" "$fixture/evidence"
    docker run --rm -i --network none --pull never --cap-drop ALL \
        --mount type=bind,src="$fixture/original",dst=/data \
        --mount type=bind,src="$project/catalog",dst=/catalog,readonly \
        --entrypoint python "$expected_old" -B - <<'PY'
from contextlib import closing

from dock_manager import DockManager
from lan_access import set_password
from module_runtime import Hub

hub = Hub("/data", "/catalog")
with closing(hub.db()) as db, db:
    manager = DockManager(hub)
    manager.set_value("initialized", True)
    manager.save_settings({"check": False, "startup_check": False})
    for name, version in (("automation-workspace", "1.3.2"), ("ai-checkin", "1.4.1"),
                          ("game-updates", "1.0.1"), ("mail-delivery", "1.3.3")):
        hub.install("local", name, version)
    db.execute("UPDATE modules SET running=1 WHERE id='automation-workspace'")
set_password(hub.root / "lan-password.hash", "synthetic-smoke-only")
hub.close()
PY
    run_fixture() {
        local image=$1 dir=$2
        docker run -d --pull never --network none --name "$smoke" --init \
            -e TASKDOCK_LAN_HOST=192.0.2.20 --mount type=bind,src="$dir",dst=/data \
            --mount type=bind,src="$runtime_catalog",dst=/catalog,readonly "$image" >/dev/null
    }
    run_fixture "$expected_old" "$fixture/original"
    http_ready "$smoke" 2.1.10
    docker stop -t 45 "$smoke" >/dev/null
    docker rm -v "$smoke" >/dev/null
    cp -a --reflink=auto "$fixture/original/." "$fixture/clone/"
    sha256sum "$fixture/original/modules.sqlite3" > "$fixture/original.sha256"
    for op in snapshot apply; do maintain "$op" "$fixture/clone" "$fixture/evidence"; done
    run_fixture "$expected_new" "$fixture/clone"
    http_ready "$smoke" 2.1.11
    maintain verify "$fixture/clone" "$fixture/evidence"
    docker stop -t 45 "$smoke" >/dev/null
    docker rm -v "$smoke" >/dev/null
    sha256sum -c "$fixture/original.sha256"
    run_fixture "$expected_old" "$fixture/original"
    http_ready "$smoke" 2.1.10
    docker stop -t 45 "$smoke" >/dev/null
    docker rm -v "$smoke" >/dev/null
    printf 'PREPARED_AND_CONTAINER_ROLLBACK_VERIFIED\n' > "$work/state"
    cat "$work/state"
}

switch() {
    phase=preflight
    [[ $(cat "$work/state") == PREPARED_AND_CONTAINER_ROLLBACK_VERIFIED ]]
    cmp -s "$compose_file" "$work/previous-compose.yaml" || fail "Production Compose changed."
    instance "$expected_old" "$old_volume" "$project/catalog"
    [[ $(image_id "$old_image") == "$expected_old" && $(image_id "$new_image") == "$expected_new" ]]
    docker volume inspect "$new_volume" >/dev/null 2>&1 && fail "Candidate volume already exists."
    schedule
    docker volume create --label taskdock.release=2.1.11 "$new_volume" >/dev/null
    local old new
    old=$(volume_dir "$old_volume")
    new=$(volume_dir "$new_volume")
    install -d -m 0700 -o 10001 -g 10001 "$work/evidence"
    printf 'SOURCE_STOPPING\n' > "$work/state"
    phase=stop_and_copy
    compose "$compose_file" stop -t 45 taskdock
    [[ $(docker inspect --format '{{.State.ExitCode}}' taskdock) == 0 ]] || fail "Old process did not stop cleanly."
    nothing_writes "$old_volume"
    nothing_writes "$new_volume"
    cp -a --reflink=auto "$old/." "$new/"
    diff -qr --no-dereference "$old" "$new" > "$work/cold-copy.diff"
    sha256sum "$old/modules.sqlite3" > "$work/original-db.sha256"
    phase=offline_apply
    for op in snapshot apply verify; do maintain "$op" "$new" "$work/evidence"; done
    sha256sum -c "$work/original-db.sha256"
    printf 'CLONE_VERIFIED\n' > "$work/state"
    phase=start_candidate
    replace_compose "$work/candidate-compose.yaml"
    compose "$compose_file" up -d --no-build --pull never taskdock
    printf 'CANDIDATE_STARTING\n' > "$work/state"
    verify
}

verify() {
    phase=verify
    cmp -s "$compose_file" "$work/candidate-compose.yaml" || fail "Unexpected active Compose file."
    instance "$expected_new" "$new_volume" "$runtime_catalog"
    http_ready taskdock 2.1.11
    maintain verify "$(volume_dir "$new_volume")" "$work/evidence"
    nothing_writes "$old_volume"
    sha256sum -c "$work/original-db.sha256"
    printf 'NAS_INTERNAL_VERIFIED\n' > "$work/state"
    cat "$work/state"
}

rollback() {
    phase=rollback
    local state
    state=$(cat "$work/state")
    case $state in SOURCE_STOPPING|CLONE_VERIFIED|CANDIDATE_STARTING|NAS_INTERNAL_VERIFIED) ;;
        *) fail "This state does not allow switching the production instance back." ;;
    esac
    [[ $(image_id "$old_image") == "$expected_old" && $(image_id taskdock:local) == "$expected_old" ]]
    if cmp -s "$compose_file" "$work/candidate-compose.yaml"; then
        compose "$compose_file" stop -t 45 taskdock
        nothing_writes "$new_volume"
        replace_compose "$work/previous-compose.yaml"
    else
        cmp -s "$compose_file" "$work/previous-compose.yaml" || fail "Unexpected Compose change."
    fi
    [[ ! -f $work/original-db.sha256 ]] || sha256sum -c "$work/original-db.sha256"
    compose "$compose_file" up -d --no-build --pull never taskdock
    instance "$expected_old" "$old_volume" "$project/catalog"
    http_ready taskdock 2.1.10
    printf 'ROLLED_BACK\n' > "$work/state"
    cat "$work/state"
}

case ${1:-} in prepare|rehearse|switch|verify|rollback) "$1" ;; *) fail "Use prepare, rehearse, switch, verify or rollback." ;; esac
