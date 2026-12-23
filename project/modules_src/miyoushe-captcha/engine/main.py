import json
import logging
import os
import random
import shutil
import threading
import time
import uuid
from contextlib import asynccontextmanager
from hmac import compare_digest
from typing import Literal

import anyio
import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

import config

config.ensure_dirs()
logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("taskdock-captcha")
for transport in ("httpx", "httpcore"):
    logging.getLogger(transport).setLevel(logging.WARNING)

from crack import Crack, UpstreamError, create_session, keepalive_loop, prewarm  # noqa: E402
from crop_image import crop_image_v3  # noqa: E402
from predict import (  # noqa: E402
    ModelNotAvailable,
    loaded_models,
    predict_dino_classify_pipeline,
    predict_onnx_dfine,
    predict_onnx_pdl,
    preload,
)

VERSION = "1.0.2"
SEMAPHORE = threading.BoundedSemaphore(config.MAX_CONCURRENCY)
PROOF_FILES = (
    config.NINE_MODEL,
    config.CLICK_MODEL,
    config.YOLO_MODEL,
    config.DINO_MODEL,
    config.DINO_HEAD_MODEL,
)


class SolveRequest(BaseModel):
    deadline: float | None = Field(default=None, allow_inf_nan=False)
    gt: str = Field(min_length=1, max_length=4096)
    challenge: str = Field(min_length=1, max_length=4096)
    kind: Literal["community", "game"] = "community"
    game: str = Field(default="", max_length=64)


@asynccontextmanager
async def lifespan(_app):
    logger.info("启动验证码识别器 %s，并发上限 %s", VERSION, config.MAX_CONCURRENCY)
    preload()
    async with create_session() as session, anyio.create_task_group() as tasks:
        _app.state.upstream = session
        if config.PREWARM:
            tasks.start_soon(prewarm, session)
            if config.KEEPALIVE_INTERVAL > 0:
                tasks.start_soon(keepalive_loop, session, config.KEEPALIVE_INTERVAL)
        try:
            yield
        finally:
            tasks.cancel_scope.cancel()
    logger.info("验证码识别器已停止")


app = FastAPI(title="TaskDock Captcha Engine", version=VERSION, lifespan=lifespan)


class UnsupportedChallenge(Exception):
    pass


class RecognitionEmpty(Exception):
    pass


def recognize(pic_type, pic_content, workspace):
    if pic_type == "nine":
        crop_image_v3(pic_content, workspace)
        result = predict_onnx_pdl(workspace)
        points = [f"{col}_{row}" for row, col in result]
    elif pic_type in {"icon", "icon1"}:
        if pic_type == "icon1":
            result = predict_onnx_dfine(pic_content, False, out_dir=workspace)
        else:
            result = predict_dino_classify_pipeline(pic_content, False, out_dir=workspace)
        points = [f"{round(x / 333 * 10000)}_{round(y / 333 * 10000)}" for x, y in result]
    else:
        raise UnsupportedChallenge
    if not points or len(points) > 12:
        raise RecognitionEmpty
    return points, pic_type


def handle_solve(payload, session=None):
    request_id = uuid.uuid4().hex[:12]
    started = time.monotonic()
    if not SEMAPHORE.acquire(blocking=False):
        return JSONResponse(
            status_code=429,
            content={"ok": False, "code": "busy", "reason": "识别器正在处理其他验证码"},
        )
    workspace = config.TMP_ROOT / request_id
    deadline = payload.deadline

    def check_budget(delay=0):
        if deadline is not None and time.monotonic() + delay >= deadline:
            raise TimeoutError

    try:
        check_budget()
        workspace.mkdir(parents=True, exist_ok=True)
        with Crack(payload.gt, payload.challenge, session=session, deadline=deadline) as crack:
            crack.get_c_s()
            delay = random.uniform(.4, .6)
            check_budget(delay)
            time.sleep(delay)
            check_budget()
            crack.ajax()
            check_budget()
            pic_content, _pic_name, pic_type = crack.get_pic(workspace)
            check_budget()
            crack.mark_pic_issued()
            points, pic_type = recognize(pic_type, pic_content, workspace)
            wait_time = max(
                0.0,
                (crack.passtime_target_ms() - crack.elapsed_since_pic_ms()) / 1000,
            )
            if wait_time:
                check_budget(wait_time)
                time.sleep(wait_time)
            check_budget()
            result = json.loads(crack.verify(points, deadline=deadline))
            check_budget()
        data = result.get("data") if isinstance(result, dict) else None
        data = data if isinstance(data, dict) else {}
        validate = data.get("validate")
        if not isinstance(validate, str) or not validate or len(validate) > 4096:
            logger.warning("[%s] rejected elapsed=%.2fs", request_id, time.monotonic() - started)
            return JSONResponse(
                status_code=200,
                content={"ok": False, "code": "solve_rejected",
                         "reason": "极验未返回通过结果"},
            )
        challenge = data.get("challenge")
        if not isinstance(challenge, str) or not challenge:
            challenge = payload.challenge
        elapsed_ms = int((time.monotonic() - started) * 1000)
        logger.info("[%s] solved elapsed=%dms", request_id, elapsed_ms)
        return {
            "ok": True,
            "proof": {"challenge": challenge, "validate": validate},
            "latency_ms": elapsed_ms,
            "engine_version": VERSION,
        }
    except ModelNotAvailable:
        logger.error("[%s] model unavailable", request_id)
        return JSONResponse(
            status_code=503,
            content={"ok": False, "code": "model_missing", "reason": "识别模型不可用"},
        )
    except (TimeoutError, httpx.TimeoutException):
        return JSONResponse(status_code=504, content={"ok": False, "code": "timeout"})
    except (httpx.HTTPError, UpstreamError):
        logger.warning("[%s] geetest upstream failed elapsed=%.2fs",
                       request_id, time.monotonic() - started)
        return JSONResponse(
            status_code=502,
            content={"ok": False, "code": "upstream_error", "reason": "无法连接极验服务"},
        )
    except RecognitionEmpty:
        return JSONResponse(status_code=422, content={"ok": False, "code": "recognition_empty"})
    except UnsupportedChallenge:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "code": "unsupported_challenge",
                     "reason": "当前验证码类型不受支持"},
        )
    except Exception:
        logger.error("[%s] internal failure", request_id)
        return JSONResponse(
            status_code=500,
            content={"ok": False, "code": "internal_error", "reason": "识别器内部错误"},
        )
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
        SEMAPHORE.release()


def require_token(request: Request):
    expected = os.getenv("CAPTCHA_ENGINE_TOKEN", "")
    if not expected:
        return
    supplied = request.headers.get("Authorization", "")
    if not compare_digest(supplied, "Bearer " + expected):
        raise PermissionError


@app.get("/healthz")
def healthz(request: Request):
    try:
        require_token(request)
    except PermissionError:
        return JSONResponse(
            status_code=401,
            content={"ok": False, "code": "unauthorized", "reason": "内部令牌不匹配"},
        )
    missing = [name for name in PROOF_FILES if not (config.MODEL_DIR / name).is_file()]
    return {
        "ok": not missing,
        "status": "ok" if not missing else "degraded",
        "version": VERSION,
        "loaded_models": loaded_models(),
        "missing_models": missing,
        "concurrency": config.MAX_CONCURRENCY,
    }


@app.post("/v1/solve")
async def solve(payload: SolveRequest, request: Request):
    try:
        require_token(request)
    except PermissionError:
        return JSONResponse(
            status_code=401,
            content={"ok": False, "code": "unauthorized", "reason": "内部令牌不匹配"},
        )
    return await run_in_threadpool(handle_solve, payload, request.app.state.upstream)


if __name__ == "__main__":
    uvicorn.run(
        app,
        host=config.HOST,
        port=config.PORT,
        log_level=config.LOG_LEVEL.lower(),
        access_log=False,
    )
