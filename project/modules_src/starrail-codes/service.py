import re
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from module_runtime import ModuleError, UpdateReservation

from .storage import CodeRecord, Store


GAME_ID = "hkrpg_cn"
MAIL_CAPABILITY = "notification.mail.v3"
MAIL_CONTENT_LIMIT = 50000
SAFE_COLLECTION_ERROR = "米游社前瞻兑换码采集失败，请稍后重试"
WARNING_LIMIT = 500
SHANGHAI = ZoneInfo("Asia/Shanghai")

CLAIM_HINT = "游戏内手机菜单 → 右上角「...」→ 兑换码"
_SOURCE = re.compile(r"首页导航|官方帖子|活动[1-3]")
_DETAIL = re.compile(r"(?:HTTP [1-5]\d\d(?: 业务码 -?\d{1,10})?|业务码 -?\d{1,10}|网络连接失败|请求或解析失败)")


def timestamp():
    return int(time.time())


def expiry_text(value):
    if value is None:
        return "未标注有效期"

    return datetime.fromtimestamp(
        value,
        SHANGHAI,
    ).strftime("%Y-%m-%d %H:%M:%S（北京时间）")


def source_error(value):
    source, _, detail = value.partition("：") if isinstance(value, str) else ("", "", "")
    if not _SOURCE.fullmatch(source):
        return "来源请求或解析失败"
    if not _DETAIL.fullmatch(detail):
        detail = "[链接已隐藏]" if detail.startswith(("https://", "http://")) else "请求或解析失败"
    return f"{source}：{detail}"


def _sequence(value):
    if value is None:
        return []

    if isinstance(value, (str, bytes, bytearray, dict)):
        return None

    try:
        return list(value)
    except TypeError:
        return None


def _records_from_items(items):
    records = {}

    for item in items:
        try:
            if isinstance(item, CodeRecord):
                raw_code = item.code
                title = item.title
                source = item.source
                to_get_time = item.to_get_time
                expire_at = item.expire_at
            else:
                raw_code = getattr(item, "value", None)
                title = getattr(item, "title", "")
                source = getattr(item, "source", "miyoushe")
                to_get_time = getattr(item, "to_get_time", None)
                expire_at = getattr(item, "expires_at", None)
        except Exception:
            continue

        if not isinstance(raw_code, str):
            continue

        code = raw_code.strip()

        if not code:
            continue

        clean_title = " ".join(
            (title if isinstance(title, str) else "").split()
        )[:160]
        clean_source = (
            source.strip()[:80]
            if isinstance(source, str) and source.strip()
            else "miyoushe"
        )

        records.setdefault(
            code.upper(),
            CodeRecord(
                code=code,
                title=clean_title,
                source=clean_source,
                to_get_time=to_get_time,
                expire_at=expire_at,
            ),
        )

    return tuple(records.values())


def _collection_parts(value):
    if isinstance(value, dict):
        raw_codes = _sequence(value.get("codes", ()))
        raw_errors = _sequence(value.get("source_errors", ()))
        raw_sources = _sequence(value.get("successful_sources", ()))
        malformed = (
            raw_codes is None
            or raw_errors is None
            or raw_sources is None
        )
        raw_codes = raw_codes or []
        raw_errors = raw_errors or []
        raw_sources = raw_sources or []
    else:
        raw_codes = _sequence(value)
        raw_errors = []
        raw_sources = []
        malformed = raw_codes is None
        raw_codes = raw_codes or []

    source_errors = []

    for item in raw_errors:
        error = source_error(item)

        if error and error not in source_errors:
            source_errors.append(error)

    if raw_errors and not source_errors:
        source_errors.append("来源请求或解析失败")

    if malformed:
        source_errors.append("来源报告格式异常")

    successful_sources = []

    for item in raw_sources:
        source = item if isinstance(item, str) and _SOURCE.fullmatch(item) else ""

        if source and source not in successful_sources:
            successful_sources.append(source)

    failed_sources = {
        re.split(r"[:：]", error, maxsplit=1)[0].strip()
        for error in source_errors
    }
    successful_sources = [
        source
        for source in successful_sources
        if source not in failed_sources
    ]

    return (
        _records_from_items(raw_codes),
        tuple(source_errors),
        tuple(successful_sources),
    )


def collection_warning(source_errors):
    if not source_errors:
        return ""

    return (
        "部分来源采集失败：" + "；".join(source_errors)
    )[:WARNING_LIMIT]


def collection_failure(source_errors):
    if not source_errors:
        return SAFE_COLLECTION_ERROR

    return (
        "前瞻兑换码来源全部失败：" + "；".join(source_errors)
    )[:WARNING_LIMIT]


_COLLECTION_STAGES = frozenset({"connect", "report", "legacy", "parse"})
_SAFE_EXCEPTION_TYPES = frozenset(
    {
        "APIError",
        "ModuleError",
        "Exception",
        "ConnectionError",
        "TimeoutError",
        "RequestError",
        "ConnectError",
        "ConnectTimeout",
        "ReadTimeout",
        "WriteTimeout",
        "PoolTimeout",
        "RemoteProtocolError",
        "DecodingError",
        "HTTPStatusError",
        "OSError",
        "ValueError",
        "TypeError",
        "KeyError",
        "AttributeError",
        "LookupError",
        "IndexError",
        "RuntimeError",
        "JSONDecodeError",
        "UnicodeDecodeError",
    }
)
_MAX_SAFE_BUSINESS_CODE = 9_999_999_999


def _safe_exception_type(exc):
    try:
        name = type(exc).__name__
    except Exception:
        return "Exception"

    return name if name in _SAFE_EXCEPTION_TYPES else "Exception"


def _safe_int_attribute(value, name, minimum, maximum):
    try:
        candidate = getattr(value, name)
    except Exception:
        return None

    if type(candidate) is int and minimum <= candidate <= maximum:
        return candidate

    return None


def _safe_collection_error(stage, exc):
    if stage not in _COLLECTION_STAGES:
        stage = "report"

    error_type = _safe_exception_type(exc)
    http_status = _safe_int_attribute(exc, "http_status", 100, 599)

    if http_status is None:
        http_status = _safe_int_attribute(exc, "status_code", 100, 599)

    if http_status is None:
        try:
            response = getattr(exc, "response")
        except Exception:
            response = None
        http_status = _safe_int_attribute(response, "status_code", 100, 599)

    retcode = _safe_int_attribute(
        exc,
        "retcode",
        -_MAX_SAFE_BUSINESS_CODE,
        _MAX_SAFE_BUSINESS_CODE,
    )

    fields = [f"阶段：{stage}", f"异常：{error_type}"]

    if http_status is not None:
        fields.append(f"HTTP {http_status}")

    if retcode is not None:
        fields.append(f"业务码 {retcode}")

    return f"{SAFE_COLLECTION_ERROR}（{'；'.join(fields)}）"[:WARNING_LIMIT]


class _CollectionFailure(ModuleError):
    def __init__(self, stage, exc):
        self.safe_message = _safe_collection_error(stage, exc)
        super().__init__(self.safe_message)


class Collector:
    """Read-only adapter for the official live-code source."""

    def __init__(self, account):
        self.api = account["api"]
        self.connect = account["connect"]

    def collect(self, now):
        stage = "connect"

        try:
            game = self.api.GAMES[GAME_ID]
            with self.connect() as client:
                stage = "report"
                report_method = getattr(client, "live_codes_report", None)
                legacy_method = getattr(client, "live_codes", None)

                if callable(report_method):
                    report = report_method(game, now)
                elif callable(legacy_method):
                    stage = "legacy"
                    report = legacy_method(game, now)
                else:
                    raise ModuleError(SAFE_COLLECTION_ERROR)
        except Exception as exc:
            raise _CollectionFailure(stage, exc) from None

        return report


def build_mail(records):
    count = len(records)
    subject = f"【星铁兑换码】发现 {count} 个可用兑换码"

    def render_body(compact=False):
        lines = [
            "崩坏：星穹铁道 · 国服前瞻兑换码",
            "",
            f"本次共整理 {count} 个尚未通知的有效兑换码。",
            "",
        ]
        for index, item in enumerate(records, start=1):
            title = (item.title or "前瞻兑换码")
            if compact:
                title = title[:40]
                lines.append(f"{index}. {item.code} | {title} | {expiry_text(item.expire_at)}")
            else:
                lines.extend(
                    [
                        f"{index}. {title}",
                        f"兑换码：{item.code}",
                        f"预计过期时间：{expiry_text(item.expire_at)}",
                        "",
                    ]
                )
        lines.extend(
            [
                "" if compact else "",
                f"兑换方式：{CLAIM_HINT}",
                "请在有效期内手动兑换。本通知仅收集兑换码，不会自动执行兑换。",
            ]
        )
        return "\n".join(line for line in lines if line is not None)

    body = render_body(compact=False)
    if len(body) > MAIL_CONTENT_LIMIT:
        body = render_body(compact=True)
    return subject, body


class Service:
    def __init__(self, context, *, collector=None, store=None):
        self.context = context

        if collector is None:
            account = context.require("miyoushe-account")
            collector = Collector(account)

        self.collector = collector
        self.store = store if store is not None else Store(context.data)

        self.stopping = threading.Event()
        self.busy = threading.Event()

        self.reservation = UpdateReservation(
            self.update_reason,
            exclusive=True,
        )

        self._run_check = self.reservation.wrap(self._check)
        self._write_settings = self.reservation.wrap(
            self._save_settings
        )
        self._write_claim = self.reservation.wrap(
            self._set_claimed
        )

    def ensure_running(self):
        if self.stopping.is_set():
            raise ModuleError("星铁兑换码插件正在停止")

    def update_reason(self, minutes):
        if self.stopping.is_set():
            return "星铁兑换码插件正在停止"

        config = self.store.settings()

        if not config["auto_check"]:
            return ""

        due = config["next_check_at"]

        if due is None or due <= timestamp() + minutes * 60:
            return "星铁兑换码检查即将在更新保护窗口内执行"

        return ""

    @staticmethod
    def is_due(config, now):
        due = config["next_check_at"]
        return config["auto_check"] and (
            due is None or now >= due
        )

    def scheduled_check(self):
        if self.stopping.is_set():
            return

        config = self.store.settings()
        now = timestamp()

        # Normal idle ticks must not be reported as deferred.
        if not self.is_due(config, now):
            return

        return self._run_check(scheduled=True)

    def check_now(self):
        self.ensure_running()
        return self._run_check(scheduled=False)

    def _check(self, *, scheduled):
        self.ensure_running()

        config = self.store.settings()
        now = timestamp()

        # Recheck after acquiring the exclusive reservation.
        if scheduled and not self.is_due(config, now):
            return

        self.busy.set()

        try:
            self.ensure_running()

            try:
                report = self.collector.collect(now)
            except _CollectionFailure as exc:
                error = exc.safe_message
            except Exception as exc:
                error = _safe_collection_error("report", exc)
            else:
                try:
                    records, source_errors, successful_sources = _collection_parts(report)
                except Exception as exc:
                    error = _safe_collection_error("parse", exc)
                else:
                    error = None

            if error is not None:
                self.store.record_failure(
                    timestamp(),
                    error,
                )
                raise ModuleError(error) from None

            if (
                source_errors
                and not records
                and not successful_sources
            ):
                error = collection_failure(source_errors)
                self.store.record_failure(timestamp(), error)
                raise ModuleError(error)

            checked_at = timestamp()
            warning = collection_warning(source_errors)

            # Persist successful collection even if stopping was
            # requested while the upstream HTTP request was running.
            inserted = self.store.save_collection(
                records,
                checked_at,
                warning=warning,
            )

            if self.stopping.is_set():
                self.store.set_status(
                    "stopped",
                    "采集已保存，插件停止，暂未发送邮件",
                )
                raise ModuleError("插件正在停止，采集结果已保存")

            if not config["email_enabled"]:
                self.store.set_status("email_off")

                return self.result(
                    records,
                    inserted,
                    checked_at,
                    "email_off",
                    0,
                    source_errors=source_errors,
                    successful_sources=successful_sources,
                    warning=warning,
                )

            delivery, count = self.deliver()

            return self.result(
                records,
                inserted,
                checked_at,
                delivery,
                count,
                source_errors=source_errors,
                successful_sources=successful_sources,
                warning=warning,
            )
        finally:
            self.busy.clear()

    @staticmethod
    def result(
        records,
        inserted,
        checked_at,
        delivery,
        count,
        *,
        source_errors=(),
        successful_sources=(),
        warning="",
    ):
        partial = bool(source_errors)

        return {
            "checked_at": checked_at,
            "collected": len(records),
            "inserted": inserted,
            "delivery": delivery,
            "notified": count if delivery == "sent" else 0,
            "batch_size": count,
            "collection_status": "partial" if partial else "ok",
            "partial": partial,
            "source_errors": list(source_errors),
            "successful_sources": list(successful_sources),
            "warning": warning,
        }

    def deliver(self):
        self.ensure_running()

        try:
            provider = self.context.optional(MAIL_CAPABILITY)
        except ModuleError:
            self.store.set_status(
                "mail_unavailable",
                "邮件能力暂不可用，请检查邮件插件",
            )
            raise
        except Exception:
            self.store.set_status(
                "mail_error",
                "读取邮件能力时发生异常",
            )
            raise

        if provider is None:
            self.store.set_status(
                "disabled",
                "邮件插件未启用，兑换码已保留",
            )
            return "disabled", 0

        self.ensure_running()

        batch = self.store.claim_unnotified_batch(timestamp())

        if batch is None:
            self.store.set_status("ok")
            return "empty", 0

        count = len(batch.codes)

        # No SMTP submission has occurred in this preparation phase.
        try:
            subject, content = build_mail(batch.codes)

            if len(content) > MAIL_CONTENT_LIMIT:
                raise ModuleError(
                    "合并邮件超过 50000 字符限制，整批保留待发"
                )

            self.ensure_running()
        except ModuleError as exc:
            self.store.finish_notify_batch(
                batch.key,
                "retry",
                timestamp(),
                str(exc),
            )
            raise
        except Exception:
            self.store.finish_notify_batch(
                batch.key,
                "retry",
                timestamp(),
                "邮件正文生成失败，整批保留待发",
            )
            raise

        # Exactly one provider invocation for the entire batch.
        try:
            outcome = provider(subject, content)
        except Exception:
            # Includes MailUncertain and unknown provider exceptions.
            # Once invoked, delivery cannot safely be assumed to fail.
            self.store.finish_notify_batch(
                batch.key,
                "uncertain",
                timestamp(),
                "邮件投递结果不明，请核实收件箱，不会自动重发",
            )
            raise ModuleError(
                "兑换码已保存，邮件投递结果待核实"
            ) from None

        if outcome == "sent":
            self.store.finish_notify_batch(
                batch.key,
                "sent",
                timestamp(),
            )
            return "sent", count

        if outcome == "failed":
            self.store.finish_notify_batch(batch.key, "failed", timestamp(), "邮件发送失败，不会自动重试")
            return "failed", count

        if outcome == "retry":
            self.store.finish_notify_batch(
                batch.key,
                "retry",
                timestamp(),
                "SMTP 明确未投递，将在下次检查时合并重试",
            )
            return "retry", count

        if outcome == "disabled":
            self.store.finish_notify_batch(
                batch.key,
                "disabled",
                timestamp(),
                "SMTP 尚未配置，兑换码已保留",
            )
            return "disabled", count

        self.store.finish_notify_batch(
            batch.key,
            "uncertain",
            timestamp(),
            "邮件提供者返回未知状态，请核实收件箱",
        )

        raise ModuleError(
            "兑换码已保存，邮件提供者返回未知状态"
        )

    def save_settings(self, payload):
        return self._write_settings(payload)

    def _save_settings(self, payload):
        self.ensure_running()

        required = {
            "auto_check",
            "interval_hours",
            "email_enabled",
        }

        if not isinstance(payload, dict) or set(payload) != required:
            raise ValueError("请提供完整且正确的检查设置")

        return self.store.save_settings(
            auto_check=payload["auto_check"],
            interval_hours=payload["interval_hours"],
            email_enabled=payload["email_enabled"],
            now=timestamp(),
        )

    def set_claimed(self, payload):
        return self._write_claim(payload)

    def _set_claimed(self, payload):
        self.ensure_running()

        if not isinstance(payload, dict) or set(payload) != {
            "code",
            "claimed",
        }:
            raise ValueError("兑换码或领取状态参数无效")

        code = payload["code"]
        claimed = payload["claimed"]

        if not isinstance(code, str) or not 1 <= len(code.strip()) <= 128:
            raise ValueError("兑换码格式无效")

        if type(claimed) is not bool:
            raise ValueError("领取状态必须为布尔值")

        self.store.set_claimed(
            code,
            claimed,
            timestamp(),
        )

        return {
            "code": code.strip(),
            "claimed": claimed,
        }

    def status(self):
        result = self.store.snapshot(timestamp())
        try:
            mail_available = self.context.optional(MAIL_CAPABILITY) is not None
        except ModuleError:
            mail_available = False

        result.update(
            {
                "busy": self.busy.is_set(),
                "stopping": self.stopping.is_set(),
                "claim_hint": CLAIM_HINT,
                "mail_available": mail_available,
            }
        )

        return result

    def quiesce(self):
        self.stopping.set()

    def stop(self):
        self.quiesce()

        # dock_manager may already hold reservation.guard() during update/rollback.
        # Only reject stop if an active in-plugin operation is still running.
        with self.reservation.lock:
            active_ops = self.reservation.operations
        if active_ops:
            raise ModuleError(
                "星铁兑换码任务尚未结束，请稍后重试停止"
            )
