"""Send workflow notifications using the dedicated Timeline Feishu bot.

Usage:
    python scripts\\send_feishu_notice.py --text "识别失败"
    python scripts\\send_feishu_notice.py --log-file <wrapper log> --exit-code 1
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from pathlib import Path
from zoneinfo import ZoneInfo

FEISHU_TIMELINE_CONFIG = Path(__file__).resolve().parents[1] / "config" / "feishu_timeline.local.json"
TENANT_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
CREATE_MESSAGE_URL = "https://open.feishu.cn/open-apis/im/v1/messages"
NOTICE_TAIL_LINES = 12
RECIPIENT_ID_TYPES = {"open_id", "union_id", "user_id", "email", "chat_id"}
TAIPEI_TIMEZONE = ZoneInfo("Asia/Taipei")


class FeishuNoticeError(RuntimeError):
    """A safe-to-log notification error that never contains credentials."""


def _load_timeline_config() -> tuple[str, str, str, str]:
    try:
        payload = json.loads(FEISHU_TIMELINE_CONFIG.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise FeishuNoticeError(f"时间线机器人本机配置不存在：{FEISHU_TIMELINE_CONFIG}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise FeishuNoticeError(f"时间线机器人本机配置无法读取：{FEISHU_TIMELINE_CONFIG}") from exc
    app_id = payload.get("app_id") if isinstance(payload, dict) else None
    app_secret = payload.get("app_secret") if isinstance(payload, dict) else None
    if not isinstance(app_id, str) or not app_id.strip() or not isinstance(app_secret, str) or not app_secret.strip():
        raise FeishuNoticeError("时间线机器人本机配置缺少 app_id 或 app_secret")
    recipient_id = payload.get("recipient_id") if isinstance(payload, dict) else None
    recipient_id_type = payload.get("recipient_id_type") if isinstance(payload, dict) else None
    if not isinstance(recipient_id, str) or not recipient_id.strip():
        raise FeishuNoticeError(
            "时间线机器人本机配置缺少 recipient_id；请填当前应用的 open_id、"
            "同开发者应用可共用的 union_id、user_id、email 或 chat_id"
        )
    if recipient_id_type not in RECIPIENT_ID_TYPES:
        allowed = ", ".join(sorted(RECIPIENT_ID_TYPES))
        raise FeishuNoticeError(f"时间线机器人本机配置的 recipient_id_type 无效；允许值：{allowed}")
    return app_id.strip(), app_secret.strip(), recipient_id.strip(), recipient_id_type


def _post_json(url: str, payload: dict, *, stage: str, token: str | None = None) -> dict:
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urlopen(request, timeout=20) as response:
            body = response.read()
    except HTTPError as exc:
        try:
            error_payload = json.loads(exc.read().decode("utf-8"))
            api_code = error_payload.get("code", "unknown") if isinstance(error_payload, dict) else "unknown"
        except (UnicodeDecodeError, json.JSONDecodeError):
            api_code = "unknown"
        raise FeishuNoticeError(
            f"飞书请求失败：stage={stage} http_status={exc.code} api_code={api_code}"
        ) from None
    except (TimeoutError, URLError, OSError) as exc:
        raise FeishuNoticeError(f"飞书网络请求失败：{type(exc).__name__}") from None
    try:
        result = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise FeishuNoticeError("飞书返回了无法解析的 JSON") from None
    if not isinstance(result, dict):
        raise FeishuNoticeError("飞书返回的数据格式错误")
    return result


def _get_tenant_access_token(app_id: str, app_secret: str) -> str:
    response = _post_json(
        TENANT_TOKEN_URL,
        {"app_id": app_id, "app_secret": app_secret},
        stage="tenant_access_token",
    )
    if response.get("code") != 0:
        raise FeishuNoticeError(f"获取机器人令牌失败：api_code={response.get('code', 'unknown')}")
    token = response.get("tenant_access_token")
    if not isinstance(token, str) or not token:
        raise FeishuNoticeError("飞书未返回机器人令牌")
    return token


def _log_tail(log_file: str) -> str:
    path = Path(log_file)
    if not path.is_file():
        return f"（日志不存在: {log_file}）"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return f"（日志读取失败: {log_file}）"
    return "\n".join(lines[-NOTICE_TAIL_LINES:])


def format_timeline_notice(
    event: str,
    started_at: datetime,
    elapsed_seconds: float,
    details: str = "",
    *,
    timeline_number: int | None = None,
    event_at: datetime | None = None,
) -> str:
    """Format a traceable timeline event in Asia/Taipei local time."""
    if started_at.tzinfo is None:
        raise ValueError("started_at must include a timezone")
    if event_at is not None and event_at.tzinfo is None:
        raise ValueError("event_at must include a timezone")
    local_start = started_at.astimezone(TAIPEI_TIMEZONE)
    local_event = (event_at or datetime.now(TAIPEI_TIMEZONE)).astimezone(TAIPEI_TIMEZONE)
    lines = [
        f"事件时间：{local_event.isoformat(timespec='seconds').replace('T', ' ')}",
        *([f"时间线：{timeline_number}"] if timeline_number is not None else []),
        f"事件：{event}",
        f"开始时间：{local_start:%H:%M:%S}",
        f"耗时：T+{max(0.0, elapsed_seconds):.1f} 秒",
    ]
    if details.strip():
        lines.append(f"详情：{details.strip()}")
    return "\n".join(lines)


def _read_workflow_start(log_file: str) -> datetime | None:
    try:
        with Path(log_file).open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                marker = "[production-stage] "
                if not line.startswith(marker):
                    continue
                try:
                    event = json.loads(line[len(marker):])
                except json.JSONDecodeError:
                    continue
                if event.get("status") != "started":
                    continue
                timestamp = event.get("timestamp_utc") or event.get("timestamp_taipei")
                if isinstance(timestamp, str):
                    parsed = datetime.fromisoformat(timestamp)
                    if parsed.tzinfo is not None:
                        return parsed
    except OSError:
        return None
    return None


def _read_workflow_timeline_number(log_file: str) -> int | None:
    try:
        with Path(log_file).open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                marker = "[production-stage] "
                if not line.startswith(marker):
                    continue
                try:
                    event = json.loads(line[len(marker):])
                    number = int(event.get("timeline_number"))
                except (json.JSONDecodeError, TypeError, ValueError, AttributeError):
                    continue
                if 1 <= number <= 999:
                    return number
    except OSError:
        return None
    return None


def send_feishu_text(text: str) -> bool:
    """Send one text message as the Timeline bot; notification failure is non-blocking."""
    if not text.strip():
        return False
    try:
        app_id, app_secret, recipient_id, recipient_id_type = _load_timeline_config()
        token = _get_tenant_access_token(app_id, app_secret)
        response = _post_json(
            f"{CREATE_MESSAGE_URL}?{urlencode({'receive_id_type': recipient_id_type})}",
            {
                "receive_id": recipient_id,
                "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            },
            stage="create_message",
            token=token,
        )
        if response.get("code") != 0:
            raise FeishuNoticeError(f"飞书拒绝发送消息：api_code={response.get('code', 'unknown')}")
        data = response.get("data") or {}
        message_id = data.get("message_id") if isinstance(data, dict) else None
    except Exception as exc:
        print(f"飞书通知发送失败（不影响主流程）：{exc}", file=sys.stderr)
        return False
    suffix = f" message_id={message_id}" if message_id else ""
    print(f"feishu notice sent via Timeline bot{suffix}")
    return True


def build_notice(log_file: str | None, exit_code: int, event: str = "搜歌全文件夹识别失败") -> str:
    started_at = _read_workflow_start(log_file) if log_file else None
    timeline_number = _read_workflow_timeline_number(log_file) if log_file else None
    if started_at is not None:
        event_at = datetime.now(started_at.tzinfo)
        elapsed_seconds = max(0.0, (event_at - started_at).total_seconds())
        header = format_timeline_notice(
            event,
            started_at,
            elapsed_seconds,
            f"退出码={exit_code}",
            timeline_number=timeline_number,
            event_at=event_at,
        )
    else:
        now = datetime.now(TAIPEI_TIMEZONE)
        lines = [f"事件时间：{now.isoformat(timespec='seconds').replace('T', ' ')}"]
        if timeline_number is not None:
            lines.append(f"时间线：{timeline_number}")
        lines.extend(
            [
                f"事件：{event}",
                "开始时间：日志未记录",
                "耗时：日志未记录",
                f"详情：退出码={exit_code}",
            ]
        )
        header = "\n".join(lines)
    if log_file:
        header += f"\n日志：{log_file}"
    tail = _log_tail(log_file) if log_file else ""
    return f"{header}\n\n{tail}" if tail else header


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--text", default=None, help="直接发送的消息文本")
    parser.add_argument("--log-file", default=None, help="Wrapper 持久化日志路径，失败时取尾部")
    parser.add_argument("--exit-code", type=int, default=1, help="失败退出码，用于消息头")
    parser.add_argument("--event", default="搜歌全文件夹识别失败", help="通知中的中文事件名称")
    args = parser.parse_args(argv)

    if args.text:
        text = args.text
    elif args.log_file:
        text = build_notice(args.log_file, args.exit_code, args.event)
    else:
        parser.error("--text 与 --log-file 至少提供一个")

    if not send_feishu_text(text):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
