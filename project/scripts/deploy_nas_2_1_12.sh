#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

base=/vol1/1000/Docker
project=$base/TaskDock
compose_file=$project/compose.yaml
work=$(dirname "$(realpath -- "$0")")
release=$work/release
runtime_catalog=$work/runtime-catalog
old_catalog=$base/.taskdock-2.1.11.3RUXjTKO/runtime-catalog
old_volume=taskdock_taskdock-data-2.1.11
new_volume=taskdock_taskdock-data-2.1.12
old_image=taskdock:2.1.11
new_image=taskdock:2.1.12
expected_old=sha256:0e3941f9ad902f47e4d21bb3011f2f812c3f9cb428fea92aa4486ff3a2ad945c
smoke=taskdock-2.1.12-isolated
archive=taskdock-upgrade-2.1.12.tar.gz
phase=preflight

fail() { printf '%s\n' "$*" >&2; return 1; }
trap 'rc=$?; if ((rc)); then printf "STOPPED_AT %s\n" "$phase" >&2; fi' EXIT
[[ $EUID == 0 && $work == "$base"/.taskdock-2.1.12.* && $(stat -c '%u:%a' "$work") == 0:700 ]] ||
    fail "Expected a dedicated root-owned release directory."
exec 9<"$base"
flock -n 9 || fail "Another TaskDock maintenance operation has the lock."
cd "$work"

compose() {
    local file=$1
    shift
    docker compose -p taskdock --project-directory "$project" -f "$file" "$@"
}
image_id() { docker image inspect --format '{{.Id}}' "$1"; }
new_id() { cat "$work/candidate-image-id"; }
volume_dir() {
    local value
    value=$(docker volume inspect --format '{{.Mountpoint}}' "$1") || return
    [[ $value == /vol1/docker/volumes/"$1"/_data && $(realpath "$value") == "$value" ]] ||
        { fail "Unexpected mountpoint for $1."; return 1; }
    printf '%s\n' "$value"
}
instance() {
    local image=$1 volume=$2 catalog=$3
    docker inspect taskdock | python3 -c '
import json, sys
row, = json.load(sys.stdin)
image, volume, catalog = sys.argv[1:]
mounts = {m["Destination"]: m for m in row["Mounts"]}
assert row["Image"] == image and row["State"]["Running"] and row["Config"]["User"] == "10001:10001"
assert set(mounts) == {"/data", "/catalog"}
assert mounts["/data"]["Name"] == volume and mounts["/data"]["RW"]
assert mounts["/catalog"]["Source"] == catalog and not mounts["/catalog"]["RW"]
assert row["HostConfig"]["PortBindings"] == {"8080/tcp": [{"HostIp": "192.168.5.7", "HostPort": "8081"}]}
' "$image" "$volume" "$catalog"
}
http_ready() {
    local name=$1 version=$2
    local check='
import json, sys
from urllib.error import HTTPError
from urllib.request import urlopen
from module_runtime import FRAMEWORK_VERSION
assert FRAMEWORK_VERSION == sys.argv[1]
with urlopen("http://127.0.0.1:8080/health", timeout=3) as response:
    assert json.load(response) == {"ok": True, "degraded": False}
try:
    urlopen("http://127.0.0.1:8080/api/modules", timeout=3).close()
except HTTPError as error:
    assert error.code == 401
else:
    raise AssertionError("Unexpected unauthenticated access")
'
    for _ in {1..45}; do
        if docker exec "$name" python -B -c "$check" "$version" >/dev/null 2>&1; then
            printf 'HTTP_VERIFIED %s %s\n' "$name" "$version"
            return
        fi
        sleep 1
    done
    docker exec "$name" python -B -c "$check" "$version"
}
maintain() {
    local action=$1 data=$2 evidence=$3
    docker run --rm --pull never --network none --no-healthcheck --cap-drop ALL --memory 512m \
        --mount type=bind,src="$data",dst=/data \
        --mount type=bind,src="$release",dst=/release,readonly \
        --mount type=bind,src="$release/catalog",dst=/catalog,readonly \
        --mount type=bind,src="$evidence",dst=/backup \
        --entrypoint python "$(new_id)" -B /release/scripts/offline_2_1_12.py "$action" \
        --data /data --catalog /catalog --backup /backup
}
no_writer() {
    [[ -z $(docker ps -q --filter "volume=$1") ]] || fail "A container still uses $1."
}
replace_compose() {
    local src=$1 temp
    temp=$(mktemp "$project/.taskdock-compose-2.1.12.XXXXXXXX")
    cp --preserve=mode,ownership -- "$src" "$temp"
    mv -T -- "$temp" "$compose_file"
}
schedule() {
    phase=task_window
    local status=0
    docker run --rm -i --pull never --network none --no-healthcheck --read-only --cap-drop ALL \
        --mount type=volume,src="$old_volume",dst=/data,readonly \
        --entrypoint python "$expected_old" -B - 2.1.11 < "$work/schedule.py" > "$work/schedule-check.json" || status=$?
    python3 -c '
import json
from pathlib import Path
s=json.loads(Path("schedule-check.json").read_text())
print("SCHEDULE_CHECK", s["framework_image"], s["guard_minutes"], s["scheduled_or_persistent_blockers"], s["routine_poll_inside_window"])
'
    return "$status"
}

prepare() {
    phase=prepare
    instance "$expected_old" "$old_volume" "$old_catalog"
    [[ $(image_id "$old_image") == "$expected_old" ]]
    [[ ! -e $work/previous-compose.yaml && ! -e $runtime_catalog ]]
    ! docker image inspect "$new_image" >/dev/null 2>&1 || fail "Candidate image tag already exists."
    local digest=${1:?Expected archive SHA-256}
    [[ $digest =~ ^[a-f0-9]{64}$ ]]
    printf '%s  %s\n' "$digest" "$archive" | sha256sum -c -
    install -d -m 0755 "$release"
    tar -xf "$archive" --directory "$release" --no-same-owner --no-same-permissions
    find "$release" -type d -exec chmod 0755 {} +
    find "$release" -type f -exec chmod 0644 {} +
    cp -a -- "$compose_file" "$work/previous-compose.yaml"
    cp -a --reflink=auto -- "$old_catalog" "$runtime_catalog"
    python3 - "$release/catalog" "$runtime_catalog" <<'PY'
import hashlib, json, shutil, sys
from pathlib import Path

src, dest = map(Path, sys.argv[1:])
index = dest / "catalog.json"
assert index.resolve() == index
original = json.loads(index.read_bytes())
rows = json.loads((src / index.name).read_bytes())["modules"]
assert {(r["id"], r["version"]) for r in rows} == {
    ("automation-workspace", "1.3.4"), ("ai-checkin", "1.4.3"), ("webpage-monitor", "1.1.3")}
known = {(r["id"], r["version"]): r for r in original["modules"]}
for row in rows:
    key = row["id"], row["version"]
    relative = Path("packages", key[0], key[1] + ".zip")
    source, target = src / relative, dest / relative
    assert source.resolve() == source and target.resolve() == target
    raw = source.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == row["sha256"]
    assert key not in known or known[key] == row
    if target.exists():
        assert target.read_bytes() == raw
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    if key not in known:
        original["modules"].append(row)
with index.open("w", encoding="utf-8") as output:
    json.dump(original, output, ensure_ascii=False, indent=2)
print("LOCAL_CATALOG_MERGED", len(known), len(original["modules"]))
PY
    docker build --pull=false --network=none --build-arg RUNTIME_IMAGE="$old_image" \
        -f "$release/Dockerfile.upgrade" -t "$new_image" "$release"
    image_id "$new_image" > "$work/candidate-image-id"
    compose "$compose_file" config --format json > "$work/previous-compose.json"
    python3 - "$runtime_catalog" "$new_volume" "$release" "$old_image" <<'PY'
import json, sys
from pathlib import Path

catalog, volume, release, old_image = sys.argv[1:]
old = json.loads(Path("previous-compose.json").read_bytes())
assert set(old["services"]) == {"taskdock"} and set(old["volumes"]) == {"taskdock-data"}
service = old["services"]["taskdock"]
settings = {item["target"]: item for item in service["volumes"]}
assert set(settings) == {"/data", "/catalog"} and settings["/catalog"]["read_only"]
assert old["volumes"]["taskdock-data"]["name"] == "taskdock_taskdock-data-2.1.11"
service["image"] = "taskdock:2.1.12"
service["pull_policy"] = "never"
service["build"] = {"context": release, "dockerfile": "Dockerfile.upgrade",
                    "network": "none", "args": {"RUNTIME_IMAGE": old_image}}
settings["/catalog"]["source"] = catalog
old["volumes"]["taskdock-data"] = {"name": volume, "external": True}
Path("candidate-compose.yaml").write_text(json.dumps(old, indent=2) + "\n", encoding="utf-8")
PY
    compose "$work/candidate-compose.yaml" config --format json > "$work/candidate-compose.json"
    python3 - "$runtime_catalog" "$new_volume" <<'PY'
import json, sys
from pathlib import Path

old, new = (json.loads(Path(f"{name}-compose.json").read_bytes()) for name in ("previous", "candidate"))
catalog, volume = sys.argv[1:]
assert new.pop("volumes") == {"taskdock-data": {"name": volume, "external": True}}
old.pop("volumes")
left, right = old["services"]["taskdock"], new["services"]["taskdock"]
assert right["image"] == "taskdock:2.1.12" and right["pull_policy"] == "never"
assert right["volumes"] == [{**entry, "source": catalog} if entry["target"] == "/catalog" else entry
                            for entry in left["volumes"]]
for key in ("image", "pull_policy", "build", "volumes"):
    left.pop(key, None)
    right.pop(key, None)
assert old == new
print("COMPOSE_EQUIVALENCE_VERIFIED")
PY
    printf 'PREPARED\n' > "$work/state"
}

rehearse() {
    phase=isolated
    [[ $(cat "$work/state") == PREPARED ]]
    instance "$expected_old" "$old_volume" "$old_catalog"
    ! docker inspect "$smoke" >/dev/null 2>&1 || fail "Isolated container name is already in use."
    local fixture
    fixture=$(mktemp -d "$work/fixture.XXXXXXXX")
    install -d -m 0700 -o 10001 -g 10001 "$fixture/original" "$fixture/clone" "$fixture/evidence"
    docker run --rm -i --network none --pull never --cap-drop ALL --memory 512m \
        --mount type=bind,src="$fixture/original",dst=/data \
        --mount type=bind,src="$old_catalog",dst=/catalog,readonly \
        --entrypoint python "$expected_old" -B - <<'PY'
from contextlib import closing
from dock_manager import DockManager
from lan_access import set_password
from module_runtime import Hub

hub = Hub("/data", "/catalog")
manager = DockManager(hub)
manager.set_value("initialized", True)
manager.save_settings({"check": False, "startup_check": False})
for name, version in (("automation-workspace", "1.3.3"), ("ai-checkin", "1.4.2"),
                      ("webpage-monitor", "1.1.2"), ("miyoushe-account", "1.1.2")):
    hub.install("local", name, version)
with closing(hub.db()) as db, db:
    db.execute("UPDATE modules SET running=1 WHERE id != 'miyoushe-account'")
set_password(hub.root / "lan-password.hash", "isolated-fixture-no-production-access")
hub.close()
PY
    run_fixture() {
        docker run -d --pull never --network none --name "$smoke" --init --memory 512m \
            -e TASKDOCK_LAN_HOST=192.0.2.20 --mount type=bind,src="$2",dst=/data \
            --mount type=bind,src="$runtime_catalog",dst=/catalog,readonly "$1" >/dev/null
    }
    stop_fixture() {
        docker stop -t 45 "$smoke" >/dev/null
        [[ $(docker inspect --format '{{.State.ExitCode}}' "$smoke") == 0 ]]
        docker rm -v "$smoke" >/dev/null
    }
    run_fixture "$expected_old" "$fixture/original"
    http_ready "$smoke" 2.1.11
    stop_fixture
    cp -a --reflink=auto -- "$fixture/original/." "$fixture/clone/"
    sha256sum "$fixture/original/modules.sqlite3" > "$fixture/original.sha256"
    for action in snapshot apply verify; do maintain "$action" "$fixture/clone" "$fixture/evidence"; done
    chmod 0644 "$fixture/clone/catalog.key" "$fixture/clone/modules.sqlite3"
    run_fixture "$(new_id)" "$fixture/clone"
    http_ready "$smoke" 2.1.12
    docker exec "$smoke" python -B -c '
import os, stat, tempfile
from contextlib import closing
from pathlib import Path
from module_runtime import Hub
assert os.getuid() == 10001
assert all(stat.S_IMODE(Path("/data", key).stat().st_mode) == 0o600 for key in ("catalog.key", "modules.sqlite3"))
with tempfile.TemporaryDirectory() as temp:
    os.umask(0o022)
    root = Path(temp)
    with closing(Hub(root / "data", root / "catalog")) as hub, closing(hub.db()) as db:
        assert all(stat.S_IMODE((hub.root / key).stat().st_mode) == 0o600 for key in ("catalog.key", "modules.sqlite3"))
        assert db.execute("PRAGMA foreign_keys").fetchone() == (1,)
        assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
print("LINUX_PERMISSIONS_AND_SQLITE_VERIFIED")
'
    maintain verify "$fixture/clone" "$fixture/evidence"
    stop_fixture
    sha256sum -c "$fixture/original.sha256"
    run_fixture "$expected_old" "$fixture/original"
    http_ready "$smoke" 2.1.11
    stop_fixture
    printf 'REHEARSED\n' > "$work/state"
    printf 'ISOLATED_UPGRADE_AND_ROLLBACK_VERIFIED\n'
}

verify() {
    phase=verify
    local data
    cmp -s "$compose_file" "$work/candidate-compose.yaml"
    instance "$(new_id)" "$new_volume" "$runtime_catalog"
    http_ready taskdock 2.1.12
    data=$(volume_dir "$new_volume")
    maintain verify "$data" "$work/evidence"
    no_writer "$old_volume"
    sha256sum -c "$work/original-db.sha256"
    printf 'VERIFIED\n' > "$work/state"
}

rollback() {
    phase=rollback
    case $(cat "$work/state") in SWITCHING|STARTING|VERIFIED) ;; *) fail "Not a production switch state." ;; esac
    [[ $(image_id "$old_image") == "$expected_old" ]]
    if cmp -s "$compose_file" "$work/candidate-compose.yaml"; then
        compose "$compose_file" stop -t 45 taskdock
        no_writer "$new_volume"
        replace_compose "$work/previous-compose.yaml"
    else
        cmp -s "$compose_file" "$work/previous-compose.yaml" || fail "Production Compose changed outside deployment."
    fi
    [[ ! -f $work/original-db.sha256 ]] || sha256sum -c "$work/original-db.sha256"
    compose "$compose_file" up -d --no-build --pull never taskdock
    instance "$expected_old" "$old_volume" "$old_catalog"
    http_ready taskdock 2.1.11
    printf 'ROLLED_BACK\n' > "$work/state"
}

switch() {
    phase=preflight
    [[ $(cat "$work/state") == REHEARSED ]]
    cmp -s "$compose_file" "$work/previous-compose.yaml"
    instance "$expected_old" "$old_volume" "$old_catalog"
    [[ $(image_id "$old_image") == "$expected_old" && $(image_id "$new_image") == "$(new_id)" ]]
    ! docker volume inspect "$new_volume" >/dev/null 2>&1 || fail "Candidate volume already exists."
    schedule
    phase=cold_copy
    docker volume create --label taskdock.release=2.1.12 "$new_volume" >/dev/null
    local old new
    old=$(volume_dir "$old_volume")
    new=$(volume_dir "$new_volume")
    install -d -m 0700 -o 10001 -g 10001 "$work/evidence"
    printf 'SWITCHING\n' > "$work/state"
    compose "$compose_file" stop -t 45 taskdock
    [[ $(docker inspect --format '{{.State.ExitCode}}' taskdock) == 0 ]] || fail "Source stopped uncleanly."
    no_writer "$old_volume"
    no_writer "$new_volume"
    cp -a --reflink=auto -- "$old/." "$new/"
    diff -qr --no-dereference "$old" "$new" > "$work/cold-copy.diff"
    sha256sum "$old/modules.sqlite3" > "$work/original-db.sha256"
    phase=offline_apply
    for action in snapshot apply verify; do maintain "$action" "$new" "$work/evidence"; done
    phase=starting_candidate
    replace_compose "$work/candidate-compose.yaml"
    compose "$compose_file" up -d --no-build --pull never taskdock
    printf 'STARTING\n' > "$work/state"
    verify
}

case ${1:-} in
    prepare) prepare "${2:-}" ;;
    rehearse|schedule|verify|rollback) "$1" ;;
    switch)
        trap 'rc=$?; trap - ERR; set +e; printf "SWITCH_FAILED_AT %s\n" "$phase" >&2;
              case $(cat "$work/state") in
                  SWITCHING|STARTING)
                      ( set -e; rollback )
                      if (( $? )); then printf "ROLLBACK_FAILED; inspect production before retrying.\n" >&2; fi ;;
              esac; exit "$rc"' ERR
        switch ;;
    *) fail "Use prepare, rehearse, schedule, switch, verify, or rollback." ;;
esac
