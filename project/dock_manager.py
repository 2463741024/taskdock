import json
import re
import threading
import time
import uuid
import weakref
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from dependency_sources import defaults as dependency_defaults, validate as validate_dependencies
from installation_tasks import safe_log

from module_runtime import (ModuleError, REPOSITORY, FRAMEWORK_VERSION, check_framework,
                            check_dependency_graph, check_dependency_versions, version_tuple)

DEFAULTS = dict(theme="system", restore=True, check=True, startup_check=True, auto=False,
                interval=60, guard=10, policies={})
REMOTE_SOURCE = re.compile(r"(?:github|gh-[a-f0-9]{12})")
DELAY_INTERVALS = (60, 300, 900, 3600)


class UpdateCancelled(ModuleError):
    pass


def candidate_key(candidate):
    return tuple(candidate.get(key) for key in ("id", "source", "version", "sha256"))


@dataclass(frozen=True)
class StopConfirmation:
    ident: str
    expires: float
    binding: tuple
    affected: tuple
    origin: str | None
    snapshot: tuple
    installed_digest: str
    participants: dict

    def check_live(self, hub):
        for key, reference in self.participants.items():
            if (key not in hub.active or hub.active[key] is not reference() or key in hub.stopping
                    or hub.calls.get(key) or hub.requests.get(key)):
                raise ModuleError("模块状态已变化，请重新确认停机更新")


def validate_source_id(ident, *, builtin=()):
    if not isinstance(ident, str) or (ident not in builtin and not REMOTE_SOURCE.fullmatch(ident)):
        raise ModuleError("插件源 ID 无效")


class DockManager:
    def __init__(self, hub):
        self.hub = hub
        self.remote = {}
        self.stop_event = threading.Event()
        self.thread = None
        self.update_lock = threading.Lock()
        self.updating = False
        self.committing = None
        self.claims = {}
        self.stop_confirmations = {}
        self.refresh_lock = threading.Lock()
        self.refreshing = False
        with closing(hub.db()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS dock_config (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS dock_sources (id TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS dock_origins (id TEXT PRIMARY KEY, source TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS dock_events (
                    id INTEGER PRIMARY KEY, at INTEGER NOT NULL, module TEXT, status TEXT, detail TEXT);
                CREATE TABLE IF NOT EXISTS dock_pending (
                    id TEXT PRIMARY KEY, value TEXT NOT NULL, reason TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS dock_update_recovery (
                    id TEXT PRIMARY KEY, manifest TEXT NOT NULL, digest TEXT NOT NULL,
                    running INTEGER NOT NULL, source TEXT);
                CREATE TABLE IF NOT EXISTS dock_update_backoff (
                    id TEXT PRIMARY KEY, digest TEXT NOT NULL, failures INTEGER NOT NULL,
                    retry_at REAL NOT NULL, reason TEXT NOT NULL);
            """)
            recovered = self._restore_update(db)
            # Older queues have neither a generation nor a machine-readable reason.
            for name, value, reason in db.execute("SELECT id,value,reason FROM dock_pending").fetchall():
                item = json.loads(value)
                if not item.get("generation"):
                    missing = "保护接口" in reason
                    item.update(generation=uuid.uuid4().hex, next_retry_at=None if missing else 0,
                                reason_code="missing_update_guard" if missing else "legacy")
                    if missing:
                        item["paused"] = True
                    db.execute("UPDATE dock_pending SET value=? WHERE id=?", (json.dumps(item), name))
            db.execute("DELETE FROM dock_origins WHERE id NOT IN (SELECT id FROM modules)")
            if not db.execute("SELECT 1 FROM dock_config WHERE key='sources_initialized'").fetchone():
                db.execute("INSERT OR IGNORE INTO dock_sources VALUES ('github', ?)", (json.dumps(dict(
                    name="官方 GitHub", repository=REPOSITORY, branch="main", enabled=True)),))
                db.execute("INSERT INTO dock_config VALUES ('sources_initialized', 'true')")
        self.source_last_ok = self.get_value("source_last_ok", {})
        hub.manager = self
        if recovered:
            self.event("framework", "已回退", "已恢复中断更新前的插件版本和启用状态：" + "、".join(recovered))
        self.migrate_origins()

    @staticmethod
    def _restore_update(db):
        saved = db.execute("SELECT id, manifest, digest, running, source FROM dock_update_recovery ORDER BY id").fetchall()
        for name, manifest, digest, running, source in saved:
            db.execute("UPDATE modules SET manifest=?, digest=?, running=? WHERE id=?",
                       (manifest, digest, running, name))
            if source is None:
                db.execute("DELETE FROM dock_origins WHERE id=?", (name,))
            else:
                db.execute("INSERT OR REPLACE INTO dock_origins VALUES (?, ?)", (name, source))
        if saved:
            db.execute("DELETE FROM dock_update_recovery")
        return [row[0] for row in saved]

    def migrate_origins(self):
        with self.hub.operations:
            self._migrate_origins()

    def _migrate_origins(self):
        origins = self.origins()
        pinned = set(self.get_value("explicit_local_origins", []))
        with self.hub.lock:
            public = {row["id"] for row in self.hub.remote.values() if not row.get("retired")}
        if public and not self.github_enabled():
            public.clear()
        for name, meta in self.hub.installed().items():
            if name in pinned:
                continue
            if name in origins:
                if origins[name] == "local" and name in public:
                    self.remember_origin(name, "github")
                continue
            matches = {row["source"] for row in self.hub.catalog()
                       if row["id"] == name and row["sha256"] == meta["sha256"]
                       and row["source"] != "cache"}
            if matches:
                self.remember_origin(name, "github" if "github" in matches else
                                     "github" if "bundled" in matches else sorted(matches)[0])

    def select_origin(self, name, source):
        validate_source_id(source, builtin=("local",))
        with self.hub.operations:
            self.hub.check_recovery(name)
            if name not in self.hub.installed():
                raise ModuleError("模块尚未安装")
            if source not in {row["id"] for row in self.sources()} | {"local"}:
                raise ModuleError("插件源不存在")
            with closing(self.hub.db()) as db, db:
                db.execute("INSERT OR REPLACE INTO dock_origins VALUES (?, ?)", (name, source))
                self.set_local_pin(db, name, source == "local")
            self.cancel_pending(name)

    @staticmethod
    def set_local_pin(db, name, pinned):
        row = db.execute("SELECT value FROM dock_config WHERE key='explicit_local_origins'").fetchone()
        names = set(json.loads(row[0])) if row else set()
        if (name in names) == pinned:
            return
        if pinned:
            names.add(name)
        else:
            names.discard(name)
        db.execute("INSERT OR REPLACE INTO dock_config VALUES ('explicit_local_origins', ?)",
                   (json.dumps(sorted(names)),))

    def resolve_candidate(self, payload):
        validate_source_id(payload.get("source"), builtin=("local", "bundled", "cache"))
        self.hub.require_package_source(payload["source"])
        matches = [row for row in self.hub.catalog()
                   if all(row.get(key) == payload.get(key) for key in ("id", "source", "version"))
                   and (payload.get("sha256") is None or row["sha256"] == payload["sha256"])]
        if len(matches) != 1:
            raise ModuleError("版本信息已变化，请重新选择版本")
        return dict(matches[0])

    def cancel_pending(self, name):
        if not isinstance(name, str):
            raise ModuleError("未指定模块")
        with self.update_lock, closing(self.hub.db()) as db, db:
            if self.committing == name:
                raise ModuleError("更新已开始提交，无法取消")
            pending = self._pending(db, name)
            claimed = self.claims.pop(name, None)
            if pending or claimed:
                # Do not immediately rediscover a cancelled version via automatic policy.
                db.execute("INSERT OR REPLACE INTO dock_config VALUES (?,?)",
                           ("cancelled_update:" + name, json.dumps(candidate_key(claimed or pending))))
            self.stop_confirmations.pop(name, None)
            db.execute("DELETE FROM dock_pending WHERE id=?", (name,))

    def get_value(self, key, default=None):
        with closing(self.hub.db()) as db:
            row = db.execute("SELECT value FROM dock_config WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_value(self, key, value):
        with closing(self.hub.db()) as db, db:
            db.execute("INSERT OR REPLACE INTO dock_config VALUES (?, ?)", (key, json.dumps(value)))

    def settings(self):
        return {**DEFAULTS, **self.get_value("settings", {})}

    def dependency_settings(self):
        try:
            return validate_dependencies(self.get_value("dependencies", dependency_defaults()))
        except (ValueError, TypeError):
            raise ModuleError("依赖源配置损坏，请在设置中重新保存。原配置已保留。") from None

    def save_dependencies(self, payload):
        try:
            value = validate_dependencies(payload)
        except ValueError as exc:
            raise ModuleError(str(exc)) from None
        self.set_value("dependencies", value)
        return value

    def save_settings(self, payload):
        if not isinstance(payload, dict) or payload.keys() - DEFAULTS.keys():
            raise ModuleError("设置字段无效")
        value = {**self.settings(), **payload}
        if value["theme"] not in ("light", "dark", "system"):
            raise ModuleError("主题无效")
        if any(type(value[key]) is not bool for key in ("restore", "check", "startup_check", "auto")):
            raise ModuleError("设置开关无效")
        for key, low, high in (("interval", 5, 1440), ("guard", 1, 120)):
            if type(value[key]) is not int or not low <= value[key] <= high:
                raise ModuleError("更新间隔或保护窗口无效")
        policies = value["policies"]
        if (not isinstance(policies, dict) or len(policies) > 100
                or any(not isinstance(key, str) or policy not in ("inherit", "notify", "auto", "fixed")
                       for key, policy in policies.items())):
            raise ModuleError("模块更新策略无效")
        if value["auto"]:
            value["check"] = True
        self.set_value("settings", value)
        return value

    def source(self, ident, private=False):
        validate_source_id(ident)
        with closing(self.hub.db()) as db:
            row = db.execute("SELECT value FROM dock_sources WHERE id=?", (ident,)).fetchone()
        if row is None:
            raise ModuleError("插件源不存在")
        return self._source_info(ident, row[0], private)

    def _source_info(self, ident, raw, private=False):
        value = json.loads(raw)
        encrypted = value.pop("credential", "")
        value.update(id=ident, has_token=bool(encrypted) or (ident == "github" and self.hub.token_file.exists()))
        if private:
            value["token"] = self.hub.cipher.decrypt(encrypted.encode()).decode() if encrypted else ""
        return value

    def sources(self):
        with closing(self.hub.db()) as db:
            rows = db.execute("SELECT id,value FROM dock_sources ORDER BY id").fetchall()
        return [self._source_info(ident, raw) for ident, raw in rows]

    def github_enabled(self):
        return any(row["id"] == "github" and row["enabled"] for row in self.sources())

    def source_status(self):
        rows = self.sources()
        last_check = self.get_value("last_check")
        with self.hub.lock:
            sources = []
            for row in rows:
                ident = row["id"]
                error = self.hub.catalog_errors.get(ident)
                sources.append(dict(id=ident, name=row["name"], repository=row["repository"],
                                    branch=row["branch"], enabled=row["enabled"],
                                    last_ok_at=self.source_last_ok.get(ident), error=error,
                                    degraded=row["enabled"] and bool(error)))
        return dict(default_repository=REPOSITORY, last_check=last_check, sources=sources)

    def record_source_success(self, ident, rows=None):
        # Serialize the whole read/modify/write with source changes, not with status readers.
        with self.hub.operations:
            with self.hub.lock:
                times = {**self.source_last_ok, ident: int(time.time())}
            self.set_value("source_last_ok", times)
            with self.hub.lock:
                self.source_last_ok = times
                self.hub.catalog_errors.pop(ident, None)
                if rows is not None:
                    if ident == "github":
                        self.hub.remote = rows
                    else:
                        self.remote[ident] = rows

    def _forget_source_success(self, db, ident):
        if ident in self.source_last_ok:
            times = self.source_last_ok.copy()
            del times[ident]
            db.execute("INSERT OR REPLACE INTO dock_config VALUES ('source_last_ok', ?)", (json.dumps(times),))
            self.source_last_ok = times

    def save_source(self, value):
        if not isinstance(value, dict):
            raise ModuleError("插件源格式无效")
        if "id" in value and value["id"] != "":
            ident = value["id"]
            previous = self.source(ident, private=True)
        else:
            ident, previous = "gh-" + uuid.uuid4().hex[:12], {}
        repository = value.get("repository", "")
        branch = value.get("branch", "main")
        name = value.get("name", "")
        enabled = value.get("enabled", True)
        if (not isinstance(repository, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
                or any(part in (".", "..") for part in repository.split("/"))
                or not isinstance(branch, str) or not re.fullmatch(r"[A-Za-z0-9_./-]{1,100}", branch)
                or not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 or type(enabled) is not bool):
            raise ModuleError("请核对来源名称、仓库和分支")
        if previous and repository != previous["repository"]:
            raise ModuleError("已有来源不能更换仓库，请添加新来源后明确切换模块来源")
        token = value.get("token", "")
        if not isinstance(token, str) or (token and not re.fullmatch(r"[A-Za-z0-9_]{1,512}", token)):
            raise ModuleError("凭据格式无效")
        token = token or previous.get("token", "")
        if value.get("clear_token") is True:
            token = ""
        stored = dict(name=name.strip(), repository=repository, branch=branch, enabled=enabled,
                      credential=self.hub.cipher.encrypt(token.encode()).decode() if token else "")
        with self.hub.operations, self.hub.lock, closing(self.hub.db()) as db, db:
            db.execute("INSERT OR REPLACE INTO dock_sources VALUES (?, ?)", (ident, json.dumps(stored)))
            if previous.get("branch") != branch:
                self._forget_source_success(db, ident)
            self.remote.pop(ident, None)
            self.hub.catalog_errors.pop(ident, None)
            if ident == "github":
                self.hub.remote = {}
                if value.get("clear_token") is True:
                    self.hub.token_file.unlink(missing_ok=True)
        return self.source(ident)

    def remove_source(self, ident):
        self.source(ident)
        with self.hub.operations, self.hub.lock, closing(self.hub.db()) as db, db:
            if ident in self.origins().values():
                raise ModuleError("此来源仍被已安装模块使用，请先更换模块来源或停用该来源")
            db.execute("DELETE FROM dock_sources WHERE id=?", (ident,))
            self._forget_source_success(db, ident)
            self.remote.pop(ident, None)
            self.hub.catalog_errors.pop(ident, None)
            if ident == "github":
                self.hub.remote = {}
                self.hub.token_file.unlink(missing_ok=True)

    def remember_origin(self, name, source):
        with closing(self.hub.db()) as db, db:
            db.execute("INSERT OR REPLACE INTO dock_origins VALUES (?, ?)", (name, source))

    def origins(self):
        with closing(self.hub.db()) as db:
            return dict(db.execute("SELECT id, source FROM dock_origins"))

    def event(self, name, status, detail):
        with closing(self.hub.db()) as db, db:
            self._event(db, name, status, detail)

    @staticmethod
    def _event(db, name, status, detail):
        db.execute("INSERT INTO dock_events(at,module,status,detail) VALUES (?,?,?,?)",
                   (int(time.time()), name, status, detail))
        db.execute("DELETE FROM dock_events WHERE id < (SELECT MAX(id)-500 FROM dock_events)")

    def events(self):
        with closing(self.hub.db()) as db:
            return [dict(at=at, module=name, status=status, detail=detail) for at, name, status, detail in
                    db.execute("SELECT at,module,status,detail FROM dock_events ORDER BY id DESC LIMIT 100")]

    def bootstrap(self):
        if self.get_value("initialized"):
            return
        if self.hub.installed():
            self.set_value("initialized", True)
            return
        candidates = [row for row in self.hub.catalog() if row["id"] == "automation-workspace"
                      and row["source"] in ("bundled", "local") and not row.get("retired")]
        if not candidates:
            self.event("automation-workspace", "失败", "首次安装缺少随附控制台安装包")
            return
        for selected in sorted(candidates, key=lambda row: (version_tuple(row["version"]),
                               row["source"] == "bundled"), reverse=True):
            name = selected["id"]
            try:
                self.hub.install(selected["source"], name, selected["version"], selected["sha256"])
                self.hub.change(name, "start")
            except Exception as exc:
                detail = safe_log(exc) if isinstance(exc, ModuleError) else type(exc).__name__
                self.event(name, "失败", f"首次安装 {selected['source']} / {selected['version']}：{detail}")
                with self.hub.operations:
                    try:
                        self.hub.deactivate(name)
                    except ModuleError:
                        self.hub.record_error(name, "首次安装失败且实例尚未停止，请从插件管理停止后处理")
                        self.event(name, "需要处理", "首次安装失败且实例尚未停止，已取消回退")
                        return
                with closing(self.hub.db()) as db, db:
                    db.execute("DELETE FROM modules WHERE id=?", (name,))
                    db.execute("DELETE FROM dock_origins WHERE id=?", (name,))
                continue
            self.remember_origin(name, "github")
            self.set_value("initialized", True)
            self.event(name, "成功", "首次部署已自动安装并启动控制台")
            return
        self.hub.record_error("automation-workspace", "首次安装未完成，请从插件管理安装可用版本")

    def compatibility_check(self):
        installed = self.hub.installed()
        disabled = {}
        for name, meta in installed.items():
            try:
                check_framework(meta)
                if any(dep not in installed for dep in meta["requires"]):
                    raise ModuleError("依赖缺失，请安装或升级依赖插件")
                check_dependency_versions(meta, installed)
            except ModuleError as exc:
                disabled[name] = str(exc)
        while True:
            dependents = {name: "依赖插件不兼容或已禁用，请升级依赖后重新启用"
                          for name, meta in installed.items() if name not in disabled
                          and any(dep in disabled for dep in meta["requires"])}
            if not dependents:
                break
            disabled.update(dependents)
        with closing(self.hub.db()) as db, db:
            for name, reason in disabled.items():
                db.execute("UPDATE modules SET running=0 WHERE id=?", (name,))
                self.hub.record_error(name, reason)
        for name, reason in disabled.items():
            self.event(name, "已禁用", reason)
        return disabled

    def plan(self, name, action):
        if action not in ("start", "stop"):
            raise ModuleError("仅支持预览启停操作")
        installed = self.hub.installed()
        if name not in installed:
            raise ModuleError("模块尚未安装")
        ordered, visiting = [], set()
        def visit(key):
            if key in ordered:
                return
            if key in visiting:
                raise ModuleError("模块存在循环依赖")
            if key not in installed:
                raise ModuleError("请先安装依赖 " + key)
            visiting.add(key)
            if action == "start":
                check_dependency_versions(installed[key], installed)
                for dep in installed[key]["requires"]:
                    if self.hub.running_addon(dep) is None:
                        visit(dep)
            else:
                for dep, meta in installed.items():
                    if key in meta["requires"] and dep in self.hub.active:
                        visit(dep)
            visiting.remove(key)
            if action == "stop" or self.hub.running_addon(key) is None:
                ordered.append(key)
        try:
            visit(name)
        except KeyError as exc:
            raise ModuleError("缺少必需依赖 " + str(exc)) from None
        return [dict(id=key, title=installed[key]["title"], version=installed[key]["version"],
                     sha256=installed[key]["sha256"])
                for key in ordered]

    def change_group(self, name, action, expected):
        with self.hub.operations:
            plan = self.plan(name, action)
            if plan != expected:
                raise ModuleError("模块状态或版本已变化，请重新确认影响范围")
            started = []
            for item in plan:
                try:
                    self.hub.change(item["id"], action)
                    started.append(item["id"])
                    self.event(item["id"], "成功", "联动" + ("启动" if action == "start" else "停止"))
                except Exception as exc:
                    if action == "start":
                        for key in reversed(started):
                            try:
                                self.hub.change(key, "stop")
                            except ModuleError:
                                self.event(key, "需要处理", "启动失败后未能恢复停止状态")
                    self.event(item["id"], "失败", str(exc) if isinstance(exc, ModuleError) else "模块操作异常")
                    raise

    def refresh(self):
        with self.refresh_lock:
            if self.refreshing:
                return
            self.refreshing = True
        try:
            self._refresh()
        finally:
            with self.refresh_lock:
                self.refreshing = False

    def _refresh(self):
        self.hub.refresh_local()
        for source in self.sources():
            if self.stop_event.is_set():
                return
            if not source["enabled"]:
                continue
            ident = source["id"]
            error = None
            try:
                rows = self.hub.read_remote_catalog(ident)
            except ModuleError as exc:
                error = str(exc) or "GitHub 目录读取失败"
            with self.hub.operations:
                try:
                    if self.source(ident) != source:
                        continue
                except ModuleError:
                    continue
                if error:
                    with self.hub.lock:
                        self.hub.catalog_errors[ident] = error
                    continue
                self.record_source_success(ident, rows)
        self.set_value("last_check", int(time.time()))
        self.migrate_origins()

    def updates(self, catalog=None):
        origins = self.origins()
        # Retain the last catalog for manual selection, not automatic update discovery.
        sources = self.sources()
        with self.hub.lock:
            enabled = {row["id"] for row in sources if row["enabled"] and not self.hub.catalog_errors.get(row["id"])}
        enabled.update(("local", "bundled"))
        result = []
        for name, meta in self.hub.installed().items():
            origin = origins.get(name)
            if origin is None:
                # Old installations have no trustworthy origin record. Require explicit selection.
                continue
            if catalog is None:
                catalog = self.hub.catalog()
            candidates = [row for row in catalog if row["id"] == name and row["source"] == origin
                          and row["source"] in enabled and not row.get("retired")
                          and version_tuple(row["version"]) > version_tuple(meta["version"])]
            if candidates:
                result.append(max(candidates, key=lambda row: version_tuple(row["version"])))
        return result

    def pending(self):
        with closing(self.hub.db()) as db:
            return [dict(json.loads(value), reason=reason) for value, reason in
                    db.execute("SELECT value,reason FROM dock_pending ORDER BY id")]

    @staticmethod
    def _pending(db, name):
        row = db.execute("SELECT value,reason FROM dock_pending WHERE id=?", (name,)).fetchone()
        return dict(json.loads(row[0]), reason=row[1]) if row else {}

    def _check_claim(self, db, claim):
        name = claim["id"]
        pending = self._pending(db, name)
        if self.claims.get(name) is not claim or pending.get("generation") != claim["generation"]:
            raise UpdateCancelled("更新请求已取消或已被替换")
        return pending

    def _claim(self, candidate, pending):
        claim = dict(candidate, generation=pending.get("generation"))
        self.claims[candidate["id"]] = claim
        return claim

    def _check_active(self, claim):
        with self.update_lock:
            if self.claims.get(claim["id"]) is not claim:
                raise UpdateCancelled("更新请求已取消或已被替换")
        self.hub.installations.check_cancelled()

    def queue_update(self, candidate, reason):
        name = candidate["id"]
        with self.update_lock, closing(self.hub.db()) as db, db:
            item = {k: v for k, v in candidate.items() if k not in ("paused", "reason", "delay_count")}
            item.update(generation=uuid.uuid4().hex, reason_code="queued", next_retry_at=0)
            db.execute("INSERT OR REPLACE INTO dock_pending VALUES (?,?,?)",
                       (name, json.dumps(item), reason))
            self.stop_confirmations.pop(name, None)
            self.claims.pop(name, None)

    def pause_manual_update(self, candidate, reason, claim):
        with self.update_lock, closing(self.hub.db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            pending = self._pending(db, candidate["id"])
            if (pending.get("manual") and pending["generation"] == claim["generation"]
                    and candidate_key(pending) == candidate_key(candidate)):
                pending.pop("reason")
                db.execute("UPDATE dock_pending SET value=?,reason=? WHERE id=?",
                           (json.dumps(dict(pending, paused=True, reason_code="failed", next_retry_at=None)),
                            "更新失败，已暂停：" + reason, candidate["id"]))

    def update_protection(self, candidate, automatic):
        name = candidate["id"]
        installed = self.hub.installed()
        current = installed.get(name)
        if current is None:
            raise ModuleError("模块尚未安装")
        if candidate["sha256"] == current["sha256"]:
            return current, [], [], None, ""
        check_framework(candidate)
        settings = self.settings()
        if automatic:
            if settings["policies"].get(name) == "fixed":
                raise ModuleError("模块已固定版本")
            if candidate["source"] != self.origins().get(name):
                raise ModuleError("自动更新不得切换插件来源")
            if version_tuple(candidate["version"]) <= version_tuple(current["version"]):
                raise ModuleError("自动更新不执行降级")
        graph = {**installed, name: candidate}
        check_dependency_graph(graph, [name, *(key for key, item in installed.items() if name in item["requires"])])
        running = [item["id"] for item in self.plan(name, "stop") if item["id"] in self.hub.active]
        affected = set(running)
        active = self.hub.active
        # Resolve optional providers on every protection check, including the pre-stop recheck.
        targets = affected | {f"capability:{cap}" for key in running for cap in active[key].capabilities}
        guards = [(key, addon) for key, addon in active.items()
                  if key in affected or targets.intersection(addon.update_guard_targets)]
        reason = ""
        if any(key in self.hub.stopping for key in {*running, *(key for key, _ in guards)}):
            reason = "模块仍在停止，请先完成停止"
        elif any(self.hub.calls.get(key) or self.hub.requests.get(key) for key, _ in guards):
            reason = "仍有业务调用或页面请求正在运行"
        participants = [(key, id(self.hub.active[key])) for key in running]
        participants.extend((key, id(addon), bool(addon.update_guard)) for key, addon in guards)
        return current, running, guards, (settings["guard"], participants), reason

    def delay_update(self, candidate, reason, claim, code="busy", prompt=None):
        name = candidate["id"]
        paused = code == "missing_update_guard"
        if paused:
            reason = "等待人工处理：" + reason
        with self.update_lock, closing(self.hub.db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = self._check_claim(db, claim)
            self.hub.installations.check_cancelled()
            same = candidate_key(previous) == candidate_key(candidate) and previous.get("reason_code") == code
            count = min(previous.get("delay_count", 0) + 1 if same else 1, len(DELAY_INTERVALS))
            retry = None if paused else time.time() + DELAY_INTERVALS[count - 1]
            item = dict(candidate, generation=uuid.uuid4().hex, paused=paused,
                        reason_code=code, delay_count=count, next_retry_at=retry)
            db.execute("INSERT OR REPLACE INTO dock_pending VALUES (?,?,?)", (name, json.dumps(item), reason))
            if not same or previous["reason"] != reason:
                self._event(db, name, "已延迟", reason)
            if prompt:
                self.stop_confirmations[name] = prompt
        return dict(delayed=True, reason=reason, reason_code=code)

    @contextmanager
    def reserve_update(self, candidate, claim):
        name = candidate["id"]
        with self.update_lock:
            # All updates share one recovery journal.
            if self.hub.recovery_required:
                raise ModuleError("上次更新回退未完成，请重启 TaskDock 恢复后再更新")
            if self.updating:
                raise ModuleError("已有插件正在更新，请稍后重试")
            with closing(self.hub.db()) as db:
                if claim is None:
                    claim = self._claim(candidate, self._pending(db, name))
                else:
                    self._check_claim(db, claim)
            self.updating = True
        try:
            yield claim
        finally:
            with self.update_lock:
                self.updating = False
                self.committing = None
                if self.claims.get(name) is claim:
                    del self.claims[name]

    def update(self, candidate, automatic=False, *, confirmation=None, interactive=True, claim=None):
        name = candidate["id"]
        with self.reserve_update(candidate, claim) as claim, self.hub.preparation(name):
            binding = candidate_key(candidate)
            invalid = "停机更新确认已失效，请重新确认停机更新"
            with self.update_lock:
                grant = self.stop_confirmations.get(name)
                # The deadline applies to acceptance, not package preparation.
                expired = grant is not None and grant.expires <= time.monotonic()
                if grant and (expired or confirmation == grant.ident
                              or (interactive and not automatic and confirmation is None)):
                    del self.stop_confirmations[name]
            if confirmation is not None and (automatic or not interactive or not grant
                    or grant.ident != confirmation or expired or grant.binding != binding):
                raise ModuleError(invalid)
            if confirmation is None:
                grant = None

            def validate(state):
                current, running, _, snapshot, reason = state
                if grant:
                    with self.hub.lock:
                        grant.check_live(self.hub)
                    if (reason or tuple(running) != grant.affected or snapshot != grant.snapshot
                            or current["sha256"] != grant.installed_digest or self.origins().get(name) != grant.origin):
                        raise ModuleError(invalid)
                return state

            committing = False
            try:
                selected = self.hub.resolve_package(candidate["source"], name, candidate["version"],
                                                    candidate["sha256"])
                candidate = {**selected, "source": candidate["source"], "manual": not automatic}
                with self.hub.operations:
                    current, running, guards, snapshot, reason = validate(self.update_protection(candidate, automatic))
                    unguarded = [key for key, addon in guards if not addon.update_guard]
                    if unguarded and (automatic or not interactive):
                        reason = "模块未提供可靠的定时任务保护接口，请停止后更新：" + "、".join(unguarded)
                        return self.delay_update(candidate, reason, claim, "missing_update_guard")
                # A prompt still needs the other guards, but never needs the package.
                if snapshot and not reason and (not unguarded or grant):
                    self.hub.stage_package(selected, candidate["source"])
                    self._check_active(claim)
                    with self.hub.operations:
                        current, running, guards, snapshot, reason = validate(self.update_protection(candidate, automatic))
                if snapshot is None:
                    with self.hub.operations:
                        self.hub.verify_installation(current)
                        with self.update_lock, closing(self.hub.db()) as db, db:
                            db.execute("BEGIN IMMEDIATE")
                            self._check_claim(db, claim)
                            self._complete(db, claim)
                    self.clear_backoff(name)
                    return dict(delayed=False)
                # Guard callbacks may wait on a plugin; keep the lifecycle lock free.
                with ExitStack() as stack:
                    missing = []
                    code = "busy"
                    if not reason:
                        for key, addon in guards:
                            if not addon.update_guard:
                                if key in running and interactive and not automatic:
                                    missing.append(key)
                                    continue
                                reason = "模块未提供可靠的定时任务保护接口，请停止后更新：" + key
                                code = "missing_update_guard"
                            else:
                                try:
                                    reason = stack.enter_context(addon.update_guard(snapshot[0])) or ""
                                except Exception:
                                    reason = "无法核对模块任务保护，已延迟更新：" + key
                                    code = "guard_error"
                            if reason:
                                break
                    with self.hub.operations:
                        self._check_active(claim)
                        if self.hub.resolve_package(candidate["source"], name, candidate["version"],
                                                    candidate["sha256"]) != selected:
                            raise ModuleError("插件目录已变化，请刷新后重试")
                        _, _, _, latest, busy = validate(self.update_protection(candidate, automatic))
                        if latest != snapshot:
                            code, reason = "state_changed", "模块状态已变化，需重新检查任务保护"
                        elif busy:
                            code, reason = "busy", busy
                        if confirmation is not None and (reason or not missing):
                            raise ModuleError(reason or invalid)
                        if reason:
                            return self.delay_update(candidate, reason, claim, code)
                        if missing and confirmation is None:
                            ident = uuid.uuid4().hex
                            origin = self.origins().get(name)
                            prompt = StopConfirmation(
                                ident, time.monotonic() + 120, binding, tuple(running), origin, snapshot, current["sha256"],
                                {key: weakref.ref(addon) for key, addon in guards})
                            reason = ("缺少定时任务保护接口：" + "、".join(missing)
                                      + "。确认后将停止并在更新后恢复：" + "、".join(running))
                            result = self.delay_update(candidate, reason, claim, "missing_update_guard", prompt)
                            return dict(result, can_stop_update=True, affected=list(running), confirmation=ident)
                        committing = True
                        result = self._commit_update(candidate, current, running, claim=claim, grant=grant)
                self.clear_backoff(name)
                return result
            except UpdateCancelled:
                raise
            except Exception as exc:
                if not committing:
                    self._check_active(claim)
                if not automatic and not self.hub.installations.cancellation_requested() and (grant is None or committing):
                    reason = safe_log(exc) if isinstance(exc, ModuleError) else "更新异常（" + type(exc).__name__ + "）"
                    self.pause_manual_update(candidate, reason, claim)
                raise

    def _complete(self, db, claim):
        name = claim["id"]
        if self._pending(db, name).get("generation") == claim["generation"]:
            db.execute("DELETE FROM dock_pending WHERE id=?", (name,))
            db.execute("DELETE FROM dock_config WHERE key=?", ("cancelled_update:" + name,))

    def _commit_update(self, candidate, current, running, *, claim, grant=None):
        name = candidate["id"]
        self.hub.verify_package(candidate)
        # A disabled installation may have incompatible metadata. Validate the
        # exact offline selection used by the recovery branch below.
        rollback = self.hub.resolve_package("cache", name, current["version"], current["sha256"])
        self.hub.verify_package(rollback)
        installed = self.hub.installed()
        for key in running:
            if key != name:
                self.hub.verify_package(installed[key])
        previous_origin = self.origins().get(name)
        with self.update_lock, closing(self.hub.db()) as db:
            self._check_claim(db, claim)
            self.hub.installations.begin_commit()
            self.committing = name
        # Retain the old selection until the entire group is running again.
        with closing(self.hub.db()) as db, db:
            db.executemany("""
                INSERT INTO dock_update_recovery (id, manifest, digest, running, source)
                SELECT m.id, m.manifest, m.digest, m.running, o.source FROM modules m
                LEFT JOIN dock_origins o ON o.id=m.id WHERE m.id=?
            """, [(key,) for key in {name, *running}])
        installing = False
        stopped = []
        try:
            if grant:
                with self.hub.lock:
                    grant.check_live(self.hub)
                    self.hub.stopping.update(running)
            for index, key in enumerate(running):
                try:
                    self.hub.change(key, "stop")
                    if key in self.hub.active or key in self.hub.stopping:
                        raise ModuleError("模块未完全停止")
                    stopped.append(key)
                except Exception:
                    # Preserve the failed stop, release only unattempted reservations.
                    if grant:
                        with self.hub.lock:
                            self.hub.stopping.difference_update(running[index + 1:])
                    raise
            installing = True
            self.hub.install(candidate["source"], name, candidate["version"], candidate["sha256"], prepared=True)
            for key in reversed(running):
                self.hub.change(key, "start")
        except Exception as exc:
            detail = str(exc) if isinstance(exc, ModuleError) else "更新失败"
            try:
                if installing:
                    for key in running:
                        if key in self.hub.active:
                            self.hub.change(key, "stop")
                    self.hub.install("cache", name, current["version"], current["sha256"], prepared=True)
                    if previous_origin:
                        self.remember_origin(name, previous_origin)
                for key in reversed(stopped):
                    self.hub.change(key, "start")
                with closing(self.hub.db()) as db, db:
                    saved = db.execute("""
                        SELECT r.id, r.digest, r.running, m.digest, m.running
                        FROM dock_update_recovery r LEFT JOIN modules m ON m.id=r.id
                    """).fetchall()
                    for key, digest, enabled, actual, running_now in saved:
                        if (digest != actual or enabled != running_now or key in self.hub.stopping
                                or bool(enabled) != (key in self.hub.active)):
                            raise ModuleError("回退状态不一致")
                    self._restore_update(db)
            except Exception:
                detail += "，原状态未能完整恢复，需要人工处理"
                self.hub.recovery_required.update({name, *running})
                for key in {name, *running}:
                    self.hub.record_error(key, detail)
                self.event(name, "需要处理", "更新失败，已保留恢复记录，请检查模块错误并重启 TaskDock")
            else:
                if installing:
                    self.event(name, "已回退", "更新失败，已恢复原版本与运行状态")
                else:
                    self.event(name, "更新中止", "未安装新版本，请检查停止状态")
            raise ModuleError(detail) from None
        with self.update_lock, closing(self.hub.db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._complete(db, claim)
            db.execute("DELETE FROM dock_update_recovery")
        self.event(name, "成功", "更新至 " + candidate["version"])
        return dict(delayed=False)

    def clear_backoff(self, name):
        with closing(self.hub.db()) as db, db:
            db.execute("DELETE FROM dock_update_backoff WHERE id=?", (name,))

    def retry_ready(self, candidate):
        with closing(self.hub.db()) as db, db:
            row = db.execute("SELECT digest,retry_at FROM dock_update_backoff WHERE id=?",
                             (candidate["id"],)).fetchone()
            if row and row[0] != candidate["sha256"]:
                db.execute("DELETE FROM dock_update_backoff WHERE id=?", (candidate["id"],))
                return True
        return not row or row[1] <= time.time()

    def failed_update(self, candidate, error):
        with closing(self.hub.db()) as db, db:
            row = db.execute("SELECT digest,failures FROM dock_update_backoff WHERE id=?",
                             (candidate["id"],)).fetchone()
            failures = row[1] + 1 if row and row[0] == candidate["sha256"] else 1
            delay = (900, 3600, 21600, 86400)[min(failures - 1, 3)]
            db.execute("INSERT OR REPLACE INTO dock_update_backoff VALUES (?,?,?,?,?)",
                       (candidate["id"], candidate["sha256"], failures, time.time() + delay,
                        safe_log(str(error))[:500]))

    def tick(self):
        settings = self.settings()
        if settings["check"] and time.time() - self.get_value("last_check", 0) >= settings["interval"] * 60:
            self.refresh()
        # Manual requests pin a version; automatic work follows the current catalog.
        pending = {row["id"]: row for row in self.pending()}
        candidates = {name: row for name, row in pending.items() if row.get("manual")}
        for row in self.updates():
            policy = settings["policies"].get(row["id"], "inherit")
            if policy == "auto" or (policy == "inherit" and settings["auto"]):
                candidates.setdefault(row["id"], row)
        last_attempt = self.get_value("last_update_attempt", "")
        for name in sorted(candidates, key=lambda name: (name <= last_attempt, name)):
            candidate = candidates[name]
            if self.stop_event.is_set():
                return
            previous = pending.get(name, {})
            if (candidate_key(previous) == candidate_key(candidate)
                    and (previous.get("paused") or (previous.get("next_retry_at") or 0) > time.time())):
                continue
            policy = settings["policies"].get(candidate["id"], "inherit")
            if policy == "fixed" and not candidate.get("manual"):
                continue
            if not candidate.get("manual") and not (policy == "auto" or (policy == "inherit" and settings["auto"])):
                continue
            if name not in self.hub.installed():
                with self.update_lock, closing(self.hub.db()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    self._complete(db, dict(id=name, generation=previous.get("generation")))
                continue
            if not candidate.get("manual") and not self.retry_ready(candidate):
                continue
            try:
                job = self.hub.installations.snapshot()
                if job and job["state"] in ("running", "cancelling"):
                    return
                with self.update_lock, closing(self.hub.db()) as db, db:
                    if self.updating or self._pending(db, name).get("generation") != previous.get("generation"):
                        continue
                    if not previous:
                        key = "cancelled_update:" + name
                        cancelled = db.execute("SELECT value FROM dock_config WHERE key=?", (key,)).fetchone()
                        if cancelled:
                            if tuple(json.loads(cancelled[0])) == candidate_key(candidate):
                                continue
                            db.execute("DELETE FROM dock_config WHERE key=?", (key,))
                    claim = self._claim(candidate, previous)

                def perform(candidate=candidate, claim=claim):
                    try:
                        return self.update(candidate, automatic=not candidate.get("manual", False),
                                           interactive=False, claim=claim)
                    except UpdateCancelled:
                        return dict(cancelled=True)
                    except Exception as exc:
                        if self.hub.installations.cancel_event.is_set():
                            raise
                        reason = safe_log(str(exc)) if isinstance(exc, ModuleError) else "更新异常（" + type(exc).__name__ + "）"
                        if not candidate.get("manual"):
                            self.failed_update(candidate, reason)
                        self.event(candidate["id"], "失败", reason)
                        raise
                try:
                    self.hub.installations.submit(name, candidate["version"], perform,
                                                  {**candidate, "action": "install"})
                except ValueError:
                    with self.update_lock:
                        if self.claims.get(name) is claim:
                            del self.claims[name]
                    raise
                self.set_value("last_update_attempt", name)
                return
            except ValueError as exc:
                self.event(candidate["id"], "失败", str(exc))

    def start(self):
        def work():
            if self.settings()["startup_check"]:
                try:
                    self.refresh()
                except Exception:
                    self.event("framework", "失败", "启动后的插件更新检查失败，可稍后手动重试")
            while not self.stop_event.wait(30):
                try:
                    self.tick()
                except Exception as exc:
                    self.event("framework", "失败", "更新检查异常（" + type(exc).__name__ + "）")
        self.thread = threading.Thread(target=work, name="taskdock-updater", daemon=True)
        self.thread.start()

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(20)
