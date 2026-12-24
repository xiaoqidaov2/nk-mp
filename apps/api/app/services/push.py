"""Push notifications: channel targets, aggregated messages and the outbox.

A push channel belongs to exactly one user and stores its Apprise URL
encrypted; a fingerprint deduplicates equal targets per owner. This module is
the only place that understands Apprise URLs: the API submits platform fields
(``build_target``), validates the result (``validate_target``) and the worker
sends through ``send_now``.

Every finished scan job aggregates its notified events into a single message
per channel (``enqueue_for_job``) and stores it as a delivery row. The worker
leases due rows (``lease_due_delivery``), sends them (``deliver``) and applies
the configured retry backoff; ``retry_delivery`` lets the user try again from
the UI. Failure text is fixed and never contains Apprise logs or the target
URL.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import socket
import time
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, quote, unquote, urlsplit

import apprise
import httpx
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import (
    ChangeEvent,
    EventType,
    MonitorTask,
    NotificationChannel,
    NotificationDelivery,
    NotificationDeliveryState,
    NotificationPlatform,
    ScanJob,
    Style,
)
from app.security import decrypt_secret

logger = logging.getLogger("nike_mp.push")

PUSH_TARGET_INVALID = "PUSH_TARGET_INVALID"
PUSH_TARGET_PRIVATE = "PUSH_TARGET_PRIVATE"
PUSH_DELIVERY_FAILED = "PUSH_DELIVERY_FAILED"
CHANNEL_REMOVED = "CHANNEL_REMOVED"

#: 发送失败时对用户展示的固定文案；绝不透出 Apprise 日志或渠道地址。
DELIVERY_FAILED_TEXT = "发送失败：平台没有接受这条消息（可在渠道里点“发送测试”复查）。"

#: 渠道被删除后残留的投递记录：历史保留，但不再尝试发送。
CHANNEL_REMOVED_TEXT = "这条提醒的渠道已被删除，没有发送。"

#: 自动续期真的无法继续时发给用户的系统通知（由凭据服务入队）。
REAUTH_REQUIRED_TITLE = "【Nike 连接】需要重新验证"
REAUTH_REQUIRED_BODY = "你的 Nike 账号自动续期已停止，检查不会更新数据；请打开「账户与额度」页重新验证。"

#: 测试消息（渠道详情页的“发送测试”）。
TEST_TITLE = "【测试】门店监控台"
TEST_BODY = "这是一条测试消息（参考价 ¥0.00）。收到即表示该渠道可用。"

#: 请求超时兜底（Apprise 默认等待上游的秒数）。
DEFAULT_TIMEOUT_SECONDS = 8
#: 投递行被 worker 领取后的租约时长；超时视为崩溃并允许重领。
DELIVERY_LEASE_SECONDS = 120
DELIVERY_RUNNING = "RUNNING"

#: 允许的 scheme；其余一律拒绝（含未知/危险 scheme）。
#: 其中 dingtalkapp 不是 Apprise scheme：它是企业机器人（AppKey/AppSecret + openConversationId）。
ALLOWED_SCHEMES = {
    "dingtalk",
    "dingtalkapp",
    "feishu",
    "wecombot",
    "schan",
    "pushdeer",
    "pushdeers",
    "bark",
    "barks",
    "ntfy",
    "ntfys",
    "gotify",
    "gotifys",
    "tgram",
    "mailto",
    "mailtos",
    "json",
    "jsons",
}
#: 这些 scheme 的目标是一个主机名，需要先做内网地址检查。
HOST_SCHEMES = {
    "pushdeer",
    "pushdeers",
    "bark",
    "barks",
    "ntfy",
    "ntfys",
    "gotify",
    "gotifys",
    "json",
    "jsons",
    "mailto",
    "mailtos",
}

#: 平台表单字段的中文名；缺失字段的报错文案用它拼装。
FIELD_LABELS = {
    "access_token": "Webhook 地址或 access_token",
    "secret": "加签密钥",
    "robot_code": "AppKey（robotCode）",
    "robot_secret": "AppSecret",
    "conversation_id": "群会话 openConversationId",
    "token": "Webhook 地址或 token",
    "key_or_url": "Webhook 地址或 key",
    "sendkey": "SendKey",
    "device_key": "Device Key",
    "server": "服务器地址",
    "smtp_host": "SMTP 服务器",
    "smtp_port": "SMTP 端口",
    "username": "邮箱账号",
    "password": "邮箱密码",
    "from": "发件地址",
    "to": "收件地址",
    "url": "Apprise URL",
}

#: 渠道留空名称时的默认名。
PLATFORM_LABELS = {
    NotificationPlatform.DINGTALK.value: "钉钉群机器人",
    NotificationPlatform.DINGTALK_APP.value: "钉钉企业机器人",
    NotificationPlatform.FEISHU.value: "飞书机器人",
    NotificationPlatform.WECOMBOT.value: "企业微信机器人",
    NotificationPlatform.SCHAN.value: "Server酱",
    NotificationPlatform.BARK.value: "Bark",
    NotificationPlatform.MAILTO.value: "邮件",
    NotificationPlatform.CUSTOM.value: "自定义",
}

_DEFAULT_BARK_SERVER = "https://api.day.app"
_WECOMBOT_KEY = re.compile(r"[?&]key=([A-Za-z0-9_-]+)")
#: 客户常把整段 Webhook 地址粘进来：从中还原所需 token，免得让人手工截取。
_DINGTALK_TOKEN = re.compile(r"access_token=([A-Za-z0-9_-]+)")
_FEISHU_HOOK = re.compile(r"/hook/([A-Za-z0-9_-]+)")

#: 钉钉企业内部应用机器人（新版接口）：AppKey/AppSecret 换 token 后发消息。
DINGTALK_TOKEN_URL = "https://api.dingtalk.com/v1.0/oauth2/accessToken"
DINGTALK_GROUP_SEND_URL = "https://api.dingtalk.com/v1.0/robot/groupMessages/send"
DINGTALK_DM_SEND_URL = "https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend"
#: 钉钉群机器人自定义 Webhook：直调并解析 errcode（Apprise 只看 HTTP 状态，
#: 关键词/加签被拒时 HTTP 仍是 200，会误报发送成功）。
DINGTALK_WEBHOOK_URL = "https://oapi.dingtalk.com/robot/send"
#: 客户机器人自定义关键词：价格消息天然带 .00，但售罄/系统/测试消息不保证，
#: 发送前缺失就补一行，保证每条钉钉提醒都能过关键词校验。
DINGTALK_KEYWORD = ".00"

_CATEGORIES = (
    (EventType.RESTOCK.value, "补货"),
    (EventType.NEW_ARRIVAL_AT_STORE.value, "新上架"),
    (EventType.SOLD_OUT.value, "售罄"),
    (EventType.PRICE_CHANGE.value, "变价"),
)
DETAIL_LIMIT = 5
BODY_LIMIT = 900


class PushTargetError(RuntimeError):
    """A channel target the user submitted cannot be used."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _require(fields: dict[str, str], name: str) -> str:
    value = str(fields.get(name) or "").strip()
    if not value:
        raise PushTargetError(PUSH_TARGET_INVALID, f"请填写{FIELD_LABELS[name]}。")
    return value


def _extract_dingtalk_token(raw: str) -> str:
    """整段 Webhook 地址或裸 access_token 都接受；地址里没有 token 时给出提示。"""
    found = _DINGTALK_TOKEN.search(raw)
    if found:
        return found.group(1)
    if "://" in raw or "/robot/send" in raw:
        raise PushTargetError(
            PUSH_TARGET_INVALID,
            "地址里没有识别出 access_token；请整段粘贴钉钉机器人的 Webhook 地址，或只填写 access_token。",
        )
    return raw


def _extract_feishu_token(raw: str) -> str:
    """同样接受整段 Webhook 地址：取 /hook/ 后面的 token。"""
    found = _FEISHU_HOOK.search(raw)
    if found:
        return found.group(1)
    if "://" in raw:
        raise PushTargetError(
            PUSH_TARGET_INVALID,
            "地址里没有识别出 token；请整段粘贴飞书机器人的 Webhook 地址，或只填写 token。",
        )
    return raw


def build_target(platform: str, fields: dict[str, str]) -> str:
    """Turn the per-platform form fields into the target we store."""
    if platform == NotificationPlatform.DINGTALK_APP.value:
        robot_code = _require(fields, "robot_code")
        robot_secret = _require(fields, "robot_secret")
        conversation_id = _require(fields, "conversation_id")
        return (
            f"dingtalkapp://{quote(robot_code, safe='')}"
            f"?secret={quote(robot_secret, safe='')}"
            f"&conversation={quote(conversation_id, safe='')}"
        )
    if platform == NotificationPlatform.DINGTALK.value:
        access_token = _extract_dingtalk_token(_require(fields, "access_token"))
        secret = str(fields.get("secret") or "").strip()
        if secret:
            return f"dingtalk://{secret}@{access_token}/?format=markdown"
        return f"dingtalk://{access_token}/?format=markdown"
    if platform == NotificationPlatform.FEISHU.value:
        return f"feishu://{_extract_feishu_token(_require(fields, 'token'))}"
    if platform == NotificationPlatform.WECOMBOT.value:
        raw = _require(fields, "key_or_url")
        found = _WECOMBOT_KEY.search(raw)
        key = found.group(1) if found else raw
        return f"wecombot://{key}"
    if platform == NotificationPlatform.SCHAN.value:
        return f"schan://{_require(fields, 'sendkey')}/"
    if platform == NotificationPlatform.BARK.value:
        device_key = _require(fields, "device_key")
        server = str(fields.get("server") or "").strip() or _DEFAULT_BARK_SERVER
        parsed = urlsplit(server if "://" in server else f"https://{server}")
        host = parsed.hostname or ""
        try:
            port = parsed.port
        except ValueError as exc:
            raise PushTargetError(PUSH_TARGET_INVALID, "请填写服务器地址。") from exc
        if port:
            host = f"{host}:{port}"
        if not host:
            raise PushTargetError(PUSH_TARGET_INVALID, "请填写服务器地址。")
        scheme = "bark" if parsed.scheme == "http" else "barks"
        return f"{scheme}://{host}/{device_key}"
    if platform == NotificationPlatform.MAILTO.value:
        host = _require(fields, "smtp_host")
        port = str(fields.get("smtp_port") or "").strip() or "587"
        username = _require(fields, "username")
        password = _require(fields, "password")
        from_addr = _require(fields, "from")
        to_addr = _require(fields, "to")
        return (
            f"mailtos://{quote(username)}:{quote(password)}@{host}:{port}"
            f"?from={quote(from_addr)}&to={quote(to_addr)}"
        )
    if platform == NotificationPlatform.CUSTOM.value:
        return _require(fields, "url")
    raise PushTargetError(PUSH_TARGET_INVALID, "不支持的推送平台。")


def target_hint(platform: str, url: str) -> str:
    """A short, non-secret reminder of what this channel points at."""
    if platform == NotificationPlatform.MAILTO.value:
        values = parse_qs(urlsplit(url).query).get("to") or [""]
        return values[0][:120]
    if platform == NotificationPlatform.DINGTALK_APP.value:
        parsed = _dingtalk_app_target(url)
        if parsed is None:
            return "••••"
        robot, _secret, conversation, user_id, is_dm = parsed
        tail = (user_id or conversation)[-4:]
        return f"{'钉钉单聊' if is_dm else '钉钉群'} · {robot[:20]} → ••••{tail}"
    if platform == NotificationPlatform.DINGTALK.value:
        token = urlsplit(url).netloc.rsplit("@", 1)[-1]
        return "••••" + token[-4:] if token else "••••"
    return "••••" + url[-4:]


def _reject_private_host(url: str, scheme: str, settings: Settings) -> None:
    probe_scheme = "smtp" if scheme in {"mailto", "mailtos"} else "https"
    host = urlsplit(url)._replace(scheme=probe_scheme).hostname or ""
    if not host:
        raise PushTargetError(PUSH_TARGET_INVALID, "渠道地址无法解析，请检查填写内容。")
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as exc:
        raise PushTargetError(
            PUSH_TARGET_INVALID, "渠道地址无法解析，请检查填写内容。"
        ) from exc
    if settings.push_allow_private_targets:
        return
    for info in infos:
        try:
            address = ipaddress.ip_address(str(info[4][0]))
        except ValueError:
            continue
        if (
            address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_reserved
            or address.is_multicast
        ):
            raise PushTargetError(
                PUSH_TARGET_PRIVATE, "不允许推送到内网地址；如确需，请联系管理员开启。"
            )


MAX_TARGET_LENGTH = 512


def validate_target(url: str, settings: Settings) -> None:
    """Reject schemes we do not support, private hosts and unknown targets."""
    if len(url) > MAX_TARGET_LENGTH:
        raise PushTargetError(
            PUSH_TARGET_INVALID, f"渠道地址太长（最多 {MAX_TARGET_LENGTH} 个字符）。"
        )
    scheme = urlsplit(url).scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise PushTargetError(
            PUSH_TARGET_INVALID,
            "不支持的推送地址；支持 dingtalk:// feishu:// wecombot:// schan:// bark:// "
            "pushdeer:// ntfy:// gotify:// tgram:// mailto:// json:// 等。",
        )
    if scheme in HOST_SCHEMES:
        _reject_private_host(url, scheme, settings)
    if scheme == "dingtalkapp":
        # 平台机器人不走 Apprise：结构对即可（凭证在发送时校验）。
        if not (urlsplit(url).hostname and _dingtalk_app_target(url)):
            raise PushTargetError(PUSH_TARGET_INVALID, "渠道地址无法识别，请检查填写内容。")
        return
    if not apprise.Apprise().add(url):
        raise PushTargetError(PUSH_TARGET_INVALID, "渠道地址无法识别，请检查填写内容。")


def _money(value) -> str:
    if value is None:
        return "—"
    return f"¥{value:,.2f}"


#: 变化后的当前状态（中文）。推送与机器人共用同一份映射，避免两处文案漂移。
AVAILABILITY_TEXT = {
    "IN_STOCK": "有货",
    "OUT_OF_STOCK": "无货",
    "NOT_CARRIED": "未上架",
}

#: 消息里门店名的截断长度；生产目录实测最长 31 字，32 覆盖真实数据、只挡病态长名。
STORE_LABEL_LIMIT = 32


def _store_label(store) -> str:
    """渲染门店：``编码·名称``（与前端门店选择器一致），缺名只用编码。"""
    if store is None:
        return ""
    code = (store.store_code or "").strip()
    name = (store.display_name or "").strip()[:STORE_LABEL_LIMIT]
    if name and code:
        return f"{code}·{name}"
    return name or code


def _supplement(event: ChangeEvent) -> str:
    if event.event_type in (EventType.RESTOCK.value, EventType.NEW_ARRIVAL_AT_STORE.value):
        if event.after_total_price is None:
            return "待补价"
        return f"¥{event.after_total_price:,.2f}"
    if event.event_type == EventType.PRICE_CHANGE.value:
        return f"{_money(event.before_total_price)} → {_money(event.after_total_price)}"
    return ""


def _detail_line(event: ChangeEvent) -> str:
    """一行说清：货号、尺码、门店、变化后的状态、价格。"""
    style_code = event.style.style_code if event.style is not None else ""
    parts = [
        "·",
        style_code,
        event.size_label,
        _store_label(event.store),
        AVAILABILITY_TEXT.get(event.after_status or "", ""),
        _supplement(event),
    ]
    return " ".join(part for part in parts if part)


def build_message(
    task_name: str,
    events: list[ChangeEvent],
    *,
    base_url: str,
    task_id: str | None = None,
) -> tuple[str, str] | None:
    """Aggregate one task's notified events into a single message.

    Format is frozen: the category order is 补货/新上架/售罄/变价, each category shows
    at most ``DETAIL_LIMIT`` lines, and when a category keeps back rows the
    footer counts them and links to the changes page. 任务作业额外带一条
    ``任务：`` 链接，手机上一键跳到该任务的监控详情（无任务作业没有这一行）。
    A body longer than ``BODY_LIMIT`` characters is truncated whole-line by
    whole-line from the tail, never losing the footer links. No events means
    no message.
    """
    if not events:
        return None
    title = f"【库存提醒】{task_name[:40]}"
    changes_url = f"{base_url}/changes"
    task_url = f"{base_url}/tasks/{task_id}" if task_id else ""
    entries: list[str] = []
    for event_type, label in _CATEGORIES:
        rows = [event for event in events if event.event_type == event_type]
        if not rows:
            continue
        entries.append(f"{label} {len(rows)} 条")
        entries.extend(_detail_line(event) for event in rows[:DETAIL_LIMIT])
    total = len(events)

    def render(kept: list[str]) -> str:
        shown = sum(1 for line in kept if line.startswith("· "))
        footer = (
            f"另有 {total - shown} 条，查看：{changes_url}"
            if shown < total
            else f"查看：{changes_url}"
        )
        lines = [*kept, footer]
        if task_url:
            lines.append(f"任务：{task_url}")
        return "\n".join(lines)

    while entries and len(render(entries)) > BODY_LIMIT:
        entries.pop()
    return title, render(entries)


def _dingtalk_app_target(url: str) -> tuple[str, str, str, str, bool] | None:
    """读 ``dingtalkapp://robot?secret=…&conversation=…`` 或 ``…&user=…&dm=1``。

    返回 ``(robot_code, secret, conversation_id, user_id, is_dm)``；凭证不全返回 None。
    """
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    robot_code = (parts.hostname or "").strip()
    secret = (query.get("secret") or [""])[0].strip()
    conversation = (query.get("conversation") or [""])[0].strip()
    user_id = (query.get("user") or [""])[0].strip()
    is_dm = (query.get("dm") or [""])[0] == "1"
    if not (robot_code and secret):
        return None
    if not conversation and not user_id:
        return None
    return robot_code, secret, conversation, user_id, is_dm


def build_bot_target(
    robot_code: str, robot_secret: str, *, conversation_id: str = "", user_id: str = ""
) -> str:
    """企业机器人在一个已绑定会话里的推送目标：群会话或单聊（二选一）。"""
    base = f"dingtalkapp://{quote(robot_code, safe='')}?secret={quote(robot_secret, safe='')}"
    if conversation_id:
        return f"{base}&conversation={quote(conversation_id, safe='')}"
    return f"{base}&user={quote(user_id, safe='')}&dm=1"


#: 填错凭据时给用户看的固定文案；不透出上游返回的任何内容。
DINGTALK_BAD_CREDENTIALS_TEXT = "AppKey 或 AppSecret 不对，请检查后重试。"
DINGTALK_UNREACHABLE_TEXT = "暂时连不上钉钉，请稍后再试。"


def fetch_dingtalk_token(robot_code: str, robot_secret: str, settings: Settings) -> str:
    """用 AppKey/AppSecret 换 accessToken；凭据不对或连不上都抛 ``PushTargetError``。"""
    timeout = settings.push_timeout_seconds or DEFAULT_TIMEOUT_SECONDS
    try:
        response = httpx.post(
            DINGTALK_TOKEN_URL,
            json={"appKey": robot_code, "appSecret": robot_secret},
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 - 网络问题按“连不上”处理
        raise PushTargetError(PUSH_TARGET_INVALID, DINGTALK_UNREACHABLE_TEXT) from exc
    if response.status_code >= 400:
        raise PushTargetError(PUSH_TARGET_INVALID, DINGTALK_BAD_CREDENTIALS_TEXT)
    token = str(response.json().get("accessToken") or "")
    if not token:
        raise PushTargetError(PUSH_TARGET_INVALID, DINGTALK_BAD_CREDENTIALS_TEXT)
    return token


def _send_dingtalk_app(
    target: str, title: str, body: str, settings: Settings
) -> tuple[bool, str | None]:
    """企业机器人（客户自己的应用）：换 accessToken 后按会话类型调群消息/单聊接口（不走 Apprise）。"""
    parsed = _dingtalk_app_target(target)
    if parsed is None:
        return False, PUSH_TARGET_INVALID
    robot_code, robot_secret, conversation_id, user_id, is_dm = parsed
    try:
        access_token = fetch_dingtalk_token(robot_code, robot_secret, settings)
    except PushTargetError:
        logger.warning("dingtalk app token request failed", exc_info=True)
        return False, PUSH_DELIVERY_FAILED
    payload: dict[str, object] = {
        "robotCode": robot_code,
        "msgKey": "sampleMarkdown",
        "msgParam": json.dumps(
            {"title": title, "text": _markdown_body(body)}, ensure_ascii=False
        ),
    }
    if is_dm:
        payload["userIds"] = [user_id]
        send_url = DINGTALK_DM_SEND_URL
    else:
        payload["openConversationId"] = conversation_id
        send_url = DINGTALK_GROUP_SEND_URL
    timeout = settings.push_timeout_seconds or DEFAULT_TIMEOUT_SECONDS
    try:
        response = httpx.post(
            send_url,
            headers={"x-acs-dingtalk-access-token": access_token},
            json=payload,
            timeout=timeout,
        )
    except Exception:  # noqa: BLE001
        logger.warning("dingtalk bot send raised", exc_info=True)
        return False, PUSH_DELIVERY_FAILED
    if response.status_code >= 400:
        logger.warning("dingtalk bot send rejected: HTTP %s", response.status_code)
        return False, PUSH_DELIVERY_FAILED
    return True, None


def _markdown_body(body: str) -> str:
    """钉钉的 markdown 渲染会把**单换行**吃掉：每个换行补成两个（已有的空行不重复补）。

    客户实测：库里正文是 ``补货 1 条\n· 货号 …\n查看：…``，钉钉群里收到却是一整行。
    text 类渠道（自定义 webhook / 邮件 / bark）保持单换行，不在这里改。
    """
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"(?<!\n)\n(?!\n)", "\n\n", text)


def _send_dingtalk_webhook(
    target: str, title: str, body: str, settings: Settings
) -> tuple[bool, str | None]:
    """群机器人直调 Webhook：解析 errcode，HTTP 200 但被拒也算失败。

    target 形态 ``dingtalk://[secret@]access_token/?format=markdown``
    （见 build_target）。带 secret 时按钉钉加签规则签名；正文缺关键词
    ``.00`` 时补一行参考价，保证过自定义关键词校验。
    """
    parsed = urlsplit(target)
    netloc = parsed.netloc
    secret = ""
    if "@" in netloc:
        secret, netloc = netloc.rsplit("@", 1)
        secret = unquote(secret)
    access_token = unquote(netloc.split(":", 1)[0].strip())
    if not access_token:
        return False, PUSH_TARGET_INVALID
    if DINGTALK_KEYWORD not in title and DINGTALK_KEYWORD not in body:
        body = f"{body.rstrip()}\n\n¥0{DINGTALK_KEYWORD}"
    text = f"### {title}\n\n{_markdown_body(body)}"
    params: dict[str, str] = {"access_token": access_token}
    if secret:
        timestamp = str(int(time.time() * 1000))
        sign = base64.b64encode(
            hmac.new(
                secret.encode(),
                f"{timestamp}\n{secret}".encode(),
                hashlib.sha256,
            ).digest()
        ).decode()
        params["timestamp"] = timestamp
        params["sign"] = sign
    try:
        response = httpx.post(
            DINGTALK_WEBHOOK_URL,
            params=params,
            json={"msgtype": "markdown", "markdown": {"title": title, "text": text}},
            timeout=settings.push_timeout_seconds or DEFAULT_TIMEOUT_SECONDS,
        )
    except Exception:  # noqa: BLE001 - a push must never crash its caller
        logger.warning("dingtalk webhook send raised", exc_info=True)
        return False, PUSH_DELIVERY_FAILED
    if response.status_code >= 400:
        logger.warning("dingtalk webhook rejected: HTTP %s", response.status_code)
        return False, PUSH_DELIVERY_FAILED
    try:
        errcode = response.json().get("errcode")
    except Exception:  # noqa: BLE001 - 非 JSON 响应按失败处理
        errcode = None
    if errcode != 0:
        logger.warning("dingtalk webhook rejected: errcode %s", errcode)
        return False, PUSH_DELIVERY_FAILED
    return True, None


def send_now(
    target: str, title: str, body: str, settings: Settings
) -> tuple[bool, str | None]:
    """Send one message now; returns ``(ok, error_code)`` with fixed codes."""
    scheme = urlsplit(target).scheme.lower()
    if scheme == "dingtalkapp":
        return _send_dingtalk_app(target, title, body, settings)
    if scheme == "dingtalk":
        return _send_dingtalk_webhook(target, title, body, settings)
    apobj = apprise.Apprise()
    if not apobj.add(target):
        return False, PUSH_TARGET_INVALID
    try:
        result = apobj.notify(
            title=title,
            body=body,
            body_format=apprise.NotifyFormat.MARKDOWN,
            timeout=settings.push_timeout_seconds or DEFAULT_TIMEOUT_SECONDS,
        )
    except Exception:  # noqa: BLE001 - a push must never crash its caller
        logger.warning("push send raised", exc_info=True)
        return False, PUSH_DELIVERY_FAILED
    if result:
        return True, None
    return False, PUSH_DELIVERY_FAILED


def _notified_types(task: MonitorTask | None, settings: Settings) -> list[str]:
    """Return the change types a job's events should announce.

    Task-less jobs (manual "立即检查" rounds, retries spawned after the task was
    deleted) have no per-task switches to honour. Returning nothing for them
    silently dropped every real change they detected, so they announce the
    categories instead — 其中**售罄默认不发**（客户要求「售空不要通知」，
    设 ``push_sold_out_default=true`` 可改回）。定时任务按任务自己的开关。
    """
    if task is None:
        return [
            event_type
            for event_type, _ in _CATEGORIES
            if event_type != EventType.SOLD_OUT.value or settings.push_sold_out_default
        ]
    return [
        event_type
        for event_type, enabled in (
            (EventType.RESTOCK.value, task.notify_on_restock),
            # 「某店第一次有货」属于到货类：挂在补货开关下，否则这类变化永远推不出去。
            (EventType.NEW_ARRIVAL_AT_STORE.value, task.notify_on_restock),
            (EventType.SOLD_OUT.value, task.notify_on_sold_out),
            (EventType.PRICE_CHANGE.value, task.notify_on_price_change),
        )
        if enabled
    ]


#: 无任务作业（手动检查、任务删除后的补跑）没有任务名，用统一抬头。
TASK_LESS_TITLE = "门店检查"


def push_usage(session: Session, settings: Settings, owner_user_id) -> tuple[int, int]:
    """Return ``(used_24h, cap)`` so the cap can be shown instead of silently dropping.

    ``enqueue_for_job`` and ``enqueue_system_notification`` share the same
    rolling 24 h window; when it is reached both queue nothing, so the caller
    surfaces the number to the user rather than leaving a silent gap.
    """
    since = datetime.now(UTC) - timedelta(days=1)
    used = session.execute(
        select(func.count())
        .select_from(NotificationDelivery)
        .where(
            NotificationDelivery.owner_user_id == owner_user_id,
            NotificationDelivery.created_at >= since,
        )
    ).scalar_one()
    return int(used), int(settings.push_max_per_day)


def _task_style_ids(session: Session, task: MonitorTask) -> set:
    """任务覆盖的 style_id 集合（事件按 style_id 归属，这里把货号映射成 id）。"""
    codes = [code.upper() for code in (task.style_codes or [])]
    if not codes:
        return set()
    rows = session.execute(
        select(Style.id).where(
            Style.owner_user_id == task.created_by, Style.style_code.in_(codes)
        )
    ).scalars()
    return set(rows)


def enqueue_for_job(session: Session, settings: Settings, job: ScanJob) -> int:
    """Queue one aggregated delivery per (enabled channel, task) for a finished job.

    合并采集后一个作业可能覆盖多个任务：**每个任务各推一条**（各自的开关与标题），
    事件按任务的货号/尺码过滤；单任务与无任务作业保持原有单条行为。

    Returns the number of rows created; the caller owns the transaction.
    """
    if not settings.push_enabled or job.owner_user_id is None:
        return 0
    channels = (
        session.execute(
            select(NotificationChannel).where(
                NotificationChannel.owner_user_id == job.owner_user_id,
                NotificationChannel.enabled.is_(True),
            )
        )
        .scalars()
        .all()
    )
    if not channels:
        return 0
    since = datetime.now(UTC) - timedelta(days=1)
    recent = session.execute(
        select(func.count())
        .select_from(NotificationDelivery)
        .where(
            NotificationDelivery.owner_user_id == job.owner_user_id,
            NotificationDelivery.created_at >= since,
        )
    ).scalar_one()
    if recent >= settings.push_max_per_day:
        logger.warning(
            "push daily cap reached for owner %s; job %s queues nothing",
            job.owner_user_id,
            job.id,
        )
        return 0

    task = session.get(MonitorTask, job.task_id) if job.task_id is not None else None
    events = (
        session.execute(
            select(ChangeEvent)
            .where(ChangeEvent.job_id == job.id)
            .order_by(ChangeEvent.detected_at, ChangeEvent.id)
        )
        .scalars()
        .all()
    )
    if not events:
        return 0

    # 待投递的分组：[(归属任务(None=无任务作业), 标题, 正文)]
    pending: list[tuple[MonitorTask | None, str, str]] = []
    merged_ids = getattr(job, "task_ids", None) or []
    merged_tasks = [session.get(MonitorTask, uuid.UUID(str(item))) for item in merged_ids]
    merged_tasks = [item for item in merged_tasks if item is not None]
    if merged_tasks:
        for item in merged_tasks:
            types = set(_notified_types(item, settings))
            if not types:
                continue
            style_ids = _task_style_ids(session, item)
            sizes = set(item.size_labels or [])
            subset = [
                event
                for event in events
                if event.event_type in types
                and (not style_ids or event.style_id in style_ids)
                and (not sizes or event.size_label in sizes)
            ]
            message = build_message(
                item.name,
                subset,
                base_url=settings.public_base_url,
                task_id=str(item.id),
            )
            if message is not None:
                pending.append((item, message[0], message[1]))
    else:
        types = _notified_types(task, settings)
        if types:
            message = build_message(
                task.name if task is not None else TASK_LESS_TITLE,
                [event for event in events if event.event_type in types],
                base_url=settings.public_base_url,
                task_id=str(task.id) if task is not None else None,
            )
            if message is not None:
                pending.append((task, message[0], message[1]))
    if not pending:
        return 0

    queued = set(
        session.execute(
            select(NotificationDelivery.channel_id, NotificationDelivery.task_id).where(
                NotificationDelivery.job_id == job.id
            )
        ).all()
    )
    created = 0
    for owner_task, title, body in pending:
        task_id = owner_task.id if owner_task is not None else job.task_id
        for channel in channels:
            if (channel.id, task_id) in queued:
                continue
            session.add(
                NotificationDelivery(
                    owner_user_id=job.owner_user_id,
                    channel_id=channel.id,
                    job_id=job.id,
                    task_id=task_id,
                    title=title,
                    body=body,
                    state=NotificationDeliveryState.PENDING.value,
                )
            )
            created += 1
    if created:
        session.flush()
    return created

def enqueue_system_notification(
    session: Session,
    settings: Settings,
    *,
    owner_user_id,
    title: str,
    body: str,
) -> int:
    """Queue one account-level notice to every enabled channel of an owner.

    Used when a credential truly needs re-verification: the notice reuses the
    same outbox (no scan job) so it retries and shows up in the delivery
    history; the caller owns the transaction.
    """
    if not settings.push_enabled:
        return 0
    channels = (
        session.execute(
            select(NotificationChannel).where(
                NotificationChannel.owner_user_id == owner_user_id,
                NotificationChannel.enabled.is_(True),
            )
        )
        .scalars()
        .all()
    )
    if not channels:
        return 0
    since = datetime.now(UTC) - timedelta(days=1)
    recent = session.execute(
        select(func.count())
        .select_from(NotificationDelivery)
        .where(
            NotificationDelivery.owner_user_id == owner_user_id,
            NotificationDelivery.created_at >= since,
        )
    ).scalar_one()
    if recent >= settings.push_max_per_day:
        logger.warning(
            "push daily cap reached for owner %s; system notice not queued",
            owner_user_id,
        )
        return 0
    for channel in channels:
        session.add(
            NotificationDelivery(
                owner_user_id=owner_user_id,
                channel_id=channel.id,
                job_id=None,
                task_id=None,
                title=title,
                body=body,
                state=NotificationDeliveryState.PENDING.value,
            )
        )
    session.flush()
    return len(channels)


def _backoff_seconds(settings: Settings) -> list[int]:
    try:
        values = [int(part) for part in settings.push_backoff_seconds.split(",") if part.strip()]
    except ValueError:
        return [60]
    return values or [60]


def lease_due_delivery(session: Session, settings: Settings) -> NotificationDelivery | None:
    """Claim the oldest due delivery (or a delivery whose lease expired)."""
    now = datetime.now(UTC)
    delivery = session.execute(
        select(NotificationDelivery)
        .where(
            or_(
                and_(
                    NotificationDelivery.state == NotificationDeliveryState.PENDING.value,
                    NotificationDelivery.next_attempt_at <= now,
                ),
                and_(
                    NotificationDelivery.state == DELIVERY_RUNNING,
                    NotificationDelivery.lease_until < now,
                ),
            )
        )
        .order_by(NotificationDelivery.next_attempt_at)
        .with_for_update(skip_locked=True)
        .limit(1)
    ).scalar_one_or_none()
    if delivery is None:
        return None
    delivery.state = DELIVERY_RUNNING
    delivery.lease_until = now + timedelta(seconds=DELIVERY_LEASE_SECONDS)
    session.flush()
    return delivery


def deliver(session: Session, settings: Settings, delivery: NotificationDelivery) -> None:
    """Send one leased delivery and record the outcome; commits the row."""
    channel = (
        session.get(NotificationChannel, delivery.channel_id)
        if delivery.channel_id is not None
        else None
    )
    if channel is None:
        # 渠道已被删除：这条投递没有去处，标记失败而不是无限续租。
        delivery.state = NotificationDeliveryState.FAILED.value
        delivery.lease_until = None
        delivery.attempts += 1
        delivery.last_error_code = CHANNEL_REMOVED
        delivery.last_error = CHANNEL_REMOVED_TEXT
        session.commit()
        return
    now = datetime.now(UTC)
    try:
        target = decrypt_secret(channel.target_enc)
    except Exception:  # noqa: BLE001 - an unreadable secret is a failed delivery
        logger.warning("push channel %s cannot be decrypted", channel.id, exc_info=True)
        ok, error_code = False, PUSH_DELIVERY_FAILED
    else:
        ok, error_code = send_now(target, delivery.title, delivery.body, settings)
    delivery.lease_until = None
    if ok:
        delivery.state = NotificationDeliveryState.SENT.value
        delivery.sent_at = now
        delivery.last_error_code = None
        delivery.last_error = None
        channel.last_ok_at = now
        channel.last_error_code = None
        channel.last_error = None
        channel.last_error_at = None
        session.commit()
        return
    delivery.attempts += 1
    backoff = _backoff_seconds(settings)
    if delivery.attempts > len(backoff):
        delivery.state = NotificationDeliveryState.FAILED.value
    else:
        delivery.state = NotificationDeliveryState.PENDING.value
        delivery.next_attempt_at = now + timedelta(seconds=backoff[delivery.attempts - 1])
    delivery.last_error_code = error_code
    delivery.last_error = DELIVERY_FAILED_TEXT
    channel.last_error_code = error_code
    channel.last_error = DELIVERY_FAILED_TEXT
    channel.last_error_at = now
    session.commit()


def retry_delivery(session: Session, settings: Settings, delivery: NotificationDelivery) -> None:
    """Reset a delivery so the worker picks it up immediately."""
    delivery.state = NotificationDeliveryState.PENDING.value
    delivery.attempts = 0
    delivery.next_attempt_at = datetime.now(UTC)
    delivery.lease_until = None
    delivery.last_error_code = None
    delivery.last_error = None
