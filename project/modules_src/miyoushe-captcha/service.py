import asyncio
import json
import math
import os
import re
import secrets
import signal
import socket
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from flask import Flask, jsonify, render_template, request

from module_runtime import FRAMEWORK_VERSION, ModuleError

CAPABILITY = "miyoushe.sign-verification.v1"
PROOF_PATTERN = re.compile(r"[\x21-\x7e]{1,4096}")
USER_AGENT = "TaskDock-Captcha/1.0"
DEFAULT_IDLE_SECONDS = 300.0
DEFAULT_START_TIMEOUT = 20.0
RUNTIME = os.environ.get(
    "TASKDOCK_CAPTCHA_RUNTIME",
    "/opt/taskdock-captcha/runtime/bin/python",
)
MODEL_DIR = os.environ.get(
    "TASKDOCK_CAPTCHA_MODEL_DIR",
    "/opt/taskdock-captcha/models",
)


class ConfigurationError(ValueError):
    pass


class SolveError(RuntimeError):
    def __init__(self, code, reason):
        super().__init__(reason)
        self.code = code


ENGINE_ERRORS = {
    "busy": "验证码识别器正在处理其他请求",
    "invalid_request": "验证请求无效",
    "stopping": "验证码识别器正在停止",
    "unsupported_challenge": "当前验证码类型不受支持，请人工验证",
    "recognition_empty": "识别结果为空，请人工验证",
    "solve_rejected": "验证未通过，请人工验证",
    "upstream_error": "验证上游异常，提交结果可能未知，请人工核实",
    "internal_error": "识别器内部错误",
    "model_missing": "识别模型不可用",
    "unauthorized": "识别器认证失败",
    "timeout": "验证码识别超时，请人工核实",
}


def engine_error(payload, status):
    code = payload.get("code") if isinstance(payload, dict) else None
    if status == 429:
        code = "busy"
    if isinstance(code, str) and code in ENGINE_ERRORS:
        return SolveError(code, ENGINE_ERRORS[code])
    return SolveError("engine_error" if status >= 400 else "invalid_response",
                      f"验证码识别器响应异常（HTTP {status}）")


def clean_text(value, limit=180):
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:limit] or "未知错误"


def iso_now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def proof_value(value):
    return isinstance(value, str) and PROOF_PATTERN.fullmatch(value) is not None


def free_loopback_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _resolve_idle_seconds(idle_seconds=None):
    raw = os.environ.get("TASKDOCK_CAPTCHA_IDLE_SECONDS") if idle_seconds is None else idle_seconds
    if raw is None or isinstance(raw, bool) or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_IDLE_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_IDLE_SECONDS
    return value if math.isfinite(value) else DEFAULT_IDLE_SECONDS


class Store:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.directory / "config.json"
        self.state_path = self.directory / "state.json"
        self.lock = threading.RLock()
        if not self.path.exists():
            self._write({
                "enabled": True,
                "timeout_seconds": 90,
                "min_pass_time": 4,
                "failure_threshold": 3,
                "cooldown_seconds": 300,
            })

    def _read(self):
        with self.lock:
            try:
                value = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                value = {}
            return {
                "enabled": value.get("enabled") is True,
                "timeout_seconds": value.get("timeout_seconds", 90),
                "min_pass_time": value.get("min_pass_time", 4),
                "failure_threshold": value.get("failure_threshold", 3),
                "cooldown_seconds": value.get("cooldown_seconds", 300),
            }

    def _write(self, value):
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")
        try:
            temporary.chmod(0o600)
        except OSError:
            pass
        temporary.replace(self.path)

    def settings(self):
        return self._read()

    def public(self):
        return self._read()

    def save(self, payload):
        value = self.validate(payload)
        with self.lock:
            self._write(value)
        return value

    @staticmethod
    def validate(payload):
        if not isinstance(payload, dict):
            raise ConfigurationError("设置格式无效")
        enabled = payload.get("enabled")
        timeout = payload.get("timeout_seconds")
        minimum = payload.get("min_pass_time")
        threshold = payload.get("failure_threshold")
        cooldown = payload.get("cooldown_seconds")
        if type(enabled) is not bool:
            raise ConfigurationError("启用状态无效")
        if type(timeout) is not int or not 15 <= timeout <= 120:
            raise ConfigurationError("验证码超时请设为 15 至 120 秒")
        if type(minimum) is not int or not 2 <= minimum <= 15:
            raise ConfigurationError("最短验证耗时请设为 2 至 15 秒")
        if type(threshold) is not int or not 1 <= threshold <= 10:
            raise ConfigurationError("连续失败熔断次数请设为 1 至 10")
        if type(cooldown) is not int or not 30 <= cooldown <= 3600:
            raise ConfigurationError("熔断恢复时间请设为 30 至 3600 秒")
        return {
            "enabled": enabled,
            "timeout_seconds": timeout,
            "min_pass_time": minimum,
            "failure_threshold": threshold,
            "cooldown_seconds": cooldown,
        }

    def state(self):
        with self.lock:
            try:
                value = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                value = {}
        return {
            "total": int(value.get("total", 0)),
            "success": int(value.get("success", 0)),
            "failed": int(value.get("failed", 0)),
            "rejected": int(value.get("rejected", 0)),
            "total_ms": int(value.get("total_ms", 0)),
            "events": value.get("events", [])[-20:],
            "health": value.get("health"),
        }

    def record_solve(self, kind, success, elapsed_ms, reason="", code=""):
        with self.lock:
            value = self.state()
            value["total"] += 1
            value["total_ms"] += max(0, int(elapsed_ms))
            value["success" if success else "failed"] += 1
            if code == "solve_rejected":
                value["rejected"] += 1
            value["events"] = (value["events"] + [{
                "time": iso_now(),
                "kind": kind if kind in {"community", "game"} else "unknown",
                "success": bool(success),
                "code": code,
                "elapsed_ms": max(0, int(elapsed_ms)),
                "reason": "" if success else clean_text(reason),
            }])[-20:]
            self._write_state(value)

    def record_health(self, result):
        with self.lock:
            value = self.state()
            value["health"] = result
            self._write_state(value)

    def reset(self):
        with self.lock:
            self._write_state({})

    def _write_state(self, value):
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")
        try:
            temporary.chmod(0o600)
        except OSError:
            pass
        temporary.replace(self.state_path)


class EngineProcess:
    def __init__(self, engine_dir, model_dir, timeout_seconds, min_pass_time, runtime=None):
        self.engine_dir = Path(engine_dir)
        self.model_dir = Path(model_dir)
        self.runtime = runtime
        self.timeout_seconds = timeout_seconds
        self.min_pass_time = min_pass_time
        self.process = None
        self.port = None
        self.token = None
        self.lock = threading.Lock()

    @property
    def endpoint(self):
        if self.port is None:
            raise SolveError("engine_stopped", "验证码识别器尚未启动")
        return f"http://127.0.0.1:{self.port}"

    def start(self, timeout_seconds, min_pass_time, timeout=DEFAULT_START_TIMEOUT):
        with self.lock:
            if self.process is not None and self.process.poll() is None:
                return
            self.timeout_seconds = timeout_seconds
            self.min_pass_time = min_pass_time
            runtime = Path(self.runtime or RUNTIME)
            entry = self.engine_dir / "main.py"
            if not runtime.is_file():
                raise ModuleError("验证码独立环境缺失，请停止插件并修复环境")
            if not entry.is_file():
                raise ModuleError("验证码识别器源码缺失")
            if not self.model_dir.is_dir():
                raise ModuleError("验证码模型目录缺失")
            wait_timeout = DEFAULT_START_TIMEOUT if timeout is None else max(0.0, float(timeout))
            if wait_timeout <= 0:
                raise ModuleError("验证码识别器启动超时，请稍后重试")
            port = free_loopback_port()
            token = secrets.token_urlsafe(32)
            environment = {
                **os.environ,
                "HOST": "127.0.0.1",
                "PORT": str(port),
                "CAPTCHA_ENGINE_TOKEN": token,
                "MODEL_DIR": str(self.model_dir),
                "MIN_PASS_TIME": str(min_pass_time),
                "HTTP_TIMEOUT": str(max(8, timeout_seconds - 10)),
                "CONNECT_TIMEOUT": "10",
                "LOG_LEVEL": "INFO",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PRELOAD_PDL": "0",
                "PRELOAD_DFINE": "0",
                "PRELOAD_MULTI": "0",
                "PREWARM": "0",
                "KEEPALIVE_INTERVAL": "0",
            }
            self.process = subprocess.Popen(
                [str(runtime), str(entry)],
                cwd=self.engine_dir,
                env=environment,
                start_new_session=True,
            )
            self.port = port
            self.token = token
            if not self._wait_ready(wait_timeout):
                self._stop_locked()
                raise ModuleError("验证码识别器启动失败，请查看 TaskDock 容器日志")

    def auth_headers(self):
        if not self.token:
            raise SolveError("engine_stopped", "验证码识别器尚未启动")
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }

    def _wait_ready(self, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process is None or self.process.poll() is not None:
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                response = httpx.get(
                    self.endpoint + "/healthz",
                    headers=self.auth_headers(),
                    timeout=min(1.0, remaining),
                    trust_env=False,
                )
                if response.status_code == 200 and response.json().get("ok") is True:
                    return True
            except (SolveError, httpx.RequestError, ValueError):
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(.25, remaining))
        return False

    def _stop_locked(self):
        process = self.process
        if process is None or process.poll() is not None:
            self.process = None
            self.port = None
            self.token = None
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (AttributeError, OSError):
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (AttributeError, OSError):
                process.kill()
            process.wait(timeout=5)
        self.process = None
        self.port = None
        self.token = None

    def stop(self):
        with self.lock:
            self._stop_locked()

    def running(self):
        with self.lock:
            return self.process is not None and self.process.poll() is None


class Solver:
    def __init__(self, store, engine, *, idle_seconds=None):
        self.store = store
        self.engine = engine
        self.idle_seconds = _resolve_idle_seconds(idle_seconds)
        self.lock = threading.Lock()
        self.condition = threading.Condition(self.lock)
        self.lifecycle = threading.Lock()
        self.engine_lock = threading.Lock()
        self.stopping = False
        self.unconfirmed_work = False
        self.accepting = True
        self.active = 0
        self.checking_health = False
        self.consecutive_failures = 0
        self.circuit_until = 0.0
        self._idle_timer = None
        self._idle_deadline = 0.0
        self._idle_generation = 0

    def _engine_running(self):
        running = getattr(self.engine, "running", None)
        if callable(running):
            return bool(running())
        return not callable(getattr(self.engine, "start", None))

    def _can_idle_stop(self):
        return (
            self.idle_seconds > 0
            and callable(getattr(self.engine, "start", None))
            and callable(getattr(self.engine, "stop", None))
            and self._engine_running()
        )

    def _cancel_idle_timer_locked(self):
        timer = self._idle_timer
        self._idle_timer = None
        self._idle_deadline = 0.0
        self._idle_generation += 1
        if timer is not None:
            timer.cancel()

    def _schedule_idle_timer_locked(self):
        self._cancel_idle_timer_locked()
        if self.stopping or not self.accepting or self.active != 0:
            return
        if not self._can_idle_stop():
            return
        generation = self._idle_generation
        self._idle_deadline = time.monotonic() + self.idle_seconds
        timer = threading.Timer(self.idle_seconds, self._idle_shutdown, args=(generation,))
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _idle_shutdown(self, generation):
        with self.engine_lock:
            with self.condition:
                if self.stopping or self.active != 0 or generation != self._idle_generation:
                    return
                remaining = self._idle_deadline - time.monotonic()
                if remaining > 0:
                    timer = threading.Timer(remaining, self._idle_shutdown, args=(generation,))
                    timer.daemon = True
                    self._idle_timer = timer
                    timer.start()
                    return
                self._idle_timer = None
                self._idle_deadline = 0.0
                self._idle_generation += 1
            try:
                self._stop_engine_locked()
            except Exception:
                pass

    def _ensure_engine_started(self, settings, deadline=None):
        with self.engine_lock:
            with self.condition:
                if self.stopping:
                    raise SolveError("stopping", "验证码插件正在停止")
            if self._engine_running():
                return
            start = getattr(self.engine, "start", None)
            if not callable(start):
                raise SolveError("engine_stopped", "验证码识别器尚未启动")
            timeout = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                timeout = min(DEFAULT_START_TIMEOUT, remaining)
            try:
                if timeout is None:
                    start(settings["timeout_seconds"], settings["min_pass_time"])
                else:
                    start(settings["timeout_seconds"], settings["min_pass_time"], timeout=timeout)
            except ModuleError as exc:
                raise SolveError("unavailable", clean_text(exc)) from exc

    def _circuit(self):
        return {
            "open": time.monotonic() < self.circuit_until,
            "remaining_seconds": max(0, int(self.circuit_until - time.monotonic())),
        }

    def _record_failure(self, settings, kind, started, error):
        if error.code not in {"solve_rejected", "busy", "stopping", "engine_stopped",
                              "invalid_request", "unsupported_challenge", "challenge_missing"}:
            with self.lock:
                self.consecutive_failures += 1
                if self.consecutive_failures >= settings["failure_threshold"]:
                    self.circuit_until = time.monotonic() + settings["cooldown_seconds"]
        self.store.record_solve(kind, False, int((time.monotonic() - started) * 1000),
                                str(error), error.code)

    async def _request(self, payload, deadline):
        headers = {"User-Agent": USER_AGENT, **self.engine.auth_headers()}
        async with httpx.AsyncClient(trust_env=False, timeout=None) as client:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError
            request = (client.get(self.engine.endpoint + "/healthz", headers=headers)
                       if payload is None else client.post(
                           self.engine.endpoint + "/v1/solve", headers=headers, json=payload))
            return await asyncio.wait_for(request, remaining)

    def solve(self, challenge):
        started = time.monotonic()
        with self.condition:
            settings = self.store.settings()
            if not settings["enabled"]:
                return None
            deadline = started + settings["timeout_seconds"]
            if not isinstance(challenge, dict):
                raise SolveError("invalid_request", "签到模块发送的验证数据无效")
            kind = challenge.get("kind")
            gt = challenge.get("gt")
            original = challenge.get("challenge")
            if kind not in ("community", "game"):
                raise SolveError("invalid_request", "签到验证类型无效")
            if not proof_value(gt) or not proof_value(original):
                raise SolveError("challenge_missing", "米游社未返回完整的验证挑战")
            if not self.accepting:
                raise SolveError("stopping", "验证码插件正在停止")
            if time.monotonic() < self.circuit_until:
                raise SolveError("circuit_open", "验证码服务连续失败，当前处于熔断状态")
            self.active += 1
            self._cancel_idle_timer_locked()

        awaiting_engine = False
        try:
            if time.monotonic() >= deadline:
                raise asyncio.TimeoutError
            self._ensure_engine_started(settings, deadline=deadline)
            if time.monotonic() >= deadline:
                raise asyncio.TimeoutError
            awaiting_engine = True
            response = asyncio.run(self._request({
                "gt": gt, "challenge": original, "kind": kind, "deadline": deadline,
                "game": str(challenge.get("game") or "")[:64]}, deadline))
            awaiting_engine = False
            if time.monotonic() >= deadline:
                raise asyncio.TimeoutError
            try:
                payload = response.json()
            except (ValueError, RecursionError):
                payload = None
            if response.status_code != 200 or not isinstance(payload, dict) or payload.get("ok") is False:
                raise engine_error(payload, response.status_code)
            proof = parse_proof(payload, original)
            with self.lock:
                if time.monotonic() >= deadline:
                    raise asyncio.TimeoutError
                self.consecutive_failures = 0
                self.circuit_until = 0.0
            self.store.record_solve(kind, True, int((time.monotonic() - started) * 1000))
            return proof
        except SolveError as exc:
            self._record_failure(settings, kind, started, exc)
            raise
        except (httpx.TimeoutException, asyncio.TimeoutError):
            error = SolveError("timeout", ENGINE_ERRORS["timeout"])
            self._record_failure(settings, kind, started, error)
            raise error from None
        except httpx.RequestError:
            error = SolveError("unavailable", "无法连接验证码识别器")
            self._record_failure(settings, kind, started, error)
            raise error from None
        finally:
            with self.condition:
                # A disconnected client does not cancel the engine's worker thread.
                self.unconfirmed_work |= awaiting_engine
                self.active -= 1
                self.condition.notify_all()
                if self.active == 0 and not self.stopping and self.accepting:
                    self._schedule_idle_timer_locked()

    def health(self):
        checked_at = iso_now()
        with self.condition:
            if not self.accepting or self.checking_health:
                return dict(ok=False, checked_at=checked_at, reason="正在停止或检查中", loaded_models=[])
            settings = self.store.settings()
            self.checking_health = True
            self.active += 1
            self._cancel_idle_timer_locked()
        try:
            result = dict(ok=False, checked_at=checked_at, reason="验证码识别器未运行", loaded_models=[])
            try:
                self._ensure_engine_started(settings)
                deadline = time.monotonic() + 5
                response = asyncio.run(self._request(None, deadline))
                payload = response.json()
                if response.status_code == 200 and isinstance(payload, dict) and payload.get("ok") is True:
                    models = payload.get("loaded_models", [])
                    if isinstance(models, list) and time.monotonic() < deadline:
                        known = {path.name for path in self.engine.model_dir.glob("*.onnx")}
                        result.update(ok=True, reason="", loaded_models=[
                            name for name in models if isinstance(name, str) and name in known])
                else:
                    result["reason"] = f"验证码识别器健康检查失败（HTTP {response.status_code}）"
            except SolveError as exc:
                if exc.code != "engine_stopped":
                    result["reason"] = clean_text(exc)
            except (httpx.RequestError, ValueError, asyncio.TimeoutError, RecursionError):
                pass
            self.store.record_health(result)
            return result
        finally:
            with self.condition:
                self.checking_health = False
                self.active -= 1
                self.condition.notify_all()
                if self.active == 0 and not self.stopping and self.accepting:
                    self._schedule_idle_timer_locked()

    def _stop_engine_locked(self):
        with self.condition:
            self.unconfirmed_work = True
        self.engine.stop()
        with self.condition:
            self.unconfirmed_work = False

    def _stop_engine(self):
        with self.engine_lock:
            self._stop_engine_locked()

    def quiesce(self):
        with self.lifecycle:
            with self.condition:
                self.stopping = True
                self.accepting = False
                self._cancel_idle_timer_locked()
                if not self.condition.wait_for(lambda: self.active == 0, timeout=60):
                    raise ModuleError("验证码识别请求仍在运行")
                need_stop = self.unconfirmed_work
            if need_stop:
                self._stop_engine()

    def stop(self):
        with self.lifecycle:
            with self.condition:
                self.stopping = True
                self.accepting = False
                self._cancel_idle_timer_locked()
            self._stop_engine()

    def reconfigure(self, payload):
        values = self.store.validate(payload)
        with self.lifecycle:
            with self.condition:
                if self.stopping:
                    raise ModuleError("验证码插件正在停止")
                previous = self.accepting
                self.accepting = False
                self._cancel_idle_timer_locked()
                if not self.condition.wait_for(lambda: self.active == 0, timeout=60):
                    self.accepting = previous
                    if self.active == 0 and previous and not self.stopping:
                        self._schedule_idle_timer_locked()
                    raise ModuleError("验证码识别请求仍在运行，请稍后再保存")
            try:
                with self.engine_lock:
                    with self.condition:
                        need_stop = self.unconfirmed_work or self._engine_running()
                    if need_stop:
                        self._stop_engine_locked()
                    self.store.save(values)
                    self.engine.timeout_seconds = values["timeout_seconds"]
                    self.engine.min_pass_time = values["min_pass_time"]
            except Exception as exc:
                raise ModuleError("验证码设置未应用，识别器不可用，请重新保存或重启插件") from exc
            with self.condition:
                self.accepting = True
                self.condition.notify_all()
            return values

    def reset(self):
        with self.lock:
            self.consecutive_failures = 0
            self.circuit_until = 0.0
        self.store.reset()

    def status(self):
        settings = self.store.settings()
        return {
            "settings": settings,
            "state": self.store.state(),
            "engine": {
                "running": self.accepting and self._engine_running(),
                "models": sorted(path.name for path in self.engine.model_dir.glob("*.onnx")),
            },
            "circuit": {
                **self._circuit(),
                "consecutive_failures": self.consecutive_failures,
            },
        }


def parse_proof(payload, original_challenge):
    if not isinstance(payload, dict):
        raise SolveError("invalid_response", "验证码识别器响应格式无效")
    if payload.get("ok") is False:
        raise engine_error(payload, 200)
    candidate = payload.get("proof")
    if not isinstance(candidate, dict):
        candidate = payload.get("data")
    if not isinstance(candidate, dict):
        candidate = payload
    validate = candidate.get("validate")
    if not proof_value(validate):
        status = str(payload.get("status") or "").lower()
        if status and status != "success":
            raise SolveError("solve_rejected", ENGINE_ERRORS["solve_rejected"])
        raise SolveError("invalid_response", "验证码识别器响应缺少有效结果")
    challenge = candidate.get("challenge") or original_challenge
    if not proof_value(challenge):
        raise SolveError("invalid_response", "验证码识别器返回的挑战值无效")
    proof = {"challenge": challenge, "validate": validate}
    seccode = candidate.get("seccode")
    if proof_value(seccode):
        proof["seccode"] = seccode
    return proof


def create_service(directory, *, runtime=None, model_dir=None, idle_seconds=None):
    store = Store(directory)
    settings = store.settings()
    engine_dir = Path(__file__).resolve().parent / "engine"
    engine = EngineProcess(engine_dir, model_dir or MODEL_DIR, settings["timeout_seconds"],
                           settings["min_pass_time"], runtime=runtime)
    solver = Solver(store, engine, idle_seconds=idle_seconds)
    app = Flask(
        __name__,
        template_folder=str(Path(__file__).resolve().parent / "templates"),
        static_folder=str(Path(__file__).resolve().parent / "static"),
    )
    app.jinja_env.globals["asset_version"] = FRAMEWORK_VERSION
    app.config["JSON_AS_ASCII"] = False

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/status")
    def status():
        return jsonify(solver.status())

    @app.post("/api/config")
    def config():
        values = solver.reconfigure(request.get_json(silent=True))
        return jsonify(settings=values, message="验证码设置已保存并应用")

    @app.post("/api/test")
    def test():
        result = solver.health()
        status_code = 200 if result["ok"] else 503
        return jsonify(result), status_code

    @app.post("/api/reset")
    def reset():
        solver.reset()
        return jsonify(message="熔断状态和统计已清除")

    @app.errorhandler(ConfigurationError)
    def config_error(exc):
        return jsonify(error=str(exc)), 400

    @app.errorhandler(ModuleError)
    def module_error(exc):
        return jsonify(error=str(exc)), 503

    return solver, app
