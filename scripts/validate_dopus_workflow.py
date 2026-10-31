from __future__ import annotations

import argparse
import json
import locale
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class CommandExpectation:
    toolbar_label: str
    user_command: str
    filename: str
    bat_name: str
    required_text: str = ""


EXPECTATIONS = (
    CommandExpectation(
        toolbar_label="全文件评论获取",
        user_command="全文件评论获取",
        filename="全文件评论获取.ouc",
        bat_name="run_comment_songlist_mini.bat",
        required_text="comment_audit",
    ),
    CommandExpectation(
        toolbar_label="全文件夹识别",
        user_command="全文件夹识别",
        filename="全文件夹识别.ouc",
        bat_name="run_comment_timestamp_precheck.bat",
        required_text="--asr-mode all --asr-source audio_first",
    ),
    CommandExpectation(
        toolbar_label="评论优先识别",
        user_command="评论优先识别",
        filename="全文件夹识别（评论优先）.ouc",
        bat_name="run_comment_timestamp_precheck.bat",
        required_text="--asr-mode needs_asr --asr-source audio_first",
    ),
    CommandExpectation(
        toolbar_label="时间线编号SOP",
        user_command="时间线编号SOP",
        filename="时间线编号SOP.ouc",
        bat_name="run_timeline_number_sop.bat",
    ),
    CommandExpectation(
        toolbar_label="ASR时间戳批量识别",
        user_command="ASR时间戳批量识别",
        filename="ASR时间戳批量识别.ouc",
        bat_name="run_asr_only_gpt_timestamp_batch.bat",
    ),
)

QUOTA_DEPENDENCY_PATTERNS = (
    re.compile(r"""(?:^|[\s"'&])codex(?:\.exe)?(?:[\s"'&]|$)""", re.IGNORECASE),
    re.compile(r"\bchatgpt\b", re.IGNORECASE),
    re.compile(r"\bapi\.openai\.com\b", re.IGNORECASE),
    re.compile(r"\bOPENAI_API_KEY\b", re.IGNORECASE),
    re.compile(r"/v1/(?:chat/)?completions\b", re.IGNORECASE),
)


class ValidationError(RuntimeError):
    pass


def _parse_xml(path: Path) -> ET.Element:
    try:
        return ET.parse(path).getroot()
    except (OSError, ET.ParseError) as exc:
        raise ValidationError(f"XML 无法解析: {path}: {exc}") from exc


def _instruction_text(element: ET.Element) -> str:
    return "\n".join(
        (node.text or "").strip()
        for node in element.findall(".//instruction")
        if (node.text or "").strip()
    )


def _toolbar_commands(toolbar_path: Path) -> dict[str, str]:
    root = _parse_xml(toolbar_path)
    commands: dict[str, str] = {}
    for button in root.findall(".//button"):
        label_node = button.find("./label")
        if label_node is None or not (label_node.text or "").strip():
            continue
        commands[(label_node.text or "").strip()] = _instruction_text(button)
    return commands


def _assert_no_quota_dependency(text: str, source: Path) -> None:
    for pattern in QUOTA_DEPENDENCY_PATTERNS:
        if pattern.search(text):
            raise ValidationError(
                f"发现 Codex/ChatGPT/OpenAI API 额度依赖: {source}: {pattern.pattern}"
            )


def _absolute_bat_paths(text: str) -> list[Path]:
    return [
        Path(match.group(0))
        for match in re.finditer(
            r"[A-Za-z]:\\[^\"\r\n]*?\.bat\b",
            text,
            re.IGNORECASE,
        )
    ]


def _normalized_path(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def validate_static(
    repo_root: Path,
    toolbar_path: Path,
    installed_commands_dir: Path,
    *,
    require_repo_installed_identical: bool = True,
    expectations: tuple[CommandExpectation, ...] = EXPECTATIONS,
) -> dict[str, Any]:
    repo_root = repo_root.resolve()
    toolbar_path = toolbar_path.resolve()
    installed_commands_dir = installed_commands_dir.resolve()
    repo_commands_dir = repo_root / "dopus_user_commands"

    if not toolbar_path.is_file():
        raise ValidationError(f"缺少活动工具栏: {toolbar_path}")
    if not repo_commands_dir.is_dir():
        raise ValidationError(f"缺少仓库 UserCommand 模板目录: {repo_commands_dir}")
    if not installed_commands_dir.is_dir():
        raise ValidationError(f"缺少已安装 UserCommand 目录: {installed_commands_dir}")

    toolbar_commands = _toolbar_commands(toolbar_path)
    checks: list[dict[str, Any]] = []

    for expected in expectations:
        toolbar_instruction = toolbar_commands.get(expected.toolbar_label, "")
        if expected.user_command not in toolbar_instruction:
            raise ValidationError(
                f"活动工具栏按钮未调用预期 UserCommand: "
                f"{expected.toolbar_label} -> {expected.user_command}"
            )

        repo_ouc = repo_commands_dir / expected.filename
        installed_ouc = installed_commands_dir / expected.filename
        if not repo_ouc.is_file():
            raise ValidationError(f"缺少仓库模板: {repo_ouc}")
        if not installed_ouc.is_file():
            raise ValidationError(f"缺少已安装 UserCommand: {installed_ouc}")

        _parse_xml(repo_ouc)
        _parse_xml(installed_ouc)
        repo_installed_identical = repo_ouc.read_bytes() == installed_ouc.read_bytes()
        if require_repo_installed_identical and not repo_installed_identical:
            raise ValidationError(f"仓库模板与已安装 UserCommand 不一致: {expected.filename}")

        command_text = _instruction_text(_parse_xml(installed_ouc))
        if expected.bat_name not in command_text:
            raise ValidationError(
                f"UserCommand 未调用预期 BAT: {expected.filename} -> {expected.bat_name}"
            )
        if expected.required_text and expected.required_text not in command_text:
            raise ValidationError(
                f"UserCommand 缺少固定模式参数: "
                f"{expected.filename} -> {expected.required_text}"
            )
        _assert_no_quota_dependency(command_text, installed_ouc)

        bat_path = repo_root / expected.bat_name
        if not bat_path.is_file():
            raise ValidationError(f"缺少 BAT: {bat_path}")
        command_bat_paths = _absolute_bat_paths(command_text)
        if not command_bat_paths:
            raise ValidationError(f"UserCommand 未使用绝对 BAT 路径: {expected.filename}")
        expected_bat_path = bat_path.resolve()
        normalized_command_bats = {
            _normalized_path(path) for path in command_bat_paths
        }
        if normalized_command_bats != {_normalized_path(expected_bat_path)}:
            raise ValidationError(
                f"UserCommand BAT 路径不是当前仓库: {expected.filename}: "
                f"expected={expected_bat_path}, actual="
                f"{', '.join(str(path) for path in command_bat_paths)}"
            )
        bat_text = bat_path.read_text(encoding="utf-8-sig")
        if 'pushd "%~dp0"' not in bat_text:
            raise ValidationError(f"BAT 未固定回到仓库目录: {bat_path}")
        if not re.search(r"exit\s+/b\s+%[A-Za-z_][A-Za-z0-9_]*%", bat_text, re.IGNORECASE):
            raise ValidationError(f"BAT 未透传 Python 退出码: {bat_path}")
        if expected.bat_name == "run_timeline_number_sop.bat":
            if (
                "scripts\\timeline_console_tee.py" not in bat_text
                or "--timeline-spec" not in bat_text
                or '"%~1"' not in bat_text
            ):
                raise ValidationError(f"时间线 SOP BAT 未把时间线选择器传给本地编排脚本: {bat_path}")
            tee_path = repo_root / "scripts" / "timeline_console_tee.py"
            tee_text = tee_path.read_text(encoding="utf-8") if tee_path.is_file() else ""
            tee_lines = [
                line
                for line in bat_text.splitlines()
                if "timeline_console_tee.py" in line
            ]
            if (
                "dopus_launcher_console.log" not in bat_text
                or len(tee_lines) != 1
                or "--log-file \"%CONSOLE_LOG%\"" not in tee_lines[0]
                or "--timeline-spec \"%~1\"" not in tee_lines[0]
                or not re.search(r"echo\s+\[%DATE%\s+%TIME%\].*SOP", bat_text, re.IGNORECASE)
                or "timeline_number_sop.py" not in tee_text
            ):
                raise ValidationError(f"时间线 SOP BAT 未实时显示并持久记录带时间戳的进度/终态: {bat_path}")
        elif expected.bat_name == "run_asr_only_gpt_timestamp_batch.bat":
            required = (
                "scripts\\asr_only_gpt_timestamp_batch.py",
                '"%TARGETS%"',
                "py -3.11 -X utf8 -u",
            )
            if any(marker not in bat_text for marker in required):
                raise ValidationError(f"ASR 时间戳批次 BAT 未把目标列表交给 Python 批次脚本: {bat_path}")
            batch_script = repo_root / "scripts" / "asr_only_gpt_timestamp_batch.py"
            script_text = batch_script.read_text(encoding="utf-8") if batch_script.is_file() else ""
            user_command = repo_root / "dopus_user_commands" / "ASR时间戳批量识别.ouc"
            user_command_text = user_command.read_text(encoding="utf-8") if user_command.is_file() else ""
            if (
                "most_recent_resumable_or_complete" not in script_text
                or "validate_complete_receipts" not in script_text
                or "继续后续 BV" not in script_text
                or "--no-feishu" not in script_text
                or "--publish-comment" not in script_text
                or "--publish-comment" not in user_command_text
                or "MsgBox" not in user_command_text
                or "--publish-comment" not in bat_text
            ):
                raise ValidationError(f"ASR 时间戳批次脚本缺少续跑、评论开关、回执校验或逐项续行逻辑: {batch_script}")
        elif "python -m app.cli" not in bat_text:
            raise ValidationError(f"BAT 未调用本地 app.cli: {bat_path}")
        if expected.bat_name == "run_comment_timestamp_precheck.bat":
            if any(ord(char) < 32 and char not in "\r\n\t" for char in bat_text):
                raise ValidationError(f"comment precheck BAT contains a control character: {bat_path}")
            if (
                not re.search(r"\bchcp\s+65001\b", bat_text, re.IGNORECASE)
                or 'set "PYTHONUTF8=1"' not in bat_text
                or 'set "PYTHONIOENCODING=utf-8"' not in bat_text
            ):
                raise ValidationError(
                    f"comment precheck BAT missing UTF-8 console/Python environment: {bat_path}"
                )
            if not re.search(r'set\s+"LOG_FILE=', bat_text, re.IGNORECASE):
                raise ValidationError(f"comment precheck BAT missing persistent log path: {bat_path}")
            if (
                "--validate-completed-log" not in bat_text
                or "validate_asr_completion.py" not in bat_text
                or "--normalize-log" not in bat_text
                or "-1073740791" not in bat_text
                or "3221226505" not in bat_text
            ):
                raise ValidationError(f"comment precheck BAT missing no-ASR completion validation mode: {bat_path}")
            if not re.search(r'type\s+"%LOG_FILE%"', bat_text, re.IGNORECASE):
                raise ValidationError(f"comment precheck BAT does not replay persistent log: {bat_path}")
            if not re.search(r'if\s+not\s+"%ERR%"\s*==\s*"0"', bat_text, re.IGNORECASE):
                raise ValidationError(f"comment precheck BAT does not check nonzero exit code: {bat_path}")
            if not re.search(r'\bpause\b', bat_text, re.IGNORECASE):
                raise ValidationError(f"comment precheck BAT does not pause on failure: {bat_path}")
            if (
                "--remote-asr auto" not in bat_text
                or "--remote-asr-host daily-song-list-mac" not in bat_text
            ):
                raise ValidationError(
                    f"comment precheck BAT missing default Windows + Mac ASR: {bat_path}"
                )
            identify_commands = [
                line
                for line in bat_text.splitlines()
                if re.search(r"\bpython\s+-m\s+app\.cli\s+full-folder-identify\b", line, re.IGNORECASE)
            ]
            if any("--delete-small-direct-videos-mb" in line for line in identify_commands):
                raise ValidationError(
                    f"comment precheck BAT must preserve source videos and use EDL-scoped render cleanup: {bat_path}"
                )
            v3_flag_is_conditionally_enabled = (
                re.search(
                    r'set\s+"BILIUP_TITLE_V3_ARG=--biliup-title-v3"',
                    bat_text,
                    re.IGNORECASE,
                )
                and re.search(
                    r'if\s+/I\s+"%SONG_SERCH_SKIP_BILIUP_TITLE_V3%"\s*==\s*"1"',
                    bat_text,
                    re.IGNORECASE,
                )
                and all("%BILIUP_TITLE_V3_ARG%" in line for line in identify_commands)
            )
            v3_flag_is_explicit = all("--biliup-title-v3" in line for line in identify_commands)
            if len(identify_commands) < 2 or not (
                v3_flag_is_explicit or v3_flag_is_conditionally_enabled
            ):
                raise ValidationError(
                    f"comment precheck BAT must enable V3 by default for the main and resume runs, "
                    f"with an explicit Timeline SOP defer switch: {bat_path}"
                )
            if any(
                not re.search(r'--render-output-root\s+"E:\\clip\\a"', line, re.IGNORECASE)
                for line in identify_commands
            ):
                raise ValidationError(
                    f"comment precheck BAT must resolve V3 context from E:\\clip\\a for every run: {bat_path}"
                )
            cleanup_commands = [
                line
                for line in bat_text.splitlines()
                if re.search(r"\bpython\s+-m\s+app\.cli\s+cleanup-ignored-rendered-slices\b", line, re.IGNORECASE)
            ]
            if len(cleanup_commands) < 2 or any(
                '"%ROOT%" "E:\\clip\\a"' not in line
                or "--max-mb 5" not in line
                or "--stable-seconds 8" not in line
                for line in cleanup_commands
            ):
                raise ValidationError(
                    f"comment precheck BAT must clean only EDL-ignored stable render slices after main/resume: {bat_path}"
                )
            teardown_branch = re.search(
                r":normalize_teardown(?P<body>.*?)(?=:auto_resume_after_teardown)",
                bat_text,
                re.IGNORECASE | re.DOTALL,
            )
            if not teardown_branch or not re.search(
                r"cleanup-ignored-rendered-slices",
                teardown_branch.group("body"),
                re.IGNORECASE,
            ):
                raise ValidationError(
                    f"comment precheck BAT must clean EDL-ignored slices after strict teardown completion: {bat_path}"
                )
        _assert_no_quota_dependency(bat_text, bat_path)

        checks.append(
            {
                "toolbar_label": expected.toolbar_label,
                "user_command": expected.user_command,
                "ouc": str(installed_ouc),
                "bat": str(bat_path),
                "command_bat": str(expected_bat_path),
                "mode": expected.required_text or "mini",
                "repo_installed_identical": repo_installed_identical,
                "xml_ok": True,
                "quota_independent": True,
            }
        )

    return {
        "status": "ok",
        "toolbar": str(toolbar_path),
        "installed_commands_dir": str(installed_commands_dir),
        "checks": checks,
    }


def _decode_output(raw: bytes) -> str:
    encodings = ("utf-8-sig", locale.getpreferredencoding(False), "cp936")
    for encoding in dict.fromkeys(encodings):
        try:
            return raw.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def run_mini_blackbox(
    bat_path: Path,
    target_root: Path,
    timeout_seconds: int,
) -> dict[str, Any]:
    bat_path = bat_path.resolve()
    if not bat_path.is_file():
        raise ValidationError(f"mini 黑盒 BAT 不存在: {bat_path}")
    if not target_root.is_dir():
        raise ValidationError(f"mini 黑盒目标目录不存在: {target_root}")

    comspec = os.environ.get("COMSPEC", "cmd.exe")
    try:
        completed = subprocess.run(
            [comspec, "/d", "/c", str(bat_path), str(target_root)],
            cwd=bat_path.parent,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_seconds,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValidationError(f"mini 黑盒执行失败: {exc}") from exc

    stdout = _decode_output(completed.stdout)
    stderr = _decode_output(completed.stderr)
    if completed.returncode != 0:
        raise ValidationError(
            f"mini 黑盒退出码={completed.returncode}; stderr={stderr.strip()}"
        )

    start = stdout.find("{")
    end = stdout.rfind("}")
    if start < 0 or end < start:
        raise ValidationError("mini 黑盒没有输出 JSON")
    try:
        payload = json.loads(stdout[start : end + 1])
    except json.JSONDecodeError as exc:
        raise ValidationError(f"mini 黑盒 JSON 无法解析: {exc}") from exc

    required = (
        "video_count",
        "comment_candidate_complete_count",
        "needs_check_count",
        "comment_song_total",
    )
    missing = [key for key in required if key not in payload]
    if missing:
        raise ValidationError(f"mini 黑盒结果缺少字段: {', '.join(missing)}")

    return {
        "exit_code": completed.returncode,
        **{key: payload[key] for key in required},
        "output": payload.get("output", ""),
    }


def _default_appdata_root() -> Path:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        raise ValidationError("APPDATA 未设置，请显式传入 --appdata-root")
    return Path(appdata) / "GPSoftware" / "Directory Opus"


def _find_active_toolbar(appdata_root: Path) -> Path:
    buttons_dir = appdata_root / "Buttons"
    preferred = [buttons_dir / "应用.dop", buttons_dir / "Applications.dop"]
    candidates = preferred + sorted(
        path for path in buttons_dir.glob("*.dop") if path not in preferred
    )
    required_labels = {item.toolbar_label for item in EXPECTATIONS}
    for path in candidates:
        if not path.is_file():
            continue
        try:
            commands = _toolbar_commands(path)
        except ValidationError:
            continue
        if required_labels.issubset(commands):
            return path
    raise ValidationError(
        f"未找到同时包含全部目标按钮的活动工具栏：{buttons_dir}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="验证 DOpus 工具栏 -> UserCommand -> BAT -> 本地 CLI 调用链。"
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
    )
    parser.add_argument("--appdata-root", type=Path)
    parser.add_argument(
        "--toolbar-path",
        type=Path,
        help="Validate the selected toolbar file instead of auto-detecting one.",
    )
    parser.add_argument("--run-mini-root", type=Path)
    parser.add_argument("--timeout-seconds", type=int, default=180)
    parser.add_argument(
        "--allow-installed-template-drift",
        action="store_true",
        help="Validate the installed command semantics without rewriting user toolbar settings.",
    )
    parser.add_argument(
        "--only-user-command",
        action="append",
        choices=[item.user_command for item in EXPECTATIONS],
        help="Validate only the named UserCommand; may be repeated.",
    )
    args = parser.parse_args(argv)

    try:
        appdata_root = args.appdata_root or _default_appdata_root()
        selected_expectations = tuple(
            item
            for item in EXPECTATIONS
            if not args.only_user_command or item.user_command in args.only_user_command
        )
        report = validate_static(
            repo_root=args.repo_root,
            toolbar_path=args.toolbar_path or _find_active_toolbar(appdata_root),
            installed_commands_dir=appdata_root / "UserCommands",
            require_repo_installed_identical=not args.allow_installed_template_drift,
            expectations=selected_expectations,
        )
        if args.run_mini_root:
            mini_check = next(
                (item for item in report["checks"] if item["mode"] == "mini"),
                None,
            )
            if mini_check is None:
                raise ValidationError("静态验证结果缺少 mini UserCommand")
            report["mini_blackbox"] = run_mini_blackbox(
                bat_path=Path(mini_check["command_bat"]),
                target_root=args.run_mini_root.resolve(),
                timeout_seconds=args.timeout_seconds,
            )
    except ValidationError as exc:
        print(f"DOPUS_VALIDATION_FAILED: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(
        "DOPUS_VALIDATION_OK "
        f"commands={len(report['checks'])} "
        f"mini={'yes' if 'mini_blackbox' in report else 'no'}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
