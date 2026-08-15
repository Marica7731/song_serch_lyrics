"""Send a song-search workflow failure notice to Feishu.

Reuses the Feishu hub from the separate feishupy_deve repository without
modifying it: the hub module is loaded via importlib and its
``send_feishu_message_to_open_id`` sends a text message to the configured
open_id.  The feishupy_deve checkout must stay at its usual path; its hub
startup and watchdog code is only executed when this script runs.

Usage:
    python scripts\\send_feishu_notice.py --text "识别失败"
    python scripts\\send_feishu_notice.py --log-file <wrapper log> --exit-code 1
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
import warnings
from pathlib import Path

FEISHUY_DEVE_HUB = (
    Path(r"G:\codex-work\feishupy_deve")
    / "feishu_yt_plus"
    / "feishu_hub.py"
)
NOTICE_TAIL_LINES = 12


def _load_hub():
    if not FEISHUY_DEVE_HUB.is_file():
        raise RuntimeError(f"找不到飞书 hub: {FEISHUY_DEVE_HUB}")
    spec = importlib.util.spec_from_file_location(
        "feishu_hub_for_song_notice", FEISHUY_DEVE_HUB
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {FEISHUY_DEVE_HUB}")
    hub = importlib.util.module_from_spec(spec)
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=r"pkg_resources is deprecated as an API.*",
            category=UserWarning,
        )
        spec.loader.exec_module(hub)
    return hub


def _log_tail(log_file: str) -> str:
    path = Path(log_file)
    if not path.is_file():
        return f"（日志不存在: {log_file}）"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return f"（日志读取失败: {log_file}）"
    return "\n".join(lines[-NOTICE_TAIL_LINES:])


def send_feishu_text(text: str) -> bool:
    """Send one Feishu text message; never raises so callers stay safe."""
    if not text.strip():
        return False
    try:
        hub = _load_hub()
        hub.send_feishu_message_to_open_id(text)
    except Exception as exc:
        print(f"飞书通知发送异常（不影响主流程）: {exc}", file=sys.stderr)
        return False
    print("feishu notice sent")
    return True


def build_notice(log_file: str | None, exit_code: int) -> str:
    header = (
        f"🔴 搜歌全文件夹识别失败\n"
        f"exit_code={exit_code}"
    )
    if log_file:
        header += f"\n日志：{log_file}"
    tail = _log_tail(log_file) if log_file else ""
    return f"{header}\n\n{tail}" if tail else header


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--text", default=None, help="直接发送的消息文本")
    parser.add_argument("--log-file", default=None, help="Wrapper 持久化日志路径，失败时取尾部")
    parser.add_argument("--exit-code", type=int, default=1, help="失败退出码，用于消息头")
    args = parser.parse_args(argv)

    if args.text:
        text = args.text
    elif args.log_file:
        text = build_notice(args.log_file, args.exit_code)
    else:
        parser.error("--text 与 --log-file 至少提供一个")

    if not send_feishu_text(text):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
