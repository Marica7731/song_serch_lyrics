from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote
from urllib.request import Request, urlopen


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from scripts.send_feishu_notice import format_timeline_notice, send_feishu_text

RUNS_ROOT = Path(r"G:\codex-work\_timeline_sop_runs")
RENDER_OUTPUT_ROOT = Path(r"E:\clip\a")
ASR_WRAPPER = REPO_ROOT / "run_comment_timestamp_precheck.bat"
RESOLVE_WORKER = REPO_ROOT / "scripts" / "resolve_timeline_sop_worker.py"
DEFAULT_RESOLVE_INSTALL_ROOT = Path(r"G:\DaVinci Resolve")
EXPORT_WAIT_SECONDS = 120
ASR_TIMEOUT_SECONDS = 12 * 60 * 60
SOURCE_STABLE_SECONDS = 8.0
SOURCE_SETTLE_AFTER_RENDER_SECONDS = 45.0
MAIN_POLL_SECONDS = 1.0
AUTO_RESUME_RETRY_BASE_SECONDS = 5.0
BILIUP_IMPORT_LOCK = threading.Lock()
MCP_STARTUP_RETRY_SECONDS = 10 * 60.0
MCP_STARTUP_RETRY_INTERVAL_SECONDS = 2.0
MCP_DISCOVERY_MISS = "No running Biliup MCP server found on localhost ports 8765-8780"
MCP_IMPORT_RECONCILE_SECONDS = 90.0
MCP_IMPORT_RECONCILE_INTERVAL_SECONDS = 2.0
MCP_IMPORT_ABSENT_READBACKS_REQUIRED = 3
MCP_IMPORT_ABSENT_CONFIRM_SECONDS = 20.0
MCP_IMPORT_MAX_ATTEMPTS = 2
VIDEO_ID_RE = re.compile(r"\[([A-Za-z0-9_-]{11})\]")
DATE_ID_RE = re.compile(r"\[(\d{4}-\d{2}-\d{2})\]\[([A-Za-z0-9_-]{11})\]")
PERSISTENT_LOG_RE = re.compile(r'Persistent log:\s*"?(.+?)"?\s*$', re.IGNORECASE)
TERMINAL_ASR_KEYS = {
    "root_dir",
    "workflow_finished_at",
    "workflow_elapsed_seconds",
    "merged_markdown_prompts",
    "results",
}
LANE_PLAN = {
    "resolve_export_render": {
        "depends_on": "DOpus timeline-number input and an open Resolve project",
        "target_duration_seconds": 43_200,
        "target_basis": "12-hour observation bound",
    },
    "asr": {
        "depends_on": "verified ALE/EDL export and source manifest",
        "target_duration_seconds": 43_200,
        "target_basis": "12-hour observation bound",
    },
    "biliup_account_selection": {
        "depends_on": "local Biliup MCP server and one eligible account",
        "target_duration_seconds": 30,
        "target_basis": "soft target",
    },
    "biliup_import": {
        "depends_on": "Resolve render output, stable file count, and eligible account",
        "target_duration_seconds": 150,
        "target_basis": "per-source soft target",
    },
    "private_publish_and_web_gpt": {
        "depends_on": "ASR source prompts and private GitHub publishing; independent of Resolve and Biliup import",
        "target_duration_seconds": 90,
        "target_basis": "browser prompt-submission confirmation deadline",
    },
}


def _stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _safe_console_print(text: str, *, file: Any = None, flush: bool = True) -> None:
    stream = file or sys.stdout
    try:
        print(text, file=stream, flush=flush)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "utf-8"
        printable = str(text).encode(encoding, errors="backslashreplace").decode(encoding)
        print(printable, file=stream, flush=flush)


def _supervision_prompt_card(
    timeline_number: int,
    started_at: str,
    run_root: Path,
    *,
    resuming: bool,
) -> str:
    mode = "自动续跑" if resuming else "按钮启动"
    run_path = str(run_root.resolve())
    return (
        "\n"
        "========== Timeline SOP 监督目标卡 =========\n"
        f"时间线：{timeline_number}\n"
        f"本轮启动时间：{started_at}\n"
        f"卡片生成时间：{_stamp()}\n"
        f"运行目录：{run_path}\n"
        f"启动方式：{mode}\n"
        "说明：以下是给 Codex/飞书转发的监督目标，不是发给网页 GPT 的歌曲提示词。\n"
        "\n"
        "可直接转发：\n"
        f"请监督并修正 Timeline {timeline_number} SOP（运行目录：{run_path}）。"
        "持续跟进 Resolve、ASR、Biliup 导入和网页 GPT 提交，发现异常就修复并从已完成回执续跑，"
        "不要把失败或跳过当作完成，也不要重复渲染、重复导入或重复提交已完成/状态不明的动作。"
        "完成条件是 Resolve 渲染完成；ASR 与 GPT 提示词保留全部有效来源及必需字段，15 秒以下片段不进入 ASR/GPT、"
        "其渲染成片在 Biliup 导入前清理；合集命中但无专属模板时使用独立的有合集兜底，未命中合集时使用独立的无合集兜底，"
        "其他有效成片进入正确的 Biliup 队列；网页 GPT 有本轮新的 submitted 回执。"
        "来源上下文正常使用运行清单与 G:\\VTUBER；只有正常映射因代码问题失败时才按视频 ID 最后兜底回查，"
        "并保留可追溯日志。不要自动投稿。最终按实际回执报告各 lane 终态。\n"
        "========== 监督目标卡结束 ==========\n"
    )


def _emit_supervision_prompt_card(
    timeline_number: int,
    started_at: str,
    run_root: Path,
    *,
    resuming: bool,
) -> Path:
    card = _supervision_prompt_card(timeline_number, started_at, run_root, resuming=resuming)
    card_path = run_root / "codex_supervision_prompt.txt"
    _safe_console_print(card)
    try:
        card_path.write_text(card, encoding="utf-8")
    except OSError as exc:
        _safe_console_print(f"[supervision_card] 保存失败；控制台内容仍可转发：{type(exc).__name__}: {exc}")
    return card_path


def _configure_console_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(errors="backslashreplace")
        except (OSError, ValueError):
            continue


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _notify_gpt_submission_once(
    run_root: Path,
    timeline_number: int,
    run_started: datetime,
    receipt: dict[str, Any],
) -> bool:
    """Notify once after a durable submitted receipt; notification errors never change submission state."""
    if str(receipt.get("status") or "") != "submitted":
        return False
    job_id = str(receipt.get("job_id") or "")
    if not job_id:
        return False

    notice_path = run_root / "gpt_submission_notice.json"
    previous = _read_json(notice_path) or {}
    if previous.get("status") == "sent" and str(previous.get("job_id") or "") == job_id:
        return False

    now = datetime.now(timezone.utc).astimezone(run_started.tzinfo)
    event_time = now
    submitted_at = receipt.get("browser_submitted_at")
    try:
        if submitted_at is not None:
            event_time = datetime.fromtimestamp(
                float(submitted_at), tz=timezone.utc
            ).astimezone(run_started.tzinfo)
    except (TypeError, ValueError, OSError, OverflowError):
        event_time = now
    elapsed_seconds = max(0.0, (event_time - run_started).total_seconds())
    prompt_path = str(receipt.get("prompt_path") or "")
    details = (
        f"job={job_id}；证据={receipt.get('submission_proof') or 'submitted'}；"
        f"HTTP={receipt.get('http_status') or '未知'}；链接数={receipt.get('sent_link_count') or 0}；"
        f"提示词={prompt_path}"
    )
    notice = format_timeline_notice(
        "网页 GPT 提交成功",
        event_time,
        elapsed_seconds,
        details,
        timeline_number=timeline_number,
    )
    attempt_count = int(previous.get("attempt_count") or 0) + 1
    try:
        _atomic_json(
            notice_path,
            {
                "status": "dispatching",
                "job_id": job_id,
                "attempt_count": attempt_count,
                "updated_at": _stamp(),
            },
        )
    except OSError as exc:
        try:
            _append_log(
                run_root / "timeline_sop_failure.log",
                f"[{_stamp()}] GPT 成功通知回执暂存失败：{exc}\n",
            )
        except OSError:
            pass
    try:
        sent = bool(send_feishu_text(notice))
        error = "" if sent else "Feishu notifier returned false"
    except Exception as exc:  # noqa: BLE001 - a notification failure must not undo a submitted prompt.
        sent = False
        error = f"{type(exc).__name__}: {exc}"
    status = "sent" if sent else "failed"
    try:
        _atomic_json(
            notice_path,
            {
                "status": status,
                "job_id": job_id,
                "attempt_count": attempt_count,
                "updated_at": _stamp(),
                "error": error,
            },
        )
    except OSError as exc:
        try:
            _append_log(
                run_root / "timeline_sop_failure.log",
                f"[{_stamp()}] GPT 成功通知结果回执写入失败：{exc}\n",
            )
        except OSError:
            pass
    error_suffix = f" error={error}" if error else ""
    try:
        with (run_root / "production_feishu_notices.log").open("a", encoding="utf-8") as stream:
            stream.write(
                f"[gpt-submission-notice] {_stamp()} timeline_number={timeline_number} "
                f"job_id={job_id} status={status} attempt={attempt_count}"
                f"{error_suffix}\n"
            )
    except OSError:
        pass
    return sent


class RunLedger:
    def __init__(
        self,
        run_root: Path,
        timeline_number: int,
        *,
        started_at: str | None = None,
        elapsed_offset_seconds: float = 0.0,
        initial_state: dict[str, Any] | None = None,
    ):
        self.run_root = run_root
        self.started_monotonic = time.monotonic()
        self.elapsed_offset_seconds = max(
            0.0,
            elapsed_offset_seconds,
            float((initial_state or {}).get("elapsed_seconds") or 0.0),
        )
        self.state_path = run_root / "timeline_sop_state.json"
        self.events_path = run_root / "timeline_sop_events.jsonl"
        self._lane_started: dict[str, float] = {}
        self.state = initial_state or {
            "schema": "timeline-number-sop/v1",
            "run_id": run_root.name,
            "timeline_number": timeline_number,
            "started_at": started_at or _stamp(),
            "updated_at": _stamp(),
            "lanes": {},
            "lane_plan": LANE_PLAN,
            "manual_submission": "required_after_user_review",
            "automatic_submission_called": False,
        }
        self.state.setdefault("lanes", {})
        self.state.setdefault("lane_plan", LANE_PLAN)
        self.state.setdefault("manual_submission", "required_after_user_review")
        self.state["automatic_submission_called"] = False
        self._write()

    def _write(self) -> None:
        now = time.monotonic()
        self.state["updated_at"] = _stamp()
        self.state["elapsed_seconds"] = round(
            self.elapsed_offset_seconds + now - self.started_monotonic,
            3,
        )
        for lane, started in self._lane_started.items():
            current = self.state["lanes"].get(lane)
            if not isinstance(current, dict) or current.get("state") != "running":
                continue
            elapsed = round(now - started, 3)
            current["elapsed_seconds"] = elapsed
            target = (LANE_PLAN.get(lane) or {}).get("target_duration_seconds")
            current["variance_seconds"] = round(elapsed - target, 3) if target is not None else None
        _atomic_json(self.state_path, self.state)

    def record(
        self,
        lane: str,
        state: str,
        detail: str = "",
        expected_checkpoint: str = "",
        next_action: str = "",
    ) -> None:
        now = time.monotonic()
        current = dict(self.state["lanes"].get(lane) or {})
        plan = LANE_PLAN.get(lane, {})
        current["depends_on"] = plan.get("depends_on", "")
        current["target_duration_seconds"] = plan.get("target_duration_seconds")
        current["target_basis"] = plan.get("target_basis", "")
        if state == "running" and lane not in self._lane_started:
            self._lane_started[lane] = now
            current["started_at"] = _stamp()
        current.update({"state": state, "updated_at": _stamp()})
        if expected_checkpoint:
            current["expected_checkpoint"] = expected_checkpoint
        if detail:
            current["detail"] = detail
        if lane in self._lane_started:
            elapsed = round(now - self._lane_started[lane], 3)
            current["elapsed_seconds"] = elapsed
            target = plan.get("target_duration_seconds")
            current["variance_seconds"] = round(elapsed - target, 3) if target is not None else None
        if state in {"completed", "failed", "partial", "timed_out", "skipped"} and lane in self._lane_started:
            current["finished_at"] = _stamp()
        if next_action:
            current["next_action"] = next_action
        elif state == "running":
            current["next_action"] = "Poll the recorded checkpoint, update elapsed time, and continue the next ready independent lane"
        elif state in {"failed", "partial", "timed_out"}:
            current["next_action"] = "Inspect this lane's receipt and log; resume only this lane without repeating completed imports or sends"
        elif state == "completed":
            current["next_action"] = "Keep its receipt and continue dependent lanes"
        elif state == "skipped":
            current["next_action"] = "Continue with independent lanes; retain the skip reason"
        self.state["lanes"][lane] = current
        self._write()
        event = {
            "timestamp": _stamp(),
            "elapsed_seconds": round(
                self.elapsed_offset_seconds + now - self.started_monotonic,
                3,
            ),
            "lane": lane,
            "state": state,
            "detail": detail,
            "expected_checkpoint": expected_checkpoint,
        }
        with self.events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
            handle.flush()
        checkpoint = expected_checkpoint or detail
        if checkpoint:
            checkpoint = " ".join(checkpoint.split())[:240]
        suffix = f" | {checkpoint}" if checkpoint else ""
        _safe_console_print(
            f"[{event['timestamp']}] +{event['elapsed_seconds']:.1f}s [{lane}] {state}{suffix}"
        )


class TimelineRunLock:
    def __init__(self, timeline_number: int, *, lock_name: str | None = None):
        self.path = RUNS_ROOT / ".locks" / (lock_name or f"Timeline{timeline_number}.lock")
        self.token = f"{os.getpid()} {_stamp()}"

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            try:
                existing_record = self.path.read_text(encoding="utf-8").strip()
                owner_pid, separator, owner_started_at = existing_record.partition(" ")
                owner_started = datetime.fromisoformat(owner_started_at) if separator else None
                pid = int(owner_pid)
            except (OSError, ValueError):
                owner_started = None
                pid = 0
                existing_record = ""

            owner_is_running = (
                _timeline_lock_owner_is_running(pid, owner_started)
                if pid > 0 and owner_started is not None
                else None
            )
            age = time.time() - self.path.stat().st_mtime
            if owner_is_running is True:
                _append_launcher_event(
                    f"[{_stamp()}] status=lock_rejected reason=owner_running pid={pid} started_at={owner_started.isoformat()}\n",
                )
                raise RuntimeError(
                    f"Timeline workflow is already running under PID {pid} "
                    f"(started {owner_started.isoformat()}); lock: {self.path}"
                ) from exc
            if owner_is_running is None and age < 12 * 60 * 60:
                _append_launcher_event(
                    f"[{_stamp()}] status=lock_rejected reason=owner_unverifiable pid={pid or 'unknown'} age_seconds={int(age)}\n",
                )
                raise RuntimeError(
                    f"Cannot verify the owner of the recent timeline lock: {self.path}; "
                    "see G:\\codex-work\\_timeline_sop_runs\\dopus_launcher.log"
                ) from exc

            current_record = self.path.read_text(encoding="utf-8").strip()
            if current_record != existing_record:
                raise RuntimeError(
                    f"Timeline lock changed while its owner was checked; retry the button: {self.path}"
                ) from exc
            self.path.unlink()
            reason = "owner_not_running" if owner_is_running is False else "expired_unverifiable_lock"
            _append_launcher_event(
                f"[{_stamp()}] status=stale_lock_reclaimed reason={reason} pid={pid or 'unknown'} age_seconds={int(age)}\n",
            )
            try:
                descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError as retry_exc:
                raise RuntimeError(
                    f"Another timeline workflow started while the stale lock was reclaimed: {self.path}"
                ) from retry_exc
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(self.token + "\n")
        _append_launcher_event(
            f"[{_stamp()}] status=lock_acquired pid={os.getpid()} token_started_at={self.token.split(' ', 1)[1]}\n",
        )

    def release(self) -> None:
        try:
            if self.path.is_file() and self.path.read_text(encoding="utf-8").strip() == self.token:
                self.path.unlink()
                _append_launcher_event(
                    f"[{_stamp()}] status=lock_released pid={os.getpid()}\n",
                )
        except OSError:
            pass


def _timeline_lock_owner_is_running(pid: int, lock_started_at: datetime) -> bool | None:
    """Return whether the PID still owns this lock; None means the owner is unverifiable."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return None
        return True

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    )
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        error = ctypes.get_last_error()
        return False if error in (6, 87) else None  # invalid handle / PID does not exist

    try:
        creation = wintypes.FILETIME()
        exit_time = wintypes.FILETIME()
        kernel_time = wintypes.FILETIME()
        user_time = wintypes.FILETIME()
        exit_code = wintypes.DWORD()
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        ) or not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return None
        if exit_code.value != 259:  # STILL_ACTIVE
            return False
        creation_ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        created_epoch = creation_ticks / 10_000_000 - 11_644_473_600
        created_at = datetime.fromtimestamp(created_epoch).astimezone()
        # A reused PID belongs to a process created after the lock timestamp.
        return created_at.timestamp() <= lock_started_at.timestamp() + 5
    finally:
        kernel32.CloseHandle(handle)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def parse_timeline_numbers(specification: str) -> list[int]:
    """Parse one timeline number, inclusive ranges, and comma/space-separated lists."""
    normalized = re.sub(r"\s*[-~～]\s*", "-", str(specification or "").strip())
    if not normalized:
        raise ValueError("enter a timeline number, range, or list")
    tokens = re.split(r"[\s,，;；、]+", normalized)
    numbers: list[int] = []
    for token in tokens:
        if not token:
            continue
        match = re.fullmatch(r"(\d{1,3})(?:-(\d{1,3}))?", token)
        if not match:
            raise ValueError(f"invalid timeline selector: {token!r}")
        start = int(match.group(1))
        end = int(match.group(2) or start)
        if not 1 <= start <= 999 or not 1 <= end <= 999:
            raise ValueError("timeline numbers must be between 1 and 999")
        if end < start:
            raise ValueError(f"timeline range runs backwards: {token!r}")
        numbers.extend(range(start, end + 1))
    if not numbers:
        raise ValueError("enter at least one timeline number")
    if len(set(numbers)) != len(numbers):
        raise ValueError("timeline selector contains a duplicate number")
    return numbers


def _append_log(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()


def _append_launcher_event(line: str) -> None:
    try:
        _append_log(RUNS_ROOT / "dopus_launcher.log", line)
    except OSError as exc:
        print(
            f"TIMELINE_SOP_LAUNCHER_LOG_FAILURE: {type(exc).__name__}: {exc}; {line.strip()}",
            file=sys.stderr,
            flush=True,
        )


def _resolve_worker_runtime() -> tuple[Path, Path, Path, Path]:
    install_root = Path(os.environ.get("RESOLVE_INSTALL_ROOT") or DEFAULT_RESOLVE_INSTALL_ROOT).resolve()
    python_executable = Path(
        os.environ.get("RESOLVE_PYTHON_EXECUTABLE")
        or install_root / "ResolvePython" / "ResolvePython.exe"
    ).resolve()
    script_modules = Path(
        os.environ.get("RESOLVE_SCRIPT_API")
        or install_root / "ResolvePython" / "lib" / "modules"
    ).resolve()
    script_library = Path(
        os.environ.get("RESOLVE_SCRIPT_LIB") or install_root / "fusionscript.dll"
    ).resolve()
    return install_root, python_executable, script_modules, script_library


def _resolve_worker_failure_detail(
    exit_code: int | None,
    worker_state: dict[str, Any],
    console_path: Path,
    timeout_seconds: int,
) -> str:
    if exit_code is None:
        return (
            f"Resolve worker timed out after {timeout_seconds}s before ALE/EDL export; "
            f"the worker was stopped. Log: {console_path}"
        )
    worker_error = str(
        worker_state.get("error")
        or worker_state.get("render_error")
        or "worker exited without a terminal error receipt"
    )
    return (
        f"Resolve worker exited before ALE/EDL export (exit={exit_code}): "
        f"{worker_error}. Log: {console_path}"
    )


def _start_resolve_worker(timeline_number: int, run_root: Path, console_path: Path) -> subprocess.Popen[Any]:
    install_root, python_executable, script_modules, script_library = _resolve_worker_runtime()
    required_paths = (
        ("Resolve Python executable", python_executable, python_executable.is_file()),
        ("Resolve scripting modules", script_modules, script_modules.is_dir()),
        ("Resolve scripting library", script_library, script_library.is_file()),
    )
    missing = [f"{label}: {path}" for label, path, exists in required_paths if not exists]
    if missing:
        raise FileNotFoundError("Resolve scripting runtime is incomplete: " + "; ".join(missing))
    command = [
        str(python_executable),
        str(RESOLVE_WORKER),
        "--timeline-number",
        str(timeline_number),
        "--run-root",
        str(run_root),
        "--render-output-root",
        str(RENDER_OUTPUT_ROOT),
    ]
    environment = os.environ.copy()
    environment.update(
        {
            "RESOLVE_INSTALL_ROOT": str(install_root),
            "RESOLVE_PYTHON_EXECUTABLE": str(python_executable),
            "RESOLVE_SCRIPT_API": str(script_modules),
            "RESOLVE_SCRIPT_LIB": str(script_library),
        }
    )
    with console_path.open("w", encoding="utf-8") as output:
        process = subprocess.Popen(
            command,
            cwd=REPO_ROOT,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    return process


def _start_resolve_batch_worker(plan_path: Path, state_path: Path, console_path: Path) -> subprocess.Popen[Any]:
    install_root, python_executable, script_modules, script_library = _resolve_worker_runtime()
    required_paths = (
        ("Resolve Python executable", python_executable, python_executable.is_file()),
        ("Resolve scripting modules", script_modules, script_modules.is_dir()),
        ("Resolve scripting library", script_library, script_library.is_file()),
    )
    missing = [f"{label}: {path}" for label, path, exists in required_paths if not exists]
    if missing:
        raise FileNotFoundError("Resolve scripting runtime is incomplete: " + "; ".join(missing))
    command = [
        str(python_executable),
        str(REPO_ROOT / "scripts" / "resolve_timeline_sop_batch_worker.py"),
        "--batch-plan",
        str(plan_path),
        "--state",
        str(state_path),
        "--render-output-root",
        str(RENDER_OUTPUT_ROOT),
    ]
    environment = os.environ.copy()
    environment.update(
        {
            "RESOLVE_INSTALL_ROOT": str(install_root),
            "RESOLVE_PYTHON_EXECUTABLE": str(python_executable),
            "RESOLVE_SCRIPT_API": str(script_modules),
            "RESOLVE_SCRIPT_LIB": str(script_library),
        }
    )
    with console_path.open("w", encoding="utf-8") as output:
        return subprocess.Popen(
            command,
            cwd=REPO_ROOT,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


def _start_resolve_batch_observer(state_path: Path, console_path: Path) -> subprocess.Popen[Any]:
    """Reconnect to recorded Resolve jobs after the coordinator or queue worker exits."""
    install_root, python_executable, script_modules, script_library = _resolve_worker_runtime()
    required_paths = (
        ("Resolve Python executable", python_executable, python_executable.is_file()),
        ("Resolve scripting modules", script_modules, script_modules.is_dir()),
        ("Resolve scripting library", script_library, script_library.is_file()),
    )
    missing = [f"{label}: {path}" for label, path, exists in required_paths if not exists]
    if missing:
        raise FileNotFoundError("Resolve scripting runtime is incomplete: " + "; ".join(missing))
    command = [
        str(python_executable),
        str(REPO_ROOT / "scripts" / "resolve_timeline_sop_batch_worker.py"),
        "--state",
        str(state_path),
        "--observe-existing",
        "--render-output-root",
        str(RENDER_OUTPUT_ROOT),
    ]
    environment = os.environ.copy()
    environment.update(
        {
            "RESOLVE_INSTALL_ROOT": str(install_root),
            "RESOLVE_PYTHON_EXECUTABLE": str(python_executable),
            "RESOLVE_SCRIPT_API": str(script_modules),
            "RESOLVE_SCRIPT_LIB": str(script_library),
        }
    )
    with console_path.open("a", encoding="utf-8") as output:
        return subprocess.Popen(
            command,
            cwd=REPO_ROOT,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


class _ResolveRunStateProcess:
    """Expose a batch worker's per-timeline receipt through the Popen poll interface."""

    def __init__(self, state_path: Path):
        self.state_path = state_path

    def poll(self) -> int | None:
        state = _read_json(self.state_path) or {}
        status = str(state.get("render_state") or "")
        if status in {"completed"}:
            return 0
        if status in {"failed", "timed_out"}:
            return 3
        return None

    @property
    def returncode(self) -> int | None:
        return self.poll()


def _tee_output(stream: Any, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", errors="replace") as handle:
        for line in iter(stream.readline, ""):
            handle.write(line)
            handle.flush()
        stream.close()


def _terminate_process_tree(process: subprocess.Popen[Any], timeout_seconds: float = 15.0) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout_seconds,
            check=False,
        )
    else:
        process.terminate()
    try:
        process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5.0)


def _start_asr(run_root: Path, log_dir: Path, console_path: Path) -> tuple[subprocess.Popen[Any], threading.Thread]:
    if not ASR_WRAPPER.is_file():
        raise FileNotFoundError(f"ASR wrapper is missing: {ASR_WRAPPER}")
    extra = [
        "--asr-mode",
        "all",
        "--asr-source",
        "audio_first",
        "--asr-audio-format",
        "wav",
        "--no-publish-github",
    ]
    cmdline = subprocess.list2cmdline([str(ASR_WRAPPER), str(run_root), *extra])
    environment = os.environ.copy()
    environment["SONG_SERCH_LOG_DIR"] = str(log_dir)
    environment["SONG_SERCH_NO_PAUSE"] = "1"
    process = subprocess.Popen(
        ["cmd.exe", "/d", "/s", "/c", cmdline],
        cwd=REPO_ROOT,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if process.stdout is None:
        raise RuntimeError("Could not capture ASR wrapper output")
    reader = threading.Thread(target=_tee_output, args=(process.stdout, console_path), daemon=True)
    reader.start()
    return process, reader


def _find_persistent_asr_log(console_path: Path, fallback_log_dir: Path) -> Path | None:
    try:
        lines = console_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return None
    # The wrapper console is append-only across automatic retries. The newest
    # persistent-log line belongs to the latest attempt; selecting the first
    # line can bind a successful retry to an obsolete, incomplete log.
    for line in reversed(lines):
        match = PERSISTENT_LOG_RE.search(line.strip())
        if match:
            candidate = Path(match.group(1).strip().strip('"'))
            if candidate.is_file():
                return candidate
    candidates = sorted(
        fallback_log_dir.glob("song_serch_lyrics_comment_timestamp_*.log"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def _parse_asr_terminal_json(log_path: Path, expected_root: Path) -> dict[str, Any]:
    text = log_path.read_text(encoding="utf-8-sig", errors="replace")
    decoder = json.JSONDecoder()
    found: dict[str, Any] | None = None
    cursor = 0
    while True:
        start = text.find("{", cursor)
        if start < 0:
            break
        try:
            value, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            cursor = start + 1
            continue
        cursor = max(end, start + 1)
        if not isinstance(value, dict) or not TERMINAL_ASR_KEYS.issubset(value):
            continue
        try:
            if Path(str(value.get("root_dir") or "")).resolve() == expected_root.resolve():
                found = value
        except OSError:
            continue
    if found is None:
        raise RuntimeError("The ASR log has no terminal summary for this exact timeline run")
    if not isinstance(found.get("results"), list) or not found.get("merged_markdown_prompts"):
        raise RuntimeError("The ASR terminal summary is incomplete or contains no merged prompt")
    return found


def _select_account(client: Any) -> int:
    accounts = client.call_tool("list_accounts", {})
    if isinstance(accounts, dict):
        accounts = accounts.get("accounts") or accounts.get("items") or []
    eligible = [
        item
        for item in accounts
        if isinstance(item, dict)
        and not bool(item.get("expired"))
        and int(item.get("uid") or 0) > 0
    ]
    if len(eligible) != 1:
        raise RuntimeError(
            f"Expected one non-expired Bilibili account for this automatic import; found {len(eligible)}"
        )
    return int(eligible[0]["uid"])


def _source_output_folder(output_root: Path, source_name: str) -> Path:
    root = output_root.expanduser().resolve()
    folder_name = Path(source_name).stem
    folder = (root / folder_name).resolve()
    if not folder_name or folder.parent != root:
        raise RuntimeError(f"Invalid Resolve Source Name output folder: {folder}")
    return folder


def _source_output_files(output_root: Path, video_id: str, source_name: str) -> list[Path]:
    folder = _source_output_folder(output_root, source_name)
    files: list[Path] = []
    if not folder.is_dir():
        return files
    for item in folder.glob("V1-*.mp4"):
        if not item.is_file():
            continue
        match = VIDEO_ID_RE.search(item.stem)
        if match and match.group(1) == video_id:
            files.append(item)
    return sorted(files, key=lambda item: item.name.casefold())


def _source_output_snapshot(
    output_root: Path,
    video_id: str,
    source_name: str,
    expected_count: int,
    render_started_epoch: float,
) -> tuple[tuple[Any, ...], str]:
    folder = _source_output_folder(output_root, source_name)
    if not folder.is_dir():
        return (), "source_output_folder_not_found"
    files = _source_output_files(output_root, video_id, source_name)
    expected_stem = Path(source_name).stem
    expected_name = re.compile(rf"^V1-\d+_{re.escape(expected_stem)}$")
    if len(files) < expected_count:
        return (), f"rendering_files={len(files)}/{expected_count}"
    if len(files) > expected_count:
        return (), f"unexpected_extra_files={len(files)}/{expected_count}"
    unexpected_names = [item.name for item in files if not expected_name.fullmatch(item.stem)]
    if unexpected_names:
        return (), "filename_does_not_match_Source_Name=" + ", ".join(unexpected_names)
    if any(item.stat().st_size <= 0 for item in files):
        return (), "empty_render_file"
    if any(item.stat().st_mtime < render_started_epoch - 2 for item in files):
        return (), "stale_file_from_before_this_render"
    snapshot = tuple((item.name, item.stat().st_size, item.stat().st_mtime_ns) for item in files)
    return snapshot, "ready_to_stabilize"


def _render_allows_source_import(render_state: str, render_started_epoch: float | None) -> bool:
    """Allow a source to enter Biliup once its own rendered group is stable."""
    return render_started_epoch is not None and render_state in {"running", "completed"}


def _append_short_clip_cleanup_log(run_root: Path, event: dict[str, Any]) -> None:
    log_path = run_root / "logs" / "short_clip_cleanup.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"at": _stamp(), **event}, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _prepare_short_slice_import_plan(run_root: Path, sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from app.songfind.short_slice_policy import short_slice_details, timeline_event_durations

    source_ids = {str(item.get("video_id") or "") for item in sources}
    durations = timeline_event_durations(run_root, source_ids, require_all_selected=True)
    short_by_source = short_slice_details(durations)
    planned: list[dict[str, Any]] = []
    for source in sources:
        video_id = str(source.get("video_id") or "")
        event_numbers = {int(value) for value in source.get("event_numbers") or []}
        source_durations = durations.get(video_id, {})
        if not event_numbers or event_numbers != set(source_durations):
            raise RuntimeError(
                f"短片段策略的运行清单与 ALE/EDL 事件不一致：{video_id} "
                f"manifest={sorted(event_numbers)} edl={sorted(source_durations)}"
            )
        raw_count = int(source.get("expected_count") or 0)
        if raw_count != len(event_numbers):
            raise RuntimeError(
                f"短片段策略的运行清单事件数不一致：{video_id} expected={raw_count} events={len(event_numbers)}"
            )
        short_events = short_by_source.get(video_id, [])
        planned_source = {
            **source,
            "render_expected_count": raw_count,
            "short_slice_events": short_events,
            "import_expected_count": raw_count - len(short_events),
            "short_slice_threshold_seconds": 15,
        }
        if planned_source["import_expected_count"] < 0:
            raise RuntimeError(f"短片段数量超过渲染事件数：{video_id}")
        planned.append(planned_source)
    _atomic_json(run_root / "source_import_plan.json", {"sources": planned})
    return planned


def _cleanup_short_rendered_clips(
    output_root: Path,
    run_root: Path,
    source: dict[str, Any],
) -> dict[str, Any]:
    """Delete only the planned short Resolve output clips before Universal Import."""
    video_id = str(source.get("video_id") or "")
    source_name = str(source.get("source_name") or "")
    raw_expected = int(source.get("render_expected_count") or source.get("expected_count") or 0)
    import_expected = int(source.get("import_expected_count") or 0)
    short_events = [item for item in source.get("short_slice_events") or [] if isinstance(item, dict)]
    receipt_path = run_root / "short_clip_cleanup" / f"{video_id}.json"
    receipt = _read_json(receipt_path) or {}
    folder = _source_output_folder(output_root, source_name).resolve()
    output_files = _source_output_files(output_root, video_id, source_name)
    prior_events = {
        int(item.get("event_number") or 0): item
        for item in receipt.get("clips", [])
        if isinstance(item, dict) and int(item.get("event_number") or 0) > 0
    }
    if not prior_events and len(output_files) != raw_expected:
        raise RuntimeError(
            f"短片段清理前渲染组尚未齐全：{video_id} {len(output_files)}/{raw_expected}"
        )
    receipt.update({
        "video_id": video_id,
        "source_name": source_name,
        "output_folder": str(folder),
        "threshold_seconds": 15,
        "render_expected_count": raw_expected,
        "import_expected_count": import_expected,
        "status": "cleaning",
        "updated_at": _stamp(),
        "clips": list(prior_events.values()),
    })
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_json(receipt_path, receipt)

    for short_event in short_events:
        event_number = int(short_event.get("event_number") or 0)
        duration = float(short_event.get("edl_duration_seconds") or 0.0)
        if event_number <= 0 or duration >= 15:
            raise RuntimeError(f"短片段清单无效：{video_id} {short_event}")
        matches = [
            path for path in output_files
            if (match := re.match(r"^V1-(\d+)_", path.name, re.IGNORECASE))
            and int(match.group(1)) == event_number
        ]
        previous = prior_events.get(event_number)
        if len(matches) > 1:
            raise RuntimeError(f"短片段输出重复：{video_id}#{event_number} {matches}")
        if not matches:
            if previous and previous.get("state") in {"delete_pending", "deleted"}:
                previous.update({"state": "deleted", "recovered_after_restart": True, "deleted_at": previous.get("deleted_at") or _stamp()})
                prior_events[event_number] = previous
                receipt.update({"clips": list(prior_events.values()), "updated_at": _stamp()})
                _atomic_json(receipt_path, receipt)
                continue
            raise RuntimeError(f"短片段成片缺失且没有删除回执：{video_id}#{event_number}")
        path = matches[0]
        if path.is_symlink() or path.resolve().parent != folder:
            raise RuntimeError(f"短片段路径不在 Resolve 来源输出目录，拒绝删除：{path}")
        entry = {
            "event_number": event_number,
            "file_name": path.name,
            "path": str(path.resolve()),
            "edl_duration_seconds": duration,
            "size_bytes": path.stat().st_size,
            "mtime_ns": path.stat().st_mtime_ns,
            "state": "delete_pending",
            "updated_at": _stamp(),
        }
        prior_events[event_number] = entry
        receipt.update({"clips": list(prior_events.values()), "updated_at": _stamp()})
        _atomic_json(receipt_path, receipt)
        _append_short_clip_cleanup_log(run_root, {"video_id": video_id, **entry, "action": "delete_rendered_short_clip"})
        path.unlink()
        entry.update({"state": "deleted", "deleted_at": _stamp()})
        receipt.update({"clips": list(prior_events.values()), "updated_at": _stamp()})
        _atomic_json(receipt_path, receipt)
        _append_short_clip_cleanup_log(run_root, {"video_id": video_id, **entry, "action": "rendered_short_clip_deleted"})
        output_files.remove(path)

    remaining = _source_output_files(output_root, video_id, source_name)
    short_numbers = {int(item.get("event_number") or 0) for item in short_events}
    remaining_numbers = {
        int(match.group(1))
        for path in remaining
        if (match := re.match(r"^V1-(\d+)_", path.name, re.IGNORECASE))
    }
    if len(remaining) != import_expected or short_numbers & remaining_numbers:
        raise RuntimeError(
            f"短片段清理回读与导入清单不一致：{video_id} "
            f"remaining={len(remaining)}/{import_expected} short_still_present={sorted(short_numbers & remaining_numbers)}"
        )
    receipt.update({
        "status": "completed",
        "updated_at": _stamp(),
        "finished_at": _stamp(),
        "deleted_count": len(short_events),
        "remaining_files": [str(path.resolve()) for path in remaining],
    })
    _atomic_json(receipt_path, receipt)
    if not short_events:
        _append_short_clip_cleanup_log(run_root, {"video_id": video_id, "action": "no_short_rendered_clips", "remaining_count": len(remaining)})
    return receipt


def _ensure_timeline_v3_prompt(
    *,
    run_root: Path,
    sources: list[dict[str, Any]],
    asr_summary: dict[str, Any],
    prompt_paths: list[Path],
    timeline_text: str,
) -> Path:
    from app.cli import (
        MERGED_GPT_PROMPT_V3,
        _build_biliup_v3_context,
        _merge_gpt_prompt,
    )
    from scripts.publish_prompts_github import V3_MARKER, _v3_context_source_ids

    source_ids = list(dict.fromkeys(str(item["video_id"]).strip() for item in sources))
    if not source_ids or any(not video_id for video_id in source_ids):
        raise RuntimeError("Timeline V3 prompt requires a source video ID for every source")
    v3_path = run_root / MERGED_GPT_PROMPT_V3

    def contains_complete_naming_context(text: str) -> bool:
        if V3_MARKER not in text:
            return False
        context_ids, incomplete_ids = _v3_context_source_ids(text)
        return context_ids == source_ids and not incomplete_ids

    # Source identity and dates come from the run manifest and G:\VTUBER.
    # Resolve output folders are only render/import artifacts and must not be
    # coupled to ASR or naming-context assembly.
    context = _build_biliup_v3_context(run_root, source_ids)
    context = dict(context)
    naming_prompt = str(context.get("naming_prompt") or "")
    items_by_id = {
        str(item.get("video_id") or "").strip(): item
        for item in context.get("items", [])
        if isinstance(item, dict) and str(item.get("video_id") or "").strip()
    }
    context_items = [items_by_id[video_id] for video_id in source_ids if video_id in items_by_id]
    missing_ids: list[str] = []
    for video_id in source_ids:
        item = items_by_id.get(video_id)
        if not item:
            missing_ids.append(video_id)
            continue
        required_values = (
            str(item.get("original_title") or "").strip(),
            str(item.get("app_template") or "").strip(),
            str(item.get("resolved_title_skeleton") or "").strip(),
        )
        if video_id not in naming_prompt or not all(required_values):
            missing_ids.append(video_id)
            continue
        if any(value not in naming_prompt for value in required_values):
            missing_ids.append(video_id)
    if missing_ids:
        diagnostics = {
            str(item.get("video_id") or "*"): str(item.get("reason") or "")[:300]
            for item in context.get("context_errors", [])
            if isinstance(item, dict)
        }
        details = "; ".join(f"{video_id}: {diagnostics.get(video_id, '命名上下文缺少原标题或模板骨架')}" for video_id in missing_ids)
        _atomic_json(
            run_root / "biliup_v3_context.json",
            {
                "generated_at": _stamp(),
                "complete": False,
                "source_video_ids": source_ids,
                "received_video_ids": list(items_by_id),
                "missing_video_ids": missing_ids,
                "diagnostics": diagnostics,
            },
        )
        raise RuntimeError(f"V3 命名上下文未覆盖全部来源：{details}")

    context["items"] = context_items
    context["context_errors"] = []
    _atomic_json(
        run_root / "biliup_v3_context.json",
        {
            "generated_at": _stamp(),
            "complete": True,
            "source_video_ids": source_ids,
            "items": context_items,
        },
    )
    merge_result = _merge_gpt_prompt(
        [str(path) for path in prompt_paths],
        output=str(v3_path),
        timeline_text=timeline_text,
        biliup_context=context,
    )
    rebuilt_path = Path(str(merge_result["output"]))
    rebuilt_text = rebuilt_path.read_text(encoding="utf-8-sig")
    if not contains_complete_naming_context(rebuilt_text):
        raise RuntimeError("生成的 V3 提示词没有保留每个来源的原标题、APP 模板和完整标题骨架")
    return rebuilt_path


def _prepare_publish_and_send(
    *,
    timeline_number: int,
    run_root: Path,
    sources: list[dict[str, Any]],
    asr_summary: dict[str, Any],
    state_path: Path,
    local_config_root: Path,
    run_started: datetime,
    existing_handoff_state: dict[str, Any] | None = None,
    existing_publish_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from app.cli import MERGED_GPT_PROMPT_V3, _build_edl_timeline_text
    from scripts.chatgpt_web_bridge import (
        ensure_default_browser_bridge,
        load_bridge_settings,
        prepare_background_chatgpt_tab,
        send_to_default_browser_chatgpt,
    )
    from scripts.publish_prompts_github import _safe_git_output, publish

    handoff_state: dict[str, Any] = dict(
        existing_handoff_state
        or {
            "updated_at": _stamp(),
            "github_state": "starting",
            "chatgpt_state": "waiting",
        }
    )
    prompt_paths = sorted(
        {
            Path(str(path)).resolve()
            for result in asr_summary.get("results", [])
            if isinstance(result, dict)
            for path in (result.get("web_search_prompt_files") or [])
            if str(path) and Path(str(path)).is_file()
        }
    )
    if not prompt_paths:
        raise RuntimeError("ASR terminal summary did not identify any source-level web search prompts")
    all_source_ids = [str(item["video_id"]) for item in sources]
    timeline_text = _build_edl_timeline_text(run_root, all_source_ids or None)
    previous_prompt_path = Path(str(handoff_state.get("prompt_path") or "")).resolve()
    previous_prompt_bytes = (
        previous_prompt_path.read_bytes()
        if existing_handoff_state is not None and previous_prompt_path.is_file()
        else None
    )
    # Validate or rebuild the V3 file before opening a browser tab. A resumed
    # pre-send handoff may contain an older generic/V2 artifact; never reuse it.
    merged_path = _ensure_timeline_v3_prompt(
        run_root=run_root,
        sources=sources,
        asr_summary=asr_summary,
        prompt_paths=prompt_paths,
        timeline_text=timeline_text,
    )
    v3_prompt_matches_saved_handoff = (
        existing_handoff_state is not None
        and previous_prompt_path == merged_path.resolve()
        and previous_prompt_bytes == merged_path.read_bytes()
        and merged_path.name == MERGED_GPT_PROMPT_V3
    )
    bridge = load_bridge_settings(local_config_root)
    bridge_log = run_root / "logs" / "default_browser_bridge.log"
    tab_prepare_receipt_path = run_root / "chatgpt_tab_prepare_receipt.json"
    tab_prepare_receipt: dict[str, Any] = {
        "timeline_number": timeline_number,
        "started_at": _stamp(),
        "status": "requesting",
        "automatic_retry": False,
    }

    def record_tab_prepare_status(snapshot: dict[str, Any]) -> None:
        tab_prepare_receipt.update(snapshot)
        _atomic_json(tab_prepare_receipt_path, tab_prepare_receipt)

    try:
        bridge_receipt = ensure_default_browser_bridge(
            base_url=bridge["base_url"],
            log_path=bridge_log,
            timeout_seconds=45.0,
        )
        # The extension version is diagnostic metadata, not a substitute for a
        # live tab-creation/page-ready receipt. The runner explicitly requests
        # a page-ready tab below and fails on that concrete acknowledgement.
        extension_version = str(bridge_receipt["health"].get("extension_version") or "")
        tab_prepare_receipt["extension_version"] = extension_version or None
        tab_prepare_receipt["bridge_health_checked_at"] = _stamp()
        _atomic_json(tab_prepare_receipt_path, tab_prepare_receipt)
        tab_prepare_result = prepare_background_chatgpt_tab(
            base_url=bridge["base_url"],
            timeline_number=timeline_number,
            timeout_seconds=60.0,
            status_observer=record_tab_prepare_status,
        )
        tab_prepare_receipt.update(tab_prepare_result)
        extension_version = str(tab_prepare_result.get("extension_version") or extension_version)
        tab_prepare_receipt["extension_version"] = extension_version or None
        tab_prepare_receipt["finished_at"] = _stamp()
        _atomic_json(tab_prepare_receipt_path, tab_prepare_receipt)
    except Exception as exc:  # noqa: BLE001 - reject before publishing or queueing when the handoff worker is stale.
        detail = f"{type(exc).__name__}: {exc}"
        tab_request_id = str(getattr(exc, "tab_request_id", "") or tab_prepare_receipt.get("request_id") or "")
        tab_prepare_receipt.update(
            {
                "status": "failed_before_send",
                "finished_at": _stamp(),
                "error": detail,
                "tab_request_id": tab_request_id,
            }
        )
        _atomic_json(tab_prepare_receipt_path, tab_prepare_receipt)
        send_receipt = {
            "timeline_number": timeline_number,
            "started_at": _stamp(),
            "status": "not_sent",
            "error": detail,
            "automatic_retry": False,
            "bridge_log": str(bridge_log),
            "prompt_path": str(handoff_state.get("prompt_path") or ""),
            "prompt_archive_path": str(handoff_state.get("prompt_archive_path") or ""),
            "github_target": str(handoff_state.get("github_target") or ""),
            "tab_request_id": tab_request_id,
        }
        _atomic_json(run_root / "chatgpt_send_receipt.json", send_receipt)
        handoff_state.update(
            {
                "github_state": handoff_state.get("github_state") if existing_handoff_state is not None else "not_attempted",
                "chatgpt_state": "failed_before_send",
                "chatgpt_detail": detail,
                "updated_at": _stamp(),
            }
        )
        _atomic_json(state_path, handoff_state)
        raise RuntimeError(f"ChatGPT handoff was not sent: {detail}") from exc

    archive_root = str((existing_publish_result or {}).get("target") or "")
    prior_raw_links = [str(item) for item in (handoff_state.get("github_raw_links") or [])]
    receipt_links = [str(item) for item in ((existing_publish_result or {}).get("raw_links") or [])]
    prior_archive_path = Path(archive_root) / merged_path.name if archive_root else Path()
    reuse_published_v3 = (
        v3_prompt_matches_saved_handoff
        and merged_path.parent == run_root.resolve()
        and bool(existing_publish_result)
        and existing_publish_result.get("pushed") is True
        and bool(prior_raw_links)
        and prior_raw_links == receipt_links
        and str(handoff_state.get("github_target") or "") == archive_root
        and str(handoff_state.get("prompt_archive_path") or "") == str(prior_archive_path)
    )
    if reuse_published_v3:
        archive_target = existing_publish_result
    else:
        # A missing, stale, or non-V3 saved handoff is repaired by publishing
        # the rebuilt V3 file; it is not turned into a user-facing dead end.
        try:
            archive_target = publish(
                merged_path,
                prompt_paths,
                run_root.name,
                comment_jsons=[run_root / "youtube_comment_raw" / f"{video_id}.info.json" for video_id in all_source_ids],
                allow_unverified_comments=True,
            )
        except Exception as exc:  # noqa: BLE001 - persist the real failure before propagating it.
            exception_message = _safe_git_output(f"{type(exc).__name__}: {exc}")
            exception_traceback = _safe_git_output(traceback.format_exc())
            archive_target = {
                "published": 0,
                "pushed": False,
                "failed_stage": "publish_call_exception",
                "exception_type": type(exc).__name__,
                "exception_message": exception_message,
                "exception_traceback": exception_traceback,
                "reason": exception_message,
                "prompt_path": str(merged_path),
                "recorded_at": _stamp(),
            }
        _atomic_json(run_root / "github_publish_receipt.json", archive_target)
    if not archive_target.get("pushed") or not archive_target.get("raw_links"):
        failure_fields = {
            key: archive_target[key]
            for key in (
                "failed_stage",
                "command",
                "returncode",
                "stdout",
                "stderr",
                "reason",
                "push_attempts",
                "exception_type",
                "exception_message",
                "exception_traceback",
                "prompt_path",
                "recorded_at",
            )
            if key in archive_target
        }
        handoff_state.update(
            {
                "prompt_path": str(merged_path),
                "github_state": "failed",
                "github_detail": str(archive_target.get("reason") or "private V3 prompt push did not complete"),
                "github_failure": failure_fields,
                "updated_at": _stamp(),
            }
        )
        _atomic_json(state_path, handoff_state)
        raise RuntimeError(handoff_state["github_detail"])
    raw_links = [str(item) for item in archive_target["raw_links"]]
    archived_prompt_path = Path(str(archive_target["target"])) / merged_path.name
    handoff_state.update(
        {
            "prompt_path": str(merged_path),
            "prompt_protocol": "biliup-title-naming/v3",
            "prompt_count": len(prompt_paths),
            "prompt_archive_path": str(archived_prompt_path),
            "github_state": "completed",
            "github_target": str(archive_target.get("target") or ""),
            "github_raw_links": raw_links,
            "github_finished_at": handoff_state.get("github_finished_at") or _stamp(),
            "chatgpt_state": "starting_bridge",
            "updated_at": _stamp(),
        }
    )
    _atomic_json(state_path, handoff_state)
    existing_publish_result = archive_target

    send_receipt = {
        "timeline_number": timeline_number,
        "started_at": _stamp(),
        "status": "queued",
        "raw_links": raw_links,
        "prompt_path": str(handoff_state.get("prompt_path") or ""),
        "prompt_archive_path": str(handoff_state.get("prompt_archive_path") or ""),
        "github_target": str(handoff_state.get("github_target") or ""),
        "bridge_started_by_this_call": bridge_receipt.get("started_by_this_call", False),
        "bridge_health_checked_at": _stamp(),
        "extension_version": extension_version,
        "prepared_tab_request_id": str(tab_prepare_receipt.get("request_id") or ""),
        "background_tab_creation": "confirmed_page_ready_before_prompt_queue",
        "background_tab_created_at": tab_prepare_receipt.get("tab_created_at"),
        "background_chatgpt_page_ready_at": tab_prepare_receipt.get("page_ready_at"),
    }
    _atomic_json(run_root / "chatgpt_send_receipt.json", send_receipt)
    handoff_state.update({"chatgpt_state": "queued", "chatgpt_started_at": send_receipt["started_at"], "updated_at": _stamp()})
    _atomic_json(state_path, handoff_state)

    def record_browser_status(snapshot: dict[str, Any]) -> None:
        observed_at = str(snapshot.get("observed_at") or _stamp())
        observed_status = str(snapshot.get("status") or "unknown_or_failed")
        send_receipt.update(
            {
                "status": observed_status,
                "job_id": str(snapshot.get("job_id") or ""),
                "last_status_observed_at": observed_at,
            }
        )
        if snapshot.get("submitted_at") is not None:
            send_receipt["browser_submitted_at"] = snapshot["submitted_at"]
        if snapshot.get("tab_created_at") is not None:
            send_receipt["background_tab_created_at"] = snapshot["tab_created_at"]
        if snapshot.get("prepared_tab_request_id"):
            send_receipt["prepared_tab_request_id"] = str(snapshot["prepared_tab_request_id"])
        if snapshot.get("error_code"):
            send_receipt["error_code"] = str(snapshot["error_code"])
        if snapshot.get("submission_proof"):
            send_receipt["submission_proof"] = str(snapshot["submission_proof"])
        if snapshot.get("http_status") is not None:
            send_receipt["http_status"] = int(snapshot["http_status"])
        if observed_status == "submitted":
            send_receipt.pop("error", None)
            send_receipt.pop("error_code", None)
        _atomic_json(run_root / "chatgpt_send_receipt.json", send_receipt)
        handoff_state.update(
            {
                "chatgpt_state": observed_status,
                "chatgpt_job_id": str(snapshot.get("job_id") or ""),
                "chatgpt_status_observed_at": observed_at,
                "updated_at": _stamp(),
            }
        )
        if snapshot.get("tab_created_at") is not None:
            handoff_state["background_tab_created_at"] = snapshot["tab_created_at"]
        if snapshot.get("prepared_tab_request_id"):
            handoff_state["prepared_tab_request_id"] = str(snapshot["prepared_tab_request_id"])
        if snapshot.get("submission_proof"):
            handoff_state["chatgpt_submission_proof"] = str(snapshot["submission_proof"])
        if snapshot.get("http_status") is not None:
            handoff_state["chatgpt_http_status"] = int(snapshot["http_status"])
        _atomic_json(state_path, handoff_state)

    try:
        response = send_to_default_browser_chatgpt(
            base_url=bridge["base_url"],
            timeline_number=timeline_number,
            raw_links=raw_links,
            project_id=bridge.get("project_id", ""),
            prepared_tab_request_id=str(tab_prepare_receipt.get("request_id") or ""),
            timeout_seconds=90.0,
            status_observer=record_browser_status,
        )
    except Exception as exc:  # noqa: BLE001 - never retry an ambiguous web send.
        known_status = str(getattr(exc, "status", "") or "")
        send_status = known_status if known_status in {"failed_before_send", "rejected_by_server"} else "unknown_or_failed"
        send_receipt.update(
            {
                "status": send_status,
                "job_id": str(getattr(exc, "job_id", "") or ""),
                "finished_at": _stamp(),
                "error": f"{type(exc).__name__}: {exc}",
                "automatic_retry": False,
            }
        )
        _atomic_json(run_root / "chatgpt_send_receipt.json", send_receipt)
        handoff_state.update(
            {
                "chatgpt_state": send_status,
                "chatgpt_detail": send_receipt["error"],
                "updated_at": _stamp(),
            }
        )
        _atomic_json(state_path, handoff_state)
        raise

    if response.get("status") != "submitted":
        raise RuntimeError("Browser bridge returned without a prompt-submission confirmation")
    send_receipt.update(
        {
            "status": "submitted",
            "finished_at": _stamp(),
            "job_id": str(response.get("job_id") or ""),
            "browser_submitted_at": response.get("submitted_at"),
            "answer_waited": False,
            "sent_link_count": response.get("sent_link_count", len(raw_links)),
            "submission_proof": response.get("submission_proof"),
            "http_status": response.get("http_status"),
            "status_observer_error": response.get("status_observer_error"),
            "automatic_retry": False,
        }
    )
    _atomic_json(run_root / "chatgpt_send_receipt.json", send_receipt)
    handoff_state.update(
        {
            "chatgpt_state": "submitted",
            "chatgpt_finished_at": send_receipt["finished_at"],
            "chatgpt_job_id": str(response.get("job_id") or ""),
            "chatgpt_submission_proof": response.get("submission_proof"),
            "chatgpt_http_status": response.get("http_status"),
            "updated_at": _stamp(),
        }
    )
    _atomic_json(state_path, handoff_state)
    _notify_gpt_submission_once(run_root, timeline_number, run_started, send_receipt)
    return {
        "status": "submitted",
        "job_id": str(response.get("job_id") or ""),
        "prompt_path": str(handoff_state.get("prompt_path") or ""),
        "prompt_archive_path": str(handoff_state.get("prompt_archive_path") or ""),
        "github_target": str(handoff_state.get("github_target") or ""),
        "sent_link_count": response.get("sent_link_count", len(raw_links)),
    }


def _read_source_manifest(run_root: Path) -> list[dict[str, Any]]:
    manifest = _read_json(run_root / "timeline_sources.json")
    if not manifest or not isinstance(manifest.get("sources"), list):
        return []
    return [item for item in manifest["sources"] if isinstance(item, dict)]


def _sync_parent_batch_manifest_after_resume(run_root: Path) -> dict[str, Any]:
    """Reconcile the parent batch summary with all child run terminal receipts."""
    resolved_run_root = run_root.resolve()
    batches_root = RUNS_ROOT / "_batches"
    if not batches_root.is_dir():
        return {"status": "not_in_batch"}

    target_key = os.path.normcase(str(resolved_run_root))
    for manifest_path in batches_root.glob("*/batch_manifest.json"):
        manifest = _read_json(manifest_path)
        if not isinstance(manifest, dict) or not isinstance(manifest.get("runs"), list):
            continue
        runs = manifest["runs"]
        matching_index: int | None = None
        for index, item in enumerate(runs):
            if not isinstance(item, dict) or not item.get("run_root"):
                continue
            try:
                item_key = os.path.normcase(str(Path(str(item["run_root"])).resolve()))
            except (OSError, RuntimeError):
                continue
            if item_key == target_key:
                matching_index = index
                break
        if matching_index is None:
            continue

        previous_batch_state = str(manifest.get("state") or "unknown")
        reconciled: list[dict[str, Any]] = []
        updated_timelines: list[int] = []
        all_children_completed = True
        for item_index, item in enumerate(runs):
            if not isinstance(item, dict) or not item.get("run_root"):
                all_children_completed = False
                continue
            child_root = Path(str(item["run_root"]))
            child_state = _read_json(child_root / "timeline_sop_state.json")
            if not isinstance(child_state, dict):
                all_children_completed = False
                continue
            terminal = str(child_state.get("terminal") or "")
            if terminal != "completed":
                all_children_completed = False
            if terminal == "completed":
                new_state, exit_code = "completed", 0
            elif terminal in {"partial", "failed", "timed_out"}:
                new_state, exit_code = "partial", 2
            else:
                continue

            previous = {
                "state": item.get("state"),
                "terminal": item.get("terminal"),
                "exit_code": item.get("exit_code"),
                "finished_at": item.get("finished_at"),
            }
            item["state"] = new_state
            item["terminal"] = terminal
            item["exit_code"] = exit_code
            if isinstance(child_state.get("required_lane_states"), dict):
                item["required_lane_states"] = child_state["required_lane_states"]
            if child_state.get("finished_at"):
                item["finished_at"] = child_state["finished_at"]
            current = {
                "timeline_number": item.get("timeline_number"),
                "state": new_state,
                "terminal": terminal,
                "exit_code": exit_code,
                "finished_at": item.get("finished_at"),
            }
            if previous != {
                "state": current["state"],
                "terminal": current["terminal"],
                "exit_code": current["exit_code"],
                "finished_at": current["finished_at"],
            }:
                if item_index == matching_index:
                    item["last_continued_at"] = _stamp()
                reconciled.append({"previous": previous, "current": current})
                updated_timelines.append(int(item.get("timeline_number") or 0))

        batch_complete = bool(runs) and all_children_completed
        next_batch_state = "completed" if batch_complete else "partial"
        if not reconciled and previous_batch_state == next_batch_state:
            return {
                "status": "already_current",
                "batch_manifest_path": str(manifest_path),
                "state": previous_batch_state,
                "reconciled_timelines": [],
            }
        now = _stamp()
        manifest.setdefault("continuation_history", []).append(
            {
                "at": now,
                "timeline_number": int(
                    manifest["runs"][matching_index].get("timeline_number") or 0
                ),
                "run_root": str(resolved_run_root),
                "previous_batch_state": previous_batch_state,
                "reconciled_runs": reconciled,
            }
        )
        manifest["state"] = next_batch_state
        manifest["updated_at"] = now
        manifest["finished_at"] = now
        try:
            started = datetime.fromisoformat(str(manifest.get("started_at") or ""))
            finished = datetime.fromisoformat(now)
            manifest["elapsed_seconds"] = round((finished - started).total_seconds(), 3)
        except ValueError:
            pass
        _atomic_json(manifest_path, manifest)
        return {
            "status": "updated",
            "batch_manifest_path": str(manifest_path),
            "state": manifest["state"],
            "reconciled_timelines": updated_timelines,
        }
    return {"status": "not_in_batch"}


def _write_batch_manifest_sync_receipt(run_root: Path) -> None:
    try:
        result = _sync_parent_batch_manifest_after_resume(run_root)
        receipt = {"at": _stamp(), **result}
    except Exception as exc:  # noqa: BLE001 - preserve the already-written lane result.
        receipt = {
            "at": _stamp(),
            "status": "failed",
            "error_type": type(exc).__name__,
        }
        _append_log(
            run_root / "timeline_sop_failure.log",
            f"Batch-manifest sync failed after lane resume: {type(exc).__name__}: {exc}\n",
        )
    try:
        _atomic_json(run_root / "batch_manifest_sync_receipt.json", receipt)
    except OSError:
        _append_log(run_root / "timeline_sop_failure.log", "Could not write batch-manifest sync receipt.\n")


def resume_timeline_gpt(run_root: Path, *, allow_ambiguous_repeat: bool = False) -> int:
    run_root = run_root.resolve()
    runs_root = RUNS_ROOT.resolve()
    try:
        run_root.relative_to(runs_root)
    except ValueError as exc:
        raise ValueError(f"run folder must be inside {runs_root}") from exc

    github_publish_receipt = _read_json(run_root / "github_publish_receipt.json")
    previous_send_receipt = _read_json(run_root / "chatgpt_send_receipt.json")
    previous_handoff = _read_json(run_root / "gpt_handoff_state.json")
    reuse_handoff_state: dict[str, Any] | None = None
    reuse_publish_result: dict[str, Any] | None = None
    ambiguous_repeat = False
    if previous_send_receipt is not None:
        ambiguous_repeat = (
            allow_ambiguous_repeat
            and previous_send_receipt.get("status") in {"sending", "unknown_or_failed"}
            and previous_handoff is not None
            and previous_handoff.get("chatgpt_state") in {"sending", "unknown_or_failed"}
            and previous_handoff.get("github_state") == "completed"
            and github_publish_receipt is not None
            and github_publish_receipt.get("pushed") is True
        )
        safe_pre_send_failure = (
            previous_send_receipt.get("status") in {"not_sent", "failed_before_send"}
            and previous_send_receipt.get("automatic_retry") is False
            and previous_handoff is not None
            and previous_handoff.get("chatgpt_state") in {"failed_before_send", "not_sent"}
            and previous_handoff.get("github_state") == "completed"
            and github_publish_receipt is not None
            and github_publish_receipt.get("pushed") is True
        )
        if not safe_pre_send_failure and not ambiguous_repeat:
            raise RuntimeError("refusing to repeat or overlap a GPT handoff; the previous send is not proven unsent")
        receipt_links = [str(item) for item in (github_publish_receipt.get("raw_links") or [])]
        if not receipt_links or receipt_links != [
            str(item) for item in (previous_handoff.get("github_raw_links") or [])
        ]:
            raise RuntimeError("refusing GPT recovery because handoff links do not match the publish receipt")
        attempts_dir = run_root / "chatgpt_send_attempts"
        attempts_dir.mkdir(parents=True, exist_ok=True)
        attempt_number = 1
        suffix = "unknown_or_failed" if ambiguous_repeat else "not-sent"
        while (attempts_dir / f"attempt-{attempt_number:03d}-{suffix}.json").exists():
            attempt_number += 1
        _atomic_json(attempts_dir / f"attempt-{attempt_number:03d}-{suffix}.json", previous_send_receipt)
        reuse_handoff_state = previous_handoff
        reuse_publish_result = github_publish_receipt
    elif previous_handoff is not None:
        safe_before_send_state = (
            previous_handoff.get("chatgpt_state") in {"waiting", "starting_bridge", "failed_before_send"}
            and not previous_handoff.get("chatgpt_started_at")
            and previous_handoff.get("github_state") == "completed"
            and github_publish_receipt is not None
            and github_publish_receipt.get("pushed") is True
        )
        if safe_before_send_state:
            reuse_handoff_state = previous_handoff
            reuse_publish_result = github_publish_receipt
        else:
            safe_before_publish_state = (
                previous_handoff.get("github_state") in {"starting", "failed", "not_attempted"}
                and previous_handoff.get("chatgpt_state") in {"waiting", "failed_before_send", "not_sent"}
                and not previous_handoff.get("chatgpt_started_at")
                and (github_publish_receipt is None or github_publish_receipt.get("pushed") is not True)
            )
            if not safe_before_publish_state:
                raise RuntimeError("GPT handoff state is not proven to be before-send; inspect it before recovery")
            attempts_dir = run_root / "gpt_handoff_attempts"
            attempts_dir.mkdir(parents=True, exist_ok=True)
            attempt_number = 1
            while (attempts_dir / f"pre-publish-{attempt_number:03d}.json").exists():
                attempt_number += 1
            _atomic_json(attempts_dir / f"pre-publish-{attempt_number:03d}.json", previous_handoff)

    manifest = _read_json(run_root / "run_manifest.json")
    state = _read_json(run_root / "timeline_sop_state.json")
    source_records = _read_source_manifest(run_root)
    if not manifest or not state or not source_records:
        raise RuntimeError("run folder is missing its manifest, state, or timeline source list")
    timeline_number = int(manifest.get("timeline_number") or 0)
    if not 1 <= timeline_number <= 999:
        raise RuntimeError("run manifest has an invalid timeline number")
    if state.get("terminal") in {"completed", "ready_for_manual_submission"}:
        raise RuntimeError("this timeline run is already complete")
    asr_receipt = _read_json(run_root / "asr_log_receipt.json")
    asr_path = Path(str((asr_receipt or {}).get("path") or ""))
    if not asr_path.is_file():
        raise RuntimeError("the completed ASR persistent log is missing")
    asr_summary = _parse_asr_terminal_json(asr_path, run_root)
    try:
        run_started = datetime.fromisoformat(str(manifest["started_at"]))
    except (KeyError, ValueError) as exc:
        raise RuntimeError("run manifest has no valid original start time") from exc

    lock = TimelineRunLock(timeline_number)
    lock.acquire()
    try:
        ledger = RunLedger(
            run_root,
            timeline_number,
            initial_state=state,
        )
        ledger.record(
            "private_publish_and_web_gpt",
            "running",
            (
                "performing an explicitly authorized repeat after an ambiguous prior send; reusing the existing private prompt and archive receipt"
                if ambiguous_repeat
                else "retrying a receipt-proven pre-send failure; reusing the existing private prompt and archive receipt"
                if previous_send_receipt is not None
                else "resuming from the verified ASR summary and existing prompt/archive before the GPT send"
            ),
            expected_checkpoint="send the private prompt links and stop on browser submission confirmation within 90 seconds",
        )
        ledger.record("workflow", "running", "resuming only the independent ASR-to-GPT send lane")
        try:
            result = _prepare_publish_and_send(
                timeline_number=timeline_number,
                run_root=run_root,
                sources=source_records,
                asr_summary=asr_summary,
                state_path=run_root / "gpt_handoff_state.json",
                local_config_root=REPO_ROOT,
                run_started=run_started,
                existing_handoff_state=reuse_handoff_state,
                existing_publish_result=reuse_publish_result,
            )
        except Exception as exc:  # noqa: BLE001 - preserve actual send ambiguity and never retry here.
            receipt = _read_json(run_root / "chatgpt_send_receipt.json") or {}
            handoff = _read_json(run_root / "gpt_handoff_state.json") or {}
            send_status = str(receipt.get("status") or "")
            if send_status in {"sending", "unknown_or_failed"}:
                lane_state = "unknown"
                next_action = "Inspect the saved send receipt and web bridge conversation; do not resend automatically"
            elif handoff.get("github_state") == "completed":
                lane_state = "partial"
                next_action = "Inspect the private publish and send receipts before continuing; do not publish or send again automatically"
            else:
                lane_state = "failed"
                next_action = "Inspect the saved GPT handoff failure log before resuming"
            _append_log(run_root / "timeline_sop_failure.log", traceback.format_exc())
            ledger.record(
                "private_publish_and_web_gpt",
                lane_state,
                f"{type(exc).__name__}: {exc}",
                next_action=next_action,
            )
            ledger.record("workflow", "partial", "ASR-to-GPT handoff did not reach a confirmed submitted state")
            result_code = _finish_run(ledger, run_root)
            _write_batch_manifest_sync_receipt(run_root)
            return result_code

        ledger.record(
            "private_publish_and_web_gpt",
            "completed",
            f"browser_submission=confirmed; job={result.get('job_id')}; "
            f"local_prompt={result.get('prompt_path')}; private_archive={result.get('prompt_archive_path')}",
        )
        ledger.record("workflow", "running", "ASR-to-GPT lane is complete; retain Resolve-to-Biliup lane state independently")
        _finish_run(ledger, run_root)
        _write_batch_manifest_sync_receipt(run_root)
        # The recovery command owns only the ASR-to-GPT lane. Its exit status
        # must reflect that lane, while the aggregate run ledger still records
        # whether Resolve-to-Biliup independently reached its terminal state.
        return 0
    finally:
        lock.release()


def inspect_timeline_run(run_root: Path) -> dict[str, Any]:
    """Read a run's durable status without exposing prompt bodies, answers, or raw links."""
    run_root = run_root.resolve(strict=True)
    runs_root = RUNS_ROOT.resolve()
    try:
        run_root.relative_to(runs_root)
    except ValueError as exc:
        raise ValueError(f"run folder must be inside {runs_root}") from exc
    if not run_root.is_dir():
        raise ValueError("run path must be a directory")

    manifest = _read_json(run_root / "run_manifest.json") or {}
    state = _read_json(run_root / "timeline_sop_state.json") or {}
    if not manifest and not state:
        raise ValueError("folder does not contain a timeline SOP run manifest or state")

    lanes: dict[str, Any] = {}
    for name, value in (state.get("lanes") or {}).items():
        if isinstance(value, dict):
            lanes[name] = {
                key: value.get(key)
                for key in ("state", "started_at", "finished_at", "elapsed_seconds", "next_action")
                if value.get(key) is not None
            }
    for name, value in (state.get("independent_lines") or {}).items():
        if isinstance(value, dict):
            lanes.setdefault(name, {})["state"] = value.get("state")

    def receipt_summary(name: str, fields: tuple[str, ...]) -> dict[str, Any] | None:
        path = run_root / name
        payload = _read_json(path)
        if payload is None:
            return None
        summary = {key: payload[key] for key in fields if payload.get(key) is not None}
        summary["receipt_path"] = str(path)
        return summary

    send = receipt_summary(
        "chatgpt_send_receipt.json",
        ("status", "job_id", "error_code", "submission_proof", "http_status", "extension_version", "automatic_retry"),
    )
    handoff = _read_json(run_root / "gpt_handoff_state.json") or {}
    github = _read_json(run_root / "github_publish_receipt.json") or {}
    send_status = str((send or {}).get("status") or "")
    send_state = str(handoff.get("chatgpt_state") or "")
    publish_done = handoff.get("github_state") == "completed" and github.get("pushed") is True
    publish_failed_before_send = (
        handoff.get("github_state") in {"starting", "failed", "not_attempted"}
        and github.get("pushed") is not True
    )
    if send is not None:
        gpt_resume_allowed = (
            send_status in {"not_sent", "failed_before_send"}
            and send.get("automatic_retry") is False
            and send_state in {"failed_before_send", "not_sent"}
            and publish_done
        )
    else:
        gpt_resume_allowed = (
            send_state in {"waiting", "starting_bridge", "failed_before_send"}
            and not handoff.get("chatgpt_started_at")
            and (publish_done or publish_failed_before_send)
        )

    imports: list[dict[str, Any]] = []
    import_dir = run_root / "biliup_imports"
    if import_dir.is_dir():
        for path in sorted(import_dir.glob("*.json")):
            payload = _read_json(path) or {}
            imports.append(
                {
                    key: payload[key]
                    for key in ("video_id", "status", "session_id", "task_count", "error_code", "bvid")
                    if payload.get(key) is not None
                }
                | {"receipt_path": str(path)}
            )

    asr_receipt = _read_json(run_root / "asr_log_receipt.json") or {}
    asr_summary = None
    if asr_receipt:
        asr_summary = {
            "log_path": asr_receipt.get("path"),
            "found_at": asr_receipt.get("found_at"),
            "receipt_path": str(run_root / "asr_log_receipt.json"),
        }

    log_names = (
        "timeline_sop_events.jsonl",
        "timeline_sop_failure.log",
        "logs/resolve_render_worker.log",
        "logs/asr_wrapper_console.log",
        "logs/default_browser_bridge.log",
    )
    logs = [
        {"path": str(run_root / name), "exists": (run_root / name).is_file()}
        for name in log_names
    ]
    launcher_log = RUNS_ROOT / "dopus_launcher_console.log"
    bridge_log = Path(r"G:\codex-work\_timeline_sop_runs\_chatgpt_default_browser_bridge\diagnostics.jsonl")
    logs.extend(
        {"path": str(path), "exists": path.is_file()}
        for path in (launcher_log, bridge_log)
    )

    if send_status in {"submitted", "rejected_by_server", "failed_before_send", "not_sent"}:
        gpt_action = "GPT has a terminal receipt; do not send again."
    elif send_status in {"sending", "unknown_or_failed"}:
        gpt_action = "GPT result is ambiguous; inspect the matching bridge job and diagnostics. Do not resend."
    elif gpt_resume_allowed:
        gpt_action = "Saved receipts prove this GPT lane stopped before send; it can be resumed alone."
    else:
        gpt_action = "Check ASR, private-publish, and GPT receipts before choosing a continuation."

    return {
        "run_root": str(run_root),
        "run_id": str(manifest.get("run_id") or state.get("run_id") or run_root.name),
        "timeline_number": manifest.get("timeline_number") or state.get("timeline_number"),
        "terminal": state.get("terminal"),
        "elapsed_seconds": state.get("elapsed_seconds"),
        "lanes": lanes,
        "resolve_receipt": receipt_summary(
            "resolve_render_state.json",
            ("render_state", "render_job_status", "timeline_name", "render_started_at", "render_finished_at"),
        ),
        "asr_receipt": asr_summary,
        "private_publish_receipt": receipt_summary(
            "github_publish_receipt.json",
            ("pushed", "published", "failed_stage", "command", "returncode", "stdout", "stderr", "reason"),
        ),
        "gpt_send_receipt": send,
        "gpt_resume_allowed": gpt_resume_allowed,
        "biliup_imports": imports,
        "logs": logs,
        "next_action": {
            "gpt": gpt_action,
            "workflow": "Continue only an incomplete lane from its saved receipt; do not rerun the full timeline button.",
        },
    }


def _refresh_browser_send_receipt(run_root: Path, local_config_root: Path) -> dict[str, Any]:
    """Read a fresh status for the same GPT job; never create a second send."""
    from scripts.chatgpt_web_bridge import load_bridge_settings

    receipt_path = run_root / "chatgpt_send_receipt.json"
    receipt = _read_json(receipt_path) or {}
    job_id = str(receipt.get("job_id") or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", job_id):
        return receipt
    settings = load_bridge_settings(local_config_root)
    request = Request(
        settings["base_url"].rstrip("/") + "/jobs/" + quote(job_id, safe=""),
        headers={"Accept": "application/json"},
    )
    with urlopen(request, timeout=5.0) as response:
        snapshot = json.loads(response.read(64_001).decode("utf-8"))
    if not isinstance(snapshot, dict):
        return receipt
    status = str(snapshot.get("status") or "")
    if status not in {"submitted", "failed_before_send", "rejected_by_server", "queued", "submitting", "unknown_or_failed"}:
        return receipt
    receipt.update({"status": status, "job_id": job_id, "last_status_observed_at": _stamp()})
    for key in ("submitted_at", "submission_proof", "http_status", "error_code"):
        if snapshot.get(key) is not None:
            receipt[key] = snapshot[key]
    if status == "submitted":
        receipt["browser_submitted_at"] = snapshot.get("submitted_at")
        receipt.pop("error", None)
    _atomic_json(receipt_path, receipt)
    handoff_path = run_root / "gpt_handoff_state.json"
    handoff = _read_json(handoff_path) or {}
    handoff.update({"chatgpt_state": status, "chatgpt_status_observed_at": receipt["last_status_observed_at"]})
    _atomic_json(handoff_path, handoff)
    return receipt


def _read_asr_output_for_process(
    process: subprocess.Popen[Any],
    console_path: Path,
    log_dir: Path,
    run_root: Path,
) -> dict[str, Any]:
    log_path = _find_persistent_asr_log(console_path, log_dir)
    if not log_path:
        raise RuntimeError(f"ASR wrapper finished without a persistent log in {log_dir}")
    _atomic_json(run_root / "asr_log_receipt.json", {"path": str(log_path), "found_at": _stamp()})
    if process.returncode != 0:
        raise RuntimeError(f"ASR wrapper exit code was {process.returncode}; see {log_path}")
    return _parse_asr_terminal_json(log_path, run_root)


def run_timeline_sop(
    timeline_number: int,
    *,
    original_t0: datetime | None = None,
    continued_from_run_ids: list[str] | None = None,
    _on_run_root: Callable[[Path], None] | None = None,
    _prepared_run_root: Path | None = None,
    _external_resolve_worker: bool = False,
    _batch_id: str = "",
) -> int:
    _configure_console_streams()
    if not 1 <= timeline_number <= 999:
        raise ValueError("timeline number must be between 1 and 999")
    attempt_started = datetime.now().astimezone()
    resume_manifest = _read_json(_prepared_run_root / "run_manifest.json") if _prepared_run_root else None
    resume_state = _read_json(_prepared_run_root / "timeline_sop_state.json") if _prepared_run_root else None
    if original_t0 is None and resume_manifest and resume_manifest.get("started_at"):
        original_t0 = datetime.fromisoformat(str(resume_manifest["started_at"]))
    if original_t0 is not None:
        if original_t0.tzinfo is None:
            raise ValueError("original T0 must include a timezone offset")
        t0 = original_t0.astimezone(attempt_started.tzinfo)
        elapsed_offset_seconds = (attempt_started - t0).total_seconds()
        if elapsed_offset_seconds < 0:
            raise ValueError("original T0 cannot be in the future")
    else:
        t0 = attempt_started
        elapsed_offset_seconds = 0.0
    run_started = t0
    RUNS_ROOT.mkdir(parents=True, exist_ok=True)
    if _prepared_run_root is None:
        run_id = attempt_started.strftime("%Y%m%dT%H%M%S") + f"_Timeline{timeline_number}_{os.getpid()}"
        run_root = RUNS_ROOT / run_id
        run_root.mkdir(parents=False, exist_ok=False)
    else:
        run_root = _prepared_run_root.resolve()
        try:
            run_root.relative_to(RUNS_ROOT.resolve())
        except ValueError as exc:
            raise ValueError(f"prepared run folder must be inside {RUNS_ROOT}") from exc
        run_root.mkdir(parents=True, exist_ok=True)
        run_id = run_root.name
    log_dir = run_root / "logs"
    log_dir.mkdir(exist_ok=True)
    ledger = RunLedger(
        run_root,
        timeline_number,
        started_at=t0.isoformat(timespec="milliseconds"),
        elapsed_offset_seconds=elapsed_offset_seconds,
        initial_state=resume_state,
    )
    if _on_run_root is not None:
        _on_run_root(run_root)
    lock = TimelineRunLock(timeline_number)
    resolve_queue_lock = TimelineRunLock(0, lock_name="ActiveResolveQueue.lock")
    queue_lock_held = False
    try:
        lock.acquire()
    except Exception as exc:
        ledger.record("workflow", "failed", f"{type(exc).__name__}: {exc}")
        lock.release()
        return _finish_run(ledger, run_root)
    executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix=f"timeline-{timeline_number}")
    notification_futures: list[Future] = []
    future_account: Future[int] | None = None
    future_import: Future[dict[str, Any]] | None = None
    future_gpt: Future[dict[str, Any]] | None = None
    pending_import: dict[str, Any] | None = None
    import_receipts: dict[str, dict[str, Any]] = {}
    import_retry_after: dict[str, float] = {}
    stability: dict[str, tuple[tuple[Any, ...], float]] = {}
    asr_summary: dict[str, Any] | None = None
    gpt_result: dict[str, Any] | None = None
    saved_send_receipt = _read_json(run_root / "chatgpt_send_receipt.json") or {}
    saved_send_status = str(saved_send_receipt.get("status") or "")
    gpt_waiting_confirmation = saved_send_status in {"sending", "queued", "submitting", "unknown_or_failed"}
    gpt_status_retry_after = time.monotonic()
    gpt_retry_after = 0.0
    if saved_send_status == "submitted":
        gpt_result = {
            "status": "submitted",
            "job_id": str(saved_send_receipt.get("job_id") or ""),
            "prompt_path": str(saved_send_receipt.get("prompt_path") or ""),
            "prompt_archive_path": str(saved_send_receipt.get("prompt_archive_path") or ""),
        }
        notification_futures.append(
            executor.submit(
                _notify_gpt_submission_once,
                run_root,
                timeline_number,
                run_started,
                saved_send_receipt,
            )
        )
    account_uid: int | None = None
    render_started_epoch: float | None = None
    resolve_console = run_root / "logs" / "resolve_render_worker.log"
    render_state_path = run_root / "resolve_render_state.json"
    asr_console = run_root / "logs" / "asr_wrapper_console.log"
    run_meta = {
        "run_id": run_id,
        "timeline_number": timeline_number,
        "batch_id": _batch_id,
        "started_at": ledger.state["started_at"],
        "attempt_started_at": attempt_started.isoformat(timespec="milliseconds"),
        "continued_from_run_ids": list(continued_from_run_ids or []),
        "run_root": str(run_root),
        "render_output_root": str(RENDER_OUTPUT_ROOT),
        "render_output_layout": "<render_output_root>/<Source Name without extension>",
        "manual_submission_required": True,
        "automatic_submission_called": False,
    }
    saved_imports = run_root / "biliup_imports"
    if saved_imports.is_dir():
        for receipt_path in saved_imports.glob("*.json"):
            saved = _read_json(receipt_path) or {}
            video_id = str(saved.get("video_id") or "")
            if (
                saved.get("status") == "completed"
                and video_id
                and saved.get("session_id")
                and saved.get("template_name")
                and int(saved.get("queue_readback_count") or -1) == int(saved.get("part_count") or -2)
            ):
                import_receipts[video_id] = saved
            elif saved.get("status") == "completed_all_parts_excluded" and video_id:
                import_receipts[video_id] = saved
    if resume_manifest:
        run_meta = {
            **resume_manifest,
            **run_meta,
            "started_at": str(resume_manifest.get("started_at") or run_meta["started_at"]),
            "resume_attempts": int(resume_manifest.get("resume_attempts") or 0) + 1,
            "last_resumed_at": attempt_started.isoformat(timespec="milliseconds"),
        }
    _atomic_json(run_root / "run_manifest.json", run_meta)

    try:
        if not ASR_WRAPPER.is_file():
            raise FileNotFoundError(f"ASR wrapper is missing: {ASR_WRAPPER}")
        ledger.record(
            "resolve_export_render",
            "running",
            expected_checkpoint="Resolve exports Timeline N ALE/EDL, verifies the 4500 Individual Clips job, and starts rendering",
        )
        prior_render_state = _read_json(render_state_path) or {}
        if _external_resolve_worker or prior_render_state.get("render_state") == "completed":
            resolve_process = _ResolveRunStateProcess(render_state_path)
        else:
            resolve_queue_lock.acquire()
            queue_lock_held = True
            resolve_process = _start_resolve_worker(timeline_number, run_root, resolve_console)
        export_ready = run_root / "resolve_export_ready.json"
        export_deadline = time.monotonic() + EXPORT_WAIT_SECONDS
        while time.monotonic() < export_deadline and not export_ready.is_file():
            if resolve_process.poll() is not None:
                break
            time.sleep(0.5)
        ready_receipt = _read_json(export_ready)
        if not ready_receipt:
            worker_exit_code = resolve_process.poll()
            worker_state = _read_json(render_state_path) or {}
            if worker_exit_code is None and not _external_resolve_worker:
                resolve_process.terminate()
                try:
                    resolve_process.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    resolve_process.kill()
                    resolve_process.wait(timeout=5.0)
            else:
                ledger.state["resolve_worker_exit_code"] = worker_exit_code
            failure_detail = _resolve_worker_failure_detail(
                worker_exit_code,
                worker_state,
                resolve_console,
                EXPORT_WAIT_SECONDS,
            )
            ledger.record(
                "resolve_export_render",
                "failed",
                failure_detail,
            )
            ledger.record(
                "asr",
                "failed",
                "ALE/EDL 导出检查点尚未就绪；自动恢复器将从同一运行目录续跑，识别未记为完成。",
                next_action="重连 Resolve 导出/渲染检查点后继续 ASR，并保留已完成的其他 lane",
            )
            return _finish_run(ledger, run_root)

        sources = _read_source_manifest(run_root)
        if not sources:
            ledger.record("asr", "failed", "Export receipt exists but source manifest has no valid video IDs")
            return _finish_run(ledger, run_root)
        sources = _prepare_short_slice_import_plan(run_root, sources)
        ledger.record(
            "asr",
            "running",
            expected_checkpoint="full-folder-identify completes ASR and writes per-source web search prompts",
        )
        asr_process: subprocess.Popen[Any] | None = None
        asr_reader: threading.Thread | None = None
        asr_start_monotonic = time.monotonic()
        asr_retry_after = 0.0
        asr_attempt = 0
        asr_done = False
        asr_error = ""
        saved_asr_receipt = _read_json(run_root / "asr_log_receipt.json") or {}
        saved_asr_log = Path(str(saved_asr_receipt.get("path") or ""))
        if saved_asr_log.is_file():
            try:
                asr_summary = _parse_asr_terminal_json(saved_asr_log, run_root)
                asr_done = True
                ledger.record("asr", "completed", "复用同一运行目录中已验证的 ASR 终态回执")
            except Exception as exc:  # noqa: BLE001 - rebuild only an invalid/incomplete ASR checkpoint.
                asr_error = f"saved ASR checkpoint needs recovery: {type(exc).__name__}: {exc}"
        if not asr_done:
            asr_attempt += 1
            try:
                asr_process, asr_reader = _start_asr(run_root, log_dir, asr_console)
            except Exception as exc:  # noqa: BLE001 - restart from this run's ASR checkpoints.
                asr_error = f"{type(exc).__name__}: {exc}"
                asr_retry_after = time.monotonic() + 5.0
                ledger.record("asr", "running", f"ASR启动失败，5秒后自动重试 attempt={asr_attempt}: {asr_error}")

        ledger.record(
            "biliup_account_selection",
            "running",
            expected_checkpoint="select the unique non-expired Bilibili account before the first import",
        )

        def select_account() -> int:
            from app.biliup_mcp import BiliupMcpClient

            client = BiliupMcpClient.from_default_config()
            return _select_account(client)

        future_account = executor.submit(select_account)

        ledger.record(
            "biliup_import",
            "running",
            expected_checkpoint="each Source Name folder under E:\\clip\\a has its ALE/EDL event count of stable V1 MP4 files",
        )
        render_done_epoch: float | None = None
        render_state_seen = ""
        account_error = ""
        account_retry_after = 0.0
        account_attempt = 1
        gpt_error = ""
        import_error = ""
        last_wait_report = time.monotonic()
        no_progress_since = time.monotonic()

        while True:
            now = time.monotonic()
            resolve_state = _read_json(render_state_path) or {}
            current_render_state = str(resolve_state.get("render_state") or "starting")
            if queue_lock_held and (
                current_render_state in {"running", "completed", "failed", "timed_out"}
                or resolve_process.poll() is not None
            ):
                resolve_queue_lock.release()
                queue_lock_held = False
            if resolve_state.get("render_started_at") and render_started_epoch is None:
                try:
                    render_started_epoch = datetime.fromisoformat(
                        str(resolve_state["render_started_at"])
                    ).timestamp()
                    no_progress_since = now
                except ValueError:
                    render_started_epoch = None
            if current_render_state != render_state_seen:
                render_state_seen = current_render_state
                if current_render_state in {"failed", "timed_out"}:
                    ledger.record(
                        "resolve_export_render",
                        "partial",
                        str(resolve_state.get("render_error") or resolve_state.get("error") or current_render_state),
                    )
                elif current_render_state == "completed":
                    render_done_epoch = now
                    ledger.record(
                        "resolve_export_render",
                        "completed",
                        f"render jobs={len(resolve_state.get('render_jobs') or [])}; source folders="
                        f"{len(resolve_state.get('render_source_directories') or [])} under {RENDER_OUTPUT_ROOT}",
                    )

            if not asr_done and asr_process and asr_process.poll() is not None:
                if asr_reader:
                    asr_reader.join(timeout=3.0)
                try:
                    asr_summary = _read_asr_output_for_process(asr_process, asr_console, log_dir, run_root)
                    asr_done = True
                    asr_error = ""
                    ledger.record(
                        "asr",
                        "completed",
                        f"elapsed={asr_summary.get('workflow_elapsed_seconds')}s; "
                        f"folders={asr_summary.get('folders')}; prompts={len(asr_summary.get('merged_markdown_prompts') or [])}",
                    )
                except Exception as exc:  # noqa: BLE001
                    asr_error = f"{type(exc).__name__}: {exc}"
                    asr_process = None
                    asr_reader = None
                    asr_retry_after = now + 5.0
                    ledger.record("asr", "running", f"ASR未产出完整终态回执，5秒后自动续跑 attempt={asr_attempt}: {asr_error}")
                no_progress_since = now
            elif not asr_done and asr_process and now - asr_start_monotonic > ASR_TIMEOUT_SECONDS:
                try:
                    _terminate_process_tree(asr_process)
                    asr_error = f"ASR wrapper exceeded {ASR_TIMEOUT_SECONDS}s and its process tree was stopped"
                except Exception as exc:  # noqa: BLE001 - keep timeout failure explicit in the ledger.
                    asr_error = (
                        f"ASR wrapper exceeded {ASR_TIMEOUT_SECONDS}s; process-tree stop failed: "
                        f"{type(exc).__name__}: {exc}"
                    )
                asr_process = None
                asr_reader = None
                asr_retry_after = now + 5.0
                ledger.record("asr", "running", f"ASR超时，保留已完成切片检查点并自动续跑 attempt={asr_attempt}: {asr_error}")

            if not asr_done and asr_process is None and now >= asr_retry_after:
                asr_attempt += 1
                ledger.record("asr", "running", f"从现有 ASR 检查点自动续跑 attempt={asr_attempt}")
                try:
                    asr_process, asr_reader = _start_asr(run_root, log_dir, asr_console)
                    asr_start_monotonic = now
                    asr_error = ""
                except Exception as exc:  # noqa: BLE001 - a launch error leaves this lane pending for another bounded retry.
                    asr_error = f"{type(exc).__name__}: {exc}"
                    asr_retry_after = now + 10.0
                    _append_log(run_root / "timeline_sop_failure.log", f"[{_stamp()}] ASR attempt={asr_attempt} start failed: {asr_error}\n")

            if future_account and future_account.done():
                try:
                    account_uid = future_account.result()
                    account_error = ""
                    ledger.record("biliup_account_selection", "completed", f"selected eligible account uid={account_uid}")
                except Exception as exc:  # noqa: BLE001
                    account_error = f"{type(exc).__name__}: {exc}"
                    account_retry_after = now + 10.0
                    ledger.record("biliup_account_selection", "running", f"账号读取失败，10秒后自动重试 attempt={account_attempt}: {account_error}")
                future_account = None

            if account_uid is None and future_account is None and now >= account_retry_after:
                account_attempt += 1
                account_retry_after = now + 10.0
                ledger.record("biliup_account_selection", "running", f"从当前 Biliup 状态重新选择有效账号 attempt={account_attempt}")
                future_account = executor.submit(select_account)

            sources_by_id = {str(item["video_id"]): item for item in sources}
            if (
                _render_allows_source_import(current_render_state, render_started_epoch)
                and account_uid is not None
                and future_import is None
            ):
                for video_id, source in sources_by_id.items():
                    if video_id in import_receipts or now < import_retry_after.get(video_id, 0.0):
                        continue
                    cleanup_path = run_root / "short_clip_cleanup" / f"{video_id}.json"
                    cleanup_receipt = _read_json(cleanup_path) or {}
                    if cleanup_receipt.get("status") == "cleaning":
                        try:
                            cleanup_receipt = _cleanup_short_rendered_clips(RENDER_OUTPUT_ROOT, run_root, source)
                        except Exception as exc:  # noqa: BLE001 - recover from the durable delete intent before import.
                            import_retry_after[video_id] = now + 3.0
                            _append_log(run_root / "timeline_sop_failure.log", f"[{_stamp()}] short clip cleanup recovery {video_id}: {type(exc).__name__}: {exc}\n")
                            continue
                    cleanup_complete = cleanup_receipt.get("status") == "completed"
                    raw_expected_count = int(source.get("render_expected_count") or source.get("expected_count") or 0)
                    expected_import_count = int(source.get("import_expected_count") if source.get("import_expected_count") is not None else raw_expected_count)
                    snapshot_count = expected_import_count if cleanup_complete else raw_expected_count
                    snapshot, reason = _source_output_snapshot(
                        RENDER_OUTPUT_ROOT,
                        video_id,
                        str(source.get("source_name") or ""),
                        snapshot_count,
                        render_started_epoch,
                    )
                    if not snapshot:
                        stability.pop(video_id, None)
                        continue
                    previous = stability.get(video_id)
                    if not previous or previous[0] != snapshot:
                        stability[video_id] = (snapshot, now)
                        continue
                    if now - previous[1] < SOURCE_STABLE_SECONDS:
                        continue
                    source_name = str(source.get("source_name") or "")
                    if not cleanup_complete:
                        try:
                            cleanup_receipt = _cleanup_short_rendered_clips(RENDER_OUTPUT_ROOT, run_root, source)
                            cleanup_complete = True
                        except Exception as exc:  # noqa: BLE001 - do not dispatch until deletion and readback are complete.
                            import_retry_after[video_id] = now + 3.0
                            ledger.record("biliup_import", "running", f"source={video_id} 渲染后短片清理失败，3秒后按回执续跑：{type(exc).__name__}: {exc}")
                            _append_log(run_root / "timeline_sop_failure.log", traceback.format_exc())
                            continue
                    output_files = _source_output_files(RENDER_OUTPUT_ROOT, video_id, source_name)
                    if len(output_files) != expected_import_count:
                        import_retry_after[video_id] = now + 3.0
                        ledger.record("biliup_import", "running", f"source={video_id} 清理后文件数复核未通过 {len(output_files)}/{expected_import_count}，保留检查点重试")
                        continue
                    if not output_files:
                        empty_receipt = {
                            "video_id": video_id,
                            "status": "completed_all_parts_excluded",
                            "finished_at": _stamp(),
                            "short_clip_cleanup_receipt": str(cleanup_path),
                            "render_expected_count": raw_expected_count,
                            "part_count": 0,
                            "automatic_submission_called": False,
                        }
                        _atomic_json(run_root / "biliup_imports" / f"{video_id}.json", empty_receipt)
                        import_receipts[video_id] = empty_receipt
                        no_progress_since = now
                        break
                    path = str(_source_output_folder(RENDER_OUTPUT_ROOT, source_name))
                    _atomic_json(
                        run_root / "biliup_imports" / f"{video_id}.json",
                        {
                            "video_id": video_id,
                            "status": "dispatching",
                            "started_at": _stamp(),
                            "output_folder": path,
                            "output_root": path,
                            "files": [str(item) for item in output_files],
                            "expected_count": expected_import_count,
                            "render_expected_count": raw_expected_count,
                            "excluded_short_clip_count": len(source.get("short_slice_events") or []),
                            "short_clip_cleanup_receipt": str(cleanup_path),
                            "clip_date": str(source.get("clip_date") or ""),
                            "uid": account_uid,
                        },
                    )
                    ledger.record(
                        "biliup_import",
                        "running",
                        f"dispatching source={video_id}; files={len(snapshot)} in {path}; route uses existing Universal Import",
                        expected_checkpoint=f"readback template, route, source ID, and {len(snapshot)} parts",
                    )
                    future_import = executor.submit(
                        _import_source_files_with_mcp_restart_retry,
                        account_uid,
                        video_id,
                        RENDER_OUTPUT_ROOT,
                        str(source.get("source_name") or ""),
                        expected_import_count,
                        str(source.get("clip_date") or ""),
                        run_root,
                    )
                    pending_import = source
                    no_progress_since = now
                    break

            if future_import and future_import.done():
                source_id = str((pending_import or {}).get("video_id") or "")
                try:
                    receipt = future_import.result()
                    if str(receipt.get("status") or "") != "completed":
                        raise RuntimeError(
                            f"Biliup import returned non-terminal status={receipt.get('status')!r}"
                        )
                except Exception as exc:  # noqa: BLE001 - continue other sources after a source-local failure.
                    import_error = f"{type(exc).__name__}: {exc}"
                    receipt_path = run_root / "biliup_imports" / f"{source_id}.json"
                    previous_receipt = _read_json(receipt_path) or {}
                    previous_status = str(previous_receipt.get("status") or "")
                    status = (
                        previous_status
                        if previous_status in {"failed_before_dispatch", "reconciliation_pending"}
                        else "failed_or_unknown"
                    )
                    failed_receipt = {
                        **previous_receipt,
                        "video_id": source_id,
                        "status": status,
                        "updated_at": _stamp(),
                        "error": import_error,
                        "automatic_retry": True,
                        "next_retry_after_seconds": 3,
                    }
                    import_retry_after[source_id] = now + 3.0
                    _atomic_json(receipt_path, failed_receipt)
                    ledger.record("biliup_import", "running", f"source={source_id} 导入未完成，按实时回读与现存回执自动重试：{import_error}")
                else:
                    # The import function returns only after session and queue
                    # readback. A later progress-log failure must never rewrite
                    # that successful external action as an import failure.
                    import_receipts[source_id] = receipt
                    try:
                        ledger.record(
                            "biliup_import",
                            "running",
                            f"source={source_id} imported; session={receipt.get('session_id')}; "
                            f"template={receipt.get('template_name')}; parts={receipt.get('part_count')}",
                        )
                    except Exception as progress_error:  # noqa: BLE001 - keep the durable import receipt authoritative.
                        _append_log(
                            run_root / "timeline_sop_failure.log",
                            f"[{_stamp()}] Biliup source {source_id} has a completed import and queue readback, "
                            f"but its progress checkpoint could not be written: "
                            f"{type(progress_error).__name__}: {progress_error}\n",
                        )
                future_import = None
                pending_import = None
                no_progress_since = now

            render_terminal = current_render_state in {"completed", "failed", "timed_out"}
            if resolve_process.poll() is not None and not render_terminal:
                worker_state = _read_json(render_state_path) or {}
                current_render_state = str(worker_state.get("render_state") or "failed")
                if current_render_state not in {"completed", "failed", "timed_out"}:
                    current_render_state = "failed"
                    ledger.record(
                        "resolve_export_render",
                        "failed",
                        f"Resolve worker exited with state={worker_state.get('render_state') or 'missing'}",
                    )
                render_terminal = True
            if render_terminal and render_done_epoch is None:
                render_done_epoch = now
            imports_terminal = _imports_terminal(sources, import_receipts)
            if imports_terminal and future_import is None:
                import_lane = ledger.state.get("lanes", {}).get("biliup_import", {})
                if import_lane.get("state") != "completed":
                    ledger.record(
                        "biliup_import",
                        "completed",
                        f"confirmed Source Name output groups={len(sources)}/{len(sources)}; all import receipts include queue readback",
                    )

            if gpt_waiting_confirmation and now >= gpt_status_retry_after:
                try:
                    fresh_send_receipt = _refresh_browser_send_receipt(run_root, REPO_ROOT)
                    fresh_status = str(fresh_send_receipt.get("status") or "")
                    if fresh_status == "submitted":
                        gpt_waiting_confirmation = False
                        notification_futures.append(
                            executor.submit(
                                _notify_gpt_submission_once,
                                run_root,
                                timeline_number,
                                run_started,
                                fresh_send_receipt,
                            )
                        )
                        gpt_result = {
                            "status": "submitted",
                            "job_id": str(fresh_send_receipt.get("job_id") or ""),
                            "prompt_path": str(fresh_send_receipt.get("prompt_path") or ""),
                            "prompt_archive_path": str(fresh_send_receipt.get("prompt_archive_path") or ""),
                        }
                        ledger.record("private_publish_and_web_gpt", "completed", f"同一 GPT job 新回执确认 submitted job={gpt_result['job_id']}")
                    elif fresh_status in {"failed_before_send", "rejected_by_server"}:
                        gpt_waiting_confirmation = False
                        gpt_retry_after = now + 5.0
                        ledger.record("private_publish_and_web_gpt", "running", f"同一 GPT job 明确未提交（{fresh_status}），5秒后自动重试")
                    else:
                        gpt_status_retry_after = now + 10.0
                except Exception as exc:  # noqa: BLE001 - keep polling this exact job while the bridge is unavailable.
                    gpt_status_retry_after = now + 10.0
                    _append_log(run_root / "timeline_sop_failure.log", f"[{_stamp()}] GPT同一job状态回查失败，10秒后重试：{type(exc).__name__}: {exc}\n")

            if asr_done and asr_summary and not future_gpt and gpt_result is None and not gpt_waiting_confirmation and now >= gpt_retry_after:
                ledger.record(
                    "private_publish_and_web_gpt",
                    "running",
                    expected_checkpoint="archive the ASR prompts and finish when the default-browser page confirms prompt submission",
                )
                handoff_path = run_root / "gpt_handoff_state.json"
                future_gpt = executor.submit(
                    _prepare_publish_and_send,
                    timeline_number=timeline_number,
                    run_root=run_root,
                    sources=sources,
                    asr_summary=asr_summary,
                    state_path=handoff_path,
                    local_config_root=REPO_ROOT,
                    run_started=run_started,
                )

            if future_gpt and future_gpt.done():
                try:
                    gpt_result = future_gpt.result()
                    ledger.record(
                        "private_publish_and_web_gpt",
                        "completed",
                        f"browser_submission=confirmed; job={gpt_result.get('job_id')}; "
                        f"local_prompt={gpt_result.get('prompt_path')}; "
                        f"private_archive={gpt_result.get('prompt_archive_path')}",
                    )
                except Exception as exc:  # noqa: BLE001
                    gpt_error = f"{type(exc).__name__}: {exc}"
                    _append_log(run_root / "timeline_sop_failure.log", traceback.format_exc())
                    receipt = _read_json(run_root / "chatgpt_send_receipt.json") or {}
                    send_status = str(receipt.get("status") or "")
                    if send_status == "submitted":
                        gpt_waiting_confirmation = False
                        notification_futures.append(
                            executor.submit(
                                _notify_gpt_submission_once,
                                run_root,
                                timeline_number,
                                run_started,
                                receipt,
                            )
                        )
                        gpt_result = {
                            "status": "submitted",
                            "job_id": str(receipt.get("job_id") or ""),
                            "prompt_path": str(receipt.get("prompt_path") or ""),
                            "prompt_archive_path": str(receipt.get("prompt_archive_path") or ""),
                        }
                        ledger.record("private_publish_and_web_gpt", "completed", f"复核到本轮 submitted 回执 job={gpt_result['job_id']}")
                    elif send_status in {"failed_before_send", "rejected_by_server"}:
                        gpt_retry_after = now + 5.0
                        ledger.record("private_publish_and_web_gpt", "running", f"GPT明确未提交，保留提示词并自动重试：{gpt_error}")
                    else:
                        gpt_waiting_confirmation = True
                        gpt_status_retry_after = now + 2.0
                        ledger.record(
                            "private_publish_and_web_gpt",
                            "running",
                            f"GPT发送结果待同一job新回执确认，不重复发送：{send_status or '未知'}；{gpt_error}",
                            expected_checkpoint="自动查询同一浏览器 job，取得 submitted 或明确未发送的回执",
                        )
                    gpt_result = None
                future_gpt = None

            if resolve_process.poll() is not None and "resolve_worker_exit_code" not in ledger.state:
                ledger.state["resolve_worker_exit_code"] = resolve_process.returncode
                worker_state = _read_json(render_state_path) or {}
                if worker_state.get("export_state") == "completed" and worker_state.get("render_state") == "completed":
                    ledger.record(
                        "resolve_export_render",
                        "completed",
                        f"Resolve worker exit={resolve_process.returncode}; verified job={worker_state.get('render_job_id')}",
                    )
                elif worker_state.get("export_state") == "completed":
                    ledger.record(
                        "resolve_export_render",
                        "partial",
                        str(worker_state.get("render_error") or worker_state.get("error") or "render did not complete"),
                    )
                else:
                    ledger.record(
                        "resolve_export_render",
                        "failed",
                        str(worker_state.get("error") or f"Resolve worker exit={resolve_process.returncode}"),
                    )

            asr_terminal = asr_done
            resolve_terminal = resolve_process.poll() is not None
            gpt_state = (ledger.state["lanes"].get("private_publish_and_web_gpt") or {}).get("state")
            gpt_terminal = gpt_result is not None and gpt_result.get("status") == "submitted"
            if (
                resolve_terminal
                and asr_terminal
                and imports_terminal
                and future_import is None
                and future_account is None
                and gpt_terminal
            ):
                break
            if now - last_wait_report >= 30:
                last_wait_report = now
                ledger.record(
                    "workflow",
                    "running",
                    f"resolve={current_render_state}; asr={'completed' if asr_done else 'running'}; "
                    f"imports={len(import_receipts)}/{len(sources)}; "
                    f"gpt={gpt_result.get('status') if gpt_result else 'running_or_waiting'}",
                    expected_checkpoint="continue independent lanes and record a timestamped checkpoint",
                )
            time.sleep(MAIN_POLL_SECONDS)

        if len(import_receipts) == len(sources):
            good_count = sum(value.get("status") in {"completed", "completed_all_parts_excluded"} for value in import_receipts.values())
            if good_count == len(sources):
                if ledger.state.get("lanes", {}).get("biliup_import", {}).get("state") != "completed":
                    ledger.record("biliup_import", "completed", f"confirmed Source Name output groups={good_count}/{len(sources)}")
            else:
                ledger.record("biliup_import", "partial", f"confirmed Source Name output groups={good_count}/{len(sources)}")
        elif import_error:
            ledger.record("biliup_import", "partial", import_error)
        if future_account is None and "biliup_account_selection" in ledger.state["lanes"]:
            account_state = ledger.state["lanes"]["biliup_account_selection"]["state"]
            if account_state not in {"completed", "failed", "skipped"}:
                ledger.record("biliup_account_selection", "partial", "Account selection did not reach a terminal result")
        _atomic_json(
            run_root / "biliup_import_summary.json",
            {
                "uid": account_uid,
                "sources": list(import_receipts.values()),
                "automatic_submission_called": False,
                "manual_submission_required": True,
            },
        )
        return _finish_run(ledger, run_root)
    except Exception as exc:  # noqa: BLE001 - persist unexpected coordinator failures as terminal lane states.
        detail = f"Unhandled {type(exc).__name__}: {exc}"
        _append_log(run_root / "timeline_sop_failure.log", traceback.format_exc())
        pending_futures = {
            "biliup_account_selection": future_account,
            "biliup_import": future_import,
            "private_publish_and_web_gpt": future_gpt,
        }
        for lane, lane_state in list(ledger.state.get("lanes", {}).items()):
            if lane_state.get("state") != "running":
                continue
            future = pending_futures.get(lane)
            if future is not None and not future.done():
                ledger.record(
                    lane,
                    "unknown",
                    f"{detail}; the lane operation may still be in flight. Inspect its receipt before any retry.",
                    next_action="Inspect the lane receipt and process state; do not retry an operation with an ambiguous result",
                )
            else:
                ledger.record(lane, "failed", detail)
        ledger.record("workflow", "failed", detail)
        return _finish_run(ledger, run_root)
    finally:
        executor.shutdown(wait=False, cancel_futures=False)
        if queue_lock_held:
            resolve_queue_lock.release()
        lock.release()


def _import_source_files(
    uid: int,
    video_id: str,
    output_root: Path,
    source_name: str,
    expected_count: int,
    clip_date: str,
    run_root: Path,
) -> dict[str, Any]:
    from app.biliup_mcp import BiliupMcpClient

    output_folder = _source_output_folder(output_root, source_name)
    files = _source_output_files(output_root, video_id, source_name)
    expected_stem = Path(source_name).stem
    expected_name = re.compile(rf"^V1-\d+_{re.escape(expected_stem)}$")
    if (
        len(files) != expected_count
        or any(item.stat().st_size <= 0 for item in files)
        or any(not expected_name.fullmatch(item.stem) for item in files)
    ):
        raise RuntimeError(
            f"Source Name output group changed after its stable check: {len(files)}/{expected_count} files"
        )
    receipt_path = run_root / "biliup_imports" / f"{video_id}.json"
    receipt = _read_json(receipt_path) or {}
    attempt_history = receipt.get("attempt_history")
    if not isinstance(attempt_history, list):
        attempt_history = []
    previous_attempt = receipt.get("active_attempt")
    if isinstance(previous_attempt, dict) and previous_attempt.get("state") not in {
        "completed",
        "failed_before_dispatch",
        "confirmed_absent_by_live_readback",
    }:
        attempt_history.append({**previous_attempt, "state": "interrupted"})
    attempt_number = int(receipt.get("import_attempt_count") or 0) + 1
    receipt.update(
        {
            "status": "dispatching",
            "dispatch_started_at": _stamp(),
            "import_attempt_count": attempt_number,
            "attempt_history": attempt_history,
            "active_attempt": {
                "attempt": attempt_number,
                "state": "preflight",
                "started_at": _stamp(),
            },
            "output_folder": str(output_folder),
            "output_root": str(output_folder),
            "files": [str(item.resolve()) for item in files],
            "uid": uid,
            "video_id": video_id,
            "expected_count": expected_count,
            "clip_date": clip_date,
            "automatic_submission_called": False,
        }
    )
    _atomic_json(receipt_path, receipt)
    client = BiliupMcpClient.from_default_config()
    sessions_before = client.call_tool("list_sessions", {})
    if not isinstance(sessions_before, list):
        raise RuntimeError("Biliup did not return the existing draft session list")
    if any(
        isinstance(item, dict)
        and bool(item.get("autoSubmitEnabled"))
        and bool(item.get("isUniversalImportEntry"))
        for item in sessions_before
    ):
        raise RuntimeError(
            "The existing Universal Import entry has automatic submission enabled; "
            "no files were imported by this SOP call"
        )
    preview = client.call_tool(
        "preview_universal_import",
        {"uid": uid, "paths": [str(item.resolve()) for item in files]},
    )
    if not isinstance(preview, dict):
        raise RuntimeError("Universal Import route preview returned no structured result")
    if str(preview.get("videoId") or "") != video_id:
        raise RuntimeError("Universal Import route preview source ID does not match the requested source")
    expected_template = str(preview.get("targetTemplateName") or "").strip()
    if not expected_template:
        raise RuntimeError("Universal Import route preview has no matched or fallback template")

    receipt.update(
        {
            "pre_import_session_ids": [
                str(item.get("sessionId") or "")
                for item in sessions_before
                if isinstance(item, dict) and item.get("sessionId")
            ],
            "expected_template": expected_template,
            "expected_file_names": [item.name for item in files],
            "route_preview": preview,
        }
    )
    _atomic_json(receipt_path, receipt)

    # Universal Import is allowed to queue uploads. This workflow never calls
    # submit_session or set_session_auto_submit; final submission remains manual.
    active_attempt = dict(receipt.get("active_attempt") or {})
    active_attempt.update(
        {
            "state": "requesting",
            "tool": "run_universal_import",
            "request_started_at": _stamp(),
        }
    )
    receipt["active_attempt"] = active_attempt
    receipt["status"] = "import_request_in_flight"
    _atomic_json(receipt_path, receipt)
    result = client.call_tool(
        "run_universal_import",
        {
            "uid": uid,
            "paths": [str(item.resolve()) for item in files],
            "activate": True,
        },
    )
    if not isinstance(result, dict):
        raise RuntimeError("Universal Import returned no structured receipt")
    active_attempt.update({"state": "response_received", "response_received_at": _stamp()})
    receipt["active_attempt"] = active_attempt
    receipt["run_universal_import_result_received"] = True
    receipt["import_result"] = result
    _atomic_json(receipt_path, receipt)
    sessions = result.get("sessions")
    active_session_id = str(result.get("activeSessionId") or "")
    if not isinstance(sessions, list) or not active_session_id:
        raise RuntimeError("Universal Import did not identify its active receiving draft")
    active_sessions = [
        item
        for item in sessions
        if isinstance(item, dict) and str(item.get("sessionId") or "") == active_session_id
    ]
    if len(active_sessions) != 1:
        raise RuntimeError(
            f"Universal Import active receiving draft {active_session_id!r} was not returned exactly once"
        )
    session = active_sessions[0]
    session_id = active_session_id
    template_name = str(session.get("templateName") or "")
    part_count = int(session.get("partCount") or 0)
    if session.get("active") is not True or active_session_id != session_id:
        raise RuntimeError("Universal Import did not leave the actual receiving draft active")
    if not session_id or not template_name:
        raise RuntimeError("Universal Import readback is missing the active draft or matched template")
    if template_name != expected_template:
        raise RuntimeError(
            f"Universal Import selected {template_name!r}; route preview expected {expected_template!r}"
        )
    if part_count != expected_count:
        raise RuntimeError(
            f"Universal Import readback part count={part_count}, expected={expected_count}"
        )

    sessions_after = client.call_tool("list_sessions", {})
    if not isinstance(sessions_after, list):
        raise RuntimeError("Biliup did not return a session readback after Universal Import")
    target_sessions = [
        item
        for item in sessions_after
        if isinstance(item, dict) and str(item.get("sessionId") or "") == session_id
    ]
    if len(target_sessions) != 1:
        raise RuntimeError("The imported draft was not found exactly once in Biliup session readback")
    if bool(target_sessions[0].get("autoSubmitEnabled")):
        raise RuntimeError(
            "The imported draft has automatic submission enabled; the SOP did not change that setting"
        )

    queue_receipt = client.call_tool("queue_session_videos", {"sessionId": session_id})
    if not isinstance(queue_receipt, dict):
        raise RuntimeError("Biliup did not return a structured upload-queue receipt")
    queue_after = client.call_tool("list_upload_queue", {})
    if not isinstance(queue_after, list):
        raise RuntimeError("Biliup did not return the upload queue readback")
    expected_names = {item.name.casefold() for item in files}
    queued_names = {
        str(item.get("fileName") or "").casefold()
        for item in queue_after
        if isinstance(item, dict)
        and int(item.get("uid") or 0) == uid
        and str(item.get("templateName") or "") == template_name
    }
    missing_queue_names = sorted(expected_names - queued_names)
    if missing_queue_names:
        raise RuntimeError(
            "Biliup queue readback is missing imported files: " + ", ".join(missing_queue_names)
        )
    receipt.update(
        {
            "status": "completed",
            "finished_at": _stamp(),
            "session_id": session_id,
            "template_name": template_name,
            "part_count": part_count,
            "source_video_id": video_id,
            "clip_date": clip_date,
            "route_preview": preview,
            "queue_receipt": queue_receipt,
            "queue_readback_count": len(expected_names),
            "season_id": session.get("seasonId"),
            "section_id": session.get("sectionId"),
            "import_result": result,
            "active_attempt": {
                **active_attempt,
                "state": "completed",
                "finished_at": _stamp(),
            },
        }
    )
    _atomic_json(receipt_path, receipt)
    return {
        "status": "completed",
        "session_id": session_id,
        "template_name": template_name,
        "part_count": part_count,
        "source": video_id,
        "queue_receipt": queue_receipt,
    }


def _mcp_video_file_names(session_result: dict[str, Any]) -> set[str]:
    fields = session_result.get("fields")
    if not isinstance(fields, dict):
        return set()
    videos = fields.get("videos")
    if not isinstance(videos, list):
        return set()
    names: set[str] = set()
    for video in videos:
        if not isinstance(video, dict):
            continue
        for key in ("fileName", "filename", "videoname", "path", "title"):
            value = str(video.get(key) or "").strip()
            if value:
                names.add(value.replace("\\", "/").rsplit("/", 1)[-1].casefold())
                break
    return names


def _reconcile_dispatched_import(
    *,
    uid: int,
    video_id: str,
    files: list[Path],
    run_root: Path,
) -> dict[str, Any]:
    """Read Biliup's live draft and queue before deciding whether an import ran."""
    from app.biliup_mcp import BiliupMcpClient

    receipt_path = run_root / "biliup_imports" / f"{video_id}.json"
    receipt = _read_json(receipt_path) or {}
    expected_names = {item.name.casefold() for item in files}
    expected_paths = {item.name.casefold(): str(item.resolve()) for item in files}
    expected_template = str(receipt.get("expected_template") or "").strip()
    if not expected_template:
        return {"status": "readback_unavailable", "detail": "route template was not persisted before dispatch"}

    deadline = time.monotonic() + MCP_IMPORT_RECONCILE_SECONDS
    reconciliation_started = time.monotonic()
    absent_snapshots = 0
    repair_attempted: set[str] = set()
    last_error = ""
    while time.monotonic() < deadline:
        try:
            # A new client rediscovers the current listener after an app restart.
            client = BiliupMcpClient.from_default_config()
            sessions = client.call_tool("list_sessions", {})
            queue = client.call_tool("list_upload_queue", {})
            if not isinstance(sessions, list) or not isinstance(queue, list):
                raise RuntimeError("Biliup live session/queue readback was not a list")

            queue_names = {
                str(item.get("fileName") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
                for item in queue
                if isinstance(item, dict)
                and int(item.get("uid") or 0) == uid
                and str(item.get("templateName") or "") == expected_template
            }
            candidates: list[tuple[dict[str, Any], dict[str, Any], set[str]]] = []
            for summary in sessions:
                if not isinstance(summary, dict):
                    continue
                if int(summary.get("uid") or 0) != uid:
                    continue
                if str(summary.get("templateName") or "") != expected_template:
                    continue
                session_id = str(summary.get("sessionId") or "")
                if not session_id:
                    continue
                detail = client.call_tool("get_session", {"sessionId": session_id})
                if not isinstance(detail, dict):
                    continue
                fields = detail.get("fields") if isinstance(detail.get("fields"), dict) else {}
                imported_source = str(fields.get("imported_source_url") or "")
                video_names = _mcp_video_file_names(detail)
                has_source_identity = video_id in imported_source or any(
                    video_id.casefold() in name for name in video_names
                )
                if imported_source and video_id not in imported_source:
                    continue
                if not has_source_identity and not (expected_names & video_names):
                    continue
                candidates.append((summary, detail, video_names))

            if expected_names.issubset(queue_names) and not candidates:
                result = {
                    "status": "completed",
                    "session_id": "",
                    "template_name": expected_template,
                    "part_count": len(expected_names),
                    "source": video_id,
                    "queue_readback_count": len(expected_names),
                    "reconciled_after_dispatch_error": True,
                    "queue_only_readback": True,
                }
                receipt.update({**result, "finished_at": _stamp(), "uid": uid, "queue_readback_verified": True})
                _atomic_json(receipt_path, receipt)
                return result

            complete_candidates = [
                item for item in candidates if expected_names.issubset(item[2])
            ]
            selected: tuple[dict[str, Any], dict[str, Any], set[str]] | None = None
            if complete_candidates:
                # Prefer the currently active draft; otherwise use the most recently updated exact match.
                active = [item for item in complete_candidates if item[0].get("active") is True]
                pool = active or complete_candidates
                selected = max(pool, key=lambda item: int(item[0].get("updatedAt") or 0))
            elif len(candidates) == 1:
                selected = candidates[0]

            if selected is not None:
                summary, detail, video_names = selected
                session_id = str(summary.get("sessionId") or "")
                missing_names = expected_names - video_names
                if missing_names:
                    if session_id not in repair_attempted:
                        repair_attempted.add(session_id)
                        missing_paths = [expected_paths[name] for name in sorted(missing_names)]
                        receipt.update(
                            {
                                "status": "reconciling",
                                "updated_at": _stamp(),
                                "reconciliation": {
                                    "step": "append_only_missing_files",
                                    "session_id": session_id,
                                    "missing_file_names": sorted(missing_names),
                                },
                            }
                        )
                        _atomic_json(receipt_path, receipt)
                        client.call_tool(
                            "add_session_videos",
                            {"sessionId": session_id, "paths": missing_paths, "skipSourceMatch": True},
                        )
                    else:
                        receipt.update(
                            {
                                "status": "reconciling",
                                "updated_at": _stamp(),
                                "reconciliation": {
                                    "step": "waiting_for_missing_files_readback",
                                    "session_id": session_id,
                                    "missing_file_names": sorted(missing_names),
                                },
                            }
                        )
                        _atomic_json(receipt_path, receipt)
                else:
                    session_has_auto_submit = bool(summary.get("autoSubmitEnabled"))
                    if session_has_auto_submit:
                        return {
                            "status": "matched_but_auto_submit_enabled",
                            "session_id": session_id,
                            "template_name": expected_template,
                        }
                    queue_receipt = client.call_tool("queue_session_videos", {"sessionId": session_id})
                    queue_after = client.call_tool("list_upload_queue", {})
                    if not isinstance(queue_after, list):
                        raise RuntimeError("Biliup queue readback after reconciliation was not a list")
                    queued_after = {
                        str(item.get("fileName") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
                        for item in queue_after
                        if isinstance(item, dict)
                        and int(item.get("uid") or 0) == uid
                        and str(item.get("templateName") or "") == expected_template
                    }
                    if expected_names.issubset(queued_after):
                        result = {
                            "status": "completed",
                            "session_id": session_id,
                            "template_name": expected_template,
                            "part_count": len(video_names & expected_names),
                            "source": video_id,
                            "queue_receipt": queue_receipt,
                            "reconciled_after_dispatch_error": True,
                        }
                        active_attempt = dict(receipt.get("active_attempt") or {})
                        active_attempt.update({"state": "completed_by_readback", "finished_at": _stamp()})
                        receipt.update(
                            {
                                **result,
                                "finished_at": _stamp(),
                                "uid": uid,
                                "expected_count": len(expected_names),
                                "queue_readback_count": len(expected_names),
                                "queue_readback_verified": True,
                                "session_readback_verified": True,
                                "active_attempt": active_attempt,
                            }
                        )
                        _atomic_json(receipt_path, receipt)
                        return result
                    receipt.update(
                        {
                            "status": "reconciling",
                            "updated_at": _stamp(),
                            "reconciliation": {
                                "step": "waiting_for_queue_readback",
                                "session_id": session_id,
                                "queued_file_count": len(expected_names & queued_after),
                                "expected_file_count": len(expected_names),
                            },
                        }
                    )
                    _atomic_json(receipt_path, receipt)

            evidence_present = bool(candidates) or bool(expected_names & queue_names)
            if evidence_present:
                absent_snapshots = 0
            else:
                absent_snapshots += 1
                if (
                    absent_snapshots >= MCP_IMPORT_ABSENT_READBACKS_REQUIRED
                    and time.monotonic() - reconciliation_started >= MCP_IMPORT_ABSENT_CONFIRM_SECONDS
                ):
                    return {"status": "confirmed_absent", "readback_count": absent_snapshots}
            last_error = ""
        except Exception as exc:  # noqa: BLE001 - failed readback is not evidence of absence.
            last_error = f"{type(exc).__name__}: {exc}"

        receipt.update(
            {
                "status": "reconciling",
                "updated_at": _stamp(),
                "reconciliation": {
                    "step": "querying_live_session_and_queue",
                    "absent_readbacks": absent_snapshots,
                    "readback_error": last_error,
                },
            }
        )
        _atomic_json(receipt_path, receipt)
        time.sleep(MCP_IMPORT_RECONCILE_INTERVAL_SECONDS)

    receipt.update(
        {
            "status": "reconciliation_pending",
            "updated_at": _stamp(),
            "automatic_retry": False,
            "reconciliation": {
                "step": "live_readback_unavailable_or_incomplete",
                "readback_error": last_error,
                "absent_readbacks": absent_snapshots,
            },
        }
    )
    _atomic_json(receipt_path, receipt)
    return {"status": "reconciliation_pending", "detail": last_error}


def _import_source_files_with_mcp_restart_retry(
    uid: int,
    video_id: str,
    output_root: Path,
    source_name: str,
    expected_count: int,
    clip_date: str,
    run_root: Path,
) -> dict[str, Any]:
    # Universal Import mutates one shared visible Biliup editor and upload queue.
    # Parallel timeline runs may render and identify independently, but imports
    # must not race while selecting or activating that shared draft. The retry
    # loop itself must not hold this lock while waiting for the app to restart.
    return _import_source_files_with_mcp_restart_retry_locked(
        uid, video_id, output_root, source_name, expected_count, clip_date, run_root
    )


def _import_source_files_with_mcp_restart_retry_locked(
    uid: int,
    video_id: str,
    output_root: Path,
    source_name: str,
    expected_count: int,
    clip_date: str,
    run_root: Path,
) -> dict[str, Any]:
    """Resume after app restarts using live session/queue readbacks before replay."""
    deadline = time.monotonic() + MCP_STARTUP_RETRY_SECONDS
    attempt = 0
    while True:
        try:
            with BILIUP_IMPORT_LOCK:
                return _import_source_files(
                    uid, video_id, output_root, source_name, expected_count, clip_date, run_root
                )
        except Exception as exc:  # noqa: BLE001 - classify using the persisted dispatch stage.
            receipt_path = run_root / "biliup_imports" / f"{video_id}.json"
            receipt = _read_json(receipt_path) or {}
            active_attempt = receipt.get("active_attempt")
            active_attempt = active_attempt if isinstance(active_attempt, dict) else {}
            request_was_started = (
                active_attempt.get("tool") == "run_universal_import"
                and active_attempt.get("state") in {"requesting", "response_received"}
            )
            if request_was_started:
                files = _source_output_files(output_root, video_id, source_name)
                reconciliation = _reconcile_dispatched_import(
                    uid=uid,
                    video_id=video_id,
                    files=files,
                    run_root=run_root,
                )
                if reconciliation.get("status") == "completed":
                    return reconciliation
                if reconciliation.get("status") != "confirmed_absent":
                    raise BiliupMcpError(
                        "Biliup import is waiting for a fresh session/queue readback; no duplicate import was sent"
                    ) from exc
                if attempt >= MCP_IMPORT_MAX_ATTEMPTS - 1:
                    raise BiliupMcpError(
                        "Biliup readbacks confirmed the import was absent after the bounded retry budget"
                    ) from exc
                active_attempt.update(
                    {
                        "state": "confirmed_absent_by_live_readback",
                        "finished_at": _stamp(),
                        "readback_count": reconciliation.get("readback_count"),
                    }
                )
                receipt["active_attempt"] = active_attempt
                receipt["attempt_history"] = list(receipt.get("attempt_history") or []) + [active_attempt]
                receipt["status"] = "retrying_after_confirmed_absence"
                _atomic_json(receipt_path, receipt)
                attempt += 1
                continue

            if MCP_DISCOVERY_MISS not in str(exc):
                if active_attempt.get("state") == "preflight" and active_attempt.get("tool") != "run_universal_import":
                    receipt.update(
                        {
                            "status": "failed_before_dispatch",
                            "finished_at": _stamp(),
                            "automatic_retry": False,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                    active_attempt.update({"state": "failed_before_dispatch", "finished_at": _stamp()})
                    receipt["active_attempt"] = active_attempt
                    _atomic_json(receipt_path, receipt)
                raise
            if active_attempt.get("state") == "preflight" and active_attempt.get("tool") != "run_universal_import":
                active_attempt.update({"state": "failed_before_dispatch", "finished_at": _stamp()})
                receipt["active_attempt"] = active_attempt
                receipt["attempt_history"] = list(receipt.get("attempt_history") or []) + [active_attempt]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                receipt.update(
                    {
                        "status": "failed_before_dispatch",
                        "finished_at": _stamp(),
                        "automatic_retry": False,
                        "retry_safe": True,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                if isinstance(active_attempt, dict):
                    active_attempt.update({"state": "failed_before_dispatch", "finished_at": _stamp()})
                    receipt["active_attempt"] = active_attempt
                _atomic_json(receipt_path, receipt)
                raise
            attempt += 1
            retry_history = list(receipt.get("retry_history") or [])
            retry_history.append(
                {
                    "timestamp": _stamp(),
                    "attempt": attempt,
                    "state": "waiting_for_mcp_restart",
                    "retry_safe": True,
                    "error": str(exc),
                }
            )
            receipt.update(
                {
                    "status": "waiting_for_mcp_restart",
                    "updated_at": _stamp(),
                    "error": str(exc),
                    "retry_safe": True,
                    "automatic_retry": True,
                    "retry_attempt": attempt,
                    "retry_deadline_seconds": MCP_STARTUP_RETRY_SECONDS,
                    "retry_history": retry_history,
                }
            )
            _atomic_json(receipt_path, receipt)
            time.sleep(min(MCP_STARTUP_RETRY_INTERVAL_SECONDS, remaining))


def _timeline_batch_runs_completed(manifest: dict[str, Any]) -> bool:
    runs = manifest.get("runs") or []
    if not runs or any(item.get("exit_code") != 0 for item in runs):
        return False
    for item in runs:
        run_root = Path(str(item.get("run_root") or ""))
        state = _read_json(run_root / "timeline_sop_state.json") or {}
        if state.get("terminal") != "completed":
            return False
    return True


def _imports_terminal(sources: list[dict[str, Any]], receipts: dict[str, dict[str, Any]]) -> bool:
    """Return true only when every planned source has a completed import receipt."""
    return bool(sources) and all(
        str(source.get("video_id") or "") in receipts
        and receipts[str(source.get("video_id") or "")].get("status")
        in {"completed", "completed_all_parts_excluded"}
        for source in sources
    )


def _find_incomplete_timeline_batch(
    timeline_numbers: list[int],
    requested_spec: str,
    launcher_id: str | None = None,
) -> Path | None:
    batch_roots = RUNS_ROOT / "_batches"
    if not batch_roots.is_dir():
        return None
    expected = [int(item) for item in timeline_numbers]
    candidates: list[tuple[str, Path]] = []
    for manifest_path in batch_roots.glob("*/batch_manifest.json"):
        manifest = _read_json(manifest_path) or {}
        if manifest.get("requested_spec") != requested_spec:
            continue
        if manifest.get("timeline_numbers") != expected:
            continue
        if launcher_id and manifest.get("launcher_id") != launcher_id:
            continue
        runs = manifest.get("runs") or []
        if not runs or len(runs) != len(expected):
            continue
        if manifest.get("state") == "completed" and _timeline_batch_runs_completed(manifest):
            continue
        candidates.append((str(manifest.get("started_at") or ""), manifest_path.parent))
    return max(candidates, key=lambda item: item[0])[1] if candidates else None


def _find_completed_timeline_batch(
    timeline_numbers: list[int],
    requested_spec: str,
    launcher_id: str | None,
) -> Path | None:
    if not launcher_id:
        return None
    batch_roots = RUNS_ROOT / "_batches"
    if not batch_roots.is_dir():
        return None
    expected = [int(item) for item in timeline_numbers]
    candidates: list[tuple[str, Path]] = []
    for manifest_path in batch_roots.glob("*/batch_manifest.json"):
        manifest = _read_json(manifest_path) or {}
        if (
            manifest.get("requested_spec") != requested_spec
            or manifest.get("timeline_numbers") != expected
            or manifest.get("launcher_id") != launcher_id
            or manifest.get("state") != "completed"
            or not _timeline_batch_runs_completed(manifest)
        ):
            continue
        candidates.append((str(manifest.get("started_at") or ""), manifest_path.parent))
    return max(candidates, key=lambda item: item[0])[1] if candidates else None


def run_timeline_batch(
    timeline_numbers: list[int],
    *,
    original_t0: datetime | None = None,
    continued_from_run_ids: list[str] | None = None,
    requested_spec: str = "",
    resume_batch_root: Path | None = None,
    launcher_id: str | None = None,
) -> int:
    _configure_console_streams()
    if not timeline_numbers:
        raise ValueError("at least one timeline number is required")
    if any(not 1 <= number <= 999 for number in timeline_numbers):
        raise ValueError("timeline numbers must be between 1 and 999")
    if len(set(timeline_numbers)) != len(timeline_numbers):
        raise ValueError("timeline batch contains a duplicate number")

    batch_started = datetime.now().astimezone()
    if resume_batch_root is not None:
        batch_root = Path(resume_batch_root).resolve()
        manifest_path = batch_root / "batch_manifest.json"
        manifest = _read_json(manifest_path)
        if not manifest:
            raise RuntimeError(f"Cannot resume a timeline batch without its manifest: {manifest_path}")
        if manifest.get("requested_spec") != requested_spec or manifest.get("timeline_numbers") != timeline_numbers:
            raise RuntimeError(f"Timeline batch resume identity does not match request: {manifest_path}")
        if launcher_id and manifest.get("launcher_id") not in {None, launcher_id}:
            raise RuntimeError(f"Timeline batch launcher identity does not match request: {manifest_path}")
        if launcher_id:
            manifest["launcher_id"] = launcher_id
        batch_started = datetime.fromisoformat(str(manifest.get("started_at") or batch_started.isoformat()))
        batch_id = str(manifest.get("batch_id") or batch_root.name)
        run_items = manifest.get("runs") or []
        run_roots = [Path(str(item.get("run_root") or "")).resolve() for item in run_items]
        if len(run_roots) != len(timeline_numbers) or any(not path.is_dir() for path in run_roots):
            raise RuntimeError(f"Timeline batch run checkpoints are incomplete: {manifest_path}")
        for item in run_items:
            item.update(
                {
                    "state": "running",
                    "exit_code": None,
                    "resume_attempts": int(item.get("resume_attempts") or 0) + 1,
                    "last_resumed_at": _stamp(),
                }
            )
            item.pop("finished_at", None)
        manifest.update(state="running", last_resumed_at=_stamp())
    else:
        batch_id = batch_started.strftime("%Y%m%dT%H%M%S_%f") + f"_TimelineBatch_{os.getpid()}"
        batch_root = RUNS_ROOT / "_batches" / batch_id
        batch_root.mkdir(parents=True, exist_ok=False)
        (batch_root / "logs").mkdir()
        manifest_path = batch_root / "batch_manifest.json"
        manifest = {
            "schema": "timeline-number-sop-batch/v1",
            "batch_id": batch_id,
            "requested_spec": requested_spec,
            "launcher_id": launcher_id,
            "timeline_numbers": timeline_numbers,
            "started_at": batch_started.isoformat(timespec="milliseconds"),
            "updated_at": _stamp(),
            "state": "running",
            "resolve_queue_mode": "single Resolve queue; all verified jobs start together",
            "manual_submission_required": True,
            "automatic_submission_called": False,
            "runs": [],
        }
        run_roots = []
        for timeline_number in timeline_numbers:
            run_started = datetime.now().astimezone()
            run_id = run_started.strftime("%Y%m%dT%H%M%S_%f") + f"_Timeline{timeline_number}_{os.getpid()}"
            run_root = RUNS_ROOT / run_id
            run_root.mkdir(parents=False, exist_ok=False)
            (run_root / "logs").mkdir()
            run_roots.append(run_root)
            manifest["runs"].append(
                {
                    "timeline_number": timeline_number,
                    "state": "running",
                    "started_at": _stamp(),
                    "run_root": str(run_root),
                    "exit_code": None,
                }
            )
    manifest_lock = threading.Lock()

    def save_manifest() -> None:
        with manifest_lock:
            manifest["updated_at"] = _stamp()
            _atomic_json(manifest_path, manifest)

    save_manifest()

    for number, run_root, item in zip(timeline_numbers, run_roots, manifest["runs"], strict=True):
        _emit_supervision_prompt_card(
            number,
            str(item.get("started_at") or manifest.get("started_at") or _stamp()),
            run_root,
            resuming=resume_batch_root is not None or int(item.get("resume_attempts") or 0) > 0,
        )

    plan_path = batch_root / "resolve_batch_plan.json"
    _atomic_json(
        plan_path,
        {
            "batch_id": batch_id,
            "timeline_numbers": timeline_numbers,
            "timelines": [
                {"timeline_number": number, "run_root": str(run_root)}
                for number, run_root in zip(timeline_numbers, run_roots, strict=True)
            ],
        },
    )
    queue_state_path = batch_root / "resolve_batch_queue_state.json"
    resolve_console = batch_root / "logs" / "resolve_batch_queue_worker.log"
    controller_lock = TimelineRunLock(0, lock_name=f"TimelineBatch_{batch_id}.lock")
    controller_lock_held = False
    queue_lock = TimelineRunLock(0, lock_name="ActiveResolveQueue.lock")
    resolve_process: subprocess.Popen[Any] | None = None
    queue_lock_held = False
    controller_pool = ThreadPoolExecutor(max_workers=len(timeline_numbers), thread_name_prefix="timeline-batch")
    futures: dict[Future[int], tuple[int, Path, dict[str, Any]]] = {}
    pending_resumes: list[tuple[float, int, Path, dict[str, Any], int]] = []
    last_report = time.monotonic()
    active_queue_state_path = queue_state_path

    def submit_run(number: int, run_root: Path, item: dict[str, Any]) -> Future[int]:
        def record_run_root(path: Path, entry: dict[str, Any] = item) -> None:
            entry["run_root"] = str(path)
            save_manifest()

        return controller_pool.submit(
            run_timeline_sop,
            number,
            original_t0=original_t0,
            continued_from_run_ids=continued_from_run_ids,
            _on_run_root=record_run_root,
            _prepared_run_root=run_root,
            _external_resolve_worker=True,
            _batch_id=batch_id,
        )

    def recover_resolve_checkpoint(number: int, run_root: Path, attempt: int) -> None:
        nonlocal queue_lock_held, active_queue_state_path, resolve_process
        render_path = run_root / "resolve_render_state.json"
        render_state = _read_json(render_path) or {}
        status = str(render_state.get("render_state") or "")
        if status == "timed_out":
            if queue_lock_held:
                queue_lock.release()
                queue_lock_held = False
            queue_lock.acquire()
            queue_lock_held = True
            resolve_process = _start_resolve_batch_observer(queue_state_path, resolve_console)
            active_queue_state_path = queue_state_path
            _append_log(
                run_root / "logs" / "automatic_resume.jsonl",
                json.dumps(
                    {
                        "timestamp": _stamp(),
                        "event": "reattach_timed_out_resolve_job",
                        "attempt": attempt,
                        "job_id": render_state.get("render_job_id"),
                        "action": "observe existing job; do not add a duplicate render",
                    },
                    ensure_ascii=False,
                ),
            )
            deadline = time.monotonic() + 120.0
            while time.monotonic() < deadline:
                current = _read_json(render_path) or {}
                if current.get("render_state") in {"running", "completed", "failed"}:
                    break
                time.sleep(0.5)
            if queue_lock_held:
                queue_lock.release()
                queue_lock_held = False
            return
        if status != "failed":
            return

        if resolve_process is not None and resolve_process.poll() is None:
            try:
                resolve_process.wait(timeout=10.0)
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError("previous Resolve worker is still exiting; render retry will recheck its receipt") from exc
        if queue_lock_held:
            queue_lock.release()
            queue_lock_held = False
        queue_lock.acquire()
        queue_lock_held = True
        recovery_root = batch_root / "render_recovery" / f"Timeline{number}_attempt{attempt}"
        recovery_root.mkdir(parents=True, exist_ok=True)
        recovery_plan = recovery_root / "resolve_batch_plan.json"
        recovery_state = recovery_root / "resolve_batch_queue_state.json"
        recovery_batch_id = f"{batch_id}_Timeline{number}_retry{attempt}"
        _atomic_json(
            recovery_plan,
            {
                "batch_id": recovery_batch_id,
                "timeline_numbers": [number],
                "timelines": [{"timeline_number": number, "run_root": str(run_root)}],
            },
        )
        recovery_console = recovery_root / "resolve_batch_queue_worker.log"
        resolve_process = _start_resolve_batch_worker(recovery_plan, recovery_state, recovery_console)
        active_queue_state_path = recovery_state
        _append_log(
            run_root / "logs" / "automatic_resume.jsonl",
            json.dumps(
                {
                    "timestamp": _stamp(),
                    "event": "failed_resolve_render_requeued",
                    "attempt": attempt,
                    "previous_job_id": render_state.get("render_job_id"),
                    "recovery_plan": str(recovery_plan),
                    "run_root": str(run_root),
                    "already_completed_checkpoints_reused": True,
                },
                ensure_ascii=False,
            ),
        )
        deadline = time.monotonic() + EXPORT_WAIT_SECONDS
        while time.monotonic() < deadline:
            current = _read_json(render_path) or {}
            queue_state = _read_json(recovery_state) or {}
            if queue_lock_held and queue_state.get("state") in {
                "running", "completed", "partial", "failed", "timed_out"
            }:
                queue_lock.release()
                queue_lock_held = False
            if current.get("render_state") in {"queued", "running", "completed"}:
                return
            if resolve_process.poll() is not None and current.get("render_state") == "failed":
                break
            time.sleep(0.5)
        if queue_lock_held:
            queue_lock.release()
            queue_lock_held = False
        current = _read_json(render_path) or {}
        if current.get("render_state") not in {"queued", "running", "completed"}:
            raise RuntimeError(
                "Resolve automatic retry did not produce a queued/running job: "
                f"{current.get('render_error') or current.get('error') or current.get('render_state')}"
            )

    try:
        controller_lock.acquire()
        controller_lock_held = True
        queue_lock.acquire()
        queue_lock_held = True
        queue_state = _read_json(queue_state_path) or {}
        render_receipts = [
            _read_json(run_root / "resolve_render_state.json") or {}
            for run_root in run_roots
        ]
        if resume_batch_root is not None and render_receipts and all(
            receipt.get("render_state") == "completed" for receipt in render_receipts
        ):
            print(
                f"[{_stamp()}] [resolve_queue] recovered completed render checkpoints; no render job requeued",
                flush=True,
            )
        elif resume_batch_root is not None and queue_state.get("jobs"):
            worker_pid = int(queue_state.get("worker_pid") or 0)
            worker_started_raw = str(queue_state.get("started_at") or "")
            try:
                worker_started = datetime.fromisoformat(worker_started_raw)
            except ValueError:
                worker_started = None
            worker_alive = (
                _timeline_lock_owner_is_running(worker_pid, worker_started)
                if worker_pid > 0 and worker_started is not None
                else False
            )
            if worker_alive:
                print(
                    f"[{_stamp()}] [resolve_queue] reattached to live worker pid={worker_pid}; existing jobs remain untouched",
                    flush=True,
                )
            else:
                resolve_process = _start_resolve_batch_observer(queue_state_path, resolve_console)
                print(
                    f"[{_stamp()}] [resolve_queue] attached read-only observer; no job will be requeued",
                    flush=True,
                )
        else:
            resolve_process = _start_resolve_batch_worker(plan_path, queue_state_path, resolve_console)
            if resolve_process.poll() is not None:
                queue_state = _read_json(queue_state_path) or {}
                if queue_state.get("jobs") and queue_state.get("state") != "completed":
                    resolve_process = _start_resolve_batch_observer(queue_state_path, resolve_console)
                    print(
                        f"[{_stamp()}] [resolve_queue] attached read-only observer after worker exit; no job will be requeued",
                        flush=True,
                    )

        for number, run_root, item in zip(timeline_numbers, run_roots, manifest["runs"], strict=True):
            future = submit_run(number, run_root, item)
            futures[future] = (number, run_root, item)

        queue_lock_released = False
        while futures or pending_resumes:
            queue_state = _read_json(active_queue_state_path) or {}
            if queue_lock_held and queue_state.get("state") in {"running", "completed", "partial", "failed", "timed_out"}:
                queue_lock.release()
                queue_lock_held = False
                queue_lock_released = True
                print(
                    f"[{_stamp()}] [resolve_queue] {queue_state.get('state')} | "
                    f"queued {len(queue_state.get('jobs') or [])}/{len(timeline_numbers)} timeline jobs",
                    flush=True,
                )
            for future, (number, run_root, item) in list(futures.items()):
                if not future.done():
                    continue
                try:
                    exit_code = int(future.result())
                    child_state = _read_json(run_root / "timeline_sop_state.json") or {}
                    failure_detail = ""
                except Exception as exc:  # noqa: BLE001
                    exit_code = 2
                    child_state = _read_json(run_root / "timeline_sop_state.json") or {}
                    failure_detail = f"{type(exc).__name__}: {exc}"
                    _append_log(batch_root / f"Timeline {number} failure.log", traceback.format_exc())
                futures.pop(future)
                terminal = str(child_state.get("terminal") or "unknown")
                if exit_code == 0 and terminal == "completed":
                    item.update(
                        {
                            "exit_code": 0,
                            "terminal": terminal,
                            "state": "completed",
                            "required_lane_states": child_state.get("required_lane_states", {}),
                            "finished_at": _stamp(),
                        }
                    )
                else:
                    attempt = int(item.get("resume_attempts") or 0) + 1
                    delay = min(60.0, AUTO_RESUME_RETRY_BASE_SECONDS * (2 ** min(attempt - 1, 4)))
                    reason = failure_detail or str(
                        child_state.get("error")
                        or child_state.get("required_lane_states")
                        or f"child exited {exit_code} with terminal={terminal}"
                    )
                    render_checkpoint = _read_json(run_root / "resolve_render_state.json") or {}
                    if render_checkpoint.get("render_state") in {"failed", "timed_out"}:
                        try:
                            recover_resolve_checkpoint(number, run_root, attempt)
                        except Exception as recovery_exc:  # noqa: BLE001 - retain the run and retry the repair lane.
                            recovery_detail = f"Resolve自动恢复失败：{type(recovery_exc).__name__}: {recovery_exc}"
                            reason = f"{reason}; {recovery_detail}"
                            _append_log(
                                run_root / "logs" / "automatic_resume.jsonl",
                                json.dumps(
                                    {
                                        "timestamp": _stamp(),
                                        "event": "resolve_recovery_attempt_failed",
                                        "attempt": attempt,
                                        "error": recovery_detail[:1600],
                                    },
                                    ensure_ascii=False,
                                ),
                            )
                    item.update(
                        {
                            "exit_code": None,
                            "terminal": terminal,
                            "state": "resuming",
                            "resume_attempts": attempt,
                            "last_failure": reason[:1600],
                            "next_retry_at": datetime.now().astimezone().timestamp() + delay,
                        }
                    )
                    item.pop("finished_at", None)
                    pending_resumes.append(
                        (time.monotonic() + delay, number, run_root, item, attempt)
                    )
                    record = {
                        "timestamp": _stamp(),
                        "timeline_number": number,
                        "attempt": attempt,
                        "terminal": terminal,
                        "exit_code": exit_code,
                        "retry_in_seconds": delay,
                        "reason": reason[:1600],
                        "run_root": str(run_root),
                    }
                    _append_log(run_root / "logs" / "automatic_resume.jsonl", json.dumps(record, ensure_ascii=False))
                    _append_log(batch_root / "logs" / "automatic_resume.jsonl", json.dumps(record, ensure_ascii=False))
                    print(
                        f"[{record['timestamp']}] [automatic_resume] Timeline {number} checkpoint retained; "
                        f"retry attempt={attempt} in {delay:g}s; reason={reason[:240]}",
                        flush=True,
                    )
                save_manifest()

            now = time.monotonic()
            for retry in list(pending_resumes):
                retry_at, number, run_root, item, _attempt = retry
                if now < retry_at:
                    continue
                pending_resumes.remove(retry)
                item["state"] = "running"
                item.pop("next_retry_at", None)
                future = submit_run(number, run_root, item)
                futures[future] = (number, run_root, item)
                save_manifest()

            if now - last_report >= 30 and (futures or pending_resumes):
                last_report = now
                live = [
                    f"{number}:{(_read_json(run_root / 'timeline_sop_state.json') or {}).get('terminal') or 'running'}"
                    for _future, (number, run_root, _item) in futures.items()
                ]
                live.extend(
                    f"{number}:auto-resume-in-{max(0, int(retry_at - now))}s"
                    for retry_at, number, _run_root, _item, _attempt in pending_resumes
                )
                print(f"[{_stamp()}] [workflow] running | timelines={','.join(live)}", flush=True)
            if futures or pending_resumes:
                time.sleep(1.0)

        if not queue_lock_released and queue_lock_held:
            queue_lock.release()
            queue_lock_held = False
        if resolve_process and resolve_process.poll() is None:
            try:
                resolve_process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                _append_log(
                    batch_root / "resolve_worker_observation.log",
                    f"[{_stamp()}] Resolve batch worker still owns a live process after child runs reached terminal; not cancelled.\n",
                )
    except Exception as exc:  # noqa: BLE001 - preserve durable batch and per-run failures.
        detail = f"{type(exc).__name__}: {exc}"
        _append_log(batch_root / "timeline_sop_failure.log", traceback.format_exc())
        queue_state = _read_json(queue_state_path) or {}
        for item, run_root in zip(manifest["runs"], run_roots, strict=True):
            if item.get("exit_code") is not None:
                continue
            child_state = _read_json(run_root / "timeline_sop_state.json") or {}
            item.update(
                {
                    "exit_code": 2,
                    "state": "partial" if child_state else "failed",
                    "terminal": child_state.get("terminal") or queue_state.get("state") or "failed",
                    "error": detail,
                    "finished_at": _stamp(),
                }
            )
        save_manifest()
    finally:
        if queue_lock_held:
            queue_lock.release()
        if controller_lock_held:
            controller_lock.release()
        controller_pool.shutdown(wait=True, cancel_futures=False)

    complete = all(item.get("exit_code") == 0 for item in manifest["runs"])
    manifest["state"] = "completed" if complete else "partial"
    manifest["finished_at"] = _stamp()
    manifest["elapsed_seconds"] = round(
        (datetime.fromisoformat(manifest["finished_at"]) - batch_started).total_seconds(),
        3,
    )
    save_manifest()
    print(f"TIMELINE_SOP_BATCH_TERMINAL={'COMPLETED' if complete else 'PARTIAL'}")
    print(f"TIMELINE_SOP_BATCH_ROOT={batch_root}")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0 if complete else 2


def _finish_run(ledger: RunLedger, run_root: Path) -> int:
    for lane, lane_state in list(ledger.state.get("lanes", {}).items()):
        if lane != "workflow" and lane_state.get("state") == "running":
            ledger.record(
                lane,
                "failed",
                "The coordinator reached a terminal exit without a terminal receipt for this lane.",
                next_action="Inspect the lane log and receipt; resume only after confirming whether an external action completed",
            )
    lanes = ledger.state.get("lanes", {})
    states = {
        name: (lanes.get(name) or {}).get("state")
        for name in ("resolve_export_render", "asr", "biliup_import", "private_publish_and_web_gpt")
    }
    resolve_biliup_state = (
        "completed"
        if states.get("resolve_export_render") == "completed" and states.get("biliup_import") == "completed"
        else "partial"
    )
    asr_gpt_state = (
        "completed"
        if states.get("asr") == "completed" and states.get("private_publish_and_web_gpt") == "completed"
        else "partial"
    )
    complete = resolve_biliup_state == "completed" and asr_gpt_state == "completed"
    ledger.record(
        "workflow",
        "completed" if complete else "partial",
        "Both independent lanes reached their defined terminal receipts"
        if complete
        else "One or both independent lanes did not reach their defined terminal receipts",
    )
    ledger.state["terminal"] = "completed" if complete else "partial"
    ledger.state["manual_submission"] = "required_after_user_review"
    ledger.state["automatic_submission_called"] = False
    ledger.state["finished_at"] = _stamp()
    ledger.state["required_lane_states"] = states
    handoff = _read_json(run_root / "gpt_handoff_state.json") or {}
    ledger.state["independent_lines"] = {
        "asr_to_gpt": {
            "state": asr_gpt_state,
            "asr_state": states.get("asr"),
            "prompt_submission_state": states.get("private_publish_and_web_gpt"),
            "local_prompt_path": str(handoff.get("prompt_path") or ""),
            "private_archive_prompt_path": str(handoff.get("prompt_archive_path") or ""),
        },
        "resolve_to_biliup": {
            "state": resolve_biliup_state,
            "render_state": states.get("resolve_export_render"),
            "biliup_import_state": states.get("biliup_import"),
        },
    }
    ledger._write()
    print(f"TIMELINE_SOP_TERMINAL={'COMPLETED' if complete else 'PARTIAL'}")
    print(f"TIMELINE_SOP_RUN_ROOT={run_root}")
    print(f"TIMELINE_SOP_LOCAL_PROMPT={ledger.state['independent_lines']['asr_to_gpt']['local_prompt_path']}")
    print(f"TIMELINE_SOP_PRIVATE_ARCHIVE_PROMPT={ledger.state['independent_lines']['asr_to_gpt']['private_archive_prompt_path']}")
    print(json.dumps(ledger.state, ensure_ascii=False, indent=2))
    return 0 if complete else 2


def main(argv: list[str] | None = None) -> int:
    _configure_console_streams()
    parser = argparse.ArgumentParser(
        description="Run numbered Resolve-to-Biliup and independent ASR-to-GPT SOP lanes."
    )
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--timeline-number", type=int, help="run one timeline (legacy option)")
    selection.add_argument(
        "--timeline-spec",
        help="one number, inclusive range, or list, for example 23, 18-21, or 18,20,23",
    )
    selection.add_argument(
        "--resume-gpt-run",
        type=Path,
        help="resume only the ASR-to-GPT lane from verified ASR and private-publish receipts",
    )
    selection.add_argument(
        "--inspect-run",
        type=Path,
        help="read a run's safe lane, receipt, and log summary without changing it",
    )
    parser.add_argument(
        "--allow-ambiguous-repeat",
        action="store_true",
        help="explicitly resend a prior GPT message whose submission was attempted but not confirmed",
    )
    parser.add_argument("--original-t0", type=datetime.fromisoformat)
    parser.add_argument("--continued-from", action="append", default=[])
    parser.add_argument(
        "--resume-latest",
        action="store_true",
        help="resume the latest incomplete batch with the same timeline specification from saved checkpoints",
    )
    parser.add_argument(
        "--launcher-id",
        default="",
        help="stable ID shared by automatic retries from one button launch",
    )
    args = parser.parse_args(argv)
    try:
        if args.inspect_run is not None:
            print(json.dumps(inspect_timeline_run(args.inspect_run), ensure_ascii=False, indent=2))
            return 0
        if args.resume_gpt_run is not None:
            return resume_timeline_gpt(
                args.resume_gpt_run,
                allow_ambiguous_repeat=args.allow_ambiguous_repeat,
            )
        if args.allow_ambiguous_repeat:
            raise ValueError("--allow-ambiguous-repeat requires --resume-gpt-run")
        if args.resume_latest and args.timeline_spec is None:
            raise ValueError("--resume-latest requires --timeline-spec")
        if args.timeline_spec is not None:
            timeline_numbers = parse_timeline_numbers(args.timeline_spec)
            if args.resume_latest:
                launcher_id = args.launcher_id.strip() or None
                resume_root = _find_incomplete_timeline_batch(
                    timeline_numbers,
                    args.timeline_spec,
                    launcher_id,
                )
                if resume_root is None:
                    completed_root = _find_completed_timeline_batch(
                        timeline_numbers,
                        args.timeline_spec,
                        launcher_id,
                    )
                    if completed_root is not None:
                        print(f"TIMELINE_SOP_ALREADY_COMPLETED_BATCH_ROOT={completed_root}", flush=True)
                        return 0
                    print(
                        f"TIMELINE_SOP_NO_RESUMABLE_BATCH spec={args.timeline_spec} launcher_id={launcher_id or 'legacy'}",
                        file=sys.stderr,
                        flush=True,
                    )
                    return 75
                print(f"TIMELINE_SOP_RESUMING_BATCH_ROOT={resume_root}", flush=True)
            return run_timeline_batch(
                timeline_numbers,
                original_t0=args.original_t0,
                continued_from_run_ids=args.continued_from,
                requested_spec=args.timeline_spec,
                resume_batch_root=resume_root if args.resume_latest else None,
                launcher_id=args.launcher_id.strip() or None,
            )
        if not 1 <= args.timeline_number <= 999:
            raise ValueError("timeline number must be between 1 and 999")
        return run_timeline_sop(
            args.timeline_number,
            original_t0=args.original_t0,
            continued_from_run_ids=args.continued_from,
        )
    except Exception as exc:  # noqa: BLE001 - DOpus gets a durable, user-visible failure receipt.
        print(f"TIMELINE_SOP_START_FAILED: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
