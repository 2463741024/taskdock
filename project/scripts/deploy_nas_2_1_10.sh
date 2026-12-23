#!/usr/bin/env bash
set +x
set -Eeuo pipefail
umask 077

# Run as root from a private transport directory, after verifying the candidate on Linux.
# preflight SHA256 IMAGE_ID [ABSOLUTE_ARCHIVE]; upgrade SHA256 IMAGE_ID [ABSOLUTE_ARCHIVE]
# verify SHA256 IMAGE_ID [ABSOLUTE_ARCHIVE] resumes post-start checks without restarting.
# rollback /vol1/1000/Docker/taskdock-before-2.1.10-20261202
# Check LAN access from a separate client after upgrade, verify, or rollback.
base=/vol1/1000/Docker
project=$base/TaskDock
backup=$base/taskdock-before-2.1.10-20261202
volume_name=taskdock_taskdock-data
volume=/vol1/docker/volumes/$volume_name/_data
old_tag=taskdock:before-upgrade-2.1.10-20261202
work=$(dirname "$(realpath -- "$0")")
archive_name=taskdock-upgrade-2.1.10-20261202.tar.gz
phase=ARGUMENTS
action=${1:-}

fail() { printf '%s\n' "$1" >&2; exit 1; }
trap 'code=$?; if ((code)); then printf "STOPPED_AT %s; no automatic recovery. Inspect %s and %s.\n" "$phase" "$work" "$backup" >&2; fi' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

[[ $EUID == 0 ]] || fail "Run on the NAS as root."
[[ $work == "$base/"* && $work != "$project"* && $work != "$backup"* && $work != "$base" ]] \
    || fail "Run the script from a dedicated transport directory under $base."
[[ $(stat -c '%u:%a' -- "$work") == 0:700 ]] || fail "Transport directory must be root-owned and mode 0700."
exec 9<"$base"
flock -n 9 || fail "Another TaskDock deployment holds the lock."
cd "$work"

host() {
    python3 - "$@" <<'PY'
import ast
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path


class VerificationError(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise VerificationError(reason)


def direct(path):
    require(path.is_absolute() and path.resolve() == path, "Unexpected filesystem path or link.")
    return path


def output(*args):
    return subprocess.check_output(args, stderr=subprocess.DEVNULL)


def mapping(port, target, ip):
    return str(port), int(target), ip, "tcp"


web = mapping(8081, 8080, "192.168.5.7")
setup = mapping(8082, 8082, "127.0.0.1")


def compose(project, file):
    config = json.loads(output("docker", "compose", "-p", "taskdock", "--project-directory", str(project),
                               "-f", str(file), "config", "--no-interpolate", "--no-env-resolution",
                               "--format", "json"))
    require(set(config["services"]) == {"taskdock"}, "Unexpected services in the production Compose.")
    service = config["services"]["taskdock"]
    require(service["image"] == "taskdock:local" and service["container_name"] == "taskdock"
            and service["environment"]["TASKDOCK_LAN_HOST"] == web[2]
            and "command" not in service and "entrypoint" not in service,
            "Production Compose does not match the expected app startup.")
    return config, service


def ports(service):
    return {mapping(x["published"], x["target"], x["host_ip"]) for x in service["ports"]
            if x["protocol"] == "tcp"}


def compare_compose(project, staged):
    original, old = compose(project, project / "compose.yaml")
    current, new = compose(project, staged / "compose.yaml")
    require(len(old["ports"]) == 2 and ports(old) == {web, setup}
            and len(new["ports"]) == 1 and ports(new) == {web}, "Unexpected Compose port mappings.")
    old["ports"] = [x for x in old["ports"] if x["host_ip"] == web[2]]
    require(original == current, "Staged Compose changed more than the legacy setup port.")


def no_nested_mounts(path):
    prefix = str(direct(path))
    require(path.is_dir(), "Expected local directory is missing.")
    for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
        mount = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), line.split()[4])
        require(mount != prefix and not mount.startswith(prefix + "/"),
                "An unexpected mounted filesystem is within the selected path.")


def other_container_writers(volume, name, ignore=None):
    no_nested_mounts(volume)
    for container in output("docker", "ps", "-q").split():
        name_and_mounts = output("docker", "inspect", "--format", "{{.Name}} {{json .Mounts}}", container.decode())
        container_name, mounts = name_and_mounts.split(b" ", 1)
        if container_name.decode() == ignore:
            continue
        mounts = json.loads(mounts)
        for mount in mounts:
            if not mount.get("RW"):
                continue
            source = Path(mount["Source"])
            if source.is_absolute():
                source = source.resolve()
                require(mount.get("Name") != name and not source.is_relative_to(volume)
                        and not volume.is_relative_to(source), "Another running container can write the data volume.")


def writers(volume, name):
    other_container_writers(volume, name)
    for pid in Path("/proc").iterdir():
        if not pid.name.isdecimal():
            continue
        try:
            for file in (pid / "fd").iterdir():
                try:
                    target = str(file.readlink()).removesuffix(" (deleted)")
                    if target == str(volume) or target.startswith(str(volume) + "/"):
                        info = (pid / "fdinfo" / file.name).read_text(encoding="utf-8")
                        flags = next(x.split()[1] for x in info.splitlines() if x.startswith("flags:"))
                        require(not (int(flags, 8) & os.O_ACCMODE), "A host process has the data volume open for writing.")
                except (FileNotFoundError, ProcessLookupError):
                    continue
            for line in (pid / "maps").read_text(encoding="utf-8", errors="replace").splitlines():
                fields = line.split(maxsplit=5)
                if len(fields) == 6 and fields[1][1] == "w" and fields[1][3] == "s":
                    require(not fields[5].startswith(str(volume) + "/"), "A host process has a shared writable data mapping.")
        except (FileNotFoundError, ProcessLookupError):
            continue


def binding(project, volume, name, expected):
    mounts = json.loads(output("docker", "inspect", "--format", "{{json .Mounts}}", "taskdock"))
    by_path = {item["Destination"]: item for item in mounts}
    require(len(mounts) == 2 and set(by_path) == {"/data", "/catalog"}, "Unexpected live mounts.")
    data, catalog = by_path["/data"], by_path["/catalog"]
    require(data["Type"] == "volume" and data["Name"] == name and data["Source"] == str(direct(volume))
            and data["RW"] and catalog["Type"] == "bind"
            and catalog["Source"] == str(direct(project / "catalog")) and not catalog["RW"],
            "The live data volume or catalog does not match the expected mounts.")
    bound = json.loads(output("docker", "inspect", "--format", "{{json .HostConfig.PortBindings}}", "taskdock"))
    require(all(key.endswith("/tcp") for key in bound), "Unexpected container port protocol.")
    actual = [mapping(item["HostPort"], key.split("/")[0], item["HostIp"])
              for key, items in bound.items() for item in items]
    desired = {web, setup} if expected == "old" else {web}
    require(len(actual) == len(desired) and set(actual) == desired, "Unexpected container port bindings.")


ROOT_FILES = {".dockerignore", "Dockerfile", "Dockerfile.upgrade", "compose.yaml", "README.md",
              "PROJECT_STATUS.md", "PLUGIN_DEVELOPMENT.md", "requirements.txt", "requirements-captcha-engine.txt",
              "app.py", "lan_access.py", "module_runtime.py", "dock_manager.py", "plugin_environment.py",
              "installation_tasks.py", "framework_releases.py", "dependency_sources.py", "plugin_storage.py",
              "task_timeline.py"}
ROOT_DIRS = {"scripts", "tests", "modules_src", "static", "templates", "docs", "catalog", "bundled-catalog"}
FILE_TYPES = {".py", ".txt", ".md", ".json", ".zip", ".html", ".css", ".js", ".mjs", ".cjs", ".sh",
              ".svg", ".png", ".ico"}
LICENSE_FILES = {"static/vendor/LICENSE", "docs/ui-preview-assets/LICENSE"}


def unpack(file, root):
    entries, size = set(), 0
    with tarfile.open(file, "r:gz") as package:
        for member in package:
            raw = member.name.removeprefix("./")
            fields = raw.split("/")
            require(all(name and name not in (".", "..") and not name.startswith(".")
                        for name in fields[1:]) and "\\" not in raw and ":" not in raw
                    and not any(ord(char) < 32 or ord(char) == 127 for char in raw)
                    and raw not in entries, "Invalid or duplicate candidate archive path.")
            allowed = (raw in ROOT_FILES and member.isfile()) or (
                fields[0] in ROOT_DIRS and (member.isdir() or
                                          (len(fields) > 1 and member.isfile() and Path(raw).suffix in FILE_TYPES)))
            if raw == "scripts/Dockerfile.audit-pip" or raw in LICENSE_FILES:
                allowed = member.isfile()
            require(allowed and "miyoushe-captcha" not in fields
                    and not (fields[0] in {"catalog", "bundled-catalog"} and fields[-1].startswith("miyoushe-captcha"))
                    and not {"assets", "__pycache__", "node_modules"}.intersection(fields),
                    "Unexpected candidate archive member or type.")
            size += member.size
            entries.add(raw)
            require(size <= 256 * 1024 * 1024 and len(entries) <= 20_000, "Candidate archive is too large.")
            path = root.joinpath(*fields)
            if member.isdir():
                path.mkdir(parents=True, exist_ok=True, mode=0o755)
                path.chmod(0o755)
                continue
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            with package.extractfile(member) as source, path.open("xb") as destination:
                shutil.copyfileobj(source, destination)
            path.chmod(0o644)
    for path in root.rglob("*"):
        if path.is_dir():
            path.chmod(0o755)
    required = ROOT_FILES - {"Dockerfile.upgrade", "requirements-captcha-engine.txt",
                             "README.md", "PROJECT_STATUS.md", "PLUGIN_DEVELOPMENT.md"}
    required |= LICENSE_FILES | {"catalog/catalog.json", "scripts/audit_maintenance.py",
                                 "scripts/nas_audit_2_1_10_schedule.py"}
    require(required <= entries,
            "Candidate archive is missing required source or maintenance files.")


def atomic_file(path, content, metadata=None):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        file.write(content)
        temp = Path(file.name)
    if metadata:
        os.chown(temp, metadata.st_uid, metadata.st_gid)
    temp.chmod(stat.S_IMODE(metadata.st_mode) if metadata else 0o644)
    temp.replace(path)


def catalog(root):
    file = direct(root / "catalog.json")
    require(file.is_file() and file.stat().st_size <= 4_000_000, "Invalid catalog file.")
    value = json.loads(file.read_bytes())
    rows = {(x["id"], x["version"]): x for x in value["modules"]}
    require(len(rows) == len(value["modules"]), "Catalog contains duplicate plugin versions.")
    return file, value, rows


def merge_catalog(staged, release):
    root = direct(staged / "catalog")
    file, current, old = catalog(root)
    _, _, candidate = catalog(direct(release / "catalog"))
    variables = ast.parse((release / "scripts/audit_maintenance.py").read_bytes())
    assignment = next(node for node in variables.body if isinstance(node, ast.Assign)
                      and any(isinstance(name, ast.Name) and name.id == "TARGETS" for name in node.targets))
    targets = ast.literal_eval(assignment.value)
    require(len(targets) == 8 and not any(name == "miyoushe-captcha" for name, _ in candidate),
            "Unexpected plugin list in reviewed release.")
    for name, version in targets.items():
        require(re.fullmatch(r"[a-z][a-z0-9-]{1,63}", name) and re.fullmatch(r"\d+\.\d+\.\d+", version),
                "Invalid reviewed plugin identifier.")
        key = name, version
        meta = candidate[key]
        require(old.get(key, meta) == meta, "Refusing to replace an existing catalog record.")
        relative = Path("packages", name, version + ".zip")
        source, target = direct(release / "catalog" / relative), direct(root / relative)
        require(0 < source.stat().st_size <= 700_000, "Reviewed plugin exceeds the package limit.")
        raw = source.read_bytes()
        require(hashlib.sha256(raw).hexdigest() == meta["sha256"], "Reviewed plugin package digest mismatch.")
        if target.exists():
            require(target.is_file() and target.stat().st_size == len(raw) and target.read_bytes() == raw,
                    "Refusing to replace an existing catalog package.")
        else:
            missing = []
            folder = target.parent
            while not folder.exists():
                missing.append(folder)
                folder = folder.parent
            for folder in reversed(missing):
                folder.mkdir(mode=0o755)
                folder.chmod(0o755)
            atomic_file(target, raw)
        if key not in old:
            current["modules"].append(meta)
    atomic_file(file, (json.dumps(current, indent=2, ensure_ascii=False) + "\n").encode(), file.stat())


def prepare(project, release, staged):
    merge_catalog(staged, release)
    for source in sorted(release.rglob("*")):
        relative = source.relative_to(release)
        if relative.parts[0] in {"compose.yaml", "catalog"}:
            continue
        target = direct(staged / relative)
        if source.is_dir():
            if not target.exists():
                target.mkdir(mode=0o755)
                target.chmod(0o755)
        else:
            require(not target.exists() or target.is_file(), "Unexpected source overlay target.")
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as file:
                tmp = Path(file.name)
            shutil.copy2(source, tmp)
            tmp.replace(target)
    file = direct(staged / "compose.yaml")
    lines = file.read_bytes().splitlines(keepends=True)
    legacy = b'- "127.0.0.1:8082:8082"'
    require(sum(line.strip() == legacy for line in lines) == 1, "Cannot identify the exact setup port line.")
    atomic_file(file, b"".join(line for line in lines if line.strip() != legacy), file.stat())
    compare_compose(project, staged)


def swap(live, new, saved):
    direct(live)
    require(direct(new).is_dir() and not direct(saved).exists(), "Directory swap inputs changed.")
    if live.exists():
        require(live.is_dir(), "Unexpected directory to be replaced.")
        live.rename(saved)
        try:
            new.rename(live)
        except OSError:
            saved.rename(live)
            raise
    else:
        new.rename(live)


try:
    mode, *args = sys.argv[1:]
    if mode == "writers":
        writers(Path(args[0]), args[1])
    elif mode == "other_writers":
        other_container_writers(Path(args[0]), args[1], "/taskdock")
    elif mode == "bindings":
        binding(Path(args[0]), Path(args[1]), args[2], args[3])
    elif mode == "prepare":
        prepare(*map(Path, args))
    elif mode in {"unpack", "swap", "compare_compose", "no_nested_mounts"}:
        globals()[mode](*map(Path, args))
    else:
        raise ValueError("Unknown local verification.")
except VerificationError as error:
    sys.exit(f"{mode}: {error}")
except (KeyError, StopIteration, OSError, RuntimeError, ValueError, TypeError, tarfile.TarError,
        subprocess.CalledProcessError):
    sys.exit(f"Local deployment verification failed: {mode}.")
PY
}

compose() {
    docker compose -p taskdock --project-directory "$project" -f "$project/compose.yaml" "$@"
}

inspect() { docker inspect --type container --format "$1" taskdock; }
image_id() { docker image inspect --format '{{.Id}}' "$1"; }
sha() {
    local sum
    sum=$(sha256sum < "$1") || return
    printf '%s\n' "${sum%% *}"
}
# Sorting makes the digest independent of directory enumeration order; it also sees unlisted files.
tree() {
    local sum
    sum=$(tar --sort=name --numeric-owner --one-file-system -C "$1" -cf - . | sha256sum) || return
    printf '%s\n' "${sum%% *}"
}

check_volume() {
    [[ $(docker volume inspect --format '{{.Driver}}|{{.Scope}}|{{if .Options}}custom{{else}}plain{{end}}|{{.Mountpoint}}' "$volume_name") \
        == "local|local|plain|$volume" ]] || fail "The named volume is not the expected plain local volume."
    host no_nested_mounts "$volume"
}

check_container() {
    [[ $(inspect '{{index .Config.Labels "com.docker.compose.project"}}|{{index .Config.Labels "com.docker.compose.service"}}|{{index .Config.Labels "com.docker.compose.project.working_dir"}}|{{index .Config.Labels "com.docker.compose.project.config_files"}}') \
       == "taskdock|taskdock|$project|$project/compose.yaml" ]] || fail "Unexpected TaskDock Compose ownership."
    [[ $(inspect '{{range .Config.Env}}{{if eq . "TASKDOCK_LAN_HOST=192.168.5.7"}}yes{{end}}{{end}}') == yes ]] \
        || fail "Unexpected management listener configuration."
    host bindings "$project" "$volume" "$volume_name" "$1"
}

check_old() {
    check_volume
    check_container old
    [[ -s $volume/lan-password.hash && ! -L $volume/lan-password.hash ]] \
        || fail "Expected an initialized, protected management password."
    [[ $(inspect '{{.State.Running}}|{{.State.Health.Status}}') == 'true|healthy' ]] || fail "Current TaskDock is not healthy."
    previous=$(inspect '{{.Image}}')
    [[ $(image_id taskdock:local) == "$previous" ]] || fail "The live image is not the current local Compose image."
    host other_writers "$volume" "$volume_name"
    docker exec taskdock python -B -c 'from module_runtime import FRAMEWORK_VERSION; assert FRAMEWORK_VERSION == "2.1.9"' \
        >/dev/null 2>&1 || fail "Expected running framework 2.1.9."
    check_update_idle docker exec -i taskdock
}

candidate_run() {
    docker run --rm --network none --no-healthcheck --read-only --cap-drop ALL \
        --security-opt no-new-privileges --memory 256m --memory-swap 256m \
        --tmpfs /tmp:rw,noexec,nosuid,nodev --user 10001:10001 "$@"
}

check_schedule_idle() {
    docker run --rm -i --pull never --network none --no-healthcheck --read-only --cap-drop ALL \
        --security-opt no-new-privileges --memory 64m --memory-swap 64m --pids-limit 32 \
        --mount "type=volume,src=$volume_name,dst=/data,readonly,volume-nocopy" \
        --entrypoint python "$previous" -B - < "$release/scripts/nas_audit_2_1_10_schedule.py"
}

check_update_idle() {
    if ! "$@" python -B - >/dev/null 2>&1 <<'PY'
import json
import sqlite3
from contextlib import closing
from dock_manager import DEFAULTS

with closing(sqlite3.connect("file:/data/modules.sqlite3?mode=ro", uri=True, timeout=5)) as db:
    db.execute("PRAGMA query_only=ON")
    row = db.execute("SELECT value FROM dock_config WHERE key='settings'").fetchone()
    settings = DEFAULTS | (json.loads(row[0]) if row else {})
    names = [name for (name,) in db.execute("SELECT id FROM modules")]
    policies = [settings["policies"].get(name, "inherit") for name in names]
    if "auto" in policies or (settings["auto"] and "inherit" in policies):
        raise SystemExit(1)
    if db.execute("SELECT 1 FROM dock_pending WHERE json_extract(value, '$.manual') LIMIT 1").fetchone():
        raise SystemExit(1)
    recovery = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dock_update_recovery'").fetchone()
    if recovery and db.execute("SELECT 1 FROM dock_update_recovery LIMIT 1").fetchone():
        raise SystemExit(1)
PY
    then
        fail "Cannot verify an idle update policy: check automatic upgrades, pending manual updates, or recovery."
    fi
}

check_image() {
    [[ $(image_id "$candidate") == "$candidate" && $candidate != "$previous" ]] || fail "Unknown candidate image."
    [[ $(docker image inspect --format '{{.Config.User}}|{{json .Config.Cmd}}|{{if .Config.Entrypoint}}custom{{else}}default{{end}}|{{.Config.WorkingDir}}' "$candidate") \
       == '10001:10001|["python","app.py"]|default|/app' ]] || fail "Unexpected candidate image startup."
    if ! candidate_run -i --tmpfs /data:rw,noexec,nosuid,nodev \
        --mount "type=bind,src=$release,dst=/candidate,readonly" "$candidate" python -B - >/dev/null 2>&1 <<'PY'
import hashlib
import subprocess
import sys
from pathlib import Path
from module_runtime import FRAMEWORK_VERSION
from plugin_environment import require_supported_pip

assert FRAMEWORK_VERSION == "2.1.10"
require_supported_pip()
files = ("app.py", "lan_access.py", "module_runtime.py", "dock_manager.py", "plugin_environment.py",
         "installation_tasks.py", "framework_releases.py", "dependency_sources.py", "plugin_storage.py",
         "task_timeline.py", "requirements.txt")
directories = ("static", "templates", "bundled-catalog")
def hashes(root):
    paths = [root / name for name in files]
    paths.extend(p for name in directories for p in (root / name).rglob("*") if p.is_file())
    return {p.relative_to(root): hashlib.sha256(p.read_bytes()).digest() for p in paths}
assert hashes(Path("/app")) == hashes(Path("/candidate"))
subprocess.run([sys.executable, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
                "install", "--dry-run", "--no-index", "--no-cache-dir", "-r", "/app/requirements.txt"], check=True)
subprocess.run([sys.executable, "-I", "-m", "pip", "--isolated", "check"], check=True)
PY
    then
        fail "Candidate runtime files or offline requirements do not match."
    fi
}

atomic_line() {
    local file=$1
    [[ ! -L $file.partial ]] || fail "Unexpected marker link."
    printf '%s\n' "$2" > "$file.partial" && mv -T -- "$file.partial" "$file" \
        || fail "Could not commit the deployment marker: $file."
}

backup_tree() {
    local source=$1 file=$2 path digest
    for path in "$file" "$file.partial" "$file.sha256" "$file.sha256.partial"; do
        [[ ! -e $path && ! -L $path ]] || fail "Refusing to overwrite a backup."
    done
    tar --acls --xattrs --xattrs-include='*' --numeric-owner --one-file-system --sparse \
        -C "$source" -czf "$file.partial" . >/dev/null 2>&1 || fail "Could not create the full backup."
    gzip -t -- "$file.partial" && tar -tzf "$file.partial" >/dev/null 2>&1 \
        || fail "Backup archive is not readable."
    compare_tree "$source" "$file.partial"
    digest=$(sha "$file.partial") || fail "Could not compute the backup digest."
    mv -T -- "$file.partial" "$file" || fail "Could not commit the backup archive."
    atomic_line "$file.sha256" "$digest"
}

compare_tree() {
    tar --acls --xattrs --xattrs-include='*' --numeric-owner -C "$1" -dzf "$2" \
        >/dev/null 2>&1 || fail "Backup comparison failed."
}

valid_backup() {
    local file=$1
    [[ -f $file && ! -L $file && -f $file.sha256 && ! -L $file.sha256
        && $(sha "$file") == "$(cat "$file.sha256")" ]] || fail "Missing or altered backup archive."
    gzip -t -- "$file" && tar -tzf "$file" >/dev/null 2>&1 || fail "Backup archive is unreadable."
}

space() {
    local target=$1 bytes=$2
    (( $(df -Pk -- "$target" | awk 'END {print $4}') * 1024 > bytes + 134217728 )) \
        || fail "Insufficient free disk space for staging or verified backups."
}

size() { du -sb -- "$1" | cut -f 1; }
mark() { atomic_line "$backup/phase" "$1"; phase=$1; }

ensure_stopped() {
    local state
    state=$(inspect '{{.State.Running}}|{{.State.Restarting}}') || fail "Could not determine TaskDock state."
    if [[ $state != 'false|false' ]]; then
        compose stop --timeout 60 taskdock >/dev/null 2>&1 || true
    fi
    [[ $(inspect '{{.State.Running}}|{{.State.Restarting}}') == 'false|false' ]] \
        || fail "TaskDock is still running or restarting; leave volume unchanged."
    host writers "$volume" "$volume_name"
}

stop_cleanly() {
    ensure_stopped
    [[ $(inspect '{{.State.Running}}|{{.State.Restarting}}|{{.State.ExitCode}}|{{.State.OOMKilled}}') \
       == 'false|false|0|false' ]] || fail "TaskDock did not record a clean stop; leave volume unchanged."
}

audit() {
    local command=$1 catalog_path=$2 data_access=,readonly backup_access=,readonly
    if [[ $command == snapshot ]]; then backup_access=; fi
    # Live reads on WAL databases may need SQLite's sidecars; verify itself uses read-only SQL.
    if [[ $command != snapshot ]]; then data_access=; fi
    candidate_run --mount "type=volume,src=$volume_name,dst=/data${data_access}" \
        --mount "type=bind,src=$release,dst=/source,readonly" \
        --mount "type=bind,src=$catalog_path,dst=/catalog,readonly" \
        --mount "type=bind,src=$backup/audit,dst=/backup${backup_access}" \
        --mount "type=bind,src=$backup/audit-tmp,dst=/scratch" --env TMPDIR=/scratch \
        --workdir /source "$candidate" python -B scripts/audit_maintenance.py "$command" \
        --data /data --catalog /catalog --backup /backup
}

check_live() {
    local expected=$1 version=$2
    [[ $(inspect '{{.State.Running}}|{{.State.Health.Status}}|{{.RestartCount}}') == 'true|healthy|0' ]] \
        || fail "TaskDock is unhealthy or restarted."
    check_container "$expected"
    docker exec -i taskdock python -E -B - "$version" >/dev/null 2>&1 <<'PY' || fail "Internal app verification failed."
import json
import sys
from urllib.error import HTTPError
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler
from module_runtime import FRAMEWORK_VERSION


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


assert FRAMEWORK_VERSION == sys.argv[1]
client = build_opener(ProxyHandler({}), NoRedirect())
with client.open("http://127.0.0.1:8080/health", timeout=5) as response:
    body = json.load(response)
    assert response.status == 200 and body.get("ok") is True and body.get("degraded") is False
try:
    client.open("http://127.0.0.1:8080/api/modules", timeout=5).close()
except HTTPError as response:
    assert response.code == 401
else:
    raise AssertionError("Authentication required")
PY
}

start_and_check() {
    local expected=$1 version=$2 status i
    compose up -d --force-recreate --no-build --pull never taskdock >/dev/null 2>&1 \
        || fail "Compose could not recreate TaskDock."
    for ((i=0; i<60; i++)); do
        status=$(inspect '{{.State.Running}}|{{.State.Health.Status}}')
        [[ $status == 'true|healthy' ]] && break
        [[ $status == true\|* ]] || fail "TaskDock stopped before becoming healthy."
        sleep 2
    done
    check_live "$expected" "$version"
}

load_stage() {
    [[ -f $work/ready && ! -L $work/ready ]] || fail "Run and complete preflight first."
    mapfile -t ready < "$work/ready"
    [[ ${#ready[@]} == 7 && ${ready[0]} == "$digest" && ${ready[1]} == "$candidate" ]] \
        || fail "The candidate changed since preflight."
    stage=${ready[3]}
    [[ $stage == "$work/preflight."* && $(realpath -- "$stage") == "$stage"
       && $(stat -c '%u:%a' -- "$stage") == 0:700 ]] || fail "Wrong preflight stage."
    release=$stage/release prepared=$stage/project
    [[ $(tree "$release") == "${ready[5]}" ]] || fail "The staged release changed."
}

finish_upgrade() {
    local live_id
    live_id=$(inspect '{{.Id}}')
    [[ $(inspect '{{.Image}}') == "$candidate" ]] || fail "TaskDock is not using the verified candidate."
    host other_writers "$volume" "$volume_name"
    mark LIVE_VERIFICATION
    audit verify "$project/catalog"
    host other_writers "$volume" "$volume_name"
    [[ $(inspect '{{.Id}}|{{.Image}}|{{.State.Running}}|{{.State.Health.Status}}|{{.RestartCount}}') \
       == "$live_id|$candidate|true|healthy|0" ]] || fail "TaskDock changed during live verification."
    mark UPGRADE_VERIFIED
    printf 'UPGRADE_VERIFIED %s\n' "$backup"
}

if [[ $action == preflight || $action == upgrade || $action == verify ]]; then
    [[ $# == 3 || $# == 4 ]] || fail "Expected $action SHA256 IMAGE_ID [ABSOLUTE_ARCHIVE]."
    digest=$2 candidate=$3 archive=${4:-$work/$archive_name}
    [[ $digest =~ ^[a-f0-9]{64}$ && $candidate =~ ^sha256:[a-f0-9]{64}$ ]] || fail "Invalid archive or image ID."
    [[ $archive == /* && -f $archive && $(realpath -- "$archive") == "$archive"
       && $(sha "$archive") == "$digest" ]] || fail "Missing archive or digest mismatch."
    if [[ $action != verify ]]; then
        [[ ! -e $backup && ! -L $backup ]] || fail "The 2.1.10 backup path already exists. Do not reuse it."
        phase=LIVE_PREFLIGHT
        check_old
        host no_nested_mounts "$project"
    fi
fi

case "$action" in
    preflight)
        [[ ! -e $work/ready && ! -L $work/ready ]] || fail "Preflight already exists in this transport directory."
        phase=STAGING
        space "$work" "$(size "$project")"
        stage=$(mktemp -d "$work/preflight.XXXXXXXX")
        [[ $(stat -c '%d' -- "$stage") == "$(stat -c '%d' -- "$project")" \
           && $(stat -c '%d' -- "$stage") == "$(stat -c '%d' -- "$base")" ]] \
            || fail "Staging and the live project must be on the same filesystem."
        release=$stage/release prepared=$stage/project
        install -d -m 755 -- "$release"
        cp --reflink=auto -- "$archive" "$stage/candidate.tar.gz"
        [[ $(sha "$stage/candidate.tar.gz") == "$digest" ]] || fail "Archive changed during staging."
        host unpack "$stage/candidate.tar.gz" "$release"
        old_tree=$(tree "$project")
        cp -a --reflink=auto -- "$project" "$prepared" || fail "Could not clone the live project for staging."
        [[ $(tree "$prepared") == "$old_tree" && $(tree "$project") == "$old_tree" ]] \
            || fail "The live project changed during staging."
        host prepare "$project" "$release" "$prepared"
        check_image
        space "$base" "$(( $(size "$project") + $(size "$volume") + 268435456 ))"
        release_tree=$(tree "$release")
        prepared_tree=$(tree "$prepared")
        printf '%s\n' "$digest" "$candidate" "$previous" "$stage" "$old_tree" \
            "$release_tree" "$prepared_tree" > "$stage/ready"
        ln -- "$stage/ready" "$work/ready"
        printf 'PREFLIGHT_VERIFIED %s\n' "$stage"
        ;;
    upgrade)
        phase=RECHECK_PREPARED_UPGRADE
        load_stage
        [[ ${ready[2]} == "$previous" && $(tree "$project") == "${ready[4]}" ]] \
            || fail "Production or the candidate changed since preflight."
        [[ $(tree "$prepared") == "${ready[6]}" ]] || fail "The prepared project changed."
        host compare_compose "$project" "$prepared"
        check_image
        check_schedule_idle || fail "A scheduled task is near or cannot be verified. Delay this upgrade."
        space "$base" "$(( $(size "$project") + $(size "$volume") + 268435456 ))"
        mkdir -m 700 -- "$backup"
        mark SOURCE_BACKUP
        atomic_line "$backup/image-id" "$previous"
        atomic_line "$backup/candidate-image-id" "$candidate"
        atomic_line "$backup/source-tree-id" "${ready[4]}"
        if docker image inspect "$old_tag" >/dev/null 2>&1; then
            [[ $(image_id "$old_tag") == "$previous" ]] || fail "Rollback image tag is occupied."
        else
            docker tag "$previous" "$old_tag"
        fi
        backup_tree "$project" "$backup/source.tar.gz"
        [[ $(tree "$project") == "${ready[4]}" ]] || fail "Production source changed during backup."
        install -d -m 700 -o 10001 -g 10001 -- "$backup/audit" "$backup/audit-tmp"
        check_old
        [[ $previous == "${ready[2]}" ]] || fail "Production image changed during backup."
        if ! check_schedule_idle; then
            deferred=$(mktemp -d "$work/deferred.XXXXXXXX")
            mv -T -- "$backup" "$deferred/backup"
            fail "Schedule became busy or uncertain before stopping; the source backup was retained in $deferred."
        fi
        mark STOPPING
        stop_cleanly
        mark DATA_BACKUP
        volume_size=$(size "$volume")
        atomic_line "$backup/volume-size" "$volume_size"
        backup_tree "$volume" "$backup/data.tar.gz"
        host writers "$volume" "$volume_name"
        mark COLD_SNAPSHOT
        check_update_idle candidate_run -i --mount "type=volume,src=$volume_name,dst=/data,readonly" "$candidate"
        audit snapshot "$prepared/catalog"
        host writers "$volume" "$volume_name"
        mark OFFLINE_CHANGES
        audit apply "$prepared/catalog"
        host writers "$volume" "$volume_name"
        mark SOURCE_SWITCH
        [[ $(tree "$project") == "${ready[4]}" ]] || fail "Production source changed during the offline upgrade."
        host swap "$project" "$prepared" "$backup/project-before"
        docker tag "$candidate" taskdock:local
        mark STARTING
        start_and_check new 2.1.10
        finish_upgrade
        ;;
    verify)
        phase=RESUME_LIVE_CHECK
        [[ -d $backup && ! -L $backup && $(stat -c '%u:%a' -- "$backup") == 0:700
           && -f $backup/phase && ! -L $backup/phase ]] || fail "Missing protected backup or phase."
        case "$(< "$backup/phase")" in
            STARTING|LIVE_VERIFICATION) ;;
            *) fail "Only resume checks after the new container was started." ;;
        esac
        load_stage
        previous=${ready[2]}
        [[ $previous =~ ^sha256:[a-f0-9]{64}$ && $previous != "$candidate"
           && $(< "$backup/image-id") == "$previous" && $(< "$backup/candidate-image-id") == "$candidate"
           && $(< "$backup/source-tree-id") == "${ready[4]}"
           && $(image_id "$old_tag") == "$previous" ]] || fail "Backup does not match this preflight."
        valid_backup "$backup/source.tar.gz"
        valid_backup "$backup/data.tar.gz"
        check_volume
        host no_nested_mounts "$project"
        [[ $(tree "$project") == "${ready[6]}" && $(inspect '{{.Image}}') == "$candidate"
           && $(image_id taskdock:local) == "$candidate" ]] || fail "Production does not match the prepared release."
        check_live new 2.1.10
        finish_upgrade
        ;;
    rollback)
        [[ $# == 2 && $2 == "$backup" && -d $backup && ! -L $backup && $(stat -c '%u:%a' -- "$backup") == 0:700 ]] \
            || fail "Specify the exact protected 2.1.10 backup path."
        phase=ROLLBACK_PREFLIGHT
        check_volume
        [[ -f $backup/phase && ! -L $backup/phase ]] || fail "Missing deployment phase; leave the volume unchanged."
        cold_phase=$(cat "$backup/phase")
        case "$cold_phase" in
            STOPPING|DATA_BACKUP|COLD_SNAPSHOT) unchanged_volume=true ;;
            OFFLINE_CHANGES|SOURCE_SWITCH|STARTING|LIVE_VERIFICATION|UPGRADE_VERIFIED|\
            ROLLBACK_STOPPING|ROLLBACK_SAVING_NEW_DATA|ROLLBACK_RESTORING) unchanged_volume=false ;;
            ROLLBACK_STARTING) fail "The restored instance may already have new writes. Verify it without restoring again." ;;
            SOURCE_BACKUP) fail "The deployment did not reach the stop stage; leave the original instance unchanged." ;;
            ROLLBACK_VERIFIED) fail "This upgrade was already rolled back." ;;
            *) fail "Unknown deployment phase; leave the volume unchanged." ;;
        esac
        valid_backup "$backup/source.tar.gz"
        previous=$(cat "$backup/image-id")
        candidate=$(cat "$backup/candidate-image-id")
        [[ $previous =~ ^sha256:[a-f0-9]{64}$ && $candidate =~ ^sha256:[a-f0-9]{64}$
           && $(image_id "$old_tag") == "$previous" ]] || fail "Original rollback image not available."
        if docker container inspect --format '{{.Id}}' taskdock >/dev/null 2>&1; then
            active=$(inspect '{{.Image}}')
            case "$active" in
                "$previous") check_container old ;;
                "$candidate") check_container new ;;
                *) fail "Existing container is not from this deployment." ;;
            esac
        else
            active=absent
        fi
        original=$backup/project-before
        [[ -e $original || -L $original ]] || original=$project
        host no_nested_mounts "$original"
        [[ $(tree "$original") == "$(cat "$backup/source-tree-id")" ]] || fail "Original project has changed."
        compare_tree "$original" "$backup/source.tar.gz"
        # Before OFFLINE_CHANGES no deployment writes touched the volume, even if its archive is incomplete.
        if [[ $unchanged_volume == true ]]; then
            [[ ( $active == "$previous" || $active == absent ) && $original == "$project"
               && $(image_id taskdock:local) == "$previous" ]] || fail "The original project/image is no longer active."
            phase=RESTARTING_ORIGINAL
            if [[ $active == absent ]]; then host writers "$volume" "$volume_name"; else ensure_stopped; fi
            start_and_check old 2.1.9
            [[ $(inspect '{{.Image}}') == "$previous" ]] || fail "Restored image differs from the original."
            mark ROLLBACK_VERIFIED
            printf 'ORIGINAL_RESTARTED; no deployment writes occurred.\n'
            exit 0
        fi
        valid_backup "$backup/data.tar.gz"
        volume_size=$(cat "$backup/volume-size")
        [[ $volume_size =~ ^[0-9]{1,16}$ ]] || fail "Missing original volume size."
        # Prepare and compare the restored copy before the service is stopped.
        rescue=$(mktemp -d "$backup/before-rollback.XXXXXXXX")
        printf '%s\n' "$active" > "$rescue/image-id"
        hold=$(mktemp -d "${volume%/*}/.taskdock-rollback.XXXXXXXX")
        printf '%s\n' "$hold" > "$rescue/volume-staging-path"
        space "$hold" "$volume_size"
        space "$rescue" "$(( $(size "$volume") + $(size "$original") ))"
        mkdir -m 700 -- "$hold/restored"
        tar --acls --xattrs --xattrs-include='*' --numeric-owner --same-owner --same-permissions \
            --delay-directory-restore -C "$hold/restored" -xzf "$backup/data.tar.gz" >/dev/null 2>&1 \
            || fail "Could not prepare the original volume in isolation."
        compare_tree "$hold/restored" "$backup/data.tar.gz"
        if [[ -d $project ]]; then
            host no_nested_mounts "$project"
            backup_tree "$project" "$rescue/source.tar.gz"
        fi
        mark ROLLBACK_STOPPING
        if [[ $active == absent ]]; then
            host writers "$volume" "$volume_name"
        elif [[ -d $project ]]; then
            ensure_stopped
        else
            [[ $(inspect '{{.State.Running}}|{{.State.Restarting}}') == 'false|false' ]] \
                || fail "Container is running with a missing project directory."
            host writers "$volume" "$volume_name"
        fi
        mark ROLLBACK_SAVING_NEW_DATA
        backup_tree "$volume" "$rescue/data.tar.gz"
        host writers "$volume" "$volume_name"
        if [[ -d $project ]]; then compare_tree "$project" "$rescue/source.tar.gz"; fi
        mark ROLLBACK_RESTORING
        host swap "$volume" "$hold/restored" "$hold/after-upgrade"
        compare_tree "$volume" "$backup/data.tar.gz"
        if [[ $original != "$project" ]]; then
            host swap "$project" "$original" "$rescue/project-after"
        fi
        docker tag "$previous" taskdock:local
        mark ROLLBACK_STARTING
        start_and_check old 2.1.9
        [[ $(inspect '{{.Image}}') == "$previous" ]] || fail "Restored image differs from the original."
        mark ROLLBACK_VERIFIED
        printf 'ROLLBACK_VERIFIED; upgrade-era data retained in %s and %s\n' "$rescue" "$hold"
        ;;
    *) fail "Use preflight, upgrade, verify, or explicit rollback; see the script header." ;;
esac
