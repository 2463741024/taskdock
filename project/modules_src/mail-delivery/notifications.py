import logging
import re
import smtplib
import ssl
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from email.errors import HeaderParseError
from email.headerregistry import Address, Group
from email.message import EmailMessage
from email.utils import parseaddr
from html import escape

from .smtp_transport import Transport


MAX_RECIPIENTS = 20
MAX_RECIPIENT_TEXT = 8192
MAILBOX = re.compile(r"[^\s\x00-\x1f\x7f-\x9f@,;]+@[^\s\x00-\x1f\x7f-\x9f@,;]+")
EVENTS = ("signin.daily", "genshin-redeem.result", "game-updates.release",
          "genshin-events.new", "genshin-events.start", "genshin-events.end")
QUIET_ZONE = timezone(timedelta(hours=8))


def delivery_settings(value):
    if not isinstance(value, dict) or value.keys() - {"events", "quiet_start", "quiet_end"}:
        raise ValueError("通知策略无效")
    events = value.get("events", {})
    if not isinstance(events, dict) or any(event not in EVENTS or mode not in ("all", "important", "off")
                                          for event, mode in events.items()):
        raise ValueError("通知事件或级别无效")
    start, end = (value.get(key, "") for key in ("quiet_start", "quiet_end"))
    if (not all(isinstance(at, str) and (not at or re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", at))
                for at in (start, end)) or bool(start) != bool(end) or (start and start == end)):
        raise ValueError("静默期须填写两个不同的有效时间")
    return {"events": {key: mode for key, mode in events.items() if mode != "all"},
            "quiet_start": start, "quiet_end": end}


def delivery_mode(config, event, *, important=True, now=None):
    policy = config.get("delivery", {})
    mode = policy.get("events", {}).get(event, "all")
    if mode == "off" or (mode == "important" and not important):
        return "suppressed"
    start, end = policy.get("quiet_start"), policy.get("quiet_end")
    if start and end:
        current = datetime.fromtimestamp(time.time() if now is None else now, QUIET_ZONE).strftime("%H:%M")
        if (start <= current < end if start < end else current >= start or current < end):
            return "deferred"
    return "send"


class MailUncertain(ValueError):
    uncertain = True

    def __init__(self, message=None, *, accepted=None, total=None):
        self.accepted, self.total = accepted, total
        super().__init__(self.safe_message())

    def safe_message(self):
        if type(self.accepted) is int and type(self.total) is int:
            return f"邮件部分投递：SMTP 已接收 {self.accepted}/{self.total} 个收件地址，不会自动重发"
        return "邮件投递结果待核实，不会自动重发"


class MailRejected(ValueError):
    """SMTP did not accept the message for any recipient."""

    def __init__(self, message=None, *, code=None, retryable=None, auth=False):
        self.code = code if type(code) is int and 400 <= code < 600 else None
        self.auth = auth
        self.retryable = (self.code is not None and self.code < 500) if retryable is None else retryable
        label = "SMTP 认证失败" if auth else "SMTP 临时失败" if self.retryable else "SMTP 拒绝发送"
        super().__init__(label + (f"（{self.code}）" if self.code else ""))


class MailConfigError(MailRejected):
    """The stored or provided mail configuration cannot be used safely."""

    configuration = True

    def __init__(self, message="邮件设置无效，请重新保存或修正"):
        self.code = None
        self.auth = False
        self.retryable = False
        ValueError.__init__(self, message)


def _refusal(replies):
    codes = [code if type(code) is int and 400 <= code < 600 else None for code, _ in replies]
    permanent = next((code for code in codes if code and code >= 500), None)
    return MailRejected(code=permanent or (codes[0] if codes and all(codes) else None))


def recipient_addresses(value, *, required=True):
    explicitly_empty = value == [] or (isinstance(value, str) and not value.strip())
    if isinstance(value, str) and len(value) <= MAX_RECIPIENT_TEXT:
        value = re.split(r"[,;\r\n，；]+", value)
    if not isinstance(value, list) or len(value) > MAX_RECIPIENT_TEXT:
        raise ValueError("收件地址格式不正确")
    addresses = {}
    for index, field in enumerate(value, 1):
        address = field.strip(" \t") if isinstance(field, str) and len(field) <= MAX_RECIPIENT_TEXT else None
        if address == "":
            continue
        try:
            if not address or len(address) > 254 or not MAILBOX.fullmatch(address):
                raise ValueError
            parsed = Address(addr_spec=address)
            if parsed.addr_spec != address:
                raise ValueError
        except (ValueError, HeaderParseError):
            raise ValueError(f"第 {index} 个收件地址无效，只能填写邮箱地址") from None
        addresses.setdefault((parsed.username, parsed.domain.casefold()), address)
        if len(addresses) > MAX_RECIPIENTS:
            raise ValueError(f"最多填写 {MAX_RECIPIENTS} 个收件地址")
    if not addresses and (required or not explicitly_empty):
        raise ValueError("请至少填写一个收件地址")
    return list(addresses.values())


def sanitize_persisted_settings(config, note=None):
    """Keep valid recipients from old data; quarantine invalid entries without logging them."""
    if not isinstance(config, dict):
        return {}, True
    cleaned = dict(config)
    raw = config.get("recipients", config.get("recipient"))
    if raw is None:
        return cleaned, False
    if isinstance(raw, str) and len(raw) <= MAX_RECIPIENT_TEXT:
        parts = re.split(r"[,;\r\n，；]+", raw)
    elif isinstance(raw, list) and len(raw) <= MAX_RECIPIENT_TEXT:
        parts = raw
    else:
        parts = None
    valid, invalid = [], 0
    if parts is not None:
        for field in parts:
            if isinstance(field, str) and not field.strip(" \t"):
                continue
            try:
                one = recipient_addresses([field], required=False)
                valid = recipient_addresses(valid + one, required=False)
            except ValueError:
                invalid += 1
    else:
        invalid = 1
    if not invalid:
        return cleaned, False
    cleaned["recipient"] = valid[0] if valid else ""
    if len(valid) > 1:
        cleaned["recipients"] = valid
    else:
        cleaned.pop("recipients", None)
    if note:
        note("邮件设置中的收件地址无效，已暂时忽略无效项；请重新保存邮件设置以修正。")
    return cleaned, True


def smtp_settings(value, previous=None):
    previous = previous or {}
    redeem_enabled = value.get("redeem_enabled", previous.get("redeem_enabled", True))
    if not isinstance(value.get("enabled"), bool) or not isinstance(redeem_enabled, bool):
        raise ValueError("邮件开关无效")
    cleaned = {"enabled": value["enabled"], "redeem_enabled": redeem_enabled}
    daily_format = value.get("daily_format", previous.get("daily_format", "text"))
    if daily_format not in ("text", "html"):
        raise ValueError("日报格式无效")
    if daily_format == "html":
        cleaned["daily_format"] = daily_format
    delivery = delivery_settings(value.get("delivery", previous.get("delivery", {})))
    if delivery["events"] or delivery["quiet_start"]:
        cleaned["delivery"] = delivery
    for key in ("host", "security", "username", "password", "sender"):
        field = value.get(key)
        if not isinstance(field, str) or len(field) > 512 or any(char in field for char in "\r\n\0"):
            raise ValueError("SMTP 设置格式不正确")
        cleaned[key] = field if key == "password" else field.strip()
    if not cleaned["password"] and value.get("clear_password") is not True:
        cleaned["password"] = previous.get("password", "")
    port = value.get("port")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("SMTP 端口应为 1 至 65535")
    cleaned["port"] = port
    recipients = value.get("recipients", value.get("recipient"))
    if "recipients" not in value and recipients == previous.get("recipient") and "recipients" in previous:
        recipients = previous["recipients"]
    addresses = recipient_addresses(recipients, required=bool(cleaned["enabled"] or cleaned["host"]))
    # Older plugin versions can still send to the primary address without exposing the list.
    cleaned["recipient"] = addresses[0] if addresses else ""
    if len(addresses) > 1:
        cleaned["recipients"] = addresses
    if not cleaned["enabled"] and not cleaned["host"]:
        return cleaned
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", cleaned["host"]):
        raise ValueError("请输入 SMTP 服务主机名")
    if cleaned["security"] not in {"tls", "starttls"}:
        raise ValueError("请选择 TLS 或 STARTTLS")
    address = cleaned["sender"]
    if parseaddr(address)[1] != address or not re.fullmatch(r"[^\s@,;]+@[^\s@,;]+", address):
        raise ValueError("请输入单个有效的发件地址")
    return cleaned


def sending_config(config):
    if not isinstance(config, dict) or not config.get("host"):
        raise MailConfigError("请先保存 SMTP 配置")
    host = config.get("host")
    security = config.get("security")
    port = config.get("port")
    username = config.get("username", "")
    password = config.get("password", "")
    sender = config.get("sender")
    if (not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host)
            or security not in ("tls", "starttls")
            or type(port) is not int or not 1 <= port <= 65535
            or not isinstance(username, str) or len(username) > 512
            or not isinstance(password, str) or len(password) > 512
            or not isinstance(sender, str)
            or parseaddr(sender)[1] != sender
            or not re.fullmatch(r"[^\s@,;]+@[^\s@,;]+", sender)):
        raise MailConfigError()
    try:
        addresses = recipient_addresses(config.get("recipients", config.get("recipient")))
    except ValueError:
        raise MailConfigError("收件地址配置无效，请重新保存邮件设置以修正") from None
    return dict(host=host, security=security, port=port, username=username,
                password=password, sender=sender, addresses=addresses)


def send_mail(config, subject, content, *, html=False):
    settings = sending_config(config)
    deadline = time.monotonic() + 8
    submitting = authenticating = False
    permanent_rcpt = None
    connection = None
    try:
        addresses = settings["addresses"]
        message = EmailMessage()
        message["From"] = settings["sender"]
        message["To"] = addresses[0] if len(addresses) == 1 else Group("undisclosed-recipients", [])
        message["Subject"] = subject
        message.set_content(content)
        if html:
            message.add_alternative(
                '<html lang="zh-CN"><body><div style="white-space:pre-wrap">'
                + escape(content) + '</div></body></html>', subtype="html")
        context = ssl.create_default_context()
        transport = Transport(deadline, context, settings["security"] == "tls")
        # Supplying local_hostname avoids an unbounded reverse DNS lookup in SMTP.__init__.
        options = dict(local_hostname="[127.0.0.1]", timeout=transport.remaining())
        if settings["security"] == "tls":
            connection = smtplib.SMTP_SSL(context=context, **options)
        else:
            connection = smtplib.SMTP(**options)
        connection._host = settings["host"]
        connection._get_socket = transport.connect
        read_reply = connection.getreply
        greeting = True

        def delivery_reply():
            nonlocal submitting
            code, response = read_reply()
            if greeting and code != 220:
                raise smtplib.SMTPConnectError(code, response)
            # login() catches SMTPAuthenticationError and tries the next mechanism.
            # Only unsupported mechanisms may fall back; 503 means already logged in.
            if authenticating and 400 <= code < 600 and code not in (503, 504):
                raise smtplib.SMTPResponseException(code, b"")
            if code == 354:
                submitting = True
            return code, response

        connection.getreply = delivery_reply
        transport.remaining()
        connection.connect(settings["host"], settings["port"])
        greeting = False
        if settings["security"] == "starttls":
            transport.remaining()
            connection.starttls(context=transport)
        if settings["username"]:
            transport.remaining()
            authenticating = True
            connection.login(settings["username"], settings["password"])
            authenticating = False
        rcpt = connection.rcpt

        def recipient(*args):
            nonlocal permanent_rcpt
            code, reply = rcpt(*args)
            if 500 <= code < 600:
                permanent_rcpt = code
            return code, reply

        connection.rcpt = recipient
        transport.remaining()
        refused = connection.send_message(message, to_addrs=addresses)
        # A final positive reply is definitive, even if QUIT subsequently times out.
        with suppress(Exception):
            transport.remaining()
            connection.quit()
    except smtplib.SMTPAuthenticationError as exc:
        raise MailRejected(code=exc.smtp_code, auth=True) from None
    except smtplib.SMTPRecipientsRefused as exc:
        raise _refusal(exc.recipients.values()) from None
    except smtplib.SMTPNotSupportedError:
        raise MailRejected(auth=authenticating) from None
    except smtplib.SMTPResponseException as exc:
        if submitting and not (isinstance(exc, smtplib.SMTPDataError) and type(exc.smtp_code) is int
                               and 400 <= exc.smtp_code < 600):
            raise MailUncertain() from None
        raise MailRejected(code=permanent_rcpt or exc.smtp_code, auth=authenticating) from None
    except Exception as exc:
        if submitting:
            raise MailUncertain() from None
        transient = isinstance(exc, OSError) and type(exc) is not smtplib.SMTPException
        raise MailRejected(code=permanent_rcpt, retryable=not permanent_rcpt and transient,
                           auth=authenticating) from None
    finally:
        if connection is not None:
            with suppress(Exception):
                connection.close()
    if refused:
        accepted = len(addresses) - len(refused)
        if not accepted:
            raise _refusal(refused.values())
        raise MailUncertain(accepted=accepted, total=len(addresses))


AI_STATUS = {"confirmed": "签到成功", "already": "已领取", "pending": "待确认", "failed": "失败",
             "idle": "未领取", "active": "未执行", "expired": "凭据已失效", "suspended": "已暂停"}


def _deliver(store, label, finish, send):
    auth = config_failed = False
    detail = ""
    try:
        send()
    except MailConfigError:
        state = "failed"
        config_failed = True
        detail = "邮件设置无效，请重新保存或修正"
    except MailRejected as exc:
        state = "retry" if exc.retryable else "failed"
        auth = exc.auth
        detail = ("认证失败" if auth else "SMTP 拒绝") + (f"（{exc.code}）" if exc.code else "")
    except MailUncertain as exc:
        state = "uncertain"
        detail = exc.safe_message()
    except ValueError:
        # Compatibility with pre-classification mail adapters.
        state = "retry"
    except Exception:
        state = "uncertain"
    else:
        state = "sent"
    try:
        saved = finish(state)
        if saved and saved != "deferred":
            status = {"retry": "稍后重试", "failed": "发送失败，不自动重发", "expired": "已过期",
                      "sent": "已发送", "uncertain": "待核实，不自动重发"}[saved]
            store.note(label + "：" + (detail + "，" if detail else "") + status)
    except Exception:
        if not auth:
            raise
        logging.warning("邮件认证失败且结果记录异常，本批次已停止")
    if config_failed:
        return "config_failed"
    if auth:
        return "auth_failed"
    if saved == "deferred":
        return "deferred"


def _mail_config(store):
    loader = getattr(store, "delivery_mail", None)
    return loader() if loader else store.mail()


def send_redemption_mail(store, *, should_stop=None):
    store.flush_results()
    config = _mail_config(store)
    if not config.get("redeem_enabled", True) or not config.get("host"):
        return
    mode = delivery_mode(config, "genshin-redeem.result", important=False)
    if mode == "deferred" or (should_stop and should_stop()):
        return
    now = int(time.time())
    pending = store.claim_code_mail(now, should_stop=should_stop)
    if pending is None:
        return
    ident, report = pending

    def finish(state):
        return store.save_result((ident,), state, now)

    if mode == "suppressed":
        finish("suppressed")
        return
    return _deliver(store, "兑换码邮件", finish,
                    lambda: send_mail(config, f"[签到助手] 新兑换码及兑换结果 #{ident}", report))


def daily_text(day, mi_rows, ai):
    lines = [f"签到结果 {day}"]
    grouped = {}
    for row in mi_rows:
        if isinstance(row, dict):
            uid, name, game = row["account_id"], row["account_name"], row["game"]
            status, detail = row["status"], row["detail"]
        else:
            uid, target, label, status, detail = row
            parts = label.split(" · ")
            name = parts[0]
            game = "米游社" if target == "community" else parts[1] if len(parts) > 1 else "游戏角色"
        group = grouped.setdefault(uid, (name, []))
        group[1].append((game, status, detail))
    success_text = {"打卡成功": "今日社区打卡完成！", "今日已打卡": "今日社区已打卡。",
                    "签到成功": "今天签到完成！", "今日已签到": "今天已经签到完成了！"}
    for name, rows in grouped.values():
        lines += ["", f"账号：{name}"]
        for game, status, detail in rows:
            text = (success_text.get(detail, detail or status) if status in {"成功", "已完成"}
                    else f"{status}：{detail}" if detail else status)
            lines += ["", f"{game}：", text]
    if ai.get("items"):
        lines += ["", f"AI 工具签到（{ai.get('day', day)}）"]
    for row in ai.get("items", []):
        status = row["journalStatus"]
        if status:
            state = AI_STATUS.get(status, status)
        elif not row.get("canClaim", True):
            state = "仅支持额度查询"
        elif row["accountStatus"] in {"expired", "suspended"}:
            state = AI_STATUS[row["accountStatus"]]
        else:
            state = "未执行" if row["autoEnabled"] else "自动签到未开启"
        lines += ["", f"{row['provider']} / {row['variant']} · 账号尾号 {row['uid'][-4:]}：", state]
        if row["amount"] is not None:
            lines.append(f"今日奖励：{row['amount']}")
        if row.get("message") and row["message"] != state:
            lines.append(row["message"])
    if not mi_rows and not ai.get("items"):
        lines += ["", "暂无签到记录。"]
    return "\n".join(lines) + "\n"


def report_account_name(uid, name):
    uid = str(uid)
    return name if name and name not in (uid, f"账号 {uid}") else f"账号尾号 {uid[-4:]}"


def report_text(day, reports):
    reports = sorted(reports, key=lambda row: (row["order"], row["key"]))
    items = [item for report in reports for item in report["items"]]
    success = sum(item["status"] in ("成功", "已完成") for item in items)
    skipped = sum(item["status"] == "跳过" for item in items)
    abnormal = len(items) - success - skipped
    lines = [f"签到结果 {day}", "", "总结",
             f"共 {len(reports)} 项签到模块，成功/已完成 {success} 项，跳过 {skipped} 项，异常/待核实 {abnormal} 项"]
    success_text = {"打卡成功": "今日社区打卡完成！", "今日已打卡": "今日社区已打卡。",
                    "签到成功": "今天签到完成！", "今日已签到": "今天已经签到完成了！"}
    for report in reports:
        lines += ["", report["title"]]
        grouped = {}
        for item in report["items"]:
            uid = item["account_id"]
            name, rows = grouped.setdefault(uid, (report_account_name(uid, item["account_name"]), []))
            rows.append(item)
        if not grouped:
            lines += ["本次无可签到项目。"]
        for name, rows in grouped.values():
            lines += ["", f"账号：{name}"]
            for item in rows:
                status, detail = item["status"], item.get("detail") or ""
                result = (success_text.get(detail, detail or "今天签到完成！")
                          if status in ("成功", "已完成")
                          else f"{status}：{detail}" if detail else status)
                lines += ["", f"{item['game']}：", result]
    return "\n".join(lines) + "\n"


class DailyMail:
    def __init__(self, store):
        self.store = store

    def send_reports(self, day, reports, *, should_stop=None):
        self.store.flush_results()
        config = _mail_config(self.store)
        if not config.get("enabled") or not config.get("host") or (should_stop and should_stop()):
            return
        self.store.queue_daily(day, reports, int(time.time()))
        for _ in range(10):
            config = _mail_config(self.store)
            if not config.get("enabled") or not config.get("host"):
                break
            if delivery_mode(config, "signin.daily") == "deferred" or (should_stop and should_stop()):
                break
            now = int(time.time())
            pending = self.store.claim_daily(day, now, should_stop=should_stop)
            if not pending:
                break
            delivery_day, ident, snapshot = pending

            def finish(state):
                return self.store.save_result((delivery_day, ident), state, now)

            important = any(item["status"] not in ("成功", "已完成", "跳过")
                            for row in snapshot for item in row["items"])
            if delivery_mode(config, "signin.daily", important=important) == "suppressed":
                finish("suppressed")
                continue

            def send():
                subject = f"[签到助手] {delivery_day} 签到结果"
                if ident != "main":
                    subject += f" · {snapshot[0]['title']}补运行"
                options = {"html": True} if config.get("daily_format") == "html" else {}
                send_mail(config, subject, report_text(delivery_day, snapshot), **options)

            result = _deliver(self.store, "签到日报" if ident == "main" else "签到补信", finish, send)
            if result in ("auth_failed", "config_failed", "deferred"):
                return result

