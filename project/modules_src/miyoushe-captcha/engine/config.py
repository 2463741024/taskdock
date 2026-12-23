import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def flag(name, default=False):
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def path_env(name, default):
    raw = os.getenv(name)
    return Path(raw).expanduser().resolve() if raw else Path(default)


MODEL_DIR = path_env("MODEL_DIR", "/opt/taskdock-captcha/models")
TMP_ROOT = path_env("TMP_ROOT", "/tmp/taskdock-captcha")
SAVE_ROOT = path_env("SAVE_ROOT", TMP_ROOT / "samples")
SAVE_PASS_DIR = SAVE_ROOT / "pass"
SAVE_FAIL_DIR = SAVE_ROOT / "fail"

NINE_MODEL = os.getenv("NINE_MODEL", "PP-HGNetV2-B4.onnx")
CLICK_MODEL = os.getenv("CLICK_MODEL", "d-fine-n.onnx")
YOLO_MODEL = os.getenv("YOLO_MODEL", "yolo11n.onnx")
DINO_MODEL = os.getenv("DINO_MODEL", "dinov3-small.onnx")
DINO_HEAD_MODEL = os.getenv("DINO_HEAD_MODEL", "atten.onnx")

PRELOAD_PDL = flag("PRELOAD_PDL", False)
PRELOAD_DFINE = flag("PRELOAD_DFINE", False)
PRELOAD_MULTI = flag("PRELOAD_MULTI", False)

HOST = os.getenv("HOST", "127.0.0.1")
PORT = int(os.getenv("PORT", "9645"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
MAX_CONCURRENCY = max(1, min(4, int(os.getenv("MAX_CONCURRENCY", "2"))))

HTTP_TIMEOUT = float(os.getenv("HTTP_TIMEOUT", "70"))
CONNECT_TIMEOUT = float(os.getenv("CONNECT_TIMEOUT", "10"))
HTTP2 = flag("HTTP2", False)
KEEPALIVE_EXPIRY = float(os.getenv("KEEPALIVE_EXPIRY", "300"))
PREWARM = flag("PREWARM", True)
KEEPALIVE_INTERVAL = float(os.getenv("KEEPALIVE_INTERVAL", "60"))
USER_AGENT = os.getenv(
    "USER_AGENT",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
)
MIN_PASS_TIME = max(0.0, float(os.getenv("MIN_PASS_TIME", "4")))


def ensure_dirs():
    for path in (TMP_ROOT, SAVE_ROOT, SAVE_PASS_DIR, SAVE_FAIL_DIR):
        path.mkdir(parents=True, exist_ok=True)
