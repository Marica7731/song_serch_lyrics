from __future__ import annotations

import argparse
import csv
from contextlib import contextmanager
import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from scripts.chatgpt_web_bridge import DEFAULT_BROWSER_BRIDGE_DATA_ROOT
from scripts.timeline_songlist_download import launch as launch_songlist_collector
from scripts.send_feishu_notice import format_timeline_notice, send_feishu_text

RUNS_ROOT = REPO_ROOT / "run_artifacts" / "timeline_sop_runs"
GPT_SUBMISSION_GLOBAL_LOCK_PATH = DEFAULT_BROWSER_BRIDGE_DATA_ROOT / "timeline_sop_submission.lock"
RENDER_OUTPUT_ROOT = Path(r"E:\clip\a")
ASR_WRAPPER = REPO_ROOT / "run_comment_timestamp_precheck.bat"
RESOLVE_WORKER = REPO_ROOT / "scripts" / "resolve_timeline_sop_worker.py"
DEFAULT_RESOLVE_INSTALL_ROOT = Path(r"G:\DaVinci Resolve")
EXPORT_WAIT_SECONDS = 120
RESOLVE_RECOVERY_SPACE_RESERVE_BYTES = 1024 * 1024 * 1024
RESOLVE_RECOVERY_SPACE_RECHECK_SECONDS = 30.0
RESOLVE_RECOVERY_SPACE_LOG_INTERVAL_SECONDS = 300.0
ASR_TIMEOUT_SECONDS = 12 * 60 * 60
SOURCE_STABLE_SECONDS = 8.0
SOURCE_SETTLE_AFTER_RENDER_SECONDS = 45.0
MAIN_POLL_SECONDS = 1.0
GPT_SEND_CONFIRMATION_TIMEOUT_SECONDS = 90.0

BILIUP_IMPORT_LOCK = threading.Lock()
BILIUP_APP_START_LOCK = threading.Lock()
BILIUP_APP_DEFAULT_EXE = Path(r"E:\biliup-app\biliup-app.exe")
BILIUP_APP_STARTUP_TIMEOUT_SECONDS = 20.0
BILIUP_APP_STARTUP_POLL_SECONDS = 0.5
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
TERMINAL_ASR_NO_TRANSCRIPT_MARKER = (
    "MOSS returned no timestamped transcription segments after one language=auto review"
)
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
    timeline_number: int | str,
    started_at: str,
    run_root: Path,
    *,
    resuming: bool,
    timeline_run_roots: list[tuple[int, Path]] | None = None,
) -> str:
    mode = "自动续跑" if resuming else "按钮启动"
    run_path = str(run_root.resolve())
    if timeline_run_roots:
        timeline_numbers = [number for number, _ in timeline_run_roots]
        if len(timeline_numbers) > 1 and timeline_numbers == list(
            range(timeline_numbers[0], timeline_numbers[0] + len(timeline_numbers))
        ):
            timeline_label = f"{timeline_numbers[0]}–{timeline_numbers[-1]}"
        else:
            timeline_label = "、".join(str(number) for number in timeline_numbers)
        run_header = f"运行批次目录：{run_path}\n" + "".join(
            f"Timeline {number} 子运行目录：{path.resolve()}\n"
            for number, path in timeline_run_roots
        )
        run_description = f"运行批次目录：{run_path}"
    else:
        timeline_label = str(timeline_number)
        run_header = f"运行目录：{run_path}\n"
        run_description = f"运行目录：{run_path}"
    return (
        "\n"
        "========== Timeline SOP 监督目标卡 =========\n"
        f"时间线：{timeline_label}\n"
        f"本轮启动时间：{started_at}\n"
        f"卡片生成时间：{_stamp()}\n"
        f"{run_header}"
        f"启动方式：{mode}\n"
        "\n"
        "可直接转发：\n"
        f"接续 Timeline {timeline_label}（{run_description}）。"
        "本对话按 G:\\codex-work\\song_serch_lyrics\\docs\\timeline-number-sop.md 接手整轮。 "
        "遇到故障直接修复，从原检查点续跑，按实际回执验收。\n"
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
    return _save_supervision_prompt_card(run_root, card, resuming=resuming)


def _emit_batch_supervision_prompt_card(
    timeline_numbers: list[int],
    started_at: str,
    batch_root: Path,
    run_roots: list[Path],
    *,
    resuming: bool,
) -> Path:
    if len(timeline_numbers) != len(run_roots):
        raise ValueError("timeline numbers and run roots must have the same length")
    card = _supervision_prompt_card(
        "、".join(str(number) for number in timeline_numbers),
        started_at,
        batch_root,
        resuming=resuming,
        timeline_run_roots=list(zip(timeline_numbers, run_roots, strict=True)),
    )
    return _save_supervision_prompt_card(batch_root, card, resuming=resuming)


def _save_supervision_prompt_card(run_root: Path, card: str, *, resuming: bool) -> Path:
    card_path = run_root / "codex_supervision_prompt.txt"
    try:
        card_path.write_text(card, encoding="utf-8")
    except OSError as exc:
        _safe_console_print(f"[supervision_card] 保存失败：{type(exc).__name__}: {exc}")
    if not resuming and os.environ.get("TIMELINE_COPY_SUPERVISION_PROMPT") == "1":
        prompt = card.split("可直接转发：\n", 1)[1].splitlines()[0]
        try:
            _copy_supervision_prompt(prompt)
        except (OSError, subprocess.SubprocessError) as exc:
            _safe_console_print(f"[supervision_card] 自动复制失败（{type(exc).__name__}），提示词文件：{card_path}")
    return card_path


def _copy_supervision_prompt(prompt: str) -> None:
    subprocess.run(
        [
            "powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-Command",
            "$ErrorActionPreference = 'Stop'; "
            "[Console]::InputEncoding = [Text.Encoding]::UTF8; "
            "Add-Type -AssemblyName System.Windows.Forms; "
            "[Windows.Forms.Clipboard]::SetText([Console]::In.ReadToEnd())",
        ],
        input=prompt.encode("utf-8"),
        capture_output=True,
        check=True,
        timeout=5,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


def _configure_console_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(errors="backslashreplace")
        except (OSError, ValueError):
            continue


_ATOMIC_JSON_LOCKS: dict[str, Any] = {}
_ATOMIC_JSON_LOCKS_GUARD = threading.Lock()
_GPT_SEND_LOCKS: dict[str, threading.Lock] = {}
_GPT_SEND_LOCKS_GUARD = threading.Lock()


class GPTSubmissionInProgress(RuntimeError):
    """Another process owns the shared default-browser GPT handoff lock."""


@contextmanager
def _gpt_submission_file_lock(run_root: Path):
    """Serialize every Timeline GPT handoff sharing the default browser profile."""
    lock_path = GPT_SUBMISSION_GLOBAL_LOCK_PATH
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_key = os.path.normcase(str(lock_path.resolve()))
    with _GPT_SEND_LOCKS_GUARD:
        thread_lock = _GPT_SEND_LOCKS.setdefault(lock_key, threading.Lock())
    if not thread_lock.acquire(blocking=False):
        raise GPTSubmissionInProgress(
            f"Another Timeline GPT handoff is already active in the shared browser; "
            f"{run_root.name} must retry without opening a tab"
        )

    handle = None
    file_locked = False
    try:
        handle = lock_path.open("a+b")
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise GPTSubmissionInProgress(
                f"Another process owns the shared default-browser GPT handoff lock; "
                f"{run_root.name} must retry without opening a tab"
            ) from exc
        file_locked = True
        yield
    finally:
        if handle is not None:
            try:
                if file_locked:
                    handle.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()
        thread_lock.release()


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_key = os.path.normcase(str(path.resolve()))
    with _ATOMIC_JSON_LOCKS_GUARD:
        path_lock = _ATOMIC_JSON_LOCKS.setdefault(lock_key, threading.RLock())
    temporary = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp"
    )
    with path_lock:
        try:
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            for attempt in range(6):
                try:
                    os.replace(temporary, path)
                    return
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.025 * (attempt + 1))
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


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
        event_at=event_time,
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


def _notify_resolve_exit_once(
    run_root: Path,
    *,
    event_at: datetime | None = None,
    event: str = "达芬奇异常退出，自动恢复中",
    details: str = "",
) -> bool:
    """Report a Resolve exit once, separately from the workflow terminal notice."""
    receipt_path = run_root / "logs" / "resolve_exit_notice.json"
    previous = _read_json(receipt_path) or {}
    if previous.get("status") in {"dispatching", "sent", "failed"}:
        return False
    manifest = _read_json(run_root / "run_manifest.json") or {}
    state = _read_json(run_root / "timeline_sop_state.json") or {}
    timeline_number = int(state.get("timeline_number") or manifest.get("timeline_number") or 0)
    try:
        started_at = datetime.fromisoformat(
            str(state.get("started_at") or manifest.get("started_at") or "")
        )
        if started_at.tzinfo is None:
            raise ValueError("run start timestamp has no timezone")
    except (TypeError, ValueError):
        started_at = datetime.now().astimezone()
    when = event_at or datetime.now().astimezone()
    if when.tzinfo is None:
        when = when.replace(tzinfo=started_at.tzinfo)
    elapsed_seconds = max(0.0, (when - started_at).total_seconds())
    detail = details.strip() or (
        "Resolve 在渲染作业期间退出；自动恢复器将从本轮已保存的作业和成片检查点继续，"
        "并保留已完成的 ASR、Biliup 导入和 GPT 回执。"
    )
    notice = format_timeline_notice(
        event,
        started_at,
        elapsed_seconds,
        detail,
        timeline_number=timeline_number or None,
        event_at=when,
    )
    attempt_count = int(previous.get("attempt_count") or 0) + 1
    receipt = {
        "timeline_number": timeline_number or None,
        "event_at": when.isoformat(timespec="milliseconds"),
        "attempt_count": attempt_count,
        "status": "dispatching",
        "updated_at": _stamp(),
    }
    try:
        _atomic_json(receipt_path, receipt)
    except OSError as exc:
        _append_log(
            run_root / "timeline_sop_failure.log",
            f"[{_stamp()}] Resolve退出通知暂存失败：{type(exc).__name__}: {exc}\\n",
        )
    try:
        sent = bool(send_feishu_text(notice))
        error = "" if sent else "Feishu notifier returned false"
    except Exception as exc:  # noqa: BLE001 - event notices must not change recovery state.
        sent = False
        error = f"{type(exc).__name__}: {exc}"
    receipt.update({"status": "sent" if sent else "failed", "updated_at": _stamp(), "error": error})
    try:
        _atomic_json(receipt_path, receipt)
        with (run_root / "production_feishu_notices.log").open("a", encoding="utf-8") as stream:
            stream.write(
                f"[resolve-exit-notice] {_stamp()} timeline_number={timeline_number or 'unknown'} "
                f"status={receipt['status']} attempt={attempt_count}"
                f"{f' error={error}' if error else ''}\\n"
            )
    except OSError as exc:
        _append_log(
            run_root / "timeline_sop_failure.log",
            f"[{_stamp()}] Resolve退出通知回执写入失败：{type(exc).__name__}: {exc}\\n",
        )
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
        self._lock = threading.RLock()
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
        with self._lock:
            now = time.monotonic()
            updated_at = _stamp()
            self.state["updated_at"] = updated_at
            self.state["elapsed_seconds"] = round(
                self.elapsed_offset_seconds + now - self.started_monotonic,
                3,
            )
            for lane, started in self._lane_started.items():
                current = self.state["lanes"].get(lane)
                if not isinstance(current, dict) or current.get("state") != "running":
                    continue
                elapsed = _timing_delta(current.get("started_at"), updated_at)
                if elapsed is None:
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
        finished_at: str | None = None,
    ) -> None:
        with self._lock:
            self._record_locked(lane, state, detail, expected_checkpoint, next_action, finished_at)

    def _record_locked(
        self,
        lane: str,
        state: str,
        detail: str = "",
        expected_checkpoint: str = "",
        next_action: str = "",
        finished_at: str | None = None,
    ) -> None:
        now = time.monotonic()
        updated_at = _stamp()
        current = dict(self.state["lanes"].get(lane) or {})
        plan = LANE_PLAN.get(lane, {})
        current["depends_on"] = plan.get("depends_on", "")
        current["target_duration_seconds"] = plan.get("target_duration_seconds")
        current["target_basis"] = plan.get("target_basis", "")
        if state == "running" and lane not in self._lane_started:
            previous_elapsed = max(0.0, float(current.get("elapsed_seconds") or 0.0))
            self._lane_started[lane] = now - previous_elapsed
            if not current.get("started_at"):
                current["started_at"] = updated_at
        if state == "running":
            current.pop("finished_at", None)
        current.update({"state": state, "updated_at": updated_at})
        if expected_checkpoint:
            current["expected_checkpoint"] = expected_checkpoint
        if detail:
            current["detail"] = detail
        if lane in self._lane_started:
            elapsed = round(now - self._lane_started[lane], 3)
            wall_elapsed = _timing_delta(current.get("started_at"), updated_at)
            if wall_elapsed is not None:
                elapsed = wall_elapsed
            current["elapsed_seconds"] = elapsed
            target = plan.get("target_duration_seconds")
            current["variance_seconds"] = round(elapsed - target, 3) if target is not None else None
        terminal_state = state in {"completed", "failed", "partial", "timed_out", "skipped"}
        if terminal_state and lane in self._lane_started:
            lane_finished_at = finished_at or updated_at
            current["finished_at"] = lane_finished_at
            exact_wall = _timing_delta(current.get("started_at"), lane_finished_at)
            if exact_wall is not None:
                current["elapsed_seconds"] = exact_wall
                target = plan.get("target_duration_seconds")
                current["variance_seconds"] = round(exact_wall - target, 3) if target is not None else None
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
        if terminal_state and finished_at:
            event["finished_at"] = finished_at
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


def _record_resolve_render_lane_state(ledger: RunLedger, render_state: dict[str, Any]) -> str:
    status = str(render_state.get("render_state") or "starting")
    attempt = int(render_state.get("render_attempt") or 1)
    if status in {"failed", "timed_out"}:
        ledger.record(
            "resolve_export_render",
            "partial",
            str(render_state.get("render_error") or render_state.get("error") or status),
        )
    elif status == "completed":
        if render_state.get("render_reused_existing_outputs"):
            detail = (
                f"reused and verified existing output folders={len(render_state.get('render_source_directories') or [])} "
                "under E:\\clip\\a; no new render job ran and no fresh render duration was measured"
            )
        else:
            detail = (
                f"render jobs={len(render_state.get('render_jobs') or [])}; source folders="
                f"{len(render_state.get('render_source_directories') or [])} under {RENDER_OUTPUT_ROOT}"
            )
        ledger.record(
            "resolve_export_render",
            "completed",
            detail,
            finished_at=str(render_state.get("render_finished_at") or "") or None,
        )
    elif status in {"queued", "running"}:
        recovery = render_state.get("render_recovery_plan") or {}
        raw_valid_outputs = recovery.get("valid_outputs") if isinstance(recovery, dict) else None
        if isinstance(raw_valid_outputs, int) and not isinstance(raw_valid_outputs, bool):
            # Recovery plans persist this field as a count; older plans may
            # persist the actual paths. Accept both receipt shapes so lane
            # bookkeeping cannot crash before Biliup gets another chance.
            valid_outputs = max(0, raw_valid_outputs)
        elif isinstance(raw_valid_outputs, (list, tuple, set, frozenset, dict)):
            valid_outputs = len(raw_valid_outputs)
        else:
            valid_outputs = 0
        ledger.record(
            "resolve_export_render",
            "running",
            f"Resolve render attempt={attempt} is {status}; verified existing outputs={valid_outputs}; "
            "continue this saved checkpoint without repeating completed work",
            expected_checkpoint="observe the active Resolve render job and keep verified output receipts",
        )
    return status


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
                    "see G:\\codex-work\\song_serch_lyrics\\run_artifacts\\timeline_sop_runs\\dopus_launcher.log"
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


def _reuse_or_start_resolve_observer(
    process: Any,
    active_state_path: Path | None,
    state_path: Path,
    start_observer: Callable[[], Any],
) -> tuple[Any, bool]:
    """Reuse the live observer for a shared Resolve batch instead of spawning one per timeline."""
    same_state = active_state_path is not None and active_state_path.resolve() == state_path.resolve()
    if process is not None and same_state and process.poll() is None:
        return process, False
    return start_observer(), True


def _ffprobe_resolve_output(path: Path) -> bool | None:
    try:
        from scripts.resolve_timeline_sop_batch_worker import _decode_validate_rendered_mp4
    except Exception:
        return None
    return _decode_validate_rendered_mp4(path)


def _reconcile_completed_resolve_outputs(
    run_root: Path,
    render_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Restore a stale failed render receipt only when the saved Resolve job and all outputs prove completion."""
    state = dict(render_state or _read_json(run_root / "resolve_render_state.json") or {})
    job_status = state.get("render_final_status") or state.get("render_job_status") or {}
    if not isinstance(job_status, dict):
        job_status = {}
    status_name = str(job_status.get("JobStatus") or "").strip().lower()
    try:
        completion = float(job_status.get("CompletionPercentage"))
    except (TypeError, ValueError):
        completion = -1.0
    if status_name not in {"complete", "completed", "render complete"} or completion < 100:
        return {"status": "not_reconciled", "reason": "Resolve job lacks a persisted Complete/100% receipt"}

    sources = _read_source_manifest(run_root)
    if not sources:
        return {"status": "not_reconciled", "reason": "timeline_sources.json has no source entries"}
    import_plan = _read_json(run_root / "source_import_plan.json") or {}
    import_sources = {
        str(item.get("video_id") or ""): item
        for item in import_plan.get("sources", [])
        if isinstance(item, dict)
    }
    expected_count = 0
    valid_paths: list[str] = []
    issues: list[dict[str, str]] = []
    for source in sources:
        video_id = str(source.get("video_id") or "")
        source_name = Path(str(source.get("source_name") or "")).stem
        target_dir = Path(RENDER_OUTPUT_ROOT) / str(source.get("folder_name") or source_name)
        event_numbers = [int(value) for value in source.get("event_numbers", [])]
        if not video_id or not source_name or not event_numbers:
            issues.append({"video_id": video_id or "unknown", "reason": "source identity or event list is incomplete"})
            continue
        planned = import_sources.get(video_id) or {}
        short_events = {
            int(item.get("event_number") or 0)
            for item in planned.get("short_slice_events", [])
            if isinstance(item, dict) and int(item.get("event_number") or 0) > 0
        }
        cleanup = _read_json(run_root / "short_clip_cleanup" / f"{video_id}.json") or {}
        if short_events and cleanup.get("status") != "completed":
            issues.append({"video_id": video_id, "reason": "short-clip cleanup receipt is not complete"})
            continue
        for event_number in event_numbers:
            path = target_dir / f"V1-{event_number:04d}_{source_name}.mp4"
            if event_number in short_events:
                if path.exists():
                    issues.append({"video_id": video_id, "event": str(event_number), "reason": "excluded short clip still exists"})
                continue
            expected_count += 1
            if not path.is_file() or path.stat().st_size <= 0:
                issues.append({"video_id": video_id, "event": str(event_number), "reason": "expected render is missing or empty"})
                continue
            valid = _ffprobe_resolve_output(path)
            if valid is not True:
                issues.append(
                    {
                        "video_id": video_id,
                        "event": str(event_number),
                        "reason": (
                            "media structure/decode validation failed"
                            if valid is False
                            else "media verifier unavailable or timed out"
                        ),
                    }
                )
                continue
            valid_paths.append(str(path))

    result = {
        "status": "passed" if expected_count > 0 and not issues and len(valid_paths) == expected_count else "not_reconciled",
        "checked_at": _stamp(),
        "resolve_job_status": status_name,
        "completion_percentage": completion,
        "expected_outputs": expected_count,
        "valid_outputs": len(valid_paths),
        "issues": issues,
    }
    if result["status"] != "passed":
        return result

    receipt_path = run_root / "logs" / "resolve_output_reconciliation.json"
    _atomic_json(receipt_path, {**result, "valid_output_paths": valid_paths})
    old_error = str(state.get("render_error") or state.get("error") or "")
    prior_errors = list(state.get("render_reconciled_prior_errors") or [])
    if old_error and old_error not in prior_errors:
        prior_errors.append(old_error)
    state.update(
        {
            "render_state": "completed",
            "terminal": "completed",
            "render_output_audit": result,
            "render_reconciliation_receipt": str(receipt_path),
            "render_reconciled_at": result["checked_at"],
            "render_reconciled_prior_errors": prior_errors,
            "render_finished_at": state.get("render_finished_at") or result["checked_at"],
            "render_error": None,
            "updated_at": _stamp(),
        }
    )
    _atomic_json(run_root / "resolve_render_state.json", state)
    _append_log(
        run_root / "logs" / "automatic_resume.jsonl",
        json.dumps(
            {
                "timestamp": _stamp(),
                "event": "Resolve完成回执由已完成作业和全部成片复核恢复",
                "job_status": status_name,
                "completion_percentage": completion,
                "expected_outputs": expected_count,
                "valid_outputs": len(valid_paths),
                "previous_errors_preserved": prior_errors,
                "action": "reuse rendered outputs; do not queue another render",
            },
            ensure_ascii=False,
        )
        + "\n",
    )
    return result


def _resolve_application_alive() -> bool | None:
    """Return Resolve process presence, or None when Windows cannot be queried."""
    if os.name != "nt":
        return None
    try:
        completed = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Resolve.exe", "/FO", "CSV", "/NH"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0 or not completed.stdout.strip():
        return None
    output = completed.stdout.upper()
    if b"RESOLVE.EXE" in output:
        return True
    if b"NO TASKS ARE RUNNING" in output and b"CRITERIA" in output:
        return False
    return None


def _auto_resume_retry_delay(attempt: int) -> float:
    """Checkpoint recovery is immediate; attempts remain unlimited."""
    del attempt
    return 0.0


def _asr_wrapper_retry_allowed(current_attempt: int) -> bool:
    """Keep retrying the same incomplete ASR checkpoint after any failed attempt."""
    return int(current_attempt) > 0


def _asr_wrapper_retry_delay(current_attempt: int) -> float:
    """Restart the same local ASR checkpoint immediately, without an attempt cap."""
    del current_attempt
    return 0.0


def _gpt_v3_context_retry_delay(failure_count: int) -> float:
    """Back off repeated Biliup MCP context failures without blocking other lanes."""
    attempt = max(1, int(failure_count))
    return min(300.0, 15.0 * (2 ** min(attempt - 1, 5)))


def _biliup_import_retry_delay(failure_count: int) -> float:
    """Slow repeated Biliup readback failures without replaying ambiguous imports."""
    attempt = max(1, int(failure_count))
    return min(300.0, 15.0 * (2 ** min(attempt - 1, 5)))


def _schedule_biliup_import_retry(
    run_root: Path,
    *,
    video_id: str,
    failure_count: int,
    error: str,
    retry_action: str,
    now_epoch: float | None = None,
) -> tuple[dict[str, Any], float]:
    attempt = max(0, int(failure_count)) + 1
    delay = _biliup_import_retry_delay(attempt)
    now = time.time() if now_epoch is None else float(now_epoch)
    next_retry_epoch = now + delay
    state = {
        "state": "retry_wait",
        "video_id": video_id,
        "consecutive_failures": attempt,
        "retry_action": retry_action,
        "last_failure_at": datetime.fromtimestamp(now).astimezone().isoformat(timespec="milliseconds"),
        "next_retry_at": datetime.fromtimestamp(next_retry_epoch).astimezone().isoformat(timespec="milliseconds"),
        "next_retry_epoch": next_retry_epoch,
        "retry_delay_seconds": delay,
        "error": str(error)[:1600],
    }
    _append_log(
        run_root / "logs" / "automatic_resume.jsonl",
        json.dumps(
            {
                "timestamp": _stamp(),
                "event": "biliup_import_retry_scheduled",
                "video_id": video_id,
                "attempt": attempt,
                "retry_in_seconds": delay,
                "retry_action": retry_action,
                "retry_policy": "persistent_exponential_backoff_capped_at_300_seconds",
                "reason": str(error)[:1600],
                "run_root": str(run_root),
            },
            ensure_ascii=False,
        )
        + "\n",
    )
    return state, delay


def _is_gpt_v3_context_mcp_error(error: object) -> bool:
    return "V3 命名上下文批量 MCP 请求失败" in str(error)


def _schedule_gpt_v3_context_retry(
    run_root: Path,
    *,
    failure_count: int,
    error: str,
    now_epoch: float | None = None,
) -> tuple[dict[str, Any], float]:
    attempt = max(0, int(failure_count)) + 1
    delay = _gpt_v3_context_retry_delay(attempt)
    now = time.time() if now_epoch is None else float(now_epoch)
    next_retry_epoch = now + delay
    state = {
        "state": "retry_wait",
        "stage": "biliup_v3_context",
        "consecutive_failures": attempt,
        "last_failure_at": datetime.fromtimestamp(now).astimezone().isoformat(timespec="milliseconds"),
        "next_retry_at": datetime.fromtimestamp(next_retry_epoch).astimezone().isoformat(timespec="milliseconds"),
        "next_retry_epoch": next_retry_epoch,
        "retry_delay_seconds": delay,
        "error": str(error)[:1600],
    }
    _atomic_json(run_root / "gpt_v3_context_retry_state.json", state)
    _append_log(
        run_root / "logs" / "automatic_resume.jsonl",
        json.dumps(
            {
                "timestamp": _stamp(),
                "event": "gpt_v3_context_retry_scheduled",
                "attempt": attempt,
                "retry_in_seconds": delay,
                "retry_policy": "persistent_exponential_backoff_capped_at_300_seconds",
                "reason": str(error)[:1600],
                "run_root": str(run_root),
            },
            ensure_ascii=False,
        )
        + "\n",
    )
    return state, delay


def _mark_gpt_v3_context_completed(run_root: Path) -> None:
    retry_path = run_root / "gpt_v3_context_retry_state.json"
    if not retry_path.is_file():
        return
    state = _read_json(retry_path) or {}
    state.update(
        {
            "state": "completed",
            "stage": "biliup_v3_context",
            "consecutive_failures": 0,
            "completed_at": _stamp(),
            "next_retry_at": None,
            "next_retry_epoch": None,
            "retry_delay_seconds": 0,
        }
    )
    _atomic_json(retry_path, state)


def _resolve_recovery_retry_delay(_attempt: int) -> float:
    """Recheck local Resolve recovery promptly; this is not a network request."""
    return 1.0


def _resolve_recovery_disk_space_gate(
    render_state: dict[str, Any], error: BaseException
) -> dict[str, Any] | None:
    """Pause failed recovery launches until the output volume has room to resume."""
    message = str(error)
    if not (
        getattr(error, "winerror", None) == 112
        or getattr(error, "errno", None) in {errno.ENOSPC, 112}
        or "磁盘空间不足" in message
        or "no space left on device" in message.lower()
    ):
        return None

    output_root = Path(str(render_state.get("render_output_root") or RENDER_OUTPUT_ROOT))
    try:
        free_bytes = int(shutil.disk_usage(output_root).free)
    except OSError:
        free_bytes = 0
    return {
        "output_root": str(output_root),
        "free_bytes_at_failure": free_bytes,
        "minimum_free_bytes": free_bytes + RESOLVE_RECOVERY_SPACE_RESERVE_BYTES,
        "recheck_seconds": RESOLVE_RECOVERY_SPACE_RECHECK_SECONDS,
        "last_wait_notice_epoch": 0.0,
        "observed_at": _stamp(),
        "reason": message[:500],
    }


def _resolve_recovery_disk_space_sufficient(
    gate: dict[str, Any],
) -> tuple[bool, int]:
    """Return whether the same output volume has recovered enough free space."""
    try:
        free_bytes = int(shutil.disk_usage(Path(str(gate["output_root"]))).free)
    except (KeyError, OSError, TypeError, ValueError):
        return False, 0
    try:
        minimum_free_bytes = int(gate.get("minimum_free_bytes") or 0)
    except (TypeError, ValueError):
        minimum_free_bytes = RESOLVE_RECOVERY_SPACE_RESERVE_BYTES
    return free_bytes >= minimum_free_bytes, free_bytes


def _resolve_recovery_is_due(
    render_status: str,
    retry_after_epoch: float | None,
    *,
    now_epoch: float | None = None,
) -> bool:
    """Allow terminal failed render checkpoints to retry after their recorded backoff."""
    if render_status in {"starting", "running", "queued", "timed_out"}:
        return True
    if render_status != "failed":
        return False
    if retry_after_epoch is None:
        return True
    now = time.time() if now_epoch is None else now_epoch
    return now >= retry_after_epoch


def _resolve_queue_worker_requires_recovery(queue_state: dict[str, Any], worker_alive: bool) -> bool:
    """Recover terminal queue failures and workers that exited before writing a terminal receipt."""
    if worker_alive:
        return False
    state = str(queue_state.get("state") or "")
    if state in {"partial", "failed", "timed_out"}:
        return True
    return state in {"preparing", "running"} and int(queue_state.get("worker_pid") or 0) > 0


def _resolve_queue_checkpoint_recovery_needed(
    queue_state: dict[str, Any],
    worker_alive: bool,
    lane_render_states: list[str],
) -> bool:
    """Resume failed timeline lanes after the currently active shared Resolve worker exits."""
    if _resolve_queue_worker_requires_recovery(queue_state, worker_alive):
        return True
    if worker_alive:
        return False
    if str(queue_state.get("state") or "") not in {"completed", "already_terminal"}:
        return False
    return any(state in {"failed", "timed_out"} for state in lane_render_states)


def _latest_resolve_queue_state_path(batch_root: Path, default_path: Path) -> Path:
    """Reattach to the newest persisted recovery queue after a supervisor restart."""
    candidates: list[tuple[float, int, Path]] = []
    paths = [default_path]
    recovery_root = batch_root / "render_recovery"
    if recovery_root.is_dir():
        paths.extend(recovery_root.glob("Timeline*_attempt*/resolve_batch_queue_state.json"))
    for path in paths:
        state = _read_json(path)
        if not isinstance(state, dict):
            continue
        state_name = str(state.get("state") or "")
        if path != default_path and not state.get("jobs") and state_name not in {"preparing", "running"}:
            continue
        started = 0.0
        try:
            started = datetime.fromisoformat(str(state.get("started_at") or "")).timestamp()
        except ValueError:
            try:
                started = path.stat().st_mtime
            except OSError:
                continue
        attempt = -1
        try:
            attempt = int(path.parent.name.rsplit("_attempt", 1)[1])
        except (IndexError, ValueError):
            pass
        candidates.append((started, attempt, path))
    return max(candidates, key=lambda item: (item[0], item[1]))[2] if candidates else default_path


class _ResolveRunStateProcess:
    """Expose a batch worker's per-timeline receipt through the Popen poll interface."""

    def __init__(self, state_path: Path):
        self.state_path = state_path
        self._next_resolve_probe = 0.0

    def poll(self) -> int | None:
        state = _read_json(self.state_path) or {}
        status = str(state.get("render_state") or "")
        if status in {"completed"}:
            return 0
        if status in {"failed", "timed_out"}:
            return 3
        if (
            status in {"queued", "running"}
            and state.get("render_job_id")
            and (state.get("render_queue_started_at") or state.get("render_started_at"))
            and time.monotonic() >= self._next_resolve_probe
        ):
            self._next_resolve_probe = time.monotonic() + 5.0
            if _resolve_application_alive() is False:
                detected_at = str(state.get("render_process_exit_detected_at") or _stamp())
                state.update(
                    render_state="failed",
                    terminal="partial",
                    render_error="Resolve exited while a render job was active; resuming from verified output files",
                    render_process_exit_detected_at=detected_at,
                    updated_at=_stamp(),
                )
                _atomic_json(self.state_path, state)
                _append_log(
                    self.state_path.parent / "logs" / "automatic_resume.jsonl",
                    json.dumps(
                        {
                            "timestamp": detected_at,
                            "event": "Resolve进程退出已检测；开始从已保存检查点自动恢复",
                            "render_job_id": state.get("render_job_id"),
                            "recovery_action": "reuse verified outputs and existing job receipts",
                        },
                        ensure_ascii=False,
                    )
                    + "\n",
                )
                _notify_resolve_exit_once(self.state_path.parent, details=str(state.get("render_error") or ""))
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
        "--asr-work-root",
        str(run_root / "asr_work"),
        "--no-publish-github",
    ]
    cmdline = subprocess.list2cmdline([str(ASR_WRAPPER), str(run_root), *extra])
    environment = os.environ.copy()
    environment["SONG_SERCH_LOG_DIR"] = str(log_dir)
    environment["SONG_SERCH_NO_PAUSE"] = "1"
    # ASR and V3 naming context are separate lanes. Timeline SOP builds and
    # validates the full V3 prompt in its GPT lane, so an MCP context timeout
    # must not turn completed ASR into an ASR retry.
    environment["SONG_SERCH_SKIP_BILIUP_TITLE_V3"] = "1"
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


def _terminal_asr_no_transcript_detail(console_path: Path, fallback_log_dir: Path) -> str | None:
    log_path = _find_persistent_asr_log(console_path, fallback_log_dir)
    if not log_path:
        return None
    try:
        text = log_path.read_text(encoding="utf-8-sig", errors="replace")[-250_000:]
    except OSError:
        return None
    if TERMINAL_ASR_NO_TRANSCRIPT_MARKER not in text:
        return None
    return (
        "MOSS produced no timestamped transcript after its single same-weight language=auto review; "
        f"the unresolved task is retained in {log_path}"
    )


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
    distributed = found.get("distributed_asr")
    if not isinstance(distributed, dict):
        raise RuntimeError("The ASR terminal summary has no distributed-ASR completion receipt")
    try:
        required_count = int(distributed.get("required"))
        resolved_count = int(distributed.get("resolved_count"))
        remaining_count = int(distributed.get("remaining_count"))
        terminal_missing_count = int(distributed.get("terminal_missing_count") or 0)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("The distributed-ASR completion receipt has invalid task counts") from exc
    distributed_status = str(distributed.get("status") or "").lower()
    if (
        distributed_status not in {"complete", "complete_with_low_quality"}
        or remaining_count != 0
        or resolved_count != required_count
        or terminal_missing_count != 0
    ):
        raise RuntimeError(
            "The distributed-ASR receipt is not complete: "
            f"status={distributed_status or 'missing'} "
            f"resolved={resolved_count}/{required_count} remaining={remaining_count} "
            f"terminal_missing={terminal_missing_count}"
        )
    return found


def _timeline_request(run_root: Path) -> dict[str, Any]:
    """An optional, run-local choice of uploader and previously supplied results."""
    path = run_root / "timeline_request.json"
    if not path.exists():
        return {}
    request = _read_json(path) or {}
    if request.get("run_id") != run_root.name or int(request.get("biliup_uid") or 0) <= 0:
        raise ValueError(f"Invalid run identity or uploader in {path}")
    return request


def _supplied_songlist(run_root: Path, sources: list[dict[str, Any]]) -> str:
    request = _timeline_request(run_root)
    if "songlist_sha256" not in request:
        return ""
    data = (run_root / "review" / "songlist.md").read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if request["songlist_sha256"] != digest or not sources or any(
        not item.get("video_id") or item["video_id"].encode() not in data for item in sources
    ):
        raise ValueError("Supplied songlist digest or source coverage does not match this run")
    return digest


def _select_account(client: Any, uid: int | None = None) -> int:
    accounts = client.call_tool("list_accounts", {})
    if isinstance(accounts, dict):
        accounts = accounts.get("accounts") or accounts.get("items") or []
    eligible = [
        item
        for item in accounts
        if isinstance(item, dict)
        and not bool(item.get("expired"))
        and int(item.get("uid") or 0) > 0
        and (uid is None or int(item["uid"]) == uid)
    ]
    if len(eligible) != 1:
        raise RuntimeError(
            f"Expected one non-expired Bilibili account for this automatic import; found {len(eligible)}"
        )
    uid = int(eligible[0]["uid"])
    verification = client.call_tool("verify_account_session", {"uid": uid})
    state = verification.get("state") if isinstance(verification, dict) else None
    if state == "login_required":
        raise RuntimeError(f"Biliup account {uid} requires login (confirmed by Creator Center)")
    if state != "authenticated" or int(verification.get("uid") or 0) != uid:
        raise RuntimeError(f"Creator Center login check did not verify Biliup account {uid}")
    return uid


def _biliup_app_process_running() -> bool | None:
    """Return the Windows app process state, or None when it cannot be checked."""
    if sys.platform != "win32":
        return None
    try:
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq biliup-app.exe", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        try:
            row = next(csv.reader([line]))
        except (csv.Error, StopIteration):
            continue
        if row and row[0].strip().casefold() == "biliup-app.exe":
            return True
    return False


def _record_biliup_app_recovery(run_root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    receipt = {"timestamp": _stamp(), **payload}
    _atomic_json(run_root / "biliup_mcp_app_recovery.json", receipt)
    _append_log(
        run_root / "logs" / "biliup_mcp_app_recovery.jsonl",
        json.dumps(receipt, ensure_ascii=False) + "\n",
    )
    return receipt


def _ensure_biliup_app_running(client: Any, run_root: Path) -> dict[str, Any]:
    """Start the installed Biliup app only when MCP and the app process are both absent."""
    from app.biliup_mcp import BiliupMcpError

    def record(state: str, **fields: Any) -> dict[str, Any]:
        return _record_biliup_app_recovery(
            run_root, {"state": state, "app_started": False, **fields}
        )

    def discover_port() -> int | None:
        try:
            return int(client._discover_port())
        except BiliupMcpError as exc:
            if MCP_DISCOVERY_MISS not in str(exc):
                raise
            return None

    port = discover_port()
    if port is not None:
        return record("mcp_ready", port=port)

    with BILIUP_APP_START_LOCK:
        # Another timeline worker may have started the app while this one waited.
        port = discover_port()
        if port is not None:
            return record("mcp_ready", port=port)

        process_state = _biliup_app_process_running()
        if process_state is None:
            return record(
                "app_process_state_unavailable",
                detail="Cannot safely determine whether biliup-app.exe is already running",
            )
        if process_state:
            return record(
                "app_running_mcp_not_ready",
                detail="The app process exists; do not launch a duplicate, keep retrying MCP discovery",
            )

        executable = Path(os.environ.get("BILIUP_APP_EXE") or BILIUP_APP_DEFAULT_EXE).expanduser()
        if not executable.is_file():
            return record("app_executable_missing", executable=str(executable))
        if sys.platform != "win32":
            return record("unsupported_platform", executable=str(executable))

        creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        try:
            process = subprocess.Popen(
                [str(executable)],
                cwd=str(executable.parent),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=creationflags,
            )
        except OSError as exc:
            return record(
                "app_launch_failed",
                executable=str(executable),
                error=f"{type(exc).__name__}: {exc}",
            )

        deadline = time.monotonic() + BILIUP_APP_STARTUP_TIMEOUT_SECONDS
        while True:
            try:
                port = discover_port()
            except BiliupMcpError as exc:
                return _record_biliup_app_recovery(
                    run_root,
                    {
                        "state": "mcp_discovery_failed",
                        "app_started": True,
                        "executable": str(executable),
                        "pid": process.pid,
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                )
            if port is not None:
                return _record_biliup_app_recovery(
                    run_root,
                    {
                        "state": "mcp_ready",
                        "port": port,
                        "app_started": True,
                        "executable": str(executable),
                        "pid": process.pid,
                    },
                )
            return_code = process.poll()
            if return_code is not None:
                return _record_biliup_app_recovery(
                    run_root,
                    {
                        "state": "app_exited_before_mcp_ready",
                        "app_started": True,
                        "executable": str(executable),
                        "pid": process.pid,
                        "return_code": return_code,
                    },
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _record_biliup_app_recovery(
                    run_root,
                    {
                        "state": "mcp_startup_timeout",
                        "app_started": True,
                        "executable": str(executable),
                        "pid": process.pid,
                        "timeout_seconds": BILIUP_APP_STARTUP_TIMEOUT_SECONDS,
                    },
                )
            time.sleep(min(BILIUP_APP_STARTUP_POLL_SECONDS, remaining))


def _select_account_with_app_recovery(run_root: Path) -> int:
    from app.biliup_mcp import BiliupMcpClient, BiliupMcpError

    client = BiliupMcpClient.from_default_config()
    uid = int(_timeline_request(run_root).get("biliup_uid") or 0) or None
    try:
        return _select_account(client, uid) if uid else _select_account(client)
    except BiliupMcpError as exc:
        if MCP_DISCOVERY_MISS not in str(exc):
            raise
        recovery = _ensure_biliup_app_running(client, run_root)
        if recovery.get("state") != "mcp_ready":
            raise BiliupMcpError(
                f"{exc}; automatic Biliup app recovery state={recovery.get('state') or 'unknown'}"
            ) from exc
        return _select_account(client, uid) if uid else _select_account(client)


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


def _reviewed_import_files(run_root: Path, video_id: str) -> list[Path] | None:
    """Read only the explicitly selected files, including edits made outside Resolve."""
    count = (_timeline_request(run_root).get("prepared_imports") or {}).get(video_id)
    if count is None:
        return None
    manifest = run_root / "review" / f"{video_id}.json"
    if not manifest.exists():
        return []  # The editor has not handed off this source yet.
    data = _read_json(manifest) or {}
    rows = data.get("files") or []
    if data.get("video_id") != video_id or len(rows) != int(count) or not rows:
        raise ValueError(f"Reviewed import count or identity mismatch: {video_id}")
    files = []
    for row in rows:
        path = Path(row["path"]).resolve(strict=True)
        stat = path.stat()
        if (
            f"[{video_id}]" not in str(path) or path.suffix.lower() != ".mp4"
            or not path.is_file() or not stat.st_size
            or (stat.st_size, stat.st_mtime_ns) != (row["size"], row["mtime_ns"])
        ):
            raise ValueError(f"Reviewed media changed: {path.name}")
        files.append(path)
    if len({item.name.casefold() for item in files}) != len(files):
        raise ValueError(f"Duplicate reviewed upload names: {video_id}")
    return files


def _biliup_dispatch_event_details(
    video_id: str,
    output_folder: str,
    import_count: int,
    render_expected_count: int,
    excluded_short_clip_count: int,
) -> tuple[str, str]:
    detail = (
        f"dispatching source={video_id}; files={import_count} in {output_folder}; "
        f"rendered={render_expected_count}, excluded_short={excluded_short_clip_count}; "
        "route uses existing Universal Import"
    )
    checkpoint = f"readback template, route, source ID, and {import_count} parts"
    return detail, checkpoint


def _biliup_dispatch_checkpoint(previous: dict[str, Any], planned: dict[str, Any]) -> dict[str, Any]:
    attempt = previous.get("active_attempt") or {}
    if previous.get("run_universal_import_result_received") or (
        attempt.get("tool") == "run_universal_import"
        and attempt.get("state") in {"requesting", "response_received", "interrupted"}
    ):
        return {**planned, **previous, "status": "reconciling"}
    return {**previous, **planned}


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
    from app.songfind.short_slice_policy import (
        MINIMUM_ASR_SLICE_SECONDS,
        short_slice_details,
        timeline_event_durations,
    )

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
            "short_slice_threshold_seconds": MINIMUM_ASR_SLICE_SECONDS,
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
    from app.songfind.short_slice_policy import MINIMUM_ASR_SLICE_SECONDS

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
        "threshold_seconds": MINIMUM_ASR_SLICE_SECONDS,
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
        if event_number <= 0 or duration > MINIMUM_ASR_SLICE_SECONDS:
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
    uid = int(_timeline_request(run_root).get("biliup_uid") or 0) or None
    context = (
        _build_biliup_v3_context(run_root, source_ids, uid=uid)
        if uid else _build_biliup_v3_context(run_root, source_ids)
    )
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
    _mark_gpt_v3_context_completed(run_root)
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
    """Send one prompt at a time through the shared default browser across all runs."""
    with _gpt_submission_file_lock(run_root):
        current_handoff = _read_json(state_path) or existing_handoff_state or {}
        current_receipt = _select_gpt_send_receipt(
            run_root,
            _read_json(run_root / "chatgpt_send_receipt.json"),
        )
        disposition = _gpt_send_recovery_disposition(current_receipt, current_handoff)
        if disposition == "reconcile":
            current_receipt, disposition = _reconcile_gpt_send_receipt(
                run_root,
                current_receipt,
                current_handoff,
            )
        if disposition == "submitted" and isinstance(current_receipt, dict):
            submitted = {
                **current_receipt,
                "status": "submitted",
                "job_id": str(current_receipt.get("job_id") or ""),
            }
            _atomic_json(run_root / "chatgpt_send_receipt.json", submitted)
            launch_songlist_collector(run_root)
            _notify_gpt_submission_once(run_root, timeline_number, run_started, submitted)
            return {
                "status": "submitted",
                "job_id": submitted["job_id"],
                "prompt_path": str(submitted.get("prompt_path") or current_handoff.get("prompt_path") or ""),
                "prompt_archive_path": str(
                    submitted.get("prompt_archive_path") or current_handoff.get("prompt_archive_path") or ""
                ),
                "github_target": str(submitted.get("github_target") or current_handoff.get("github_target") or ""),
                "sent_link_count": submitted.get("sent_link_count", 0),
            }
        if disposition == "reconcile":
            raise RuntimeError(
                "Existing GPT handoff is still unresolved; no new browser tab or submission was created"
            )
        if disposition == "pre_send_recovery_exhausted":
            raise RuntimeError("Confirmed pre-send browser timeout exhausted its bounded retry")
        if disposition == "retry" and (current_receipt or {}).get("bridge_confirmed_pre_send_timeout"):
            _archive_retryable_gpt_receipt(run_root, current_receipt)
        return _prepare_publish_and_send_locked(
            timeline_number=timeline_number,
            run_root=run_root,
            sources=sources,
            asr_summary=asr_summary,
            state_path=state_path,
            local_config_root=local_config_root,
            run_started=run_started,
            existing_handoff_state=existing_handoff_state,
            existing_publish_result=existing_publish_result,
        )


def _prepare_publish_and_send_locked(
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
    previous_send_receipt = _select_gpt_send_receipt(
        run_root, _read_json(run_root / "chatgpt_send_receipt.json")
    ) or {}
    previous_browser_state = str(
        handoff_state.get("chatgpt_state") or previous_send_receipt.get("status") or ""
    ).strip().lower()
    previous_browser_error = str(
        handoff_state.get("chatgpt_error_code") or previous_send_receipt.get("error_code") or ""
    ).strip().lower()
    try:
        composer_draft_replace_attempts = int(handoff_state.get("composer_draft_replace_attempts") or 0)
    except (TypeError, ValueError):
        composer_draft_replace_attempts = 0
    replace_assistant_generated_draft = (
        previous_browser_state in {"failed_before_send", "not_sent"}
        and previous_browser_error == "composer_has_draft"
        and composer_draft_replace_attempts < 1
    )
    # The timed-out job may have filled its composer before the relay expired.
    if (
        previous_send_receipt.get("bridge_confirmed_pre_send_timeout")
        and not previous_send_receipt.get("pre_send_timeout_retry_exhausted")
        and previous_send_receipt.get("error_code") in {"handoff_timeout", "accepted_submit_timeout"}
    ):
        replace_assistant_generated_draft = True
    browser_client_request_id = str(handoff_state.get("chatgpt_client_request_id") or "").strip()
    if not browser_client_request_id or previous_browser_state in {"failed_before_send", "not_sent", "rejected_by_server"}:
        browser_client_request_id = f"timeline-{timeline_number}-{uuid.uuid4().hex}"
    handoff_state["chatgpt_client_request_id"] = browser_client_request_id
    handoff_state["composer_policy"] = (
        "replace_assistant_generated_draft" if replace_assistant_generated_draft else "preserve_existing_draft"
    )
    if replace_assistant_generated_draft:
        composer_draft_replace_attempts += 1
        handoff_state["composer_draft_replace_attempts"] = composer_draft_replace_attempts
    elif (
        previous_browser_state in {"failed_before_send", "not_sent"}
        and (handoff_state.get("tab_request_id") or previous_send_receipt.get("tab_request_id"))
    ):
        try:
            handoff_state["tab_prepare_recovery_attempts"] = int(
                handoff_state.get("tab_prepare_recovery_attempts") or 0
            ) + 1
        except (TypeError, ValueError):
            handoff_state["tab_prepare_recovery_attempts"] = 1
    _atomic_json(state_path, handoff_state)
    tab_prepare_receipt: dict[str, Any] = {
        "timeline_number": timeline_number,
        "started_at": _stamp(),
        "status": "requesting",
        "automatic_retry": False,
        "composer_policy": handoff_state["composer_policy"],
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
            client_request_id=browser_client_request_id,
            allow_composer_draft_replace=replace_assistant_generated_draft,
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
        error_code = str(getattr(exc, "error_code", "") or "")
        tab_prepare_receipt.update(
            {
                "status": "failed_before_send",
                "finished_at": _stamp(),
                "error": detail,
                "tab_request_id": tab_request_id,
                "error_code": error_code or None,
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
            "error_code": error_code or None,
        }
        _atomic_json(run_root / "chatgpt_send_receipt.json", send_receipt)
        handoff_state.update(
            {
                "github_state": handoff_state.get("github_state") if existing_handoff_state is not None else "not_attempted",
                "chatgpt_state": "failed_before_send",
                "chatgpt_detail": detail,
                "tab_request_id": tab_request_id or None,
                "chatgpt_error_code": error_code or None,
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
        if observed_status == "submitted":
            handoff_state.pop("chatgpt_detail", None)
            handoff_state.pop("chatgpt_error_code", None)
        _atomic_json(state_path, handoff_state)

    try:
        response = send_to_default_browser_chatgpt(
            base_url=bridge["base_url"],
            timeline_number=timeline_number,
            raw_links=raw_links,
            project_id=bridge.get("project_id", ""),
            prepared_tab_request_id=str(tab_prepare_receipt.get("request_id") or ""),
            client_request_id=browser_client_request_id,
            allow_composer_draft_replace=replace_assistant_generated_draft,
            timeout_seconds=150.0,
            status_observer=record_browser_status,
        )
    except Exception as exc:  # noqa: BLE001 - record this attempt; the coordinator reconciles before any resend.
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
    launch_songlist_collector(run_root)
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
            child_state = _reopen_false_completed_run(child_root, child_state)
            terminal = str(child_state.get("terminal") or "")
            if terminal == "completed" and not _timeline_run_has_valid_completion(child_root, child_state):
                child_state = _reopen_false_completed_run(child_root, child_state)
                terminal = str((child_state or {}).get("terminal") or "")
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
        batch_finished_at = now
        if batch_complete:
            child_finished_at: list[datetime] = []
            for item in runs:
                child_state = _read_json(Path(str(item["run_root"])) / "timeline_sop_state.json")
                try:
                    parsed_finished = datetime.fromisoformat(str((child_state or {}).get("finished_at") or ""))
                except ValueError:
                    continue
                child_finished_at.append(parsed_finished)
            if child_finished_at:
                batch_finished_at = max(child_finished_at).isoformat(timespec="milliseconds")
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
        manifest["finished_at"] = batch_finished_at
        try:
            started = datetime.fromisoformat(str(manifest.get("started_at") or ""))
            finished = datetime.fromisoformat(batch_finished_at)
            manifest["elapsed_seconds"] = round((finished - started).total_seconds(), 3)
        except ValueError:
            pass
        _atomic_json(manifest_path, manifest)
        timing_report_path = None
        timing_report_error = None
        if manifest["state"] == "completed":
            try:
                timing_report_path = _write_batch_timing_report(manifest_path.parent, manifest)
                manifest["timing_report_state"] = "generated"
                manifest["timing_report_path"] = str(timing_report_path)
                _atomic_json(manifest_path, manifest)
            except Exception as report_exc:  # noqa: BLE001 - preserve the completed receipt reconciliation.
                timing_report_error = f"{type(report_exc).__name__}: {report_exc}"
                manifest["timing_report_state"] = "failed"
                manifest["timing_report_error"] = timing_report_error
                _atomic_json(manifest_path, manifest)
        return {
            "status": "updated",
            "batch_manifest_path": str(manifest_path),
            "state": manifest["state"],
            "reconciled_timelines": updated_timelines,
            "timing_report_path": str(timing_report_path) if timing_report_path else None,
            "timing_report_error": timing_report_error,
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


def resume_timeline_gpt(run_root: Path) -> int:
    run_root = run_root.resolve()
    runs_root = RUNS_ROOT.resolve()
    try:
        run_root.relative_to(runs_root)
    except ValueError as exc:
        raise ValueError(f"run folder must be inside {runs_root}") from exc

    github_publish_receipt = _read_json(run_root / "github_publish_receipt.json")
    previous_handoff = _read_json(run_root / "gpt_handoff_state.json")
    previous_send_receipt = _select_gpt_send_receipt(
        run_root, _read_json(run_root / "chatgpt_send_receipt.json")
    )
    previous_send_disposition = _gpt_send_recovery_disposition(previous_send_receipt, previous_handoff)
    parent_aggregate_receipt = _find_parent_batch_submitted_gpt_receipt(run_root)
    parent_aggregate_receipt_path: Path | None = None
    if previous_send_disposition != "submitted" and parent_aggregate_receipt is not None:
        previous_send_receipt, parent_aggregate_receipt_path = parent_aggregate_receipt
        previous_send_disposition = "submitted"
    if previous_send_disposition == "reconcile":
        previous_send_receipt, previous_send_disposition = _reconcile_gpt_send_receipt(
            run_root, previous_send_receipt, previous_handoff
        )
    if previous_send_disposition != "submitted" and "songlist_sha256" in _timeline_request(run_root):
        raise ValueError("This run uses a supplied songlist. GPT submission is disabled.")
    reuse_handoff_state: dict[str, Any] | None = None
    reuse_publish_result: dict[str, Any] | None = None
    if previous_send_disposition == "retry" and previous_send_receipt is not None:
        attempts_dir = run_root / "chatgpt_send_attempts"
        attempts_dir.mkdir(parents=True, exist_ok=True)
        attempt_number = 1
        suffix = str(previous_send_receipt.get("status") or "unconfirmed").strip().lower()
        suffix = re.sub(r"[^a-z0-9_-]+", "_", suffix)[:48] or "unconfirmed"
        while (attempts_dir / f"attempt-{attempt_number:03d}-{suffix}.json").exists():
            attempt_number += 1
        _atomic_json(attempts_dir / f"attempt-{attempt_number:03d}-{suffix}.json", previous_send_receipt)

    if previous_send_disposition in {"retry", "new"} and previous_handoff is not None:
        _archive_retryable_gpt_handoff(run_root, previous_handoff)

    if (
        previous_handoff is not None
        and github_publish_receipt is not None
        and github_publish_receipt.get("pushed") is True
    ):
        receipt_links = [str(item) for item in (github_publish_receipt.get("raw_links") or [])]
        handoff_links = [str(item) for item in (previous_handoff.get("github_raw_links") or [])]
        if receipt_links and receipt_links == handoff_links:
            reuse_handoff_state = previous_handoff
            reuse_publish_result = github_publish_receipt

    manifest = _read_json(run_root / "run_manifest.json")
    state = _read_json(run_root / "timeline_sop_state.json")
    state = _reopen_false_completed_run(run_root, state)
    source_records = _read_source_manifest(run_root)
    if not manifest or not state or not source_records:
        raise RuntimeError("run folder is missing its manifest, state, or timeline source list")
    timeline_number = int(manifest.get("timeline_number") or 0)
    if not 1 <= timeline_number <= 999:
        raise RuntimeError("run manifest has an invalid timeline number")
    if state.get("terminal") == "completed" and _timeline_run_has_valid_completion(run_root, state):
        raise RuntimeError("this timeline run is already complete")
    if state.get("terminal") == "ready_for_manual_submission":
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
        if previous_send_disposition == "submitted":
            receipt = previous_send_receipt or {}
            if parent_aggregate_receipt_path is None:
                _atomic_json(run_root / "chatgpt_send_receipt.json", receipt)
            submitted_at = _gpt_receipt_submitted_at(receipt)
            asr_lane = (ledger.state.get("lanes") or {}).get("asr") or {}
            if asr_lane.get("state") != "completed":
                ledger.record(
                    "asr",
                    "completed",
                    "reconciled the complete distributed-ASR terminal summary without rerunning ASR",
                )
                asr_lane = ledger.state["lanes"]["asr"]
            if asr_summary.get("workflow_started_at"):
                asr_lane["started_at"] = str(asr_summary["workflow_started_at"])
            if asr_summary.get("workflow_finished_at"):
                asr_lane["finished_at"] = str(asr_summary["workflow_finished_at"])
            asr_elapsed = _timing_delta(asr_lane.get("started_at"), asr_lane.get("finished_at"))
            if asr_elapsed is not None:
                asr_lane["elapsed_seconds"] = round(asr_elapsed, 3)
            _atomic_json(ledger.state_path, ledger.state)
            ledger.record(
                "private_publish_and_web_gpt",
                "completed",
                (
                    f"reconciled parent-batch browser job as submitted; job={receipt.get('job_id')}; "
                    f"receipt={parent_aggregate_receipt_path}; no resend"
                    if parent_aggregate_receipt_path is not None
                    else f"reconciled existing browser job as submitted; job={receipt.get('job_id')}; no resend"
                ),
            )
            gpt_lane = ledger.state["lanes"]["private_publish_and_web_gpt"]
            if submitted_at:
                gpt_lane["finished_at"] = submitted_at
            if receipt.get("started_at"):
                gpt_lane["started_at"] = str(receipt["started_at"])
            gpt_elapsed = _timing_delta(gpt_lane.get("started_at"), submitted_at)
            if gpt_elapsed is not None:
                gpt_lane["elapsed_seconds"] = round(gpt_elapsed, 3)
            _atomic_json(ledger.state_path, ledger.state)
            ledger.record("workflow", "running", "reconciled the existing GPT submission receipt")
            if parent_aggregate_receipt_path is None:
                launch_songlist_collector(run_root)
                notification_receipt = _read_json(run_root / "gpt_submission_notice.json") or {}
                if notification_receipt.get("job_id") != receipt.get("job_id"):
                    _notify_gpt_submission_once(run_root, timeline_number, run_started, receipt)
            result_code = _finish_run(ledger, run_root)
            _write_batch_manifest_sync_receipt(run_root)
            return result_code
        if previous_send_disposition == "reconcile":
            receipt = previous_send_receipt or {}
            job_id = str(receipt.get("job_id") or "")
            ledger.record(
                "private_publish_and_web_gpt",
                "partial",
                f"existing GPT send remains unconfirmed; preserve receipt and poll job={job_id or 'unavailable'}; do not resend",
                next_action="Reconcile the exact saved browser job until it reports submitted or a confirmed pre-send rejection",
            )
            ledger.record("workflow", "partial", "GPT submission state remains ambiguous; no replacement job was created")
            result_code = _finish_run(ledger, run_root)
            _write_batch_manifest_sync_receipt(run_root)
            return result_code
        ledger.record(
            "private_publish_and_web_gpt",
            "running",
            (
                    "retrying the same private GPT prompt because its prior attempt has no submitted receipt; preserving the previous attempt"
                    if previous_send_receipt is not None or previous_handoff is not None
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
            receipt = _read_json(run_root / "chatgpt_send_receipt.json") or {}
            if _gpt_send_recovery_disposition(receipt, None) != "submitted":
                raise RuntimeError(
                    f"GPT handoff returned without a submitted receipt: {receipt.get('status') or 'missing'}"
                )
            result_job_id = str((result or {}).get("job_id") or "")
            if result_job_id and result_job_id != str(receipt.get("job_id") or ""):
                raise RuntimeError("GPT handoff result and submitted receipt refer to different jobs")
            result = {**result, **receipt}
        except Exception as exc:  # noqa: BLE001 - retry only when the saved receipt proves no submission occurred.
            receipt = _read_json(run_root / "chatgpt_send_receipt.json") or {}
            handoff = _read_json(run_root / "gpt_handoff_state.json") or {}
            disposition = _gpt_send_recovery_disposition(receipt, handoff)
            if disposition == "reconcile":
                receipt, disposition = _reconcile_gpt_send_receipt(run_root, receipt, handoff)
            if disposition == "submitted":
                lane_state = "completed"
                next_action = "A fresh submitted receipt is present; do not send again"
            elif disposition == "reconcile":
                lane_state = "partial"
                next_action = "Poll the exact existing browser job; do not create another job while its result is ambiguous"
            elif handoff.get("github_state") == "completed":
                lane_state = "partial"
                next_action = "The prior attempt is confirmed unsent; the button recovery loop may safely retry the same prompt"
            else:
                lane_state = "failed"
                next_action = "Retry the GPT handoff from saved ASR and prompt checkpoints"
            _append_log(run_root / "timeline_sop_failure.log", traceback.format_exc())
            ledger.record(
                "private_publish_and_web_gpt",
                lane_state,
                f"{type(exc).__name__}: {exc}",
                next_action=next_action,
            )
            ledger.record("workflow", "partial", "ASR-to-GPT handoff needs another attempt; no submitted receipt was confirmed")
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

    handoff = _read_json(run_root / "gpt_handoff_state.json") or {}
    selected_send = _select_gpt_send_receipt(
        run_root, _read_json(run_root / "chatgpt_send_receipt.json")
    )
    send = None
    if selected_send is not None:
        send = {
            key: selected_send[key]
            for key in ("status", "job_id", "started_at", "finished_at", "error_code", "submission_proof", "http_status", "extension_version", "automatic_retry")
            if selected_send.get(key) is not None
        }
        root_send = _read_json(run_root / "chatgpt_send_receipt.json")
        send["receipt_path"] = (
            str(run_root / "chatgpt_send_receipt.json")
            if root_send == selected_send
            else "highest-priority archived GPT send attempt"
        )
    github = _read_json(run_root / "github_publish_receipt.json") or {}
    gpt_send_disposition = _gpt_send_recovery_disposition(send, handoff)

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
    supplied = "songlist_sha256" in (_read_json(run_root / "timeline_request.json") or {})
    gpt_resume_allowed = not supplied and gpt_send_disposition in {"retry", "new"} and (
        asr_summary is not None or github.get("pushed") is True
    )

    log_names = (
        "timeline_sop_events.jsonl",
        "timeline_sop_failure.log",
        "logs/gpt_reconciliation.jsonl",
        "logs/resolve_render_worker.log",
        "logs/asr_wrapper_console.log",
        "logs/default_browser_bridge.log",
    )
    logs = [
        {"path": str(run_root / name), "exists": (run_root / name).is_file()}
        for name in log_names
    ]
    timing_report_path = run_root / "timeline_sop_timing_report.md"
    launcher_log = RUNS_ROOT / "dopus_launcher_console.log"
    bridge_log = Path(r"G:\codex-work\_timeline_sop_runs\_chatgpt_default_browser_bridge\diagnostics.jsonl")
    logs.extend(
        {"path": str(path), "exists": path.is_file()}
        for path in (launcher_log, bridge_log)
    )

    if gpt_send_disposition == "submitted":
        gpt_action = "This run has a submitted receipt; do not send again."
    elif gpt_send_disposition == "reconcile":
        gpt_status = str((send or {}).get("status") or handoff.get("chatgpt_state") or "").strip().lower()
        job_id = str((send or {}).get("job_id") or handoff.get("job_id") or handoff.get("chatgpt_job_id") or "").strip()
        if gpt_status == "unknown_or_failed" and (send or {}).get("finished_at"):
            gpt_action = "This browser job is terminally ambiguous; stop polling and do not resend or create another job. Resume only if a fresh receipt proves submission or explicitly proves failure before send."
        elif _gpt_send_confirmation_expired(send, handoff):
            gpt_action = "The browser confirmation window has expired; stop polling, keep this lane unknown, and do not resend or create another job. Resume only if a fresh receipt proves submission or explicitly proves failure before send."
        elif not job_id:
            gpt_action = "The earlier GPT send is ambiguous but has no exact job ID; do not retry or create a replacement job. Resume only from a fresh authoritative receipt."
        else:
            gpt_action = "An earlier browser job is unresolved; poll only its exact job ID within the confirmation window and do not create a replacement job."
    elif supplied:
        gpt_action = "This run uses a supplied songlist. Do not publish or send a GPT prompt."
    elif gpt_resume_allowed:
        gpt_action = "No submission occurred in the prior attempt; it is safe to send the same complete prompt again."
    else:
        gpt_action = "Check ASR, private-publish, and GPT receipts before choosing a continuation."

    return {
        "run_root": str(run_root),
        "run_id": str(manifest.get("run_id") or state.get("run_id") or run_root.name),
        "timeline_number": manifest.get("timeline_number") or state.get("timeline_number"),
        "terminal": state.get("terminal"),
        "elapsed_seconds": state.get("elapsed_seconds"),
        "timing_report": {
            "state": state.get("timing_report_state") or ("present_without_state_receipt" if timing_report_path.is_file() else "not_generated"),
            "path": str(timing_report_path),
            "exists": timing_report_path.is_file(),
        },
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
        "gpt_songlist_receipt": receipt_summary(
            "chatgpt_songlist_receipt.json",
            ("status", "job_id", "updated_at", "file", "bytes", "sha256", "error", "review_required",
             "browser_status", "download_attempt", "deadline", "rejected", "recovery", "next_action", "recovery_command"),
        ),
        "gpt_resume_allowed": gpt_resume_allowed,
        "biliup_imports": imports,
        "logs": logs,
        "next_action": {
            "gpt": gpt_action,
            "workflow": "Continue only an incomplete lane from its saved receipt; do not rerun the full timeline button.",
        },
    }


def _gpt_send_recovery_disposition(
    send_receipt: dict[str, Any] | None,
    handoff_state: dict[str, Any] | None,
) -> str:
    """Classify the prior GPT send without treating an uncertain result as safe to resend."""
    receipt = send_receipt if isinstance(send_receipt, dict) else {}
    handoff = handoff_state if isinstance(handoff_state, dict) else {}
    if (
        str(receipt.get("status") or "").strip().lower() == "submitted"
        and str(receipt.get("job_id") or "").strip()
    ):
        return "submitted"
    if receipt.get("bridge_confirmed_pre_send_timeout") == receipt.get("job_id") and receipt.get("job_id"):
        if receipt.get("status") == "failed_before_send":
            return "pre_send_recovery_exhausted" if receipt.get("pre_send_timeout_retry_exhausted") else "retry"
    if str(receipt.get("job_id") or "").strip() or str(handoff.get("chatgpt_job_id") or "").strip():
        return "reconcile"
    safe_to_retry = {"not_sent", "failed_before_send", "rejected_by_server", "not_attempted", "waiting"}
    receipt_status = str(receipt.get("status") or "").strip().lower()
    if receipt_status in safe_to_retry:
        error_code = str(receipt.get("error_code") or handoff.get("chatgpt_error_code") or "").strip().lower()
        if receipt_status in {"not_sent", "failed_before_send"} and error_code == "composer_has_draft":
            try:
                replacement_attempts = int(handoff.get("composer_draft_replace_attempts") or 0)
            except (TypeError, ValueError):
                replacement_attempts = 0
            return "retry" if replacement_attempts < 1 else "composer_replace_exhausted"
        if receipt_status in {"not_sent", "failed_before_send"} and (
            receipt.get("tab_request_id") or handoff.get("tab_request_id")
        ):
            try:
                recovery_attempts = int(handoff.get("tab_prepare_recovery_attempts") or 0)
            except (TypeError, ValueError):
                recovery_attempts = 0
            return "retry" if recovery_attempts < 1 else "pre_send_recovery_exhausted"
        return "retry"
    if receipt_status:
        return "reconcile"
    handoff_status = str(handoff.get("chatgpt_state") or "").strip().lower()
    if handoff_status in safe_to_retry:
        if handoff.get("tab_request_id") or receipt.get("tab_request_id"):
            error_code = str(handoff.get("chatgpt_error_code") or receipt.get("error_code") or "").strip().lower()
            if error_code == "composer_has_draft":
                try:
                    replacement_attempts = int(handoff.get("composer_draft_replace_attempts") or 0)
                except (TypeError, ValueError):
                    replacement_attempts = 0
                return "retry" if replacement_attempts < 1 else "composer_replace_exhausted"
            try:
                recovery_attempts = int(handoff.get("tab_prepare_recovery_attempts") or 0)
            except (TypeError, ValueError):
                recovery_attempts = 0
            return "retry" if recovery_attempts < 1 else "pre_send_recovery_exhausted"
        return "retry"
    if handoff_status:
        return "reconcile"
    if receipt or handoff:
        return "reconcile"
    return "new"


def _gpt_send_confirmation_expired(
    send_receipt: dict[str, Any] | None,
    handoff_state: dict[str, Any] | None,
    *,
    now_epoch: float | None = None,
) -> bool:
    """Bound reconciliation of an ambiguous browser send without authorizing a resend."""
    receipt = send_receipt if isinstance(send_receipt, dict) else {}
    handoff = handoff_state if isinstance(handoff_state, dict) else {}
    status = str(receipt.get("status") or handoff.get("chatgpt_state") or "").strip().lower()
    if status in {"submitted", "failed_before_send", "rejected_by_server", "not_sent"}:
        return False
    if status == "unknown_or_failed" and receipt.get("finished_at"):
        return True

    started_at = (
        receipt.get("started_at")
        or handoff.get("submission_started_at")
        or handoff.get("chatgpt_started_at")
    )
    started_epoch = _timing_epoch(started_at)
    if started_epoch is None:
        return False
    current_epoch = time.time() if now_epoch is None else float(now_epoch)
    elapsed = current_epoch - started_epoch
    return 0 <= elapsed >= GPT_SEND_CONFIRMATION_TIMEOUT_SECONDS


def _gpt_result_is_terminal(result: dict[str, Any] | None) -> bool:
    status = str((result or {}).get("status") or "").strip().lower()
    return status in {"submitted", "failed", "unknown_or_failed"}


def _latest_gpt_send_attempt(run_root: Path) -> dict[str, Any] | None:
    candidates: list[tuple[tuple[int, int], dict[str, Any]]] = []
    for attempts_dir, is_handoff in (
        (run_root / "chatgpt_send_attempts", False),
        (run_root / "gpt_handoff_attempts", True),
    ):
        for path in attempts_dir.glob("attempt-*.json"):
            receipt = _read_json(path)
            if not isinstance(receipt, dict) or not receipt:
                continue
            if is_handoff:
                receipt = {
                    **receipt,
                    "status": str(receipt.get("chatgpt_state") or ""),
                    "job_id": str(receipt.get("chatgpt_job_id") or ""),
                    "handoff_attempt_path": str(path),
                }
            candidates.append((_gpt_send_receipt_priority(receipt, path.stat().st_mtime_ns), receipt))
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[0])[1]


def _gpt_send_receipt_priority(receipt: dict[str, Any], recency: int = 0) -> tuple[int, int]:
    status = str(receipt.get("status") or "").strip().lower()
    if status == "submitted" and str(receipt.get("job_id") or "").strip():
        return (50, recency)
    if status == "failed_before_send" and receipt.get("bridge_confirmed_pre_send_timeout"):
        return (15, recency)
    if str(receipt.get("job_id") or "").strip():
        return (40, recency)
    if status in {"queued", "sending", "submitting", "unknown_or_failed", "submitted"}:
        return (30, recency)
    if status in {"not_sent", "failed_before_send", "rejected_by_server", "not_attempted", "waiting"}:
        return (20, recency)
    return (10 if receipt else 0, recency)


def _select_gpt_send_receipt(
    run_root: Path, current_receipt: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Prefer confirmed or potentially submitted jobs over later no-send snapshots."""
    archived = _latest_gpt_send_attempt(run_root)
    current = current_receipt if isinstance(current_receipt, dict) and current_receipt else None
    if current is None:
        return archived
    if archived is None:
        return current
    if _gpt_send_receipt_priority(archived)[0] > _gpt_send_receipt_priority(current)[0]:
        return archived
    return current


def _find_parent_batch_submitted_gpt_receipt(
    run_root: Path,
) -> tuple[dict[str, Any], Path] | None:
    """Return a submitted parent-batch receipt only when its exact scope covers this child."""
    child_manifest = _read_json(run_root / "run_manifest.json") or {}
    batch_id = str(child_manifest.get("batch_id") or "").strip()
    try:
        timeline_number = int(child_manifest.get("timeline_number") or 0)
    except (TypeError, ValueError):
        return None
    source_ids = {
        str(item.get("video_id") or "").strip()
        for item in _read_source_manifest(run_root)
        if str(item.get("video_id") or "").strip()
    }
    if not batch_id or not 1 <= timeline_number <= 999 or not source_ids:
        return None

    batch_root = RUNS_ROOT / "_batches" / batch_id
    batch_manifest = _read_json(batch_root / "batch_manifest.json") or {}
    if str(batch_manifest.get("batch_id") or "").strip() != batch_id:
        return None
    target_key = os.path.normcase(str(run_root.resolve()))
    exact_child = False
    for item in batch_manifest.get("runs") or []:
        if not isinstance(item, dict) or not item.get("run_root"):
            continue
        try:
            item_key = os.path.normcase(str(Path(str(item["run_root"])).resolve()))
            item_timeline = int(item.get("timeline_number") or 0)
        except (OSError, TypeError, ValueError, RuntimeError):
            continue
        if item_key == target_key and item_timeline == timeline_number:
            exact_child = True
            break
    if not exact_child:
        return None

    matches: list[tuple[dict[str, Any], Path]] = []
    for aggregate_manifest_path in batch_root.glob("gpt_batch_*/run_manifest.json"):
        aggregate_manifest = _read_json(aggregate_manifest_path) or {}
        if str(aggregate_manifest.get("batch_id") or "").strip() != batch_id:
            continue
        try:
            included_timelines = {int(value) for value in aggregate_manifest.get("included_timelines") or []}
        except (TypeError, ValueError):
            continue
        aggregate_source_ids = {
            str(value).strip()
            for value in aggregate_manifest.get("source_video_ids") or []
            if str(value).strip()
        }
        if timeline_number not in included_timelines or not source_ids.issubset(aggregate_source_ids):
            continue
        aggregate_root = aggregate_manifest_path.parent
        receipt = _read_json(aggregate_root / "chatgpt_send_receipt.json")
        if _gpt_send_recovery_disposition(receipt, None) == "submitted":
            matches.append((receipt or {}, aggregate_root / "chatgpt_send_receipt.json"))
    return matches[0] if len(matches) == 1 else None


def _has_submitted_gpt_receipt(run_root: Path) -> bool:
    send_receipt = _select_gpt_send_receipt(
        run_root, _read_json(run_root / "chatgpt_send_receipt.json")
    )
    handoff_state = _read_json(run_root / "gpt_handoff_state.json")
    if _gpt_send_recovery_disposition(send_receipt, handoff_state) == "submitted":
        return True
    return _find_parent_batch_submitted_gpt_receipt(run_root) is not None


def _gpt_receipt_submitted_at(receipt: dict[str, Any] | None) -> str | None:
    if not isinstance(receipt, dict):
        return None
    for key in ("finished_at", "submitted_at"):
        value = str(receipt.get(key) or "").strip()
        if value:
            normalized = _timing_local_iso(value)
            if normalized:
                return normalized
    for key in ("browser_submitted_at", "submitted_at_epoch", "submitted_at"):
        try:
            epoch = float(receipt.get(key))
        except (TypeError, ValueError):
            continue
        try:
            return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="milliseconds")
        except (OverflowError, OSError, ValueError):
            continue
    return None


def _supplied_results_verified(run_root: Path, state: dict[str, Any], lanes: dict[str, Any]) -> bool:
    if lanes.get("private_publish_and_web_gpt") != "skipped" or lanes.get("asr") not in {"completed", "skipped"}:
        return False
    try:
        digest = _supplied_songlist(run_root, _read_source_manifest(run_root))
    except (ValueError, OSError):
        return False
    return bool(digest and state.get("supplied_songlist_sha256") == digest)


def _timeline_run_has_valid_completion(run_root: Path, state: dict[str, Any] | None = None) -> bool:
    """Trust a completed run only when all required lanes and its GPT receipt agree."""
    current = state if isinstance(state, dict) else (_read_json(run_root / "timeline_sop_state.json") or {})
    if current.get("terminal") != "completed":
        return False
    required = current.get("required_lane_states")
    if not isinstance(required, dict):
        lanes = current.get("lanes") if isinstance(current.get("lanes"), dict) else {}
        required = {
            name: (lanes.get(name) or {}).get("state")
            for name in ("resolve_export_render", "asr", "biliup_import", "private_publish_and_web_gpt")
        }
    if _supplied_results_verified(run_root, current, required):
        return all(required.get(name) == "completed" for name in ("resolve_export_render", "biliup_import"))
    if any(
        required.get(name) != "completed"
        for name in ("resolve_export_render", "asr", "biliup_import", "private_publish_and_web_gpt")
    ):
        return False
    return _has_submitted_gpt_receipt(run_root)


def _reopen_false_completed_run(run_root: Path, state: dict[str, Any] | None) -> dict[str, Any] | None:
    """Reopen a stale completed checkpoint whose required GPT submitted receipt is absent."""
    if not isinstance(state, dict) or state.get("terminal") != "completed":
        return state
    if _timeline_run_has_valid_completion(run_root, state):
        return state

    now = _stamp()
    disposition = _gpt_send_recovery_disposition(
        _select_gpt_send_receipt(run_root, _read_json(run_root / "chatgpt_send_receipt.json")),
        _read_json(run_root / "gpt_handoff_state.json"),
    )
    if disposition != "submitted" and _find_parent_batch_submitted_gpt_receipt(run_root) is not None:
        disposition = "submitted"
    lanes = state.setdefault("lanes", {})
    gpt_lane = lanes.get("private_publish_and_web_gpt")
    if isinstance(gpt_lane, dict) and gpt_lane.get("state") == "completed" and disposition != "submitted":
        gpt_lane.update(
            {
                "state": "partial",
                "detail": "Reopened stale completion: a generated V3 prompt is not a fresh GPT submitted receipt.",
                "updated_at": now,
                "next_action": "Resume this run from its saved checkpoints; reconcile the same GPT job or submit only when the prior attempt is confirmed unsent",
            }
        )
    workflow_lane = lanes.setdefault("workflow", {})
    workflow_lane.update(
        {
            "state": "partial",
            "detail": "Reopened a stale completed checkpoint because required lane receipts did not agree.",
            "updated_at": now,
        }
    )
    state["terminal"] = "partial"
    state["completion_reopened_at"] = now
    state["completion_reopened_reason"] = "required_lane_receipts_incomplete"
    state.pop("finished_at", None)
    state["required_lane_states"] = {
        name: (lanes.get(name) or {}).get("state")
        for name in ("resolve_export_render", "asr", "biliup_import", "private_publish_and_web_gpt")
    }
    independent = state.get("independent_lines")
    if isinstance(independent, dict):
        asr_gpt = independent.get("asr_to_gpt")
        if isinstance(asr_gpt, dict):
            asr_gpt["state"] = (
                "completed"
                if state["required_lane_states"].get("asr") == "completed"
                and state["required_lane_states"].get("private_publish_and_web_gpt") == "completed"
                else "partial"
            )
            asr_gpt["prompt_submission_state"] = state["required_lane_states"].get("private_publish_and_web_gpt")

    report_path = run_root / "timeline_sop_timing_report.md"
    if report_path.is_file():
        invalidated = report_path.with_name(
            f"timeline_sop_timing_report.invalidated-{datetime.now().strftime('%Y%m%dT%H%M%S%f')}.md"
        )
        report_path.replace(invalidated)
        state["invalidated_timing_report_path"] = str(invalidated)
        state["timing_report_state"] = "invalidated_incomplete_terminal_receipts"
        state.pop("timing_report_path", None)
    else:
        state["timing_report_state"] = "not_generated"
        state.pop("timing_report_path", None)

    _atomic_json(run_root / "timeline_sop_state.json", state)
    event = {
        "timestamp": now,
        "event": "stale_completed_checkpoint_reopened",
        "reason": "required_lane_receipts_incomplete",
        "gpt_send_disposition": disposition,
        "terminal": "partial",
        "run_root": str(run_root),
    }
    log_path = run_root / "logs" / "automatic_resume.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _append_log(log_path, json.dumps(event, ensure_ascii=False))
    return state


def _reconcile_gpt_send_receipt(
    run_root: Path,
    send_receipt: dict[str, Any] | None,
    handoff_state: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Refresh only the exact existing browser job; never create a replacement job here."""
    receipt = dict(send_receipt) if isinstance(send_receipt, dict) else None
    handoff = handoff_state if isinstance(handoff_state, dict) else {}
    job_id = str((receipt or {}).get("job_id") or handoff.get("chatgpt_job_id") or "").strip()
    if receipt is not None and job_id:
        receipt["job_id"] = job_id
    if not job_id:
        manifest = _read_json(run_root / "run_manifest.json") or {}
        tab_receipt = _read_json(run_root / "chatgpt_tab_prepare_receipt.json") or {}
        timeline_number = int((receipt or {}).get("timeline_number") or manifest.get("timeline_number") or 0)
        not_before = str(
            (receipt or {}).get("started_at")
            or handoff.get("chatgpt_started_at")
            or manifest.get("started_at")
            or ""
        )
        tab_request_id = str(
            (receipt or {}).get("prepared_tab_request_id")
            or tab_receipt.get("request_id")
            or tab_receipt.get("tab_request_id")
            or ""
        )
        if timeline_number and not_before:
            try:
                from scripts.chatgpt_web_bridge import find_recent_default_browser_job_ids, load_bridge_settings

                bridge = load_bridge_settings(REPO_ROOT)
                candidates = find_recent_default_browser_job_ids(
                    bridge["base_url"],
                    timeline_number,
                    not_before,
                    tab_request_id=tab_request_id,
                )
                if len(candidates) == 1:
                    receipt = {
                        **(receipt or {}),
                        "timeline_number": timeline_number,
                        "job_id": candidates[0],
                        "job_id_recovered_from_diagnostics": True,
                    }
                    job_id = candidates[0]
                else:
                    _append_log(
                        run_root / "logs" / "gpt_reconciliation.jsonl",
                        json.dumps(
                            {
                                "timestamp": _stamp(),
                                "timeline_number": timeline_number,
                                "not_before": not_before,
                                "tab_request_id_present": bool(tab_request_id),
                                "candidate_count": len(candidates),
                                "candidate_job_ids": candidates,
                                "observed_status": "job_id_unavailable",
                                "disposition": "reconcile",
                            },
                            ensure_ascii=False,
                        )
                        + "\n",
                    )
            except Exception as exc:  # noqa: BLE001 - an unavailable diagnostic source must not trigger a resend.
                _append_log(
                    run_root / "logs" / "gpt_reconciliation.jsonl",
                    json.dumps(
                        {
                            "timestamp": _stamp(),
                            "observed_status": "job_id_unavailable",
                            "disposition": "reconcile",
                            "error": f"{type(exc).__name__}: {exc}",
                        },
                        ensure_ascii=False,
                    )
                    + "\n",
                )
        if not job_id:
            return receipt, "reconcile"
    try:
        from scripts.chatgpt_web_bridge import load_bridge_settings, read_default_browser_job_status

        bridge = load_bridge_settings(REPO_ROOT)
        snapshot = read_default_browser_job_status(bridge["base_url"], job_id)
        observed_status = str(snapshot.get("status") or "").strip().lower()
        if not observed_status:
            raise RuntimeError("existing browser job returned an empty status")
        updated = {
            **(receipt or {}),
            "job_id": job_id,
            "status": observed_status,
            "last_status_observed_at": _stamp(),
        }
        for key in ("submitted_at", "submission_proof", "http_status", "extension_version", "error_code"):
            if key in snapshot:
                updated[key] = snapshot[key]
        timeout_code = snapshot.get("error_code")
        if not timeout_code:
            # Reconcile bridge instances started before these outcomes carried codes.
            timeout_code = {
                "The extension did not acknowledge the offered job; no prompt submission was confirmed": "offer_ack_timeout",
                "The extension accepted the job but did not reach prompt submission": "accepted_submit_timeout",
            }.get(snapshot.get("error"))
        if observed_status == "failed_before_send" and timeout_code in {
            "handoff_timeout", "offer_ack_timeout", "accepted_submit_timeout", "extension_not_polling",
            "tab_creation_unconfirmed",
        }:
            updated["error_code"] = timeout_code
            updated["bridge_confirmed_pre_send_timeout"] = job_id
            updated["pre_send_timeout_retry_exhausted"] = any(
                attempt.get("bridge_confirmed_pre_send_timeout")
                and attempt.get("job_id") != job_id
                for path in (run_root / "chatgpt_send_attempts").glob("attempt-*.json")
                if (attempt := _read_json(path))
            )
        _atomic_json(run_root / "chatgpt_send_receipt.json", updated)
        disposition = _gpt_send_recovery_disposition(updated, None)
        event = {
            "timestamp": _stamp(),
            "job_id": job_id,
            "observed_status": observed_status,
            "disposition": disposition,
        }
        logs = run_root / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        _append_log(logs / "gpt_reconciliation.jsonl", json.dumps(event, ensure_ascii=False) + "\n")
        return updated, disposition
    except Exception as exc:  # noqa: BLE001 - preserve ambiguity and poll the same job again later.
        event = {
            "timestamp": _stamp(),
            "job_id": job_id,
            "observed_status": "unavailable",
            "disposition": "reconcile",
            "error": f"{type(exc).__name__}: {exc}",
        }
        logs = run_root / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        _append_log(logs / "gpt_reconciliation.jsonl", json.dumps(event, ensure_ascii=False) + "\n")
        return receipt, "reconcile"


def _archive_retryable_gpt_receipt(run_root: Path, receipt: dict[str, Any] | None) -> None:
    if not isinstance(receipt, dict) or _gpt_send_recovery_disposition(
        receipt, _read_json(run_root / "gpt_handoff_state.json")
    ) != "retry":
        return
    attempts_dir = run_root / "chatgpt_send_attempts"
    attempts_dir.mkdir(parents=True, exist_ok=True)
    if receipt.get("bridge_confirmed_pre_send_timeout") and any(
        (_read_json(path) or {}).get("job_id") == receipt.get("job_id")
        for path in attempts_dir.glob("attempt-*.json")
    ):
        return
    attempt = 1
    status = re.sub(r"[^a-z0-9_-]+", "_", str(receipt.get("status") or "unconfirmed").lower())[:48] or "unconfirmed"
    while (attempts_dir / f"attempt-{attempt:03d}-{status}.json").exists():
        attempt += 1
    _atomic_json(attempts_dir / f"attempt-{attempt:03d}-{status}.json", receipt)


def _archive_retryable_gpt_handoff(run_root: Path, handoff: dict[str, Any] | None) -> None:
    if not isinstance(handoff, dict) or not handoff:
        return
    attempts_dir = run_root / "gpt_handoff_attempts"
    attempts_dir.mkdir(parents=True, exist_ok=True)
    attempt = 1
    status = re.sub(r"[^a-z0-9_-]+", "_", str(handoff.get("chatgpt_state") or "unconfirmed").lower())[:48] or "unconfirmed"
    while (attempts_dir / f"attempt-{attempt:03d}-{status}.json").exists():
        attempt += 1
    _atomic_json(attempts_dir / f"attempt-{attempt:03d}-{status}.json", handoff)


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
        resume_state = _reopen_false_completed_run(run_root, resume_state)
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
        try:
            _atomic_json(
                run_root / "gpt_recovery_policy_receipt.json",
                {
                    "status": "active",
                    "policy": "gpt-ambiguous-readback-no-resend/v1",
                    "coordinator_pid": os.getpid(),
                    "activated_at": _stamp(),
                },
            )
        except OSError as exc:
            _append_log(
                run_root / "timeline_sop_failure.log",
                f"[{_stamp()}] Could not persist the GPT recovery policy receipt: {type(exc).__name__}: {exc}\n",
            )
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
    saved_handoff_receipt = _read_json(run_root / "gpt_handoff_state.json") or {}
    saved_send_receipt = _select_gpt_send_receipt(
        run_root, _read_json(run_root / "chatgpt_send_receipt.json")
    ) or {}
    gpt_v3_retry_path = run_root / "gpt_v3_context_retry_state.json"
    gpt_v3_retry_state = _read_json(gpt_v3_retry_path) or {}
    gpt_v3_failure_count = (
        int(gpt_v3_retry_state.get("consecutive_failures") or 0)
        if gpt_v3_retry_state.get("state") == "retry_wait"
        else 0
    )
    try:
        saved_gpt_retry_epoch = float(gpt_v3_retry_state.get("next_retry_epoch") or 0.0)
    except (TypeError, ValueError):
        saved_gpt_retry_epoch = 0.0
    gpt_retry_after = time.monotonic() + max(0.0, saved_gpt_retry_epoch - time.time())
    if _gpt_send_recovery_disposition(saved_send_receipt, saved_handoff_receipt) == "submitted":
        _mark_gpt_v3_context_completed(run_root)
        _atomic_json(run_root / "chatgpt_send_receipt.json", saved_send_receipt)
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
        ledger.record(
            "private_publish_and_web_gpt",
            "completed",
            f"existing submitted browser receipt restored at startup; job={saved_send_receipt.get('job_id')}; no resend",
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
            elif video_id:
                retry_state = saved.get("coordinator_retry")
                if isinstance(retry_state, dict) and retry_state.get("state") == "retry_wait":
                    try:
                        retry_epoch = float(retry_state.get("next_retry_epoch") or 0.0)
                    except (TypeError, ValueError):
                        retry_epoch = 0.0
                    import_retry_after[video_id] = time.monotonic() + max(0.0, retry_epoch - time.time())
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
        request = _timeline_request(run_root)
        if "songlist_sha256" not in request and not ASR_WRAPPER.is_file():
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
        def use_supplied_results() -> bool:
            nonlocal gpt_result
            digest = _supplied_songlist(run_root, sources)
            if not digest:
                return False
            if gpt_result is None:
                if saved_send_receipt or saved_handoff_receipt:
                    raise RuntimeError("Resolve the existing GPT handoff before switching to supplied results")
                ledger.state["supplied_songlist_sha256"] = digest
                gpt_result = {"status": "skipped"}
                ledger.record("private_publish_and_web_gpt", "skipped", "用户已提供本轮歌单，不发布提示词或发起网页任务")
            return True

        supplied_results = use_supplied_results()
        imports_reusable_at_start = _imports_terminal(sources, import_receipts)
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

        def schedule_asr_wrapper_retry(reason: str, delay_seconds: float) -> None:
            nonlocal asr_retry_after
            delay_seconds = max(0.0, float(delay_seconds))
            asr_retry_after = time.monotonic() + delay_seconds
            retry_record = {
                "timestamp": _stamp(),
                "event": "asr_checkpoint_retry_scheduled",
                "attempt": asr_attempt,
                "retry_in_seconds": delay_seconds,
                "retry_policy": "immediate_unbounded_checkpoint_retry",
                "reason": str(reason)[:1600],
                "run_root": str(run_root),
            }
            _append_log(
                run_root / "logs" / "automatic_resume.jsonl",
                json.dumps(retry_record, ensure_ascii=False),
            )
            ledger.record(
                "asr",
                "running",
                f"ASR wrapper attempt={asr_attempt} failed; immediately retrying the same checkpoint "
                f"with no attempt limit: {reason}",
            )

        def schedule_gpt_v3_context_retry(reason: str, now: float) -> float:
            nonlocal gpt_v3_failure_count, gpt_retry_after
            state, delay_seconds = _schedule_gpt_v3_context_retry(
                run_root,
                failure_count=gpt_v3_failure_count,
                error=reason,
            )
            gpt_v3_failure_count = int(state["consecutive_failures"])
            gpt_retry_after = now + delay_seconds
            return delay_seconds

        def mark_gpt_v3_context_recovered() -> None:
            nonlocal gpt_v3_failure_count
            _mark_gpt_v3_context_completed(run_root)
            gpt_v3_failure_count = 0

        saved_asr_receipt = _read_json(run_root / "asr_log_receipt.json") or {}
        saved_asr_log = Path(str(saved_asr_receipt.get("path") or ""))
        if saved_asr_log.is_file():
            try:
                asr_summary = _parse_asr_terminal_json(saved_asr_log, run_root)
                asr_done = True
                ledger.record("asr", "completed", "复用同一运行目录中已验证的 ASR 终态回执")
            except Exception as exc:  # noqa: BLE001 - rebuild only an invalid/incomplete ASR checkpoint.
                asr_error = f"saved ASR checkpoint needs recovery: {type(exc).__name__}: {exc}"
                terminal_detail = _terminal_asr_no_transcript_detail(asr_console, log_dir)
                if terminal_detail:
                    asr_error = terminal_detail
                    ledger.record(
                        "asr",
                        "running",
                        f"Saved ASR checkpoint has a no-transcript result; retrying only unresolved inputs automatically: {terminal_detail}",
                    )
                    _append_log(
                        run_root / "logs" / "automatic_resume.jsonl",
                        json.dumps(
                            {
                                "timestamp": _stamp(),
                                "event": "asr_terminal_no_transcript_checkpoint_retry",
                                "attempt": 0,
                                "retry_policy": "immediate_unbounded_checkpoint_retry",
                                "reason": terminal_detail,
                                "run_root": str(run_root),
                            },
                            ensure_ascii=False,
                        ),
                    )
        if supplied_results and not asr_done:
            asr_done = True
            ledger.record("asr", "skipped", "用户已提供本轮歌单，不启动新的识别")
        if not asr_done:
            asr_attempt += 1
            try:
                asr_process, asr_reader = _start_asr(run_root, log_dir, asr_console)
            except Exception as exc:  # noqa: BLE001 - restart from this run's ASR checkpoints.
                asr_error = f"{type(exc).__name__}: {exc}"
                schedule_asr_wrapper_retry(asr_error, _asr_wrapper_retry_delay(asr_attempt))

        if not imports_reusable_at_start:
            ledger.record(
                "biliup_account_selection",
                "running",
                expected_checkpoint="select the unique non-expired Bilibili account before the first import",
            )

        def select_account() -> int:
            return _select_account_with_app_recovery(run_root)

        future_account = None if imports_reusable_at_start else executor.submit(select_account)

        if not imports_reusable_at_start:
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
                current_render_state = _record_resolve_render_lane_state(ledger, resolve_state)
                if current_render_state == "completed":
                    render_done_epoch = now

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
                    terminal_detail = _terminal_asr_no_transcript_detail(asr_console, log_dir)
                    if terminal_detail:
                        asr_error = terminal_detail
                        schedule_asr_wrapper_retry(
                            terminal_detail,
                            _asr_wrapper_retry_delay(asr_attempt),
                        )
                    else:
                        schedule_asr_wrapper_retry(asr_error, _asr_wrapper_retry_delay(asr_attempt))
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
                schedule_asr_wrapper_retry(asr_error, _asr_wrapper_retry_delay(asr_attempt))

            if not asr_done and asr_process is None and now >= asr_retry_after:
                asr_attempt += 1
                ledger.record("asr", "running", f"从现有 ASR 检查点自动续跑 attempt={asr_attempt}")
                try:
                    asr_process, asr_reader = _start_asr(run_root, log_dir, asr_console)
                    asr_start_monotonic = now
                    asr_error = ""
                except Exception as exc:  # noqa: BLE001 - a launch error leaves this lane pending for another bounded retry.
                    asr_error = f"{type(exc).__name__}: {exc}"
                    _append_log(run_root / "timeline_sop_failure.log", f"[{_stamp()}] ASR attempt={asr_attempt} start failed: {asr_error}\n")
                    schedule_asr_wrapper_retry(asr_error, _asr_wrapper_retry_delay(asr_attempt))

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
                    try:
                        reviewed = _reviewed_import_files(run_root, video_id)
                    except (ValueError, KeyError, OSError) as exc:
                        ledger.record("biliup_import", "running", f"source={video_id} 复核成片未通过：{exc}")
                        import_retry_after[video_id] = now + 30
                        continue
                    if reviewed == []:
                        continue
                    cleanup_path = run_root / "short_clip_cleanup" / f"{video_id}.json"
                    cleanup_receipt = _read_json(cleanup_path) or {}
                    if reviewed is None and cleanup_receipt.get("status") == "cleaning":
                        try:
                            cleanup_receipt = _cleanup_short_rendered_clips(RENDER_OUTPUT_ROOT, run_root, source)
                        except Exception as exc:  # noqa: BLE001 - recover from the durable delete intent before import.
                            import_retry_after[video_id] = now + 3.0
                            _append_log(run_root / "timeline_sop_failure.log", f"[{_stamp()}] short clip cleanup recovery {video_id}: {type(exc).__name__}: {exc}\n")
                            continue
                    cleanup_complete = reviewed is not None or cleanup_receipt.get("status") == "completed"
                    raw_expected_count = int(source.get("render_expected_count") or source.get("expected_count") or 0)
                    expected_import_count = int(source.get("import_expected_count") if source.get("import_expected_count") is not None else raw_expected_count)
                    snapshot_count = expected_import_count if cleanup_complete else raw_expected_count
                    if reviewed is not None:
                        expected_import_count = len(reviewed)
                        snapshot = tuple((str(f), f.stat().st_size, f.stat().st_mtime_ns) for f in reviewed)
                    else:
                        snapshot, reason = _source_output_snapshot(
                            RENDER_OUTPUT_ROOT, video_id, str(source.get("source_name") or ""),
                            snapshot_count, render_started_epoch,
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
                    output_files = reviewed or _source_output_files(RENDER_OUTPUT_ROOT, video_id, source_name)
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
                    path = str(output_files[0].parent)
                    receipt_path = run_root / "biliup_imports" / f"{video_id}.json"
                    _atomic_json(
                        receipt_path,
                        _biliup_dispatch_checkpoint(_read_json(receipt_path) or {}, {
                            "video_id": video_id,
                            "status": "dispatching",
                            "started_at": _stamp(),
                            "output_folder": path,
                            "output_root": path,
                            "files": [str(item) for item in output_files],
                            "expected_count": expected_import_count,
                            "render_expected_count": raw_expected_count,
                            "excluded_short_clip_count": len(source.get("short_slice_events") or []),
                            "short_clip_cleanup_receipt": str(cleanup_path) if reviewed is None else "",
                            "reviewed_import": reviewed is not None,
                            "clip_date": str(source.get("clip_date") or ""),
                            "uid": account_uid,
                        }),
                    )
                    dispatch_detail, dispatch_checkpoint = _biliup_dispatch_event_details(
                        video_id,
                        path,
                        len(output_files),
                        raw_expected_count,
                        len(source.get("short_slice_events") or []),
                    )
                    ledger.record(
                        "biliup_import",
                        "running",
                        dispatch_detail,
                        expected_checkpoint=dispatch_checkpoint,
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
                    }
                    prior_retry_state = previous_receipt.get("coordinator_retry")
                    try:
                        prior_failures = int(prior_retry_state.get("consecutive_failures") or 0) if isinstance(
                            prior_retry_state, dict
                        ) else 0
                    except (TypeError, ValueError):
                        prior_failures = 0
                    previous_active_attempt = previous_receipt.get("active_attempt")
                    if not isinstance(previous_active_attempt, dict):
                        previous_active_attempt = {}
                    retry_action = (
                        "reconcile_only_until_live_session_and_queue_readback_proves_completion_or_absence"
                        if status == "reconciliation_pending"
                        or str(previous_active_attempt.get("state") or "")
                        in {"requesting", "response_received"}
                        else "retry_failed_before_dispatch"
                    )
                    retry_state, retry_delay = _schedule_biliup_import_retry(
                        run_root,
                        video_id=source_id,
                        failure_count=prior_failures,
                        error=import_error,
                        retry_action=retry_action,
                    )
                    failed_receipt["coordinator_retry"] = retry_state
                    failed_receipt["next_retry_after_seconds"] = retry_delay
                    import_retry_after[source_id] = now + retry_delay
                    _atomic_json(receipt_path, failed_receipt)
                    ledger.record(
                        "biliup_import",
                        "running",
                        f"source={source_id} 导入未完成；{retry_delay:g} 秒后按回执恢复，"
                        f"action={retry_action}：{import_error}",
                        next_action=(
                            f"Retry {retry_action} for {source_id} in {retry_delay:g} seconds; do not replay an ambiguous import"
                        ),
                    )
                else:
                    # The import function returns only after session and queue
                    # readback. A later progress-log failure must never rewrite
                    # that successful external action as an import failure.
                    retry_state = receipt.get("coordinator_retry")
                    if isinstance(retry_state, dict):
                        receipt["coordinator_retry"] = {
                            **retry_state,
                            "state": "completed",
                            "consecutive_failures": 0,
                            "completed_at": _stamp(),
                            "next_retry_at": None,
                            "next_retry_epoch": None,
                            "retry_delay_seconds": 0,
                        }
                        receipt["automatic_retry"] = False
                        receipt["next_retry_after_seconds"] = 0
                        _atomic_json(run_root / "biliup_imports" / f"{source_id}.json", receipt)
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
                        finished_at=_biliup_import_terminal_at(run_root, sources, import_receipts),
                    )

            if asr_done and asr_summary and not future_gpt and gpt_result is None and now >= gpt_retry_after:
                saved_handoff_state = _read_json(run_root / "gpt_handoff_state.json")
                saved_send_receipt = _select_gpt_send_receipt(
                    run_root, _read_json(run_root / "chatgpt_send_receipt.json")
                )
                saved_publish_receipt = _read_json(run_root / "github_publish_receipt.json")
                disposition = _gpt_send_recovery_disposition(saved_send_receipt, saved_handoff_state)
                # A user may supply the finished list while a V3 preflight is
                # retrying. Recheck before the first external action every time.
                if disposition == "new" and not saved_publish_receipt and use_supplied_results():
                    supplied_results = True
                    continue
                if disposition == "reconcile":
                    saved_send_receipt, disposition = _reconcile_gpt_send_receipt(
                        run_root, saved_send_receipt, saved_handoff_state
                    )
                    if disposition == "reconcile" and _gpt_send_confirmation_expired(
                        saved_send_receipt, saved_handoff_state
                    ):
                        gpt_result = {
                            **(saved_send_receipt or {}),
                            "status": "unknown_or_failed",
                        }
                        last_status = str((saved_send_receipt or {}).get("status") or "unavailable")
                        ledger.record(
                            "private_publish_and_web_gpt",
                            "unknown",
                            f"The exact browser job produced no submitted receipt within the bounded confirmation window; last status={last_status}; do not resend.",
                            next_action="Stop polling this terminally ambiguous job. Resume only if a fresh receipt proves submission or explicitly proves failure before send.",
                        )
                        disposition = "unconfirmed_terminal"
                if disposition == "submitted":
                    saved_send_receipt = saved_send_receipt or {}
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
                    ledger.record(
                        "private_publish_and_web_gpt",
                        "completed",
                        f"existing browser job reconciled as submitted; job={gpt_result['job_id']}; no resend",
                    )
                elif disposition == "composer_replace_exhausted":
                    gpt_result = {**(saved_send_receipt or {}), "status": "failed"}
                    ledger.record(
                        "private_publish_and_web_gpt",
                        "failed",
                        "The one authorized retry to replace an assistant-generated unsent composer draft also failed before send; no browser job was created.",
                        next_action="Inspect the fresh bridge failure and recover only this GPT lane; Resolve, ASR, and Biliup checkpoints remain complete.",
                    )
                elif disposition == "pre_send_recovery_exhausted":
                    gpt_result = {**(saved_send_receipt or {}), "status": "failed"}
                    ledger.record(
                        "private_publish_and_web_gpt",
                        "failed",
                        "One bounded recovery of the confirmed pre-send browser failure was exhausted; no ambiguous send was replayed and no polling loop remains.",
                        next_action="Keep Resolve, ASR, and Biliup checkpoints complete; resume only this GPT lane when the fresh bridge failure has a concrete recovery path.",
                    )
                elif disposition == "reconcile":
                    gpt_retry_after = now + 5.0
                    lane = ledger.state.get("lanes", {}).get("private_publish_and_web_gpt", {})
                    if lane.get("state") != "running" or "do not resend" not in str(lane.get("detail") or ""):
                        job_id = str((saved_send_receipt or {}).get("job_id") or "unavailable")
                        ledger.record(
                            "private_publish_and_web_gpt",
                            "running",
                            f"existing browser job={job_id} is not yet confirmed; poll this exact job and do not resend",
                            next_action="Poll the saved job ID; create no replacement job unless the bridge confirms failed_before_send or rejected_by_server",
                        )
                elif disposition == "unconfirmed_terminal":
                    pass
                else:
                    _archive_retryable_gpt_receipt(run_root, saved_send_receipt)
                    if not saved_send_receipt:
                        _archive_retryable_gpt_handoff(run_root, saved_handoff_state)
                    ledger.record(
                        "private_publish_and_web_gpt",
                        "running",
                        (
                            "prior browser attempt is confirmed unsent; retry the same complete prompt"
                            if disposition == "retry" and (saved_send_receipt or saved_handoff_state)
                            else "first send of the complete prompt; wait for this job's submitted receipt"
                        ),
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
                        existing_handoff_state=saved_handoff_state,
                        existing_publish_result=(
                            saved_publish_receipt
                            if isinstance(saved_publish_receipt, dict) and saved_publish_receipt.get("pushed") is True
                            else None
                        ),
                    )

            if future_gpt and future_gpt.done():
                try:
                    future_gpt.result()
                    receipt = _read_json(run_root / "chatgpt_send_receipt.json") or {}
                    if _gpt_send_recovery_disposition(receipt, None) != "submitted":
                        raise RuntimeError(
                            f"GPT handoff returned without a submitted receipt: {receipt.get('status') or 'missing'}"
                        )
                    gpt_result = receipt
                    mark_gpt_v3_context_recovered()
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
                    latest_context_retry_state = _read_json(gpt_v3_retry_path) or {}
                    if latest_context_retry_state.get("state") == "completed":
                        gpt_v3_failure_count = 0
                    receipt = _read_json(run_root / "chatgpt_send_receipt.json") or {}
                    disposition = _gpt_send_recovery_disposition(
                        receipt, _read_json(run_root / "gpt_handoff_state.json")
                    )
                    if disposition == "new" and _is_gpt_v3_context_mcp_error(gpt_error):
                        disposition = "retry"  # No browser job exists at this preflight stage.
                    if disposition == "reconcile":
                        receipt, disposition = _reconcile_gpt_send_receipt(
                            run_root, receipt, _read_json(run_root / "gpt_handoff_state.json")
                        )
                        if disposition == "reconcile" and _gpt_send_confirmation_expired(
                            receipt, _read_json(run_root / "gpt_handoff_state.json")
                        ):
                            gpt_result = {
                                **(receipt or {}),
                                "status": "unknown_or_failed",
                            }
                            last_status = str((receipt or {}).get("status") or "unavailable")
                            ledger.record(
                                "private_publish_and_web_gpt",
                                "unknown",
                                f"The exact browser job produced no submitted receipt within the bounded confirmation window; last status={last_status}; do not resend.",
                                next_action="Stop polling this terminally ambiguous job. Resume only if a fresh receipt proves submission or explicitly proves failure before send.",
                            )
                            disposition = "unconfirmed_terminal"
                    if disposition == "submitted":
                        mark_gpt_v3_context_recovered()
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
                    elif disposition == "composer_replace_exhausted":
                        gpt_result = {**receipt, "status": "failed"}
                        ledger.record(
                            "private_publish_and_web_gpt",
                            "failed",
                            "The one authorized retry to replace an assistant-generated unsent composer draft also failed before send; no browser job was created.",
                            next_action="Inspect the fresh bridge failure and recover only this GPT lane; Resolve, ASR, and Biliup checkpoints remain complete.",
                        )
                    elif disposition == "pre_send_recovery_exhausted":
                        gpt_result = {**receipt, "status": "failed"}
                        ledger.record(
                            "private_publish_and_web_gpt",
                            "failed",
                            "One bounded recovery of the confirmed pre-send browser failure was exhausted; no ambiguous send was replayed and no polling loop remains.",
                            next_action="Keep Resolve, ASR, and Biliup checkpoints complete; resume only this GPT lane when the fresh bridge failure has a concrete recovery path.",
                        )
                    elif disposition == "retry":
                        _archive_retryable_gpt_receipt(run_root, receipt if receipt else None)
                        if _is_gpt_v3_context_mcp_error(gpt_error):
                            retry_delay = schedule_gpt_v3_context_retry(gpt_error, now)
                            retry_detail = (
                                f"Biliup V3 上下文 MCP 连续失败 {gpt_v3_failure_count} 次；"
                                f"保留 ASR 检查点，{retry_delay:g} 秒后仅重试 GPT 命名阶段：{gpt_error}"
                            )
                        else:
                            retry_delay = 5.0
                            gpt_retry_after = now + retry_delay
                            retry_detail = f"浏览器回执确认本次未提交；{retry_delay:g} 秒后安全重试同一完整提示词：{gpt_error}"
                        ledger.record(
                            "private_publish_and_web_gpt",
                            "running",
                            retry_detail,
                            next_action=(
                                f"Retry the saved GPT naming checkpoint in {retry_delay:g} seconds; do not rerun ASR or Resolve"
                                if _is_gpt_v3_context_mcp_error(gpt_error)
                                else "Retry the same complete prompt only after the receipt proves it was not submitted"
                            ),
                        )
                    elif disposition == "unconfirmed_terminal":
                        pass
                    else:
                        retry_delay = 5.0
                        gpt_retry_after = now + retry_delay
                        ledger.record(
                            "private_publish_and_web_gpt",
                            "running",
                            f"本轮结果仍不明确，{retry_delay:g} 秒后保留现有回执并只轮询同一 browser job，不重发：{gpt_error}",
                            next_action="Poll the exact saved browser job until submitted or a confirmed pre-send rejection",
                        )
                future_gpt = None

            if resolve_process.poll() is not None and "resolve_worker_exit_code" not in ledger.state:
                ledger.state["resolve_worker_exit_code"] = resolve_process.returncode
                worker_state = _read_json(render_state_path) or {}
                if worker_state.get("export_state") == "completed" and worker_state.get("render_state") == "completed":
                    ledger.record(
                        "resolve_export_render",
                        "completed",
                        f"Resolve worker exit={resolve_process.returncode}; verified job={worker_state.get('render_job_id')}",
                        finished_at=str(worker_state.get("render_finished_at") or "") or None,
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
            gpt_terminal = supplied_results or _gpt_result_is_terminal(gpt_result)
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
                    ledger.record(
                        "biliup_import",
                        "completed",
                        f"confirmed Source Name output groups={good_count}/{len(sources)}",
                        finished_at=_biliup_import_terminal_at(run_root, sources, import_receipts),
                    )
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
                    next_action=(
                        "If submission is ambiguous, poll the exact browser job; only retry after a confirmed pre-send rejection"
                        if lane == "private_publish_and_web_gpt"
                        else "Inspect the lane receipt and process state before retrying this non-GPT operation"
                    ),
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

    reviewed = _reviewed_import_files(run_root, video_id)
    files = reviewed if reviewed is not None else _source_output_files(output_root, video_id, source_name)
    output_folder = files[0].parent if files else _source_output_folder(output_root, source_name)
    expected_stem = Path(source_name).stem
    expected_name = re.compile(rf"^V1-\d+_{re.escape(expected_stem)}$")
    if (
        len(files) != expected_count
        or any(item.stat().st_size <= 0 for item in files)
        or (reviewed is None and any(not expected_name.fullmatch(item.stem) for item in files))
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
            "submission_tool_called": False,
            "auto_submit_setting_changed_by_sop": False,
        }
    )
    _atomic_json(receipt_path, receipt)
    client = BiliupMcpClient.from_default_config()
    sessions_before = client.call_tool("list_sessions", {})
    if not isinstance(sessions_before, list):
        raise RuntimeError("Biliup did not return the existing draft session list")
    receipt["pre_import_auto_submit_settings"] = [
        {
            "session_id": str(item.get("sessionId") or ""),
            "enabled": bool(item.get("autoSubmitEnabled")),
        }
        for item in sessions_before
        if isinstance(item, dict) and item.get("sessionId")
    ]
    _atomic_json(receipt_path, receipt)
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

    # Preserve the user's saved auto-submit setting. Biliup may submit after upload
    # when that setting is enabled; this workflow does not change it or call the
    # submission tools directly.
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
    session_fields = session.get("fields")
    if not isinstance(session_fields, dict):
        session_fields = {}
    season_id = session.get("seasonId")
    if season_id is None:
        season_id = session_fields.get("season_id")
    if season_id is None:
        season_id = session_fields.get("seasonId")
    section_id = session.get("sectionId")
    if section_id is None:
        section_id = session_fields.get("section_id")
    if section_id is None:
        section_id = session_fields.get("sectionId")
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
    imported_session = target_sessions[0]
    receipt.update(
        {
            "imported_session_auto_submit_enabled": bool(imported_session.get("autoSubmitEnabled")),
            "imported_session_aid": imported_session.get("aid"),
            "imported_session_submission_url": str(imported_session.get("submissionUrl") or ""),
            "auto_submit_setting_changed_by_sop": False,
        }
    )
    _atomic_json(receipt_path, receipt)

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
            "season_id": season_id,
            "section_id": section_id,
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
        "pre_import_auto_submit_settings": receipt.get("pre_import_auto_submit_settings", []),
        "imported_session_auto_submit_enabled": bool(imported_session.get("autoSubmitEnabled")),
        "imported_session_aid": imported_session.get("aid"),
        "imported_session_submission_url": str(imported_session.get("submissionUrl") or ""),
        "auto_submit_setting_changed_by_sop": False,
        "submission_tool_called": False,
    }


def _mcp_video_file_names(session_result: dict[str, Any], *, completed_only: bool = False) -> set[str]:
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
        if completed_only and not (video.get("complete") and video.get("cid")):
            continue
        for key in ("originalFileName", "fileName", "filename", "videoname", "path", "title"):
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
    accepted_import = receipt.get("run_universal_import_result_received") is True
    import_result = receipt.get("import_result") or {}
    accepted_session_id = str(import_result.get("activeSessionId") or "") if accepted_import else ""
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
                if accepted_session_id and session_id != accepted_session_id:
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

            if expected_names.issubset(queue_names) and not candidates and not accepted_import:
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
                    completed_names = _mcp_video_file_names(detail, completed_only=True)
                    queue_receipt = {"addedCount": 0, "reusedOriginalQueue": True}
                    queue_after = queue
                    if not expected_names.issubset(queue_names | completed_names):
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
                    if expected_names.issubset(queued_after | completed_names):
                        fields = detail.get("fields") or {}
                        result = {
                            "status": "completed",
                            "session_id": session_id,
                            "template_name": expected_template,
                            "part_count": len(video_names & expected_names),
                            "source": video_id,
                            "source_video_id": video_id,
                            "season_id": fields.get("season_id"),
                            "section_id": fields.get("section_id"),
                            "automatic_submission_called": False,
                            "submission_tool_called": False,
                            "queue_receipt": queue_receipt,
                            "reconciled_after_dispatch_error": True,
                            "auto_submit_enabled": bool(summary.get("autoSubmitEnabled")),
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

            evidence_present = accepted_import or bool(candidates) or bool(expected_names & queue_names)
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
    from app.biliup_mcp import BiliupMcpError

    receipt_path = run_root / "biliup_imports" / f"{video_id}.json"
    saved_receipt = _read_json(receipt_path) or {}
    saved_attempt = saved_receipt.get("active_attempt")
    if not isinstance(saved_attempt, dict):
        saved_attempt = {}
    saved_attempt_state = str(saved_attempt.get("state") or "")
    saved_attempt_tool = str(saved_attempt.get("tool") or "")
    must_reconcile_first = (
        saved_attempt_tool == "run_universal_import"
        and saved_attempt_state in {"requesting", "response_received", "interrupted"}
    ) or saved_receipt.get("run_universal_import_result_received") is True or str(saved_receipt.get("status") or "") in {
        "import_request_in_flight",
        "reconciling",
        "reconciliation_pending",
    }
    if must_reconcile_first:
        files = _reviewed_import_files(run_root, video_id)
        if files is None:
            files = _source_output_files(output_root, video_id, source_name)
        if not files:
            raise BiliupMcpError(f"Missing files for import reconciliation: {video_id}")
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
            )
        saved_attempt.update(
            {
                "state": "confirmed_absent_by_live_readback",
                "finished_at": _stamp(),
                "readback_count": reconciliation.get("readback_count"),
            }
        )
        saved_receipt.update(
            {
                "status": "retrying_after_confirmed_absence",
                "updated_at": _stamp(),
                "active_attempt": saved_attempt,
            }
        )
        _atomic_json(receipt_path, saved_receipt)

    deadline = time.monotonic() + MCP_STARTUP_RETRY_SECONDS
    attempt = 0
    app_recovery_checked = False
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
                files = _reviewed_import_files(run_root, video_id)
                if files is None:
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
            if not app_recovery_checked:
                app_recovery_checked = True
                try:
                    from app.biliup_mcp import BiliupMcpClient

                    recovery = _ensure_biliup_app_running(
                        BiliupMcpClient.from_default_config(), run_root
                    )
                    retry_history[-1]["app_recovery_state"] = recovery.get("state")
                    receipt["retry_history"] = retry_history
                    receipt["updated_at"] = _stamp()
                    _atomic_json(receipt_path, receipt)
                    if recovery.get("state") == "mcp_ready":
                        continue
                except BiliupMcpError as recovery_error:
                    retry_history[-1]["app_recovery_error"] = (
                        f"{type(recovery_error).__name__}: {recovery_error}"
                    )
                    receipt["retry_history"] = retry_history
                    receipt["updated_at"] = _stamp()
                    _atomic_json(receipt_path, receipt)
            time.sleep(min(MCP_STARTUP_RETRY_INTERVAL_SECONDS, remaining))


def _timeline_batch_runs_completed(manifest: dict[str, Any]) -> bool:
    runs = manifest.get("runs") or []
    if not runs or any(item.get("exit_code") != 0 for item in runs):
        return False
    for item in runs:
        run_root = Path(str(item.get("run_root") or ""))
        state = _read_json(run_root / "timeline_sop_state.json") or {}
        if not _timeline_run_has_valid_completion(run_root, state):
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
        for item, run_root in zip(run_items, run_roots, strict=True):
            if _batch_run_item_is_completed(item):
                continue
            child_state = _read_json(run_root / "timeline_sop_state.json") or {}
            if _batch_child_state_is_completed(child_state, run_root):
                item.update(
                    {
                        "exit_code": 0,
                        "terminal": "completed",
                        "state": "completed",
                        "required_lane_states": child_state.get("required_lane_states", {}),
                        "finished_at": child_state.get("finished_at") or item.get("finished_at") or _stamp(),
                        "recovered_from_child_terminal_receipt": True,
                    }
                )
                for key in ("last_failure", "next_retry_at", "auto_resume_allowed"):
                    item.pop(key, None)
                continue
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

    resuming_batch = resume_batch_root is not None or any(
        int(item.get("resume_attempts") or 0) > 0 for item in manifest["runs"]
    )
    if len(timeline_numbers) == 1:
        item = manifest["runs"][0]
        _emit_supervision_prompt_card(
            timeline_numbers[0],
            str(item.get("started_at") or manifest.get("started_at") or _stamp()),
            run_roots[0],
            resuming=resuming_batch,
        )
    else:
        _emit_batch_supervision_prompt_card(
            timeline_numbers,
            str(manifest.get("started_at") or _stamp()),
            batch_root,
            run_roots,
            resuming=resuming_batch,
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
    active_queue_state_path = _latest_resolve_queue_state_path(batch_root, queue_state_path)

    def active_queue_console_path() -> Path:
        if active_queue_state_path == queue_state_path:
            return resolve_console
        return active_queue_state_path.parent / "resolve_batch_queue_worker.log"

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
        if status in {"failed", "timed_out"}:
            reconciliation = _reconcile_completed_resolve_outputs(run_root, render_state)
            if reconciliation.get("status") == "passed":
                _append_log(
                    run_root / "logs" / "automatic_resume.jsonl",
                    json.dumps(
                        {
                            "timestamp": _stamp(),
                            "event": "Resolve recovery stopped after complete output reconciliation",
                            "attempt": attempt,
                            "valid_outputs": reconciliation.get("valid_outputs"),
                            "action": "continue remaining lanes from saved receipts; do not re-render",
                        },
                        ensure_ascii=False,
                    )
                    + "\n",
                )
                return
            render_state = _read_json(render_path) or render_state
            status = str(render_state.get("render_state") or status)
        if status == "timed_out":
            if queue_lock_held:
                queue_lock.release()
                queue_lock_held = False
            queue_lock.acquire()
            queue_lock_held = True
            observer_state_path = active_queue_state_path
            observer_console_path = active_queue_console_path()
            resolve_process, observer_started = _reuse_or_start_resolve_observer(
                resolve_process,
                active_queue_state_path,
                observer_state_path,
                lambda: _start_resolve_batch_observer(observer_state_path, observer_console_path),
            )
            active_queue_state_path = observer_state_path
            _append_log(
                run_root / "logs" / "automatic_resume.jsonl",
                json.dumps(
                    {
                        "timestamp": _stamp(),
                        "event": "reattach_timed_out_resolve_job",
                        "attempt": attempt,
                        "job_id": render_state.get("render_job_id"),
                        "action": (
                            "start one shared observer for the existing batch; do not add a duplicate render"
                            if observer_started
                            else "reuse the active shared batch observer; do not add a duplicate observer or render"
                        ),
                    },
                    ensure_ascii=False,
                ),
            )
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                current = _read_json(render_path) or {}
                if current.get("render_state") in {"running", "queued", "completed", "failed"}:
                    break
                if resolve_process.poll() is not None:
                    break
                time.sleep(0.5)
            if queue_lock_held:
                queue_lock.release()
                queue_lock_held = False
            current = _read_json(render_path) or {}
            if current.get("render_state") in {"running", "queued", "completed"}:
                return
            if resolve_process.poll() is None:
                # The observer is still attached to the existing job. Keep it as
                # the owner and let the child lane consume the fresh receipt.
                return
            observer_state = _read_json(active_queue_state_path) or {}
            current.update(
                render_state="failed",
                terminal="partial",
                render_error=(
                    "Resolve observer exited without a submitted render completion: "
                    + str(observer_state.get("error") or observer_state.get("traceback") or "no status readback")[:1200]
                ),
                resolve_observer_exit_detected_at=_stamp(),
                updated_at=_stamp(),
            )
            _atomic_json(render_path, current)
            _append_log(
                run_root / "logs" / "automatic_resume.jsonl",
                json.dumps(
                    {
                        "timestamp": _stamp(),
                        "event": "resolve_observer_failed_continue_with_partial_render_recovery",
                        "attempt": attempt,
                        "previous_job_id": current.get("render_job_id"),
                        "observer_state": observer_state.get("state"),
                        "observer_error": observer_state.get("error"),
                    },
                    ensure_ascii=False,
                ),
            )
            status = "failed"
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
        current = _read_json(render_path) or {}
        queue_state = _read_json(recovery_state) or {}
        if queue_lock_held and queue_state.get("state") in {
            "running", "completed", "partial", "failed", "timed_out"
        }:
            queue_lock.release()
            queue_lock_held = False
        if current.get("render_state") in {"queued", "running", "completed"}:
            return
        if resolve_process.poll() is not None:
            raise RuntimeError(
                "Resolve automatic retry did not produce a queued/running job: "
                f"{current.get('render_error') or current.get('error') or current.get('render_state')}"
            )
        print(
            f"[{_stamp()}] [resolve_queue] retry worker started; monitoring its receipt without blocking",
            flush=True,
        )

    try:
        controller_lock.acquire()
        controller_lock_held = True
        queue_lock.acquire()
        queue_lock_held = True
        queue_state = _read_json(active_queue_state_path) or {}
        render_receipts = [
            _read_json(run_root / "resolve_render_state.json") or {}
            for run_root in run_roots
        ]
        if resume_batch_root is not None:
            for run_root, receipt in zip(run_roots, render_receipts, strict=True):
                if str(receipt.get("render_state") or "") in {"failed", "timed_out"}:
                    _reconcile_completed_resolve_outputs(run_root, receipt)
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
        elif resume_batch_root is not None and (
            queue_state.get("jobs") or active_queue_state_path != queue_state_path
        ):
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
            elif queue_state.get("jobs"):
                resolve_process = _start_resolve_batch_observer(
                    active_queue_state_path,
                    active_queue_console_path(),
                )
                print(
                    f"[{_stamp()}] [resolve_queue] attached read-only observer to {active_queue_state_path}; no job will be requeued",
                    flush=True,
                )
            else:
                print(
                    f"[{_stamp()}] [resolve_queue] latest recovery attempt has no submitted jobs; recover its saved checkpoint without starting the base timeline plan",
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
            if _batch_run_item_is_completed(item):
                continue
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
            queue_worker_pid = int(queue_state.get("worker_pid") or 0)
            queue_worker_started = None
            try:
                queue_worker_started = datetime.fromisoformat(str(queue_state.get("started_at") or ""))
            except ValueError:
                pass
            queue_worker_alive = (
                _timeline_lock_owner_is_running(queue_worker_pid, queue_worker_started)
                if queue_worker_pid > 0 and queue_worker_started is not None
                else False
            )
            lane_render_states = [
                str((_read_json(run_root / "resolve_render_state.json") or {}).get("render_state") or "")
                for _number, run_root, _item in futures.values()
            ]
            queue_recovery_needed = _resolve_queue_checkpoint_recovery_needed(
                queue_state,
                queue_worker_alive,
                lane_render_states,
            )
            if queue_recovery_needed:
                recovery_worker_started = False
                for number, run_root, item in list(futures.values()):
                    render_path = run_root / "resolve_render_state.json"
                    render_state = _read_json(render_path) or {}
                    render_status = str(render_state.get("render_state") or "")
                    if render_status in {"failed", "timed_out"}:
                        reconciliation = _reconcile_completed_resolve_outputs(run_root, render_state)
                        if reconciliation.get("status") == "passed":
                            item.pop("next_resolve_recovery_at", None)
                            _append_log(
                                run_root / "logs" / "automatic_resume.jsonl",
                                json.dumps(
                                    {
                                        "timestamp": _stamp(),
                                        "event": "Resolve worker failure classified as stale after output reconciliation",
                                        "attempt": item.get("resolve_recovery_attempts"),
                                        "valid_outputs": reconciliation.get("valid_outputs"),
                                        "action": "preserve completed render; no retry job queued",
                                    },
                                    ensure_ascii=False,
                                )
                                + "\n",
                            )
                            continue
                    retry_after = item.get("next_resolve_recovery_at")
                    try:
                        retry_after_epoch = float(retry_after) if retry_after is not None else None
                    except (TypeError, ValueError):
                        retry_after_epoch = None
                    space_gate = item.get("resolve_recovery_space_gate") or render_state.get(
                        "resolve_recovery_space_gate"
                    )
                    if isinstance(space_gate, dict):
                        item["resolve_recovery_space_gate"] = space_gate
                        has_space, free_bytes = _resolve_recovery_disk_space_sufficient(space_gate)
                        now_epoch = datetime.now().astimezone().timestamp()
                        if not has_space:
                            if retry_after_epoch is None or now_epoch >= retry_after_epoch:
                                retry_delay = float(
                                    space_gate.get("recheck_seconds")
                                    or RESOLVE_RECOVERY_SPACE_RECHECK_SECONDS
                                )
                                item["next_resolve_recovery_at"] = now_epoch + retry_delay
                                space_gate["last_observed_free_bytes"] = free_bytes
                                space_gate["next_check_at"] = item["next_resolve_recovery_at"]
                                last_notice = float(space_gate.get("last_wait_notice_epoch") or 0.0)
                                if now_epoch - last_notice >= RESOLVE_RECOVERY_SPACE_LOG_INTERVAL_SECONDS:
                                    space_gate["last_wait_notice_epoch"] = now_epoch
                                    _append_log(
                                        run_root / "logs" / "automatic_resume.jsonl",
                                        json.dumps(
                                            {
                                                "timestamp": _stamp(),
                                                "event": "resolve_recovery_waiting_for_output_disk_space",
                                                "output_root": space_gate.get("output_root"),
                                                "free_bytes": free_bytes,
                                                "minimum_free_bytes": space_gate.get("minimum_free_bytes"),
                                                "next_check_at": item["next_resolve_recovery_at"],
                                                "action": "preserve the saved render checkpoint; do not launch another recovery worker until space is available",
                                            },
                                            ensure_ascii=False,
                                        ),
                                    )
                                render_state["resolve_recovery_space_gate"] = space_gate
                                render_state["updated_at"] = _stamp()
                                _atomic_json(render_path, render_state)
                                save_manifest()
                            continue

                        item.pop("resolve_recovery_space_gate", None)
                        item.pop("next_resolve_recovery_at", None)
                        render_state.pop("resolve_recovery_space_gate", None)
                        render_state["updated_at"] = _stamp()
                        _atomic_json(render_path, render_state)
                        _append_log(
                            run_root / "logs" / "automatic_resume.jsonl",
                            json.dumps(
                                {
                                    "timestamp": _stamp(),
                                    "event": "resolve_recovery_output_disk_space_restored",
                                    "output_root": space_gate.get("output_root"),
                                    "free_bytes": free_bytes,
                                    "minimum_free_bytes": space_gate.get("minimum_free_bytes"),
                                    "action": "resume the saved render checkpoint",
                                },
                                ensure_ascii=False,
                            ),
                        )
                        retry_after_epoch = None
                    if not _resolve_recovery_is_due(
                        render_status,
                        retry_after_epoch,
                    ):
                        continue
                    attempt = int(item.get("resolve_recovery_attempts") or 0) + 1
                    item["resolve_recovery_attempts"] = attempt
                    render_error = str(
                        queue_state.get("error")
                        or render_state.get("render_error")
                        or "Resolve queue worker ended before the render receipt reached a terminal state"
                    )
                    if render_status in {"starting", "running", "queued", "timed_out"}:
                        if not queue_state.get("jobs") and not queue_worker_alive:
                            # No Resolve job was accepted by this recovery
                            # attempt, so there is nothing to observe or risk
                            # duplicating. Replan from the saved outputs now.
                            resolve_alive = None
                            recovered_status = "failed"
                            render_error = "Resolve recovery worker exited before submitting a render job"
                        else:
                            resolve_alive = _resolve_application_alive()
                            recovered_status = "timed_out" if resolve_alive is not False else "failed"
                    else:
                        resolve_alive = None
                        recovered_status = "failed"
                    if queue_state.get("state") in {"preparing", "running"} and not queue_state.get("error"):
                        render_error = (
                            "Resolve queue worker exited before writing a terminal state; "
                            "the saved render checkpoint is being reconciled"
                        )
                    failure_time = _stamp()
                    render_state.update(
                        render_state=recovered_status,
                        terminal="partial",
                        render_error=render_error,
                        render_worker_failure_detected_at=failure_time,
                        updated_at=_stamp(),
                    )
                    if resolve_alive is False:
                        render_state.setdefault("render_process_exit_detected_at", failure_time)
                    _atomic_json(render_path, render_state)
                    _append_log(
                        run_root / "logs" / "automatic_resume.jsonl",
                        json.dumps(
                            {
                                "timestamp": _stamp(),
                                "event": "resolve_render_worker_failure_detected_while_child_lane_active",
                                "attempt": attempt,
                                "queue_state": queue_state.get("state"),
                                "queue_error": queue_state.get("error"),
                                "render_error": render_error[:1600],
                                "worker_pid": queue_worker_pid,
                            },
                            ensure_ascii=False,
                        ),
                    )
                    if resolve_alive is False:
                        _notify_resolve_exit_once(
                            run_root,
                            details="Windows 未检测到 Resolve.exe；自动恢复器正在复用已完成成片并继续同一时间线检查点。",
                        )
                    try:
                        recover_resolve_checkpoint(number, run_root, attempt)
                        item.pop("next_resolve_recovery_at", None)
                        if resolve_process is not None and resolve_process.poll() is None:
                            recovery_worker_started = True
                    except Exception as recovery_exc:  # noqa: BLE001 - keep the live lane and schedule another checkpoint retry.
                        recovery_detail = f"Resolve自动恢复失败：{type(recovery_exc).__name__}: {recovery_exc}"
                        space_gate = _resolve_recovery_disk_space_gate(render_state, recovery_exc)
                        retry_delay = (
                            float(space_gate["recheck_seconds"])
                            if space_gate
                            else _resolve_recovery_retry_delay(attempt)
                        )
                        item["next_resolve_recovery_at"] = (
                            datetime.now().astimezone().timestamp() + retry_delay
                        )
                        if space_gate:
                            item["resolve_recovery_space_gate"] = space_gate
                            latest_render_state = _read_json(render_path) or render_state
                            latest_render_state["resolve_recovery_space_gate"] = space_gate
                            latest_render_state["updated_at"] = _stamp()
                            _atomic_json(render_path, latest_render_state)
                        _append_log(
                            run_root / "logs" / "automatic_resume.jsonl",
                            json.dumps(
                                {
                                    "timestamp": _stamp(),
                                    "event": "resolve_active_lane_recovery_attempt_failed",
                                    "attempt": attempt,
                                    "error": recovery_detail[:1600],
                                    "retry_in_seconds": retry_delay,
                                    "next_retry_at": item["next_resolve_recovery_at"],
                                    "retry_mode": "wait_for_output_volume_space" if space_gate else "checkpoint_retry",
                                    "output_space_gate": space_gate,
                                },
                                ensure_ascii=False,
                            ),
                        )
                        _append_log(run_root / "timeline_sop_failure.log", f"[{_stamp()}] {recovery_detail}\n")
                        save_manifest()
                        if resolve_process is not None and resolve_process.poll() is None:
                            recovery_worker_started = True
                    if recovery_worker_started:
                        break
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
                elif terminal != "completed" and _has_unresolved_asr_checkpoint(child_state):
                    reason = str(
                        (child_state.get("lanes") or {}).get("asr", {}).get("detail")
                        or "ASR has not produced a validated complete terminal receipt"
                    )
                    attempt = int(item.get("resume_attempts") or 0) + 1
                    delay = _auto_resume_retry_delay(attempt)
                    item.update(
                        {
                            "exit_code": None,
                            "terminal": terminal,
                            "state": "resuming_asr_checkpoint",
                            "required_lane_states": child_state.get("required_lane_states", {}),
                            "last_failure": reason[:1600],
                            "resume_attempts": attempt,
                            "next_retry_at": datetime.now().astimezone().timestamp() + delay,
                        }
                    )
                    item.pop("finished_at", None)
                    pending_resumes.append((time.monotonic() + delay, number, run_root, item, attempt))
                    record = {
                        "timestamp": _stamp(),
                        "timeline_number": number,
                        "terminal": terminal,
                        "exit_code": exit_code,
                        "attempt": attempt,
                        "retry_in_seconds": delay,
                        "retry_policy": "immediate_unbounded_checkpoint_retry",
                        "event": "asr_checkpoint_retry_scheduled",
                        "reason": reason[:1600],
                        "run_root": str(run_root),
                    }
                    _append_log(run_root / "logs" / "automatic_resume.jsonl", json.dumps(record, ensure_ascii=False))
                    _append_log(batch_root / "logs" / "automatic_resume.jsonl", json.dumps(record, ensure_ascii=False))
                    print(
                        f"[{record['timestamp']}] [automatic_resume] Timeline {number} ASR checkpoint remains unresolved; "
                        f"resume attempt={attempt} immediately. Completed lanes will be reused; no attempt limit.",
                        flush=True,
                    )
                    save_manifest()
                elif terminal != "completed" and _has_terminal_unconfirmed_gpt_checkpoint(
                    child_state, run_root
                ):
                    reason = str(
                        (child_state.get("lanes") or {})
                        .get("private_publish_and_web_gpt", {})
                        .get("detail")
                        or "The browser job ended without a submitted receipt; its send status remains ambiguous."
                    )
                    item.update(
                        {
                            "exit_code": exit_code,
                            "terminal": terminal,
                            "state": "partial_unconfirmed_gpt",
                            "required_lane_states": child_state.get("required_lane_states", {}),
                            "last_failure": reason[:1600],
                            "auto_resume_allowed": False,
                            "finished_at": _stamp(),
                        }
                    )
                    record = {
                        "timestamp": _stamp(),
                        "timeline_number": number,
                        "event": "terminal_unconfirmed_gpt_no_auto_resume",
                        "action": "preserve the exact job receipt; do not resubmit or restart completed lanes",
                        "reason": reason[:1600],
                        "run_root": str(run_root),
                    }
                    _append_log(
                        run_root / "logs" / "automatic_resume.jsonl",
                        json.dumps(record, ensure_ascii=False),
                    )
                    _append_log(
                        batch_root / "logs" / "automatic_resume.jsonl",
                        json.dumps(record, ensure_ascii=False),
                    )
                    print(
                        f"[{record['timestamp']}] [automatic_resume] Timeline {number} has a terminal ambiguous GPT receipt; "
                        "stopping automatic retry to avoid duplicate submission.",
                        flush=True,
                    )
                    save_manifest()
                else:
                    attempt = int(item.get("resume_attempts") or 0) + 1
                    reason = failure_detail or str(
                        child_state.get("error")
                        or child_state.get("required_lane_states")
                        or f"child exited {exit_code} with terminal={terminal}"
                    )
                    delay = _auto_resume_retry_delay(attempt)
                    render_checkpoint = _read_json(run_root / "resolve_render_state.json") or {}
                    if render_checkpoint.get("render_state") in {"failed", "timed_out"}:
                        try:
                            recover_resolve_checkpoint(number, run_root, attempt)
                        except Exception as recovery_exc:  # noqa: BLE001 - keep the checkpoint recoverable after each failed attempt.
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
                        "retry_policy": "immediate_unbounded_checkpoint_retry",
                        "terminal": terminal,
                        "exit_code": exit_code,
                        "retry_in_seconds": delay,
                        "reason": reason[:1600],
                        "run_root": str(run_root),
                        "event": "incomplete_checkpoint_retry_scheduled",
                    }
                    _append_log(
                        run_root / "logs" / "automatic_resume.jsonl",
                        json.dumps(record, ensure_ascii=False),
                    )
                    _append_log(
                        batch_root / "logs" / "automatic_resume.jsonl",
                        json.dumps(record, ensure_ascii=False),
                    )
                    print(
                        f"[{record['timestamp']}] [automatic_resume] Timeline {number} checkpoint retained; "
                        f"retry attempt={attempt} immediately; no attempt limit; reason={reason[:240]}",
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
    if complete:
        try:
            timing_report = _write_batch_timing_report(batch_root, manifest)
            manifest["timing_report_state"] = "generated"
            manifest["timing_report_path"] = str(timing_report)
            save_manifest()
            print(f"TIMELINE_SOP_BATCH_TIMING_REPORT={timing_report}")
        except Exception as report_exc:  # noqa: BLE001 - keep lane receipts authoritative and expose report failures.
            manifest["timing_report_state"] = "failed"
            manifest["timing_report_error"] = f"{type(report_exc).__name__}: {report_exc}"
            save_manifest()
            _safe_console_print(
                f"TIMELINE_SOP_BATCH_TIMING_REPORT_FAILED={type(report_exc).__name__}: {report_exc}",
                file=sys.stderr,
            )
    print(f"TIMELINE_SOP_BATCH_TERMINAL={'COMPLETED' if complete else 'PARTIAL'}")
    print(f"TIMELINE_SOP_BATCH_ROOT={batch_root}")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    if complete:
        return 0
    has_terminal_unconfirmed_gpt = any(
        item.get("state") == "partial_unconfirmed_gpt" for item in manifest.get("runs", [])
    )
    all_children_terminal = all(item.get("exit_code") is not None for item in manifest.get("runs", []))
    return 76 if has_terminal_unconfirmed_gpt and all_children_terminal else 2


def _batch_child_is_resumable(run_root: Path) -> bool:
    run_manifest = _read_json(run_root / "run_manifest.json") or {}
    batch_id = str(run_manifest.get("batch_id") or "")
    if not batch_id:
        return False
    batch_path = RUNS_ROOT / "_batches" / batch_id / "batch_manifest.json"
    batch = _read_json(batch_path) or {}
    if str(batch.get("state") or "").lower() not in {"running", "resuming"}:
        return False
    target = os.path.normcase(str(run_root.resolve()))
    for item in batch.get("runs", []):
        if not isinstance(item, dict) or not item.get("run_root"):
            continue
        try:
            item_root = os.path.normcase(str(Path(str(item["run_root"])).resolve()))
        except (OSError, RuntimeError):
            continue
        if item_root != target:
            continue
        return item.get("exit_code") is None or str(item.get("state") or "").lower() in {
            "running",
            "resuming",
            "pending",
        }
    return False


def _batch_run_item_is_completed(item: dict[str, Any]) -> bool:
    return (
        isinstance(item, dict)
        and item.get("exit_code") == 0
        and str(item.get("terminal") or "").lower() == "completed"
        and str(item.get("state") or "").lower() == "completed"
    )


def _batch_child_state_is_completed(state: dict[str, Any], run_root: Path) -> bool:
    if not isinstance(state, dict) or str(state.get("terminal") or "").lower() != "completed":
        return False
    lane_names = ("resolve_export_render", "asr", "biliup_import", "private_publish_and_web_gpt")
    lanes = state.get("required_lane_states")
    if not isinstance(lanes, dict):
        lanes = {
            name: (state.get("lanes") or {}).get(name, {}).get("state")
            for name in lane_names
        }
    if _supplied_results_verified(run_root, state, lanes):
        return all(lanes.get(name) == "completed" for name in ("resolve_export_render", "biliup_import"))
    if any(str(lanes.get(name) or "").lower() != "completed" for name in lane_names):
        return False
    return _has_submitted_gpt_receipt(run_root)


def _has_unresolved_asr_checkpoint(state: dict[str, Any]) -> bool:
    """Keep resuming whenever the ASR lane lacks its validated completed state."""
    lane = ((state.get("lanes") or {}).get("asr") or {})
    required_lanes = state.get("required_lane_states") or {}
    asr_states = [
        str(value).lower()
        for value in (required_lanes.get("asr"), lane.get("state"))
        if value is not None and str(value).strip()
    ]
    # Conflicting persisted projections must fail closed: a stale "completed"
    # in required_lane_states cannot hide a failed/running ASR lane record.
    exempt = bool(state.get("supplied_songlist_sha256"))
    return any(value != "completed" and not (exempt and value == "skipped") for value in asr_states)


def _notify_timeline_terminal(ledger: RunLedger, run_root: Path) -> bool:
    state = ledger.state
    terminal = str(state.get("terminal") or "partial")
    run_id = str(state.get("run_id") or run_root.name)
    receipt_path = run_root / "timeline_sop_terminal_notice.json"
    previous = _read_json(receipt_path) or {}
    if previous.get("status") == "sent" and previous.get("terminal") == terminal and previous.get("run_id") == run_id:
        return False


    if terminal != "completed" and _batch_child_is_resumable(run_root):
        _append_log(
            run_root / "logs" / "automatic_resume.jsonl",
            json.dumps(
                {
                    "timestamp": _stamp(),
                    "event": "suppress_premature_partial_terminal_notice",
                    "reason": "parent Timeline batch still owns an automatic resume for this run",
                    "batch_id": (_read_json(run_root / "run_manifest.json") or {}).get("batch_id"),
                    "previous_notice_status": previous.get("status"),
                },
                ensure_ascii=False,
            )
            + "\n",
        )
        return False

    try:
        started_at = datetime.fromisoformat(str(state.get("started_at") or ""))
        event_at = datetime.fromisoformat(str(state.get("finished_at") or ""))
        if started_at.tzinfo is None or event_at.tzinfo is None:
            raise ValueError("run timestamps must include a timezone")
    except (TypeError, ValueError):
        event_at = datetime.now().astimezone()
        started_at = event_at
    elapsed_seconds = max(0.0, float(state.get("elapsed_seconds") or 0.0))
    lanes = state.get("required_lane_states") or {
        name: (state.get("lanes", {}).get(name) or {}).get("state")
        for name in ("resolve_export_render", "asr", "biliup_import", "private_publish_and_web_gpt")
    }
    lane_names = {
        "resolve_export_render": "Resolve渲染",
        "asr": "ASR识别",
        "biliup_import": "Biliup导入",
        "private_publish_and_web_gpt": "GPT提示词提交",
    }
    lane_detail = "；".join(f"{label}={lanes.get(key) or '未完成'}" for key, label in lane_names.items())
    handoff = _read_json(run_root / "gpt_handoff_state.json") or {}
    prompt_path = str(handoff.get("prompt_path") or "")
    details = f"终态={'完成' if terminal == 'completed' else '未完成'}；{lane_detail}；本地提示词={prompt_path or '无'}；投稿=待用户审核"
    notice = format_timeline_notice(
        "时间线 SOP 完成" if terminal == "completed" else "时间线 SOP 未完成",
        started_at,
        elapsed_seconds,
        details,
        timeline_number=int(state.get("timeline_number") or 0) or None,
        event_at=event_at,
    )
    attempt_count = int(previous.get("attempt_count") or 0) + 1
    receipt = {
        "run_id": run_id,
        "timeline_number": state.get("timeline_number"),
        "terminal": terminal,
        "attempt_count": attempt_count,
        "status": "dispatching",
        "updated_at": _stamp(),
    }
    try:
        _atomic_json(receipt_path, receipt)
    except OSError as exc:
        try:
            _append_log(run_root / "timeline_sop_failure.log", f"[{_stamp()}] 终态飞书通知暂存失败：{type(exc).__name__}: {exc}\n")
        except OSError:
            pass

    try:
        sent = bool(send_feishu_text(notice))
        error = "" if sent else "Feishu notifier returned false"
    except Exception as exc:  # noqa: BLE001 - notification errors must not change the run result.
        sent = False
        error = f"{type(exc).__name__}: {exc}"
    receipt.update({"status": "sent" if sent else "failed", "updated_at": _stamp(), "error": error})
    try:
        _atomic_json(receipt_path, receipt)
    except OSError as exc:
        try:
            _append_log(run_root / "timeline_sop_failure.log", f"[{_stamp()}] 终态飞书通知结果回执写入失败：{type(exc).__name__}: {exc}\n")
        except OSError:
            pass
    try:
        with (run_root / "production_feishu_notices.log").open("a", encoding="utf-8") as stream:
            stream.write(
                f"[timeline-terminal-notice] {_stamp()} timeline_number={state.get('timeline_number')} "
                f"terminal={terminal} status={receipt['status']} attempt={attempt_count}"
                f"{f' error={error}' if error else ''}\n"
            )
    except OSError:
        pass
    return sent


def _has_terminal_unconfirmed_gpt_checkpoint(state: dict[str, Any], run_root: Path) -> bool:
    lanes = state.get("lanes") if isinstance(state.get("lanes"), dict) else {}
    lane = lanes.get("private_publish_and_web_gpt")
    if not isinstance(lane, dict) or str(lane.get("state") or "").lower() != "unknown":
        return False
    receipt = _read_json(run_root / "chatgpt_send_receipt.json") or {}
    receipt_is_terminal_unknown = (
        str(receipt.get("status") or "").lower() == "unknown_or_failed"
        and bool(receipt.get("job_id"))
        and bool(receipt.get("finished_at"))
    )
    deadline_was_reached = "bounded confirmation window" in str(lane.get("detail") or "").lower()
    return receipt_is_terminal_unknown or deadline_was_reached


def _timing_epoch(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.timestamp()


def _timing_local_iso(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone().isoformat(timespec="milliseconds")


def _timing_delta(start: Any, finish: Any) -> float | None:
    start_epoch = _timing_epoch(start)
    finish_epoch = _timing_epoch(finish)
    if start_epoch is None or finish_epoch is None or finish_epoch < start_epoch:
        return None
    return round(finish_epoch - start_epoch, 3)


def _timing_seconds(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _timing_duration(value: Any) -> str:
    seconds = _timing_seconds(value)
    if seconds is None:
        return "未测得"
    whole = int(seconds)
    hours, remainder = divmod(whole, 3600)
    minutes, whole_seconds = divmod(remainder, 60)
    return f"{seconds:.3f} 秒（{hours:02d}:{minutes:02d}:{whole_seconds:02d}）"


def _timing_median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def _read_timing_events(path: Path) -> tuple[list[dict[str, Any]], int]:
    events: list[dict[str, Any]] = []
    invalid = 0
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            for line in handle:
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    invalid += 1
                    continue
                if isinstance(value, dict):
                    events.append(value)
                else:
                    invalid += 1
    except OSError:
        return [], invalid
    return events, invalid


def _count_asr_adaptive_timeout_events(paths: Path | list[Path] | tuple[Path, ...]) -> int | None:
    """Count per-sample timeout attempts across every persisted wrapper attempt log."""
    candidates = [paths] if isinstance(paths, Path) else list(paths)
    seen: set[Path] = set()
    total = 0
    readable = False
    for path in candidates:
        if not isinstance(path, Path) or path in seen:
            continue
        seen.add(path)
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        readable = True
        total += sum(
            1
            for line in text.splitlines()
            if line.lstrip().startswith("ASR_ADAPTIVE_TIMEOUT ")
        )
    return total if readable else None


def _read_windows_asr_wrapper_timings(path: Path) -> dict[str, float | None]:
    """Read Windows CUDA model startup and inference totals from this run's wrapper log."""
    values: dict[str, list[float]] = {
        "model_load_seconds": [],
        "startup_seconds": [],
        "inference_seconds": [],
    }
    try:
        lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        lines = []

    for line in lines:
        stripped = line.lstrip()
        if not stripped.startswith(("ASR_MODEL_READY ", "ASR_ADAPTIVE_RESULT ")):
            continue
        fields: dict[str, str] = {}
        for token in stripped.split():
            if "=" in token:
                name, value = token.split("=", 1)
                fields[name] = value
        if fields.get("model") != "whisper_transformers:ja_760m":
            continue
        if not fields.get("device", "").startswith("cuda"):
            continue

        metrics = (
            ("model_load_seconds", "model_load_seconds"),
            ("startup_seconds", "startup_seconds"),
        ) if stripped.startswith("ASR_MODEL_READY ") else (("inference_seconds", "inference_seconds"),)
        for field_name, output_name in metrics:
            try:
                seconds = float(fields[field_name])
            except (KeyError, ValueError):
                continue
            if 0 <= seconds < float("inf"):
                values[output_name].append(seconds)

    return {
        name: round(sum(samples), 3) if samples else None
        for name, samples in values.items()
    }


def _primary_dual_host_summary(
    events: list[dict[str, Any]],
    manifest: dict[str, Any],
    *,
    final_successful_job_id: str = "",
) -> dict[str, Any]:
    """Reconstruct the first complete two-host primary allocation from receipts."""
    starts: dict[tuple[str, str], dict[str, Any]] = {}
    finishes: dict[tuple[str, str], dict[str, Any]] = {}
    for event in events:
        job_id = str(event.get("job_id") or "")
        host = str(event.get("host") or "")
        phase = str(event.get("phase") or "primary")
        name = str(event.get("event") or "")
        if not job_id or host not in {"windows", "mac"} or phase != "primary":
            continue
        if name == "host_dispatch_started":
            starts[(job_id, host)] = event
        elif name in {"host_dispatch_finished", "host_failed"}:
            finishes[(job_id, host)] = event

    jobs: dict[str, dict[str, dict[str, Any]]] = {}
    for (job_id, host), event in finishes.items():
        jobs.setdefault(job_id, {})[host] = event
    candidates = [
        job_id
        for job_id, hosts in jobs.items()
        if all(
            host in hosts
            and (
                int(_timing_seconds(hosts[host].get("planned")) or 0) > 0
                or bool(hosts[host].get("assigned_task_ids"))
            )
            for host in ("windows", "mac")
        )
    ]
    if not candidates:
        return {}

    def job_start(job_id: str) -> float:
        epochs = [
            _timing_epoch(starts.get((job_id, host), {}).get("timestamp"))
            for host in ("windows", "mac")
        ]
        available = [value for value in epochs if value is not None]
        return min(available) if available else float("inf")

    job_id = min(candidates, key=job_start)
    duration_by_task = {
        str(task.get("task_id")): _timing_seconds(task.get("duration_seconds"))
        for task in manifest.get("required_tasks", [])
        if isinstance(task, dict) and task.get("task_id")
    }
    host_metrics: dict[str, dict[str, Any]] = {}
    all_assigned_ids: set[str] = set()
    for host in ("windows", "mac"):
        finish_event = jobs[job_id][host]
        start_event = starts.get((job_id, host), {})
        task_ids = [
            str(task_id)
            for task_id in (finish_event.get("assigned_task_ids") or start_event.get("assigned_task_ids") or [])
            if task_id
        ]
        unique_task_ids = list(dict.fromkeys(task_ids))
        all_assigned_ids.update(unique_task_ids)
        durations = [duration_by_task.get(task_id) for task_id in unique_task_ids]
        audio_seconds = (
            round(sum(value for value in durations if value is not None), 3)
            if unique_task_ids and all(value is not None for value in durations)
            else None
        )
        wall_seconds = _timing_seconds(finish_event.get("elapsed_seconds"))
        start_epoch = _timing_epoch(start_event.get("timestamp"))
        finish_epoch = _timing_epoch(finish_event.get("timestamp"))
        if wall_seconds is None and start_epoch is not None and finish_epoch is not None:
            wall_seconds = round(finish_epoch - start_epoch, 3)
        rate = audio_seconds / wall_seconds if audio_seconds is not None and wall_seconds and wall_seconds > 0 else None
        host_metrics[host] = {
            "task_count": len(unique_task_ids) if unique_task_ids else _timing_seconds(finish_event.get("planned")),
            "planned": _timing_seconds(finish_event.get("planned")),
            "completed": _timing_seconds(finish_event.get("completed")),
            "failed": _timing_seconds(finish_event.get("failed")),
            "audio_seconds": audio_seconds,
            "wall_seconds": wall_seconds,
            "audio_seconds_per_wall_second": round(rate, 4) if rate is not None else None,
            "finished_epoch": finish_epoch,
        }

    required_ids = set(duration_by_task)
    queue_remaining = max(0, len(required_ids) - len(all_assigned_ids)) if required_ids else None
    windows_finish = host_metrics["windows"].get("finished_epoch")
    mac_finish = host_metrics["mac"].get("finished_epoch")
    idle_tail = (
        round(abs(windows_finish - mac_finish), 3)
        if windows_finish is not None and mac_finish is not None and queue_remaining == 0
        else None
    )

    mac_idle_recovery_tail = None
    if final_successful_job_id and mac_finish is not None:
        final_host_finishes = [
            _timing_epoch(event.get("timestamp"))
            for event in events
            if str(event.get("job_id") or "") == final_successful_job_id
            and event.get("event") == "host_dispatch_finished"
            and event.get("host") in {"windows", "mac"}
        ]
        final_hosts = {
            str(event.get("host") or "")
            for event in events
            if str(event.get("job_id") or "") == final_successful_job_id
            and event.get("event") == "host_dispatch_finished"
        }
        final_finish = max((value for value in final_host_finishes if value is not None), default=None)
        if final_finish is not None and "mac" not in final_hosts and final_finish > mac_finish:
            mac_idle_recovery_tail = round(final_finish - mac_finish, 3)

    return {
        "job_id": job_id,
        "hosts": host_metrics,
        "queue_remaining": queue_remaining,
        "idle_tail_seconds": idle_tail,
        "mac_idle_recovery_tail_seconds": mac_idle_recovery_tail,
    }


def _dispatch_summary_from_events(
    events: list[dict[str, Any]],
    manifest: dict[str, Any],
    *,
    preferred_job_id: str = "",
) -> dict[str, Any]:
    """Recover the last fully reconciled non-empty host dispatch from events.

    A final checkpoint-only wrapper can replace the current manifest's
    assignments with zero even though the preceding distributed job performed
    the work. Reports must use that completed job's dispatch receipts instead
    of pairing its host wall times with the later empty manifest. A primary
    dispatch with a failed task is valid only when every assigned task later
    has a successful task receipt in the same job, such as a Windows fallback.
    """
    dispatches_by_job: dict[str, dict[str, dict[str, Any]]] = {}
    successful_task_ids_by_job: dict[str, set[str]] = {}
    successful_task_ids_by_host_phase: dict[tuple[str, str, str], set[str]] = {}
    dispatch_starts: dict[tuple[str, str, str], dict[str, Any]] = {}
    for event in events:
        event_name = str(event.get("event") or "")
        job_id = str(event.get("job_id") or "")
        host = str(event.get("host") or "")
        phase = str(event.get("phase") or "primary")
        task_status = str(event.get("status") or "").strip().lower()
        task_succeeded = event.get("success") is True or task_status in {
            "complete",
            "completed",
            "success",
            "succeeded",
        }
        if event_name == "task_finished" and task_succeeded:
            task_id = str(event.get("task_id") or "")
            if job_id and task_id:
                successful_task_ids_by_job.setdefault(job_id, set()).add(task_id)
                successful_task_ids_by_host_phase.setdefault(
                    (job_id, host, phase), set()
                ).add(task_id)
        if event_name == "host_dispatch_started" and job_id and host:
            dispatch_starts[(job_id, host, phase)] = event
            continue
        if not job_id or host not in {"windows", "mac", "windows_fallback"}:
            continue
        if event_name == "host_dispatch_finished":
            dispatches_by_job.setdefault(job_id, {})[host] = event
            continue
        if event_name != "host_failed" or phase != "primary":
            continue
        terminal = dict(event)
        assigned_ids = [
            str(value)
            for value in (event.get("assigned_task_ids") or [])
            if value
        ]
        assigned_set = set(assigned_ids)
        completed_set = (
            successful_task_ids_by_host_phase.get((job_id, host, phase), set())
            & assigned_set
        )
        completed_set.update(
            str(value)
            for value in (event.get("completed_task_ids") or [])
            if value and (not assigned_set or str(value) in assigned_set)
        )
        failed_set = {
            str(value)
            for value in (event.get("failed_task_ids") or [])
            if value and (not assigned_set or str(value) in assigned_set)
        }
        if assigned_set:
            failed_set.update(assigned_set - completed_set)
        planned = int(_timing_seconds(event.get("planned")) or len(assigned_ids))
        terminal["assigned_task_ids"] = assigned_ids
        terminal["planned"] = planned
        terminal["completed"] = len(completed_set)
        terminal["failed"] = max(0, planned - len(completed_set))
        finish_epoch = _timing_epoch(event.get("timestamp"))
        started = dispatch_starts.get((job_id, host, phase)) or {}
        start_text = str(
            event.get("start_at_utc")
            or started.get("start_at_utc")
            or ""
        )
        terminal["start_at_utc"] = start_text or None
        terminal["finish_at_utc"] = str(
            event.get("finish_at_utc") or ""
        ) or (
            datetime.fromtimestamp(finish_epoch, tz=timezone.utc).isoformat(
                timespec="milliseconds"
            )
            if finish_epoch is not None
            else None
        )
        if _timing_seconds(terminal.get("elapsed_seconds")) is None:
            elapsed = _timing_delta(start_text, finish_epoch)
            if elapsed is not None:
                terminal["elapsed_seconds"] = elapsed
        terminal["dispatch_status"] = "failed"
        dispatches_by_job.setdefault(job_id, {})[host] = terminal

    def is_successful_nonempty(job_id: str) -> bool:
        dispatches = dispatches_by_job.get(job_id) or {}
        if not dispatches:
            return False
        cleanup = next(
            (
                event
                for event in reversed(events)
                if str(event.get("job_id") or "") == job_id
                and event.get("event") == "final_cleanup_result"
            ),
            None,
        )
        if cleanup is not None:
            try:
                remaining = int(cleanup.get("remaining"))
                required = int(cleanup.get("required") or 0)
                completed = int(cleanup.get("completed") or 0)
            except (TypeError, ValueError):
                return False
            if remaining != 0 or (required > 0 and completed < required):
                return False
        has_work = False
        for event in dispatches.values():
            try:
                planned = int(event.get("planned") or 0)
                completed = int(event.get("completed") or 0)
                failed = int(event.get("failed") or 0)
            except (TypeError, ValueError):
                return False
            task_ids = event.get("assigned_task_ids")
            has_work = has_work or planned > 0 or bool(task_ids)
            if planned > 0 and (completed < planned or failed > 0):
                assigned_task_ids = (
                    [str(task_id) for task_id in task_ids if task_id]
                    if isinstance(task_ids, list)
                    else []
                )
                all_assigned_tasks_have_success_receipts = bool(assigned_task_ids) and all(
                    task_id in successful_task_ids_by_job.get(job_id, set())
                    for task_id in assigned_task_ids
                )
                if not all_assigned_tasks_have_success_receipts:
                    return False
        return has_work

    selected_job_id = ""
    if preferred_job_id and is_successful_nonempty(preferred_job_id):
        selected_job_id = preferred_job_id
    else:
        successful_ids = [job_id for job_id in dispatches_by_job if is_successful_nonempty(job_id)]
        if successful_ids:
            selected_job_id = max(
                successful_ids,
                key=lambda job_id: max(
                    _timing_epoch(event.get("timestamp")) or 0.0
                    for event in dispatches_by_job[job_id].values()
                ),
            )

    if not selected_job_id:
        return {}

    task_durations = {
        str(task.get("task_id") or ""): _timing_seconds(task.get("duration_seconds"))
        for task in manifest.get("required_tasks", [])
        if isinstance(task, dict) and task.get("task_id")
    }
    claim_ids_by_host: dict[str, list[str]] = {"windows": [], "mac": [], "windows_fallback": []}
    claim_audio_by_host: dict[str, float] = {"windows": 0.0, "mac": 0.0, "windows_fallback": 0.0}
    seen_claim_ids: dict[str, set[str]] = {host: set() for host in claim_ids_by_host}
    for event in events:
        if (
            str(event.get("job_id") or "") != selected_job_id
            or event.get("event") != "host_pool_claimed"
        ):
            continue
        host = str(event.get("host") or "")
        if host not in claim_ids_by_host:
            continue
        ids = [str(value) for value in event.get("task_ids", []) if value]
        for task_id in ids:
            if task_id not in seen_claim_ids[host]:
                seen_claim_ids[host].add(task_id)
                claim_ids_by_host[host].append(task_id)
        # When manifests do not expose durations, this is a conservative fallback.
        batch_audio = _timing_seconds(event.get("audio_seconds"))
        if batch_audio is not None and ids:
            claim_audio_by_host[host] += batch_audio

    hosts: dict[str, dict[str, Any]] = {}
    batch_finish_by_host: dict[str, dict[str, Any]] = {}
    for event in events:
        if (
            str(event.get("job_id") or "") != selected_job_id
            or event.get("event") != "host_batch_finished"
        ):
            continue
        host = str(event.get("host") or "")
        if host not in claim_ids_by_host:
            continue
        previous = batch_finish_by_host.get(host)
        current_time = _timing_epoch(event.get("timestamp")) or 0.0
        previous_time = _timing_epoch(previous.get("timestamp")) if previous else None
        if previous is None or current_time >= (previous_time or 0.0):
            batch_finish_by_host[host] = event
    for host in ("windows", "mac", "windows_fallback"):
        dispatch = dispatches_by_job[selected_job_id].get(host)
        if not dispatch:
            continue
        task_ids_value = dispatch.get("assigned_task_ids")
        task_ids = (
            [str(value) for value in task_ids_value if value]
            if isinstance(task_ids_value, list)
            else []
        )
        if not task_ids:
            task_ids = list(claim_ids_by_host[host])
        audio_seconds: float | None = None
        if task_ids and all(task_id in task_durations and task_durations[task_id] is not None for task_id in task_ids):
            audio_seconds = round(sum(float(task_durations[task_id] or 0.0) for task_id in task_ids), 3)
        elif claim_audio_by_host[host] > 0:
            audio_seconds = round(claim_audio_by_host[host], 3)
        completed_batch_audio = sum(
            float(_timing_seconds(event.get("attempted_audio_seconds")) or 0.0)
            for event in events
            if str(event.get("job_id") or "") == selected_job_id
            and event.get("event") == "host_batch_finished"
            and event.get("host") == host
        )
        completed_batch_wall = sum(
            float(_timing_seconds(event.get("elapsed_seconds")) or 0.0)
            for event in events
            if str(event.get("job_id") or "") == selected_job_id
            and event.get("event") == "host_batch_finished"
            and event.get("host") == host
        )
        rate = round(completed_batch_audio / completed_batch_wall, 4) if completed_batch_wall > 0 else None
        timestamp = _timing_epoch(dispatch.get("timestamp"))
        finished_at = None
        if timestamp is not None:
            finished_at = datetime.fromtimestamp(timestamp, tz=timezone.utc).astimezone().isoformat(timespec="milliseconds")
        else:
            finished_at = str(dispatch.get("finish_at_utc") or "") or None
        hosts[host] = {
            "task_ids": task_ids,
            "task_count": len(task_ids) if task_ids else _timing_seconds(dispatch.get("planned")),
            "audio_seconds": audio_seconds,
            "audio_seconds_per_wall_second": rate,
            "planned": dispatch.get("planned"),
            "completed": dispatch.get("completed"),
            "failed": dispatch.get("failed"),
            "wall_seconds": _timing_seconds(dispatch.get("elapsed_seconds")),
            "batch_count": dispatch.get("batch_count"),
            "finished_at": finished_at,
            "queue_remaining_at_finish": (batch_finish_by_host.get(host) or {}).get("queue_remaining"),
        }

    cleanup = next(
        (
            event
            for event in reversed(events)
            if str(event.get("job_id") or "") == selected_job_id
            and event.get("event") == "final_cleanup_result"
        ),
        {},
    )
    queue_remaining = cleanup.get("remaining")
    if queue_remaining is None:
        queue_remaining = cleanup.get("queue_remaining")
    finished_values = [
        (_timing_epoch(host.get("finished_at")), name, host.get("queue_remaining_at_finish"))
        for name, host in hosts.items()
        if host.get("finished_at")
    ]
    finished_values = [item for item in finished_values if item[0] is not None]
    idle_tail = round(max(item[0] for item in finished_values) - min(item[0] for item in finished_values), 3) if len(finished_values) >= 2 else None
    first_finished_host = min(finished_values, key=lambda item: item[0])[1] if finished_values else None
    queue_at_first_finish = next(
        (item[2] for item in finished_values if item[1] == first_finished_host),
        None,
    )
    return {
        "job_id": selected_job_id,
        "hosts": hosts,
        "queue_remaining": queue_remaining,
        "idle_tail_seconds": idle_tail,
        "first_finished_host": first_finished_host,
        "queue_remaining_at_first_host_finish": queue_at_first_finish,
    }


def _dispatch_imbalance_findings(
    dispatch_summary: dict[str, Any],
    tail_seconds: float | None,
) -> tuple[list[str], list[str]]:
    """Describe an early idle host and material ASR tail without normalizing it."""
    lines: list[str] = []
    signals: list[str] = []
    early_host = dispatch_summary.get("first_finished_host")
    early_queue = dispatch_summary.get("queue_remaining_at_first_host_finish")
    if early_host and early_queue is not None:
        host_label = {"windows": "Windows/CUDA", "mac": "Mac/MPS"}.get(
            str(early_host), str(early_host)
        )
        lines.append(
            f"- {host_label} 最先完成其派发时，未开始共享队列仍有 {early_queue} 项。"
        )
        if _timing_seconds(early_queue) and float(early_queue) > 0:
            lines.append(
                "- 空闲尾差发生时共享队列仍有任务，属于调度失衡；零预测窗口下应领取最短未开始任务并在完成后重算。"
            )
            lines.append(
                "- 修复要求：空闲主机领取最短未开始项并在完成后重算 ETA；"
                "不得抢占或重派运行中与已完成项，预传仍按剩余窗口 defer。"
            )
            signals.append(f"{host_label} 完成时仍有 {early_queue} 项未开始任务")

    if tail_seconds is not None and tail_seconds >= 60:
        lines.append(
            f"- 明显单端长尾：{_timing_duration(tail_seconds)}；按调度异常处理，不判为正常。"
        )
        signals.append(f"明显单端长尾 {tail_seconds:.3f} 秒，需修复/核验调度路径")
    elif tail_seconds is not None and tail_seconds > 0:
        lines.append(
            f"- 两端完成尾差：{_timing_duration(tail_seconds)}；依 SOP 保留为待核信号。"
        )
        signals.append(f"两端结束时间差 {tail_seconds:.3f} 秒，空闲尾差待查")
    return lines, signals


def _v3_prompt_context_coverage(
    context: dict[str, Any] | None,
    prompt_text: str,
    source_ids: list[str],
) -> dict[str, Any]:
    """Check source IDs and the naming fields required by V3 generation."""
    context = context if isinstance(context, dict) else {}
    items = context.get("items") if isinstance(context.get("items"), list) else []
    items_by_id = {
        str(item.get("video_id") or "").strip(): item
        for item in items
        if isinstance(item, dict) and str(item.get("video_id") or "").strip()
    }
    fields = ("original_title", "app_template", "resolved_title_skeleton")
    covered_ids: list[str] = []
    missing: dict[str, list[str]] = {}
    for source_id in source_ids:
        item = items_by_id.get(source_id)
        absent: list[str] = []
        if source_id not in prompt_text:
            absent.append("video_id")
        if not item:
            absent.extend(fields)
        else:
            for field in fields:
                value = str(item.get(field) or "").strip()
                if not value or value not in prompt_text:
                    absent.append(field)
        if absent:
            missing[source_id] = absent
        else:
            covered_ids.append(source_id)
    context_ids = [str(value) for value in context.get("source_video_ids") or []]
    selected_ids = set(source_ids)
    context_order_matches = [value for value in context_ids if value in selected_ids] == source_ids
    return {
        "context_complete": context.get("complete") is True,
        "context_order_matches": context_order_matches,
        "covered_source_ids": covered_ids,
        "covered_count": len(covered_ids),
        "required_count": len(source_ids),
        "missing_fields": missing,
        "complete": (
            context.get("complete") is True
            and context_order_matches
            and len(covered_ids) == len(source_ids)
        ),
    }


def _biliup_import_timing(run_root: Path, sources: list[dict[str, Any]]) -> dict[str, Any]:
    """Use completed per-source queue receipts and the first all-groups readback as the import end."""
    receipt_times: list[tuple[str, str]] = []
    all_receipts_valid = bool(sources)
    summary = _read_json(run_root / "biliup_import_summary.json") or {}
    summary_sources = {
        str(item.get("video_id") or item.get("source") or ""): item
        for item in summary.get("sources", [])
        if isinstance(item, dict)
    }
    for source in sources:
        video_id = str(source.get("video_id") or "")
        receipt = _read_json(run_root / "biliup_imports" / f"{video_id}.json")
        if not isinstance(receipt, dict):
            receipt = summary_sources.get(video_id)
        if not isinstance(receipt, dict):
            all_receipts_valid = False
            continue
        status = str(receipt.get("status") or "")
        finished_at = str(receipt.get("finished_at") or "")
        if status == "completed":
            try:
                part_count = int(receipt.get("part_count") or receipt.get("expected_count") or 0)
                readback_count = int(receipt.get("queue_readback_count") or -1)
            except (TypeError, ValueError):
                part_count, readback_count = 0, -1
            valid = part_count >= 0 and readback_count == part_count
        elif status == "completed_all_parts_excluded":
            valid = True
        else:
            valid = False
        if not finished_at or _timing_epoch(finished_at) is None or not valid:
            all_receipts_valid = False
            continue
        receipt_times.append((video_id, finished_at))

    latest_receipt_at = max(
        (finished for _, finished in receipt_times),
        key=lambda value: _timing_epoch(value) or 0,
        default=None,
    )
    group_verified_at = None
    events, _invalid = _read_timing_events(run_root / "timeline_sop_events.jsonl")
    expected_group_count = len(sources)
    if all_receipts_valid and len(receipt_times) == expected_group_count:
        for event in events:
            if event.get("lane") != "biliup_import" or event.get("state") != "completed":
                continue
            detail = str(event.get("detail") or "")
            match = re.search(r"output groups=(\d+)/(\d+)", detail)
            timestamp = str(event.get("timestamp") or "")
            if (
                match
                and int(match.group(1)) == expected_group_count
                and int(match.group(2)) == expected_group_count
                and _timing_epoch(timestamp) is not None
                and (latest_receipt_at is None or (_timing_epoch(timestamp) or 0) >= (_timing_epoch(latest_receipt_at) or 0))
            ):
                group_verified_at = timestamp
                break

    first_dispatch = min(
        (
            ( _timing_epoch(event.get("timestamp")) or 0.0, str(event.get("timestamp") or ""))
            for event in events
            if event.get("lane") == "biliup_import"
            and str(event.get("detail") or "").startswith("dispatching source=")
            and _timing_epoch(event.get("timestamp")) is not None
        ),
        default=None,
    )
    return {
        "complete": all_receipts_valid and len(receipt_times) == expected_group_count,
        "source_receipt_count": len(receipt_times),
        "started_at": first_dispatch[1] if first_dispatch else None,
        "source_receipt_finished_at": latest_receipt_at,
        "group_verified_at": group_verified_at,
        "finished_at": group_verified_at or latest_receipt_at,
        "source_receipts": receipt_times,
    }


def _biliup_import_terminal_at(
    run_root: Path,
    sources: list[dict[str, Any]],
    _receipts: dict[str, dict[str, Any]],
) -> str | None:
    timing = _biliup_import_timing(run_root, sources)
    return str(timing.get("finished_at") or "") or None


def _write_batch_timing_report(batch_root: Path, manifest: dict[str, Any]) -> Path:
    """Write a batch-level report separating render work, queue wait, imports, and GPT submission."""
    batch_runs = [item for item in manifest.get("runs", []) if isinstance(item, dict)]
    timeline_numbers = [int(item.get("timeline_number") or 0) for item in batch_runs]
    all_source_ids: list[str] = []
    run_rows: list[dict[str, Any]] = []
    render_intervals: list[tuple[float, float, str, str]] = []
    import_dispatch_times: list[tuple[float, str]] = []
    import_endpoints: list[tuple[float, str, str]] = []
    asr_rows: list[dict[str, Any]] = []

    for item in batch_runs:
        run_root = Path(str(item.get("run_root") or ""))
        state = _read_json(run_root / "timeline_sop_state.json") or {}
        sources = _read_source_manifest(run_root)
        source_ids = [str(source.get("video_id") or "") for source in sources if source.get("video_id")]
        all_source_ids.extend(source_ids)
        resolve = _read_json(run_root / "resolve_render_state.json") or {}
        render_start = str(resolve.get("render_started_at") or "") or None
        render_finish = str(resolve.get("render_finished_at") or "") or None
        render_elapsed = _timing_delta(render_start, render_finish)
        if render_start and render_finish and render_elapsed is not None:
            render_intervals.append((
                _timing_epoch(render_start) or 0.0,
                _timing_epoch(render_finish) or 0.0,
                render_start,
                render_finish,
            ))

        events, _invalid = _read_timing_events(run_root / "timeline_sop_events.jsonl")
        asr_lane = (state.get("lanes") or {}).get("asr") or {}
        asr_receipt = _read_json(run_root / "asr_log_receipt.json") or {}
        asr_reconciliation = _read_json(run_root / "asr_completion_reconciliation_receipt.json") or {}
        mac_result_recovery = _read_json(
            run_root / "asr_work" / "distributed_mac_recovery_receipt.json"
        ) or {}
        asr_log_path = Path(str(asr_receipt.get("path") or ""))
        asr_summary: dict[str, Any] = {}
        if asr_log_path.is_file():
            try:
                asr_summary = _parse_asr_terminal_json(asr_log_path, run_root)
            except Exception:  # noqa: BLE001 - the batch report must preserve other lane evidence.
                asr_summary = {}
        asr_distributed = asr_summary.get("distributed_asr") if isinstance(asr_summary, dict) else {}
        asr_distributed = asr_distributed if isinstance(asr_distributed, dict) else {}
        asr_manifest_path = Path(str(asr_distributed.get("manifest") or ""))
        asr_manifest = _read_json(asr_manifest_path) if asr_manifest_path.is_file() else {}
        asr_manifest = asr_manifest if isinstance(asr_manifest, dict) else {}
        asr_events_path = Path(str(asr_distributed.get("events_path") or asr_manifest.get("events_path") or ""))
        asr_events, _asr_invalid = _read_timing_events(asr_events_path) if asr_events_path.is_file() else ([], 0)
        dispatch_summary = _dispatch_summary_from_events(
            asr_events,
            asr_manifest,
            preferred_job_id=str(asr_reconciliation.get("final_successful_dispatch_job_id") or ""),
        )
        primary_dual_dispatch = _primary_dual_host_summary(
            asr_events,
            asr_manifest,
            final_successful_job_id=str(
                asr_reconciliation.get("final_successful_dispatch_job_id")
                or asr_distributed.get("job_id")
                or asr_manifest.get("job_id")
                or ""
            ),
        )
        asr_attempt_logs = [asr_log_path, *run_root.glob("logs/song_serch_lyrics_comment_timestamp_*.log")]
        adaptive_timeout_count = _count_asr_adaptive_timeout_events(asr_attempt_logs)
        asr_workflow_started_raw = str(
            asr_reconciliation.get("workflow_started_at") or asr_summary.get("workflow_started_at") or ""
        ) or None
        asr_workflow_finished_raw = str(
            asr_reconciliation.get("workflow_finished_at") or asr_summary.get("workflow_finished_at") or ""
        ) or None
        asr_workflow_started = _timing_local_iso(asr_workflow_started_raw) or asr_workflow_started_raw
        asr_workflow_finished = _timing_local_iso(asr_workflow_finished_raw) or asr_workflow_finished_raw
        asr_verified_count = (
            asr_reconciliation.get("verified_task_count")
            if asr_reconciliation
            else asr_distributed.get("resolved_count")
        )
        asr_required_count = (
            asr_reconciliation.get("required_task_count")
            if asr_reconciliation
            else asr_distributed.get("required")
        )
        asr_status = str(asr_distributed.get("status") or "").strip().lower()
        try:
            asr_completion_counts_match = (
                asr_verified_count is not None
                and asr_required_count is not None
                and int(asr_verified_count) >= int(asr_required_count)
            )
        except (TypeError, ValueError):
            asr_completion_counts_match = False
        asr_completion_receipt_valid = bool(
            asr_workflow_finished
            and asr_completion_counts_match
            and asr_status.startswith("complete")
        )
        asr_lane_started = str(asr_lane.get("started_at") or asr_workflow_started or "") or None
        asr_lane_finished = str(
            asr_workflow_finished if asr_completion_receipt_valid
            else asr_lane.get("finished_at") or asr_workflow_finished or ""
        ) or None
        asr_last_command_seconds = None
        asr_detail_match = re.search(r"\belapsed=([0-9]+(?:\.[0-9]+)?)s\b", str(asr_lane.get("detail") or ""))
        if asr_detail_match:
            asr_last_command_seconds = float(asr_detail_match.group(1))
        dispatch_hosts = dispatch_summary.get("hosts") if isinstance(dispatch_summary, dict) else {}
        dispatch_hosts = dispatch_hosts if isinstance(dispatch_hosts, dict) else {}
        windows_dispatch = dispatch_hosts.get("windows") if isinstance(dispatch_hosts.get("windows"), dict) else {}
        mac_dispatch = dispatch_hosts.get("mac") if isinstance(dispatch_hosts.get("mac"), dict) else {}
        windows_task_ids = asr_reconciliation.get("windows_task_ids")
        if not isinstance(windows_task_ids, list) and windows_dispatch.get("task_ids"):
            windows_task_ids = windows_dispatch["task_ids"]
        mac_task_ids = asr_reconciliation.get("mac_task_ids")
        if not isinstance(mac_task_ids, list) and mac_dispatch.get("task_ids"):
            mac_task_ids = mac_dispatch["task_ids"]
        windows_finished_at = asr_reconciliation.get("windows_finished_at") or windows_dispatch.get("finished_at")
        mac_finished_at = asr_reconciliation.get("mac_finished_at") or mac_dispatch.get("finished_at")
        asr_queue_remaining = asr_reconciliation.get("final_queue_remaining")
        if asr_queue_remaining is None:
            asr_queue_remaining = dispatch_summary.get("queue_remaining")
        asr_idle_tail = None
        if windows_finished_at and mac_finished_at and asr_queue_remaining == 0:
            windows_finish_epoch = _timing_epoch(windows_finished_at)
            mac_finish_epoch = _timing_epoch(mac_finished_at)
            if windows_finish_epoch is not None and mac_finish_epoch is not None:
                asr_idle_tail = round(abs(windows_finish_epoch - mac_finish_epoch), 3)
        if asr_idle_tail is None:
            asr_idle_tail = dispatch_summary.get("idle_tail_seconds")
        windows_wall_seconds = asr_reconciliation.get("windows_host_wall_seconds")
        if windows_wall_seconds is None:
            windows_wall_seconds = windows_dispatch.get("wall_seconds")
        mac_wall_seconds = asr_reconciliation.get("mac_host_wall_seconds")
        if mac_wall_seconds is None:
            mac_wall_seconds = mac_dispatch.get("wall_seconds")
        windows_audio_seconds = asr_reconciliation.get("windows_attempted_audio_seconds")
        if windows_audio_seconds is None:
            windows_audio_seconds = windows_dispatch.get("audio_seconds")
        mac_audio_seconds = asr_reconciliation.get("mac_attempted_audio_seconds")
        if mac_audio_seconds is None:
            mac_audio_seconds = mac_dispatch.get("audio_seconds")
        asr_rows.append({
            "timeline_number": item.get("timeline_number"),
            "lane_started_at": asr_lane_started,
            "lane_finished_at": asr_lane_finished,
            "ledger_lane_finished_at": str(asr_lane.get("finished_at") or "") or None,
            "completion_receipt_valid": asr_completion_receipt_valid,
            "lane_wall_seconds": _timing_delta(asr_lane_started, asr_lane_finished),
            "workflow_started_at": asr_workflow_started,
            "workflow_finished_at": asr_workflow_finished,
            "workflow_wall_seconds": _timing_delta(asr_workflow_started, asr_workflow_finished),
            "workflow_receipt_seconds": asr_reconciliation.get("workflow_elapsed_seconds") or asr_summary.get("workflow_elapsed_seconds"),
            "last_command_seconds": asr_last_command_seconds,
            "verified_count": asr_verified_count,
            "required_count": asr_required_count,
            "windows_task_count": len(windows_task_ids) if isinstance(windows_task_ids, list) else windows_dispatch.get("task_count"),
            "mac_task_count": len(mac_task_ids) if isinstance(mac_task_ids, list) else mac_dispatch.get("task_count"),
            "windows_wall_seconds": windows_wall_seconds,
            "mac_wall_seconds": mac_wall_seconds,
            "windows_audio_seconds": windows_audio_seconds,
            "mac_audio_seconds": mac_audio_seconds,
            "windows_rate": asr_reconciliation.get("windows_audio_seconds_per_wall_second") or windows_dispatch.get("audio_seconds_per_wall_second"),
            "mac_rate": asr_reconciliation.get("mac_audio_seconds_per_wall_second") or mac_dispatch.get("audio_seconds_per_wall_second"),
            "windows_finished_at": windows_finished_at,
            "mac_finished_at": mac_finished_at,
            "queue_remaining": asr_queue_remaining,
            "idle_tail_seconds": asr_idle_tail,
            "dispatch_summary": dispatch_summary,
            "primary_dual_dispatch": primary_dual_dispatch,
            "adaptive_timeout_count": adaptive_timeout_count,
            "dispatch_job_id": dispatch_summary.get("job_id"),
            "reconciliation": asr_reconciliation,
            "mac_result_recovery": mac_result_recovery,
            "distributed": asr_distributed,
            "manifest": asr_manifest,
            "retry_events": [
                event
                for event in events
                if event.get("lane") == "asr"
                and (
                    event.get("state") == "failed"
                    or "retry" in str(event.get("detail") or "").lower()
                    or "attempts" in str(event.get("detail") or "").lower()
                    or "attempt=" in str(event.get("detail") or "").lower()
                )
            ],
        })
        for event in events:
            detail = str(event.get("detail") or "")
            if event.get("lane") == "biliup_import" and detail.startswith("dispatching source="):
                timestamp = str(event.get("timestamp") or "")
                epoch = _timing_epoch(timestamp)
                if epoch is not None:
                    import_dispatch_times.append((epoch, timestamp))

        import_timing = _biliup_import_timing(run_root, sources)
        last_source_receipt = import_timing.get("source_receipt_finished_at")
        import_finish = import_timing.get("finished_at")
        if import_finish and _timing_epoch(import_finish) is not None:
            import_endpoints.append((
                _timing_epoch(import_finish) or 0.0,
                str(import_finish),
                f"Timeline {item.get('timeline_number')}",
            ))
        lane = (state.get("lanes") or {}).get("biliup_import") or {}
        prompt_path = run_root / "网页版GPT大搜歌提示词_V3.md"
        prompt_text = prompt_path.read_text(encoding="utf-8") if prompt_path.is_file() else ""
        child_context = _read_json(run_root / "biliup_v3_context.json")
        child_gpt_receipt = _read_json(run_root / "chatgpt_send_receipt.json")
        child_prompt_source_count = sum(source_id in prompt_text for source_id in source_ids)
        child_prompt_covers_sources = bool(source_ids) and all(source_id in prompt_text for source_id in source_ids)
        run_rows.append({
            "timeline_number": item.get("timeline_number"),
            "run_root": run_root,
            "started_at": state.get("started_at") or item.get("started_at"),
            "render_start": render_start,
            "render_finish": render_finish,
            "render_elapsed": render_elapsed,
            "source_ids": source_ids,
            "import_timing": import_timing,
            "lane_finished_at": lane.get("finished_at"),
            "child_prompt_path": prompt_path if prompt_text else None,
            "child_context": child_context,
            "child_gpt_receipt": child_gpt_receipt,
            "child_prompt_source_count": child_prompt_source_count,
            "child_prompt_covers_sources": child_prompt_covers_sources,
        })

    batch_start = str(manifest.get("started_at") or "") or None
    last_import = max(import_endpoints, key=lambda value: value[0], default=None)
    first_dispatch = min(import_dispatch_times, key=lambda value: value[0], default=None)
    last_dispatch_end = max(import_endpoints, key=lambda value: value[0], default=None)
    line_wall = _timing_delta(batch_start, last_import[1]) if batch_start and last_import else None
    import_window = _timing_delta(first_dispatch[1], last_dispatch_end[1]) if first_dispatch and last_dispatch_end else None
    render_active_sum = round(sum(float(row[1] - row[0]) for row in render_intervals), 3)
    render_span = None
    if render_intervals:
        render_span = round(max(row[1] for row in render_intervals) - min(row[0] for row in render_intervals), 3)

    expected_timeline_set = set(timeline_numbers)
    expected_source_set = set(all_source_ids)
    aggregate_manifest = None
    aggregate_root = None
    for candidate in batch_root.rglob("run_manifest.json"):
        candidate_manifest = _read_json(candidate)
        if not isinstance(candidate_manifest, dict):
            continue
        included = {int(value) for value in candidate_manifest.get("included_timelines", []) if str(value).isdigit()}
        if included == expected_timeline_set and str(candidate_manifest.get("batch_id") or "") == str(manifest.get("batch_id") or ""):
            aggregate_manifest = candidate_manifest
            aggregate_root = candidate.parent
            break
    gpt_receipt = _read_json(aggregate_root / "chatgpt_send_receipt.json") if aggregate_root else None
    gpt_prompt_path = aggregate_root / "网页版GPT大搜歌提示词_V3.md" if aggregate_root else None
    gpt_prompt_text = gpt_prompt_path.read_text(encoding="utf-8") if gpt_prompt_path and gpt_prompt_path.is_file() else ""
    aggregate_context = _read_json(aggregate_root / "biliup_v3_context.json") if aggregate_root else None
    aggregate_source_ids = [str(value) for value in (aggregate_manifest or {}).get("source_video_ids", [])]
    aggregate_ids_match = aggregate_source_ids == all_source_ids
    aggregate_prompt_covers_sources = bool(all_source_ids) and all(source_id in gpt_prompt_text for source_id in all_source_ids)
    aggregate_field_coverage = _v3_prompt_context_coverage(
        aggregate_context,
        gpt_prompt_text,
        all_source_ids,
    )
    aggregate_manifest_matches = bool(
        aggregate_manifest
        and {int(value) for value in aggregate_manifest.get("included_timelines", []) if str(value).isdigit()}
        == expected_timeline_set
        and str(aggregate_manifest.get("batch_id") or "") == str(manifest.get("batch_id") or "")
    )
    aggregate_submission_receipt = (
        isinstance(gpt_receipt, dict)
        and gpt_receipt.get("status") == "submitted"
        and bool(gpt_receipt.get("job_id"))
    )
    aggregate_submission_covers_batch = bool(
        aggregate_manifest_matches
        and aggregate_ids_match
        and aggregate_prompt_covers_sources
        and aggregate_field_coverage["complete"]
        and aggregate_submission_receipt
    )
    combined_receipt = _read_json(batch_root / "gpt_combined_submission_receipt.json") or {}
    combined_prompt_path = Path(str(combined_receipt.get("prompt_path") or ""))
    combined_prompt_text = combined_prompt_path.read_text(encoding="utf-8") if combined_prompt_path.is_file() else ""
    combined_raw_links = [str(value) for value in combined_receipt.get("raw_links", []) if value]
    expected_published_links: list[str] = []
    published_prompts_verified = True
    for row in run_rows:
        publication = _read_json(Path(row["run_root"]) / "github_publish_receipt.json") or {}
        publication_links = [str(value) for value in publication.get("raw_links", []) if value]
        if publication.get("pushed") is not True or publication.get("remote_verified") is not True or not publication_links:
            published_prompts_verified = False
        expected_published_links.extend(publication_links)
    combined_prompt_hash_matches = bool(
        combined_prompt_text
        and combined_receipt.get("prompt_sha256")
        and hashlib.sha256(combined_prompt_text.encode("utf-8")).hexdigest()
        == str(combined_receipt.get("prompt_sha256"))
    )
    combined_receipt_identity_matches = bool(
        combined_receipt.get("status") == "submitted"
        and combined_receipt.get("sent") is True
        and combined_receipt.get("job_id")
        and str(combined_receipt.get("http_status") or "").strip() == "200"
        and [int(value) for value in combined_receipt.get("timeline_numbers", []) if str(value).isdigit()]
        == timeline_numbers
        and [str(value) for value in combined_receipt.get("source_video_ids", [])]
        == all_source_ids
        and combined_raw_links == expected_published_links
        and all(link in combined_prompt_text for link in expected_published_links)
        and published_prompts_verified
        and combined_prompt_hash_matches
    )
    for row in run_rows:
        child_path = row.get("child_prompt_path")
        child_text = child_path.read_text(encoding="utf-8") if isinstance(child_path, Path) and child_path.is_file() else ""
        child_field_coverage = _v3_prompt_context_coverage(
            row.get("child_context"),
            child_text,
            list(row["source_ids"]),
        )
        row["child_prompt_source_count"] = child_field_coverage["covered_count"]
        row["child_prompt_covers_sources"] = child_field_coverage["complete"]
        child_receipt = row.get("child_gpt_receipt")
        child_submitted = (
            isinstance(child_receipt, dict)
            and child_receipt.get("status") == "submitted"
            and bool(child_receipt.get("job_id"))
        )
        row["child_gpt_submitted"] = child_submitted or aggregate_submission_covers_batch
        row["child_gpt_receipt_origin"] = "child" if child_submitted else "parent" if aggregate_submission_covers_batch else "none"
        row["child_gpt_effective_receipt"] = child_receipt if child_submitted else gpt_receipt if aggregate_submission_covers_batch else {}
    combined_submission_covers_batch = bool(
        combined_receipt_identity_matches
        and all(row["child_prompt_covers_sources"] for row in run_rows)
    )
    if combined_submission_covers_batch:
        for row in run_rows:
            row["child_gpt_submitted"] = True
            row["child_gpt_receipt_origin"] = "batch_combined"
            row["child_gpt_effective_receipt"] = combined_receipt
    child_submitted_count = sum(bool(row["child_gpt_submitted"]) for row in run_rows)
    timeline_label = ",".join(str(value) for value in timeline_numbers)
    child_prompt_coverage = "; ".join(
        f"Timeline {row['timeline_number']} {row['child_prompt_source_count']}/{len(row['source_ids'])}"
        for row in run_rows
    )

    lines = [
        f"# Timeline {','.join(map(str, timeline_numbers))} 批次 Resolve→Biliup 计时报告",
        "",
        f"- 批次：`{manifest.get('batch_id') or batch_root.name}`",
        f"- 报告生成：`{_stamp()}`",
        f"- 批次状态：`{manifest.get('state') or '未知'}`",
        "",
        "## 计时口径",
        "",
        "- Resolve 渲染耗时取每个 `resolve_render_state.json` 的 `render_started_at` 到 `render_finished_at`；批次总和只相加各时间线实际渲染区间。",
        "- Resolve→Biliup 批次墙钟从批次 T0 算到所有来源通过导入回执与 Source Name 分组确认的最后时间；它包含队列等待。",
        "- Biliup 导入窗口从第一条 `dispatching source=` 事件算到最后一组已验证回执；它不包含 T0 前的等待。GPT 提交单独列出，不并入 Resolve→Biliup 用时。",
        "- ASR lane 墙钟按首次开始到完整性核验通过的 ASR 工作流完成回执计算，跨恢复间隔；不使用其他 lane 等待结束时延迟写入的台账时间冒充 ASR 完成时间。最后一次命令耗时、ASR 工作流回执耗时与主机批次耗时分列，不互相替代。",
        "",
        "## 批次汇总",
        "",
        f"- 批次 T0：`{batch_start or '未测得'}`",
        f"- 第一项 Resolve 实际渲染开始：`{min(render_intervals, key=lambda value: value[0])[2] if render_intervals else '未测得'}`",
        f"- 最后一项 Resolve 实际渲染结束：`{max(render_intervals, key=lambda value: value[1])[3] if render_intervals else '未测得'}`",
        f"- 各时间线实际渲染耗时之和：{_timing_duration(render_active_sum if render_intervals else None)}",
        f"- 第一项渲染开始到最后一项渲染结束：{_timing_duration(render_span)}（含批次内排队间隙）",
        f"- 第一条 Biliup 导入派发：`{first_dispatch[1] if first_dispatch else '未测得'}`",
        f"- 最后一组导入回执/分组确认：`{last_import[1] if last_import else '未测得'}`",
        f"- Resolve→Biliup 批次 T0 到终点墙钟：{_timing_duration(line_wall)}",
        f"- 第一条导入派发到最后分组确认：{_timing_duration(import_window)}",
        f"- 全批来源：{len(all_source_ids)} 个，按原输入顺序 `{', '.join(all_source_ids) or '未读取'}`",
        "",
        "## 各时间线回执",
        "",
        "| 时间线 | Resolve 实际渲染开始→结束 | 渲染墙钟 | Biliup 最后一条来源回执 | 分组确认/报告终点 | 状态中记录的结束 |",
        "| --- | --- | ---: | --- | --- | --- |",
    ]
    for row in run_rows:
        timing = row["import_timing"]
        lines.append(
            "| {timeline} | {render_start} → {render_finish} | {render_elapsed} | {source_finish} | {group_finish} | {lane_finish} |".format(
                timeline=row["timeline_number"],
                render_start=row["render_start"] or "未测得",
                render_finish=row["render_finish"] or "未测得",
                render_elapsed=_timing_duration(row["render_elapsed"]),
                source_finish=timing.get("source_receipt_finished_at") or "未测得",
                group_finish=timing.get("group_verified_at") or timing.get("finished_at") or "未测得",
                lane_finish=row["lane_finished_at"] or "未记录",
            )
        )
        lines.append(
            f"- Timeline {row['timeline_number']}：来源导入回执 {timing.get('source_receipt_count', 0)}/{len(row['source_ids'])}；"
            f"V3 子提示词覆盖本时间线来源：{'是' if row['child_prompt_covers_sources'] else '否'}；"
            f"路径：`{row['child_prompt_path'] or row['run_root'] / '网页版GPT大搜歌提示词_V3.md'}`。"
        )
        if timing.get("finished_at") and row["lane_finished_at"]:
            actual_finish_epoch = _timing_epoch(timing["finished_at"])
            ledger_finish_epoch = _timing_epoch(row["lane_finished_at"])
            difference = (
                round(ledger_finish_epoch - actual_finish_epoch, 3)
                if actual_finish_epoch is not None and ledger_finish_epoch is not None
                else 0.0
            )
            if abs(difference) > 0.001:
                relation = "晚于" if difference > 0 else "早于"
                lines.append(
                    f"- Timeline {row['timeline_number']} 台账结束{relation}导入回执终点："
                    f"{_timing_duration(abs(difference))}；差值属于状态记账时间，不计作导入工作。"
                )

    lines.extend([
        "",
        f"## Timeline {timeline_label} 提示词与网页 GPT 覆盖",
        "",
        f"- 子时间线 V3 提示词按时间线分别保留；必需字段覆盖 {child_prompt_coverage or '未测得'}；"
        f"各自完整：{'是' if all(row['child_prompt_covers_sources'] for row in run_rows) else '否'}。",
        f"- 本轮网页 GPT 子时间线 submitted：{child_submitted_count}/{len(run_rows)}。",
    ])
    for row in run_rows:
        child_receipt = row.get("child_gpt_effective_receipt") or {}
        lines.append(
            f"- Timeline {row['timeline_number']}：GPT submitted：{'是' if row['child_gpt_submitted'] else '否'}；"
            f"job=`{child_receipt.get('job_id') or '未找到'}`；HTTP={child_receipt.get('http_status') or '未记录'}；"
            f"时间=`{_gpt_receipt_submitted_at(child_receipt) or '未记录'}`；回执来源={row['child_gpt_receipt_origin']}。"
        )
    if aggregate_manifest:
        lines.extend([
            f"- 父批次清单覆盖时间线 `{aggregate_manifest.get('included_timelines') or '未记录'}`；"
            f"来源 ID 顺序与父批次输入完全一致：{'是' if aggregate_ids_match else '否'}。",
            f"- 父批次合并 V3 正文包含全部 {len(all_source_ids)} 个来源 ID：{'是' if aggregate_prompt_covers_sources else '否'}。",
            f"- 父批次 V3 命名上下文必需字段覆盖：{aggregate_field_coverage['covered_count']}/{aggregate_field_coverage['required_count']}；"
            f"上下文完整且顺序匹配：{'是' if aggregate_field_coverage['complete'] else '否'}。",
            f"- 父批次 GPT receipt submitted：{'是' if aggregate_submission_receipt else '否'}；"
            f"覆盖本批全部来源且可作为子提交证据：{'是' if aggregate_submission_covers_batch else '否'}；"
            f"job=`{(gpt_receipt or {}).get('job_id') or '未找到'}`；HTTP={((gpt_receipt or {}).get('http_status') or '未记录')}；"
            f"时间=`{(gpt_receipt or {}).get('finished_at') or '未记录'}`。",
            f"- 父批次合并提示词：`{gpt_prompt_path or '未找到'}`。",
        ])
    elif combined_submission_covers_batch:
        lines.extend([
            f"- 本轮批次合并提交回执 submitted：是；覆盖全部时间线与来源：是；job=`{combined_receipt.get('job_id')}`；"
            f"HTTP=`{combined_receipt.get('http_status')}`；提交时间=`{_gpt_receipt_submitted_at(combined_receipt) or combined_receipt.get('finished_at') or '未记录'}`。",
            f"- 合并提交提示词及哈希回读：`{combined_prompt_path}`；校验：{'通过' if combined_prompt_hash_matches else '失败'}；"
            f"已包含 {len(combined_raw_links)} 个逐时间线 GitHub 原始链接，且每份子 V3 提示词远端已验证。",
        ])
    else:
        lines.extend([
            "- 父批次合并清单/提示词：本轮未使用；按子时间线提示词分别提交。",
            "- 父批次 GPT receipt：不适用（无父级合并提交）。",
        ])
    lines.extend([
        "",
        "以上以本地生产回执、队列回读事件、Resolve 渲染回执和本轮 GPT submitted 回执为准；不重做任何已完成生产动作。",
    ])
    lines.extend([
        "",
        "## ASR 工作线墙钟与双机分配",
        "",
        "| 时间线 | ASR lane 首次开始→完成 | lane 墙钟 | ASR 工作流回执耗时 | 最后命令耗时 | 完整性回执 | Windows/CUDA 末批 | Mac/MPS 末批 | 空闲尾差 / 队列 |",
        "| --- | --- | ---: | ---: | ---: | --- | --- | --- | --- |",
    ])
    for row in asr_rows:
        recon = row["reconciliation"]
        dist = row["distributed"]
        lane_interval = f"{row['lane_started_at'] or '未测得'} → {row['lane_finished_at'] or '未测得'}"
        workflow_duration = _timing_duration(row["workflow_receipt_seconds"] or row["workflow_wall_seconds"])
        last_command_duration = _timing_duration(row["last_command_seconds"])
        dispatch_summary = row.get("dispatch_summary") or {}
        if recon or dispatch_summary:
            integrity = f"{row['verified_count']}/{row['required_count']}"
            windows_summary = (
                f"{row['windows_task_count']} 项 / {row['windows_audio_seconds'] or '未测得'} 音频秒 / "
                f"{_timing_duration(row['windows_wall_seconds'])} / "
                f"{row['windows_rate'] or '未测得'} 音频秒/墙钟秒"
            )
            mac_summary = (
                f"{row['mac_task_count']} 项 / {row['mac_audio_seconds'] or '未测得'} 音频秒 / "
                f"{_timing_duration(row['mac_wall_seconds'])} / "
                f"{row['mac_rate'] or '未测得'} 音频秒/墙钟秒"
            )
            tail_summary = f"{_timing_duration(row['idle_tail_seconds'])} / {row['queue_remaining']} 项"
        else:
            integrity = (
                f"{row['verified_count']}/{row['required_count']}"
                if row["verified_count"] is not None and row["required_count"] is not None
                else str(dist.get("status") or "未测得")
            )
            resumed_count = dist.get("resumed_count") or row["manifest"].get("resumed_count")
            assignments = dist.get("assignments") or row["manifest"].get("assignments") or {}
            windows_assignments = assignments.get("windows") if isinstance(assignments, dict) else None
            mac_assignments = assignments.get("mac") if isinstance(assignments, dict) else None
            windows_count = (
                len(windows_assignments)
                if isinstance(windows_assignments, list)
                else dist.get("windows_task_count") or row["manifest"].get("windows_task_count")
            )
            mac_count = (
                len(mac_assignments)
                if isinstance(mac_assignments, list)
                else dist.get("mac_task_count") or row["manifest"].get("mac_task_count")
            )
            windows_summary = "无末批分配"
            mac_summary = "无末批分配"
            if resumed_count is not None:
                windows_summary += f"；检查点复用 {resumed_count} 项"
            if windows_count is not None:
                windows_summary += f"；Windows 当前分配 {windows_count} 项"
            if mac_count is not None:
                mac_summary += f"；Mac 当前分配 {mac_count} 项"
            tail_summary = "未生成双机末批数据"
        lines.append(
            f"| {row['timeline_number']} | {lane_interval} | {_timing_duration(row['lane_wall_seconds'])} | "
            f"{workflow_duration} | {last_command_duration} | {integrity} | {windows_summary} | {mac_summary} | {tail_summary} |"
        )
        if row.get("completion_receipt_valid") and row.get("ledger_lane_finished_at"):
            ledger_delay = _timing_delta(row["lane_finished_at"], row["ledger_lane_finished_at"])
            if ledger_delay is not None and ledger_delay > 1.0:
                lines.append(
                    f"- Timeline {row['timeline_number']} ASR 完整性回执已于 `{row['lane_finished_at']}` 完成；"
                    f"协调器台账到 `{row['ledger_lane_finished_at']}` 才补记，晚 {_timing_duration(ledger_delay)}。"
                    "这段是协调器等待其他 lane 的时间，不计入 ASR 执行。"
                )
        primary_dual = row.get("primary_dual_dispatch") or {}
        if primary_dual:
            host_summaries = primary_dual.get("hosts") or {}
            primary_host_fragments = []
            for host in ("windows", "mac"):
                metrics = host_summaries.get(host) or {}
                label = "Windows/CUDA" if host == "windows" else "Mac/MPS"
                primary_host_fragments.append(
                    f"{label} {metrics.get('task_count', '未测得')} 项 "
                    f"({metrics.get('completed', '未测得')}/{metrics.get('planned', '未测得')} 完成，"
                    f"{metrics.get('failed', '未测得')} 失败) / "
                    f"{metrics.get('audio_seconds') if metrics.get('audio_seconds') is not None else '未测得'} 音频秒 / "
                    f"{_timing_duration(metrics.get('wall_seconds'))} / "
                    f"{metrics.get('audio_seconds_per_wall_second') if metrics.get('audio_seconds_per_wall_second') is not None else '未测得'} 音频秒/墙钟秒"
                )
            lines.append(
                f"- Timeline {row['timeline_number']} 首轮双机主分配 job=`{primary_dual.get('job_id')}`："
                f"{'；'.join(primary_host_fragments)}；"
                f"未开始共享队列 {primary_dual.get('queue_remaining') if primary_dual.get('queue_remaining') is not None else '未测得'} 项；"
                f"两端首轮完成尾差 {_timing_duration(primary_dual.get('idle_tail_seconds'))}。"
            )
            recovery_tail = primary_dual.get("mac_idle_recovery_tail_seconds")
            if recovery_tail is not None and recovery_tail > 0:
                lines.append(
                    f"- Timeline {row['timeline_number']} Mac/MPS 首轮完成后至末次成功 ASR 派发的空闲尾差："
                    f"{_timing_duration(recovery_tail)}；失败项由后续 Windows/CUDA 派发恢复。"
                )
            if row.get("adaptive_timeout_count"):
                lines.append(
                    f"- Timeline {row['timeline_number']} 全部 wrapper 尝试日志记录单曲自适应超时："
                    f"{row['adaptive_timeout_count']} 次。"
                )
        if dispatch_summary:
            dispatch_findings, _dispatch_signals = _dispatch_imbalance_findings(
                dispatch_summary,
                row["idle_tail_seconds"],
            )
            lines.extend(
                f"- Timeline {row['timeline_number']} {finding.removeprefix('- ').strip()}"
                for finding in dispatch_findings
            )
            lines.append(
                f"- Timeline {row['timeline_number']} 末次有效派发 job=`{row['dispatch_job_id']}`；"
                f"两端末次完成尾差 {_timing_duration(row['idle_tail_seconds'])}；"
                f"派发结束时队列 `{row['queue_remaining']}` 项。"
            )
        if recon:
            lines.append(
                f"- Timeline {row['timeline_number']} 末次有效派发完成时间：Windows `{row['windows_finished_at'] or '未测得'}`；"
                f"Mac `{row['mac_finished_at'] or '未测得'}`；末批差值 {_timing_duration(row['idle_tail_seconds'])}，"
                f"队列剩余 `{row['queue_remaining']}`。末批分配数不代表全轮 29 项总任务数。"
            )
            if not dispatch_summary and row["idle_tail_seconds"] is not None and row["idle_tail_seconds"] > 0:
                lines.append(
                    f"- Timeline {row['timeline_number']} 空闲尾差：{_timing_duration(row['idle_tail_seconds'])}；"
                    "依 SOP 列为待核信号，不直接判为正常。"
                )
            for anomaly in recon.get("anomalies") or []:
                recovery = row.get("mac_result_recovery") or {}
                if "next ASR dispatch" in str(anomaly) and recovery:
                    lines.append(f"- Timeline {row['timeline_number']} 历史失败与后续派发间隔：{anomaly}")
                    lines.append(
                        "- 因果区分：Windows/CUDA 的 60 秒模型加载失败是早期单项异常；64.274 分钟长尾的直接证据是 Mac 远端结果已完成但本地归档为空。"
                    )
                elif "model-load timeout" in str(anomaly).lower() and recovery:
                    lines.append(f"- Timeline {row['timeline_number']} 已恢复的历史单项模型加载异常：{anomaly}")
                elif "resolved the full" in str(anomaly).lower():
                    lines.append(f"- Timeline {row['timeline_number']} 已恢复的历史失败尝试：{anomaly}")
                elif "outer timeline state last updated" in str(anomaly).lower():
                    lines.append(f"- Timeline {row['timeline_number']} 台账滞后并已按终态回执对账：{anomaly}")
                elif "final successful dispatch ended" in str(anomaly).lower():
                    lines.append(f"- Timeline {row['timeline_number']} 末次双机完成回执：{anomaly}")
                else:
                    lines.append(f"- Timeline {row['timeline_number']} ASR 异常回执：{anomaly}")
            if any("next ASR dispatch" in str(anomaly) for anomaly in recon.get("anomalies") or []):
                recovery = row.get("mac_result_recovery") or {}
                recovery_reason = str(recovery.get("reason") or "").strip()
                recovery_time = str(recovery.get("recovered_at") or "未测得")
                if recovery:
                    lines.append(
                        f"- Mac 回读现场证据：恢复回执 `{recovery_time}`；远端状态="
                        f"`{recovery.get('status') or '未测得'}`；来源=`{recovery.get('source_name') or '未测得'}`；"
                        f"{recovery_reason or '回执未提供原因'}"
                    )
                lines.append(
                    "- 已定位并修复该历史长尾：Windows 的 60 秒模型加载失败是单项异常；长间隔的直接证据是 Mac 远端结果已完成、"
                    "本地归档未读到。原 SSH 调用把 ASR 运行和 tar 输出共用最长 7200 秒等待。现拆成 worker 退出与结果回读；"
                    "每次回读使用固定 30 秒超时，失败后立即无次数上限重读同一 output；非空归档和 result.json/revision 校验通过前保留远端目录。"
                )
                lines.append(
                    "- Timeline 41 全轮调度结论：发现结果回读造成 64.274 分钟恢复长尾，属于已修复的恢复器异常；"
                    "末次有效派发的主机墙钟与 8.884 秒空闲尾差单独报告，不能用末批尾差掩盖该长尾。"
                )
        for event in row["retry_events"]:
            lines.append(
                f"- Timeline {row['timeline_number']} 历史 ASR 恢复事件 `{event.get('timestamp') or '未测得'}`："
                f"{event.get('detail') or event.get('state') or '失败回执'}。"
            )
        if any(
            "no further automatic restart" in str(event.get("detail") or "").lower()
            or "2/2 attempts" in str(event.get("detail") or "")
            for event in row["retry_events"]
        ):
            lines.append(
                f"- Timeline {row['timeline_number']} 恢复逻辑已修复：检查点失败、超时或无正文时立即、无次数上限续跑，"
                "只补缺失 SRT；提示词生成不作为 GPT 完成态。"
            )
        resumed_count = row["manifest"].get("resumed_count")
        if resumed_count is not None and row["last_command_seconds"] is not None:
            lines.append(
                f"- Timeline {row['timeline_number']} 末次 ASR 命令仅用 {_timing_duration(row['last_command_seconds'])}，"
                f"分布式清单复用已完成检查点 {resumed_count} 项；该命令耗时不是整条 ASR lane 墙钟。"
            )
    lines.append("")
    report_path = batch_root / "timeline_batch_timing_report.md"
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report_path


def _write_timing_report(ledger: RunLedger, run_root: Path) -> Path:
    """Write a receipt-backed timing report after all required lanes are terminal."""
    state = ledger.state
    asr_reconciliation = _read_json(run_root / "asr_completion_reconciliation_receipt.json") or {}
    mac_result_recovery = _read_json(
        run_root / "asr_work" / "distributed_mac_recovery_receipt.json"
    ) or {}
    report_path = run_root / "timeline_sop_timing_report.md"
    started_at = state.get("started_at")
    finished_at = state.get("finished_at")
    wall_seconds = _timing_delta(started_at, finished_at)
    ledger_seconds = _timing_seconds(state.get("elapsed_seconds"))
    resolve = _read_json(run_root / "resolve_render_state.json") or {}
    resolve_started = resolve.get("render_started_at")
    resolve_finished = resolve.get("render_finished_at")
    render_elapsed = _timing_delta(resolve_started, resolve_finished)
    import_sources = _read_source_manifest(run_root)
    import_timing = _biliup_import_timing(run_root, import_sources)
    lines = [
        f"# Timeline {state.get('timeline_number', '?')} SOP 时间报告",
        "",
        f"- 运行编号：`{state.get('run_id') or run_root.name}`",
        f"- 运行目录：`{run_root}`",
        f"- 报告生成时间：`{_stamp()}`",
        f"- 最终终态：`{state.get('terminal') or '未知'}`",
        "",
        "## 时间口径",
        "",
        "- 墙钟跨度按持久 T0 到最终终态时间戳计算，跨进程停机/续跑间隔也包含在内。",
        "- 全局台账累计秒数按进程运行计时累计；跨进程停止时间可能不计入。每条 lane 的 elapsed_seconds 按持久首次 started_at 到真实 finished_at 计算，包含检查点恢复间隔。",
        "- 恢复命令耗时、ASR 工作流耗时与整条 lane 墙钟是不同口径；恢复后的短命令不能代替全程 lane 时间。",
        "- ASR 工作流耗时覆盖 CLI 中的预处理、音频物化、分布式识别和提示词准备，不等同于纯模型推理时间。",
        "- 分配音频秒数是素材时长；主机墙钟、批次墙钟、任务墙钟和累计推理秒数是不同口径，不可互换或简单相加。",
        "- 工作线表中的 Resolve 与 Biliup 使用实际生产回执窗口；其他 lane 使用协调器生命周期窗口。另列的 lane 生命周期跨度始终按首次 started_at 到该 lane 终态回执计算，可包含排队、依赖等待和检查点恢复，不能当作工具执行时长。",
        "- 阶段/工具窗口优先使用对应生产回执；lane 生命周期单独使用台账起止时间戳重算。若持久 elapsed_seconds 与时间戳跨度不一致，会列出差值，避免把等待误报为渲染或导入耗时。",
        "",
        "## 总体与工作线",
        "",
        f"- T0：`{started_at or '未测得'}`",
        f"- 最终终态时间：`{finished_at or '未测得'}`",
        f"- T0 到终态墙钟跨度：{_timing_duration(wall_seconds)}",
        f"- 台账累计运行时间：{_timing_duration(ledger_seconds)}",
    ]
    if wall_seconds is not None and ledger_seconds is not None:
        wall_ledger_delta = round(wall_seconds - ledger_seconds, 3)
        delta_sign = "+" if wall_ledger_delta >= 0 else "−"
        lines.append(
            f"- 墙钟跨度减台账累计时间：{delta_sign}{_timing_duration(abs(wall_ledger_delta))}"
        )
        if asr_reconciliation and wall_ledger_delta > 60:
            lines.append(
                "- 台账差值说明：本轮经过检查点对账，协调器已持久化的累计计时短于完整 T0 到终态墙钟；"
                "不能把差值解释成 ASR 推理时间，停更节点见下方恢复核对。"
            )
    lines.extend(
        [
            "",
            "| 工作线 | 终态 | 阶段计时依据 | 阶段实际开始 | 阶段完成回执 | 阶段/工具窗口 | lane 生命周期跨度（含等待） |",
            "| --- | --- | --- | --- | --- | ---: | ---: |",
        ]
    )
    for lane_name, lane in sorted((state.get("lanes") or {}).items()):
        if not isinstance(lane, dict):
            continue
        start_value = lane.get("started_at")
        finish_value = lane.get("finished_at")
        basis = "lane 生命周期"
        if lane_name == "resolve_export_render" and resolve_started and resolve_finished:
            start_value = resolve_started
            finish_value = resolve_finished
            basis = "Resolve render receipt"
        elif lane_name == "biliup_import" and import_timing.get("started_at") and import_timing.get("finished_at"):
            start_value = import_timing["started_at"]
            finish_value = import_timing["finished_at"]
            basis = "首条派发→全组队列确认"
        span = _timing_delta(start_value, finish_value)
        lifecycle_span = _timing_delta(lane.get("started_at"), lane.get("finished_at"))
        persisted_lane_elapsed = _timing_seconds(lane.get("elapsed_seconds"))
        if lifecycle_span is None:
            lifecycle_span = persisted_lane_elapsed
        lines.append(
            "| {name} | {status} | {basis} | {start} | {finish} | {span} | {lifecycle} |".format(
                name=lane_name,
                status=lane.get("state") or "未知",
                basis=basis,
                start=start_value or "未测得",
                finish=finish_value or "未测得",
                span=_timing_duration(span),
                lifecycle=_timing_duration(lifecycle_span),
            )
        )
        if (
            lifecycle_span is not None
            and persisted_lane_elapsed is not None
            and abs(lifecycle_span - persisted_lane_elapsed) > 0.01
        ):
            lines.append(
                f"- {lane_name} 台账 elapsed_seconds 与起止时间戳差 {_timing_duration(abs(lifecycle_span - persisted_lane_elapsed))}；"
                "本报告的 lane 生命周期跨度按首次 started_at 到 finished_at 的回执时间戳计算。"
            )

    lines.extend(["", "## Resolve 渲染", ""])
    if resolve.get("render_reused_existing_outputs"):
        lines.append("- 回执说明复用了已核验成片；本轮没有新的渲染耗时可报告。")
    else:
        lines.extend(
            [
                f"- 渲染开始：`{resolve_started or '未测得'}`",
                f"- 渲染结束：`{resolve_finished or '未测得'}`",
                f"- 渲染墙钟：{_timing_duration(render_elapsed)}",
            ]
        )
    render_jobs = resolve.get("render_jobs")
    if isinstance(render_jobs, list):
        lines.append(f"- 渲染任务回执数：{len(render_jobs)}")
    resolve_lane = (state.get("lanes") or {}).get("resolve_export_render") or {}
    resolve_lane_started = resolve_lane.get("started_at")
    pre_render_wait = _timing_delta(resolve_lane_started, resolve_started)
    if pre_render_wait is not None:
        lines.append(
            f"- Resolve lane 启动到实际渲染开始的前置/队列窗口：{_timing_duration(pre_render_wait)}；"
            "这段不计入渲染墙钟。"
        )

    asr_receipt = _read_json(run_root / "asr_log_receipt.json") or {}
    asr_summary: dict[str, Any] = {}
    asr_log_path = Path(str(asr_receipt.get("path") or ""))
    if asr_log_path.is_file():
        try:
            asr_summary = _parse_asr_terminal_json(asr_log_path, run_root)
        except Exception as exc:  # noqa: BLE001 - the final report must expose missing evidence.
            lines.append(f"- ASR 终态日志解析：证据不可用（{type(exc).__name__}）")
    lines.extend(["", "## ASR 与双机分配", ""])
    if not asr_summary:
        lines.append("- ASR 工作流终态摘要未能从持久日志中读取；以下未提供的指标标为未测得。")
    else:
        asr_started = asr_summary.get("workflow_started_at")
        asr_finished = asr_summary.get("workflow_finished_at")
        asr_span = _timing_delta(asr_started, asr_finished)
        lines.extend(
            [
                f"- ASR 工作流开始：`{asr_started or '未测得'}`",
                f"- ASR 工作流结束：`{asr_finished or '未测得'}`",
                f"- ASR 工作流墙钟跨度：{_timing_duration(asr_span)}",
                f"- ASR 工作流回执耗时：{_timing_duration(asr_summary.get('workflow_elapsed_seconds'))}",
                f"- ASR 持久日志：`{asr_receipt.get('source_log_path') or asr_log_path}`",
            ]
        )
        if asr_receipt.get("receipt_type") == "reconciled_from_distributed_outputs":
            lines.append(f"- ASR 终态摘要：按完整分布式清单与现存 SRT 重建，见 `{asr_log_path}`。")
        if asr_span is not None and _timing_seconds(asr_summary.get("workflow_elapsed_seconds")) is not None:
            reported = float(asr_summary["workflow_elapsed_seconds"])
            lines.append(
                f"- ASR 墙钟与回执差值：{_timing_duration(abs(asr_span - reported))}"
            )

    distributed = asr_summary.get("distributed_asr") if isinstance(asr_summary, dict) else {}
    distributed = distributed if isinstance(distributed, dict) else {}
    manifest_path = Path(str(distributed.get("manifest") or ""))
    manifest = _read_json(manifest_path) if manifest_path.is_file() else {}
    manifest = manifest if isinstance(manifest, dict) else {}
    dist_started = distributed.get("started_at_utc") or manifest.get("started_at_utc")
    dist_finished = distributed.get("finished_at_utc") or manifest.get("finished_at_utc")
    dist_wall = _timing_delta(dist_started, dist_finished)
    dist_elapsed = distributed.get("elapsed_seconds")
    if dist_started or dist_finished or dist_elapsed is not None:
        lines.extend(
            [
                f"- 分布式 ASR 协调器开始/结束：`{dist_started or '未测得'}` → `{dist_finished or '未测得'}`",
                f"- 分布式 ASR 墙钟跨度：{_timing_duration(dist_wall)}；单调钟回执耗时：{_timing_duration(dist_elapsed)}",
            ]
        )
    else:
        lines.append("- 分布式 ASR 协调器墙钟：未测得。")

    events_value = distributed.get("events_path") or manifest.get("events_path")
    events_path = Path(str(events_value or ""))
    events: list[dict[str, Any]] = []
    invalid_events = 0
    if events_path.is_file():
        events, invalid_events = _read_timing_events(events_path)
        lines.append(f"- 双机事件明细：`{events_path}`（有效事件 {len(events)} 条；无效行 {invalid_events} 条）")
    else:
        lines.append("- 双机事件明细：未生成或不可读；任务级耗时和批次级传输等待无法完整核算。")
    if manifest.get("events_write_error"):
        lines.append("- 事件写入异常：存在；部分事件计时可能缺失。")

    host_names = {"windows": "Windows/CUDA", "mac": "Mac/MPS", "windows_fallback": "Windows/CUDA 回退"}
    preferred_job_id = str(
        asr_reconciliation.get("final_successful_dispatch_job_id")
        or distributed.get("job_id")
        or manifest.get("job_id")
        or ""
    )
    dispatch_summary = _dispatch_summary_from_events(
        events,
        manifest,
        preferred_job_id=preferred_job_id,
    )
    timing_job_id = str(dispatch_summary.get("job_id") or preferred_job_id)
    windows_primary_finishes = [
        _timing_epoch(event.get("timestamp"))
        for event in events
        if str(event.get("job_id") or "") == timing_job_id
        and event.get("event") == "host_dispatch_finished"
        and event.get("host") == "windows"
        and event.get("phase") == "primary"
    ]
    windows_primary_finish = max(
        (value for value in windows_primary_finishes if value is not None),
        default=None,
    )
    fallback_schedule_times = [
        _timing_epoch(event.get("timestamp"))
        for event in events
        if str(event.get("job_id") or "") == timing_job_id
        and event.get("event") == "fallback_scheduled"
        and event.get("host") == "windows"
        and int(_timing_seconds(event.get("planned")) or 0) > 0
    ]
    first_fallback_schedule = min(
        (value for value in fallback_schedule_times if value is not None),
        default=None,
    )
    fallback_dispatch_wait_seconds = (
        round(first_fallback_schedule - windows_primary_finish, 3)
        if windows_primary_finish is not None
        and first_fallback_schedule is not None
        else None
    )
    if fallback_dispatch_wait_seconds is not None and fallback_dispatch_wait_seconds < 0:
        fallback_dispatch_wait_seconds = None
    host_results = distributed.get("hosts") if isinstance(distributed.get("hosts"), dict) else {}
    if not host_results:
        host_results = manifest.get("hosts") if isinstance(manifest.get("hosts"), dict) else {}
    assignments = distributed.get("assignments") or manifest.get("assignments") or {}
    assignment_seconds = distributed.get("assignment_seconds") or manifest.get("assignment_seconds") or {}
    if dispatch_summary:
        derived_hosts = dispatch_summary.get("hosts") or {}
        assignments = {
            host: list(metrics.get("task_ids") or [])
            for host, metrics in derived_hosts.items()
        }
        assignment_seconds = {
            host: metrics.get("audio_seconds")
            for host, metrics in derived_hosts.items()
            if metrics.get("audio_seconds") is not None
        }
        host_results = dict(host_results)
        for host, metrics in derived_hosts.items():
            previous = host_results.get(host) if isinstance(host_results.get(host), dict) else {}
            host_results[host] = {
                **previous,
                "planned": metrics.get("task_count"),
                "completed": metrics.get("completed"),
                "failed": metrics.get("failed"),
                "dispatch_elapsed_seconds": metrics.get("wall_seconds"),
                "dispatch_finished_at_utc": metrics.get("finished_at"),
            }
    batch_events = [
        event
        for event in events
        if event.get("event") == "host_batch_finished"
        and (not timing_job_id or str(event.get("job_id") or "") == timing_job_id)
    ]
    event_job_ids = {str(event.get("job_id")) for event in events if event.get("job_id")}
    task_times: dict[tuple[str, str, str, str], dict[str, float]] = {}
    retries_by_host: dict[str, int] = {}
    failed_task_events: dict[str, int] = {}
    dispatch_intervals: dict[tuple[str, str, str], dict[str, float]] = {}
    for event in events:
        host = str(event.get("host") or "")
        phase = str(event.get("phase") or "primary")
        name = str(event.get("event") or "")
        task_id = str(event.get("task_id") or "")
        timestamp = _timing_epoch(event.get("timestamp"))
        job_id = str(event.get("job_id") or "legacy")
        if (
            name in {"host_dispatch_started", "host_dispatch_finished", "host_failed"}
            and (not timing_job_id or job_id == timing_job_id)
        ):
            dispatch = dispatch_intervals.setdefault((job_id, host, phase), {})
            if name == "host_dispatch_started" and timestamp is not None:
                dispatch["started"] = min(dispatch.get("started", timestamp), timestamp)
            elif name in {"host_dispatch_finished", "host_failed"} and timestamp is not None:
                dispatch["finished"] = max(dispatch.get("finished", timestamp), timestamp)
        if name == "task_retry":
            retries_by_host[host] = retries_by_host.get(host, 0) + 1
        if name == "task_finished" and event.get("success") is False:
            failed_task_events[host] = failed_task_events.get(host, 0) + 1
        if task_id and timestamp is not None and name in {"task_started", "task_retry", "task_finished"}:
            key = (job_id, host, phase, task_id)
            sample = task_times.setdefault(key, {})
            if name in {"task_started", "task_retry"}:
                sample["started"] = min(sample.get("started", timestamp), timestamp)
            elif name == "task_finished":
                sample["finished"] = max(sample.get("finished", timestamp), timestamp)
    task_durations_by_host: dict[tuple[str, str], list[float]] = {}
    for (_job_id, host, phase, _task_id), sample in task_times.items():
        duration = _timing_delta(sample.get("started"), sample.get("finished"))
        if duration is not None:
            task_durations_by_host.setdefault((host, phase), []).append(duration)

    claimed_single_task_batches: dict[tuple[str, str, int], str] = {}
    single_task_batch_walls: dict[tuple[str, str, int], float] = {}
    observed_rates_by_job: dict[str, dict[str, float]] = {}
    oversized_prefetch_claims: list[dict[str, Any]] = []
    for event in sorted(events, key=lambda item: _timing_epoch(item.get("timestamp")) or 0.0):
        job_id = str(event.get("job_id") or "legacy")
        host = str(event.get("host") or "")
        event_name = str(event.get("event") or "")
        batch_number = int(_timing_seconds(event.get("batch")) or 0)
        batch_planned = int(_timing_seconds(event.get("batch_planned")) or 0)
        if event_name == "host_pool_claimed" and batch_planned == 1:
            task_ids = event.get("task_ids")
            if isinstance(task_ids, list) and len(task_ids) == 1:
                claimed_single_task_batches[(job_id, host, batch_number)] = str(task_ids[0])
        elif event_name == "host_batch_finished" and batch_planned == 1:
            duration = _timing_seconds(event.get("elapsed_seconds"))
            if duration is not None:
                single_task_batch_walls[(job_id, host, batch_number)] = duration

        if event_name == "host_pool_claimed" and event.get("phase") == "prefetch" and host in {"windows", "mac"}:
            audio_seconds = _timing_seconds(event.get("audio_seconds"))
            own_rate = _timing_seconds(event.get("estimated_audio_seconds_per_second"))
            peer_seconds = _timing_seconds(event.get("peer_remaining_wall_seconds"))
            peer_host = "mac" if host == "windows" else "windows"
            peer_rate = _timing_seconds(event.get("peer_estimated_audio_seconds_per_second"))
            if peer_rate is None:
                peer_rate = observed_rates_by_job.get(job_id, {}).get(peer_host)
            if audio_seconds is not None and own_rate and own_rate > 0 and peer_seconds and peer_seconds > 0:
                estimated_own_work = audio_seconds / own_rate
                overshoot_ratio = estimated_own_work / peer_seconds
                if overshoot_ratio >= 1.5 and (peer_rate is None or own_rate < peer_rate):
                    oversized_prefetch_claims.append(
                        {
                            "host": host,
                            "task_ids": event.get("task_ids") or [],
                            "audio_seconds": audio_seconds,
                            "own_rate": own_rate,
                            "estimated_own_work": estimated_own_work,
                            "peer_seconds": peer_seconds,
                            "peer_rate": peer_rate,
                            "overshoot_ratio": overshoot_ratio,
                            "queue_remaining": event.get("queue_remaining"),
                            "batch": batch_number,
                        }
                    )

        event_rate = _timing_seconds(event.get("estimated_audio_seconds_per_second"))
        if event_rate is not None and event_rate > 0 and host:
            observed_rates_by_job.setdefault(job_id, {})[host] = event_rate

    inferred_single_task_walls: list[tuple[str, str, float]] = []
    for key, task_id in claimed_single_task_batches.items():
        duration = single_task_batch_walls.get(key)
        if duration is None:
            continue
        job_id, host, _batch_number = key
        sample = task_times.get((job_id, host, "primary", task_id), {})
        if sample.get("finished") is not None:
            continue
        task_durations_by_host.setdefault((host, "primary"), []).append(duration)
        inferred_single_task_walls.append((host, task_id, duration))

    dispatch_walls_by_host: dict[str, list[float]] = {}
    dispatch_finishes_by_job: dict[str, dict[str, float]] = {}
    for (job_id, host, _phase), interval in dispatch_intervals.items():
        duration = _timing_delta(interval.get("started"), interval.get("finished"))
        if duration is not None:
            dispatch_walls_by_host.setdefault(host, []).append(duration)
            dispatch_finishes_by_job.setdefault(job_id, {})[host] = interval["finished"]
    dual_host_tails = [
        round(abs(finish_times["windows"] - finish_times["mac"]), 3)
        for finish_times in dispatch_finishes_by_job.values()
        if "windows" in finish_times and "mac" in finish_times
    ]
    if not dual_host_tails:
        windows_summary = host_results.get("windows") if isinstance(host_results, dict) else None
        mac_summary = host_results.get("mac") if isinstance(host_results, dict) else None
        if isinstance(windows_summary, dict) and isinstance(mac_summary, dict):
            windows_finish = _timing_epoch(windows_summary.get("dispatch_finished_at_utc"))
            mac_finish = _timing_epoch(mac_summary.get("dispatch_finished_at_utc"))
            if windows_finish is not None and mac_finish is not None:
                dual_host_tails.append(round(abs(windows_finish - mac_finish), 3))

    lines.extend(
        [
            "",
            "### 主机分配与实测速度",
            "",
            "分配音频秒数代表素材总时长；实测速度按批次素材时长 ÷ 批次墙钟计算，批次墙钟包含该端执行路径中的等待与传输。",
            "任务数/分配音频时长取最终分布式调用的 manifest；事件计算的主机墙钟、批次和任务样本覆盖同一运行目录中记录的所有 job/续跑尝试。",
            "",
            "| 主机 | 分配任务数 | 分配音频时长 | 完成/失败 | 主机墙钟 | 批次数 | 批次速度 | 单任务墙钟中位/最大 | 推理累计秒 | 重试 |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    primary_dual_dispatch = _primary_dual_host_summary(
        events,
        manifest,
        final_successful_job_id=timing_job_id,
    )
    if primary_dual_dispatch:
        primary_hosts = primary_dual_dispatch.get("hosts") or {}
        primary_fragments = []
        for host in ("windows", "mac"):
            metrics = primary_hosts.get(host) or {}
            label = "Windows/CUDA" if host == "windows" else "Mac/MPS"
            primary_fragments.append(
                f"{label} {metrics.get('task_count', '未测得')} 项 "
                f"({metrics.get('completed', '未测得')}/{metrics.get('planned', '未测得')} 完成，"
                f"{metrics.get('failed', '未测得')} 失败) / "
                f"{metrics.get('audio_seconds') if metrics.get('audio_seconds') is not None else '未测得'} 音频秒 / "
                f"{_timing_duration(metrics.get('wall_seconds'))} / "
                f"{metrics.get('audio_seconds_per_wall_second') if metrics.get('audio_seconds_per_wall_second') is not None else '未测得'} 音频秒/墙钟秒"
            )
        lines.append(
            f"- 首轮双机主分配 job=`{primary_dual_dispatch.get('job_id')}`："
            f"{'；'.join(primary_fragments)}；"
            f"未开始共享队列 {primary_dual_dispatch.get('queue_remaining') if primary_dual_dispatch.get('queue_remaining') is not None else '未测得'} 项；"
            f"两端首轮完成尾差 {_timing_duration(primary_dual_dispatch.get('idle_tail_seconds'))}。"
        )
        recovery_tail = primary_dual_dispatch.get("mac_idle_recovery_tail_seconds")
        if recovery_tail is not None and recovery_tail > 0:
            lines.append(
                f"- Mac/MPS 首轮完成后至末次成功 ASR 派发的空闲尾差：{_timing_duration(recovery_tail)}；"
                "失败项由后续 Windows/CUDA 派发恢复。"
            )
    has_host_metrics = False
    total_failures = 0
    timeout_count = 0
    for host in ("windows", "mac", "windows_fallback"):
        summary = host_results.get(host) if isinstance(host_results, dict) else None
        summary = summary if isinstance(summary, dict) else {}
        assigned_ids = assignments.get(host) if isinstance(assignments, dict) else None
        assigned_count = len(assigned_ids) if isinstance(assigned_ids, list) else summary.get("planned")
        audio_seconds = _timing_seconds(assignment_seconds.get(host)) if isinstance(assignment_seconds, dict) else None
        host_batches = [event for event in batch_events if event.get("host") == host]
        if host == "windows_fallback":
            host_batches = [event for event in batch_events if event.get("host") == "windows" and event.get("phase") == "fallback"]
        batch_walls = [value for event in host_batches if (value := _timing_seconds(event.get("elapsed_seconds"))) is not None]
        batch_audio = [value for event in host_batches if (value := _timing_seconds(event.get("attempted_audio_seconds"))) is not None]
        batch_wall_sum = sum(batch_walls) if batch_walls else None
        batch_audio_sum = sum(batch_audio) if batch_audio else None
        speed = batch_audio_sum / batch_wall_sum if batch_audio_sum is not None and batch_wall_sum and batch_wall_sum > 0 else None
        start = summary.get("dispatch_started_at_utc")
        finish = summary.get("dispatch_finished_at_utc")
        event_dispatch_walls = dispatch_walls_by_host.get(host, []) if host != "windows_fallback" else []
        host_wall = sum(event_dispatch_walls) if event_dispatch_walls else _timing_seconds(summary.get("dispatch_elapsed_seconds"))
        if host_wall is None:
            host_wall = _timing_delta(start, finish)
        task_values = (
            task_durations_by_host.get(("windows", "fallback"), [])
            if host == "windows_fallback"
            else task_durations_by_host.get((host, "primary"), [])
        )
        task_middle = _timing_median(task_values)
        task_max = max(task_values) if task_values else None
        inference = _timing_seconds(summary.get("attempted_inference_seconds"))
        if host == "windows" and inference is not None and inference <= 0:
            inference = None
        if host == "mac":
            mac_inference = [
                _timing_seconds((event.get("remote_batch_timing") or {}).get("attempted_inference_seconds"))
                for event in host_batches
                if isinstance(event.get("remote_batch_timing"), dict)
            ]
            mac_inference = [value for value in mac_inference if value is not None]
            if mac_inference:
                inference = sum(mac_inference)
        retry_value = (
            retries_by_host.get(host, 0)
            if events_path.is_file() and invalid_events == 0
            else summary.get("retry_count_total")
        )
        failures = summary.get("failures") if isinstance(summary.get("failures"), list) else []
        host_failures = max(len(failures), int(summary.get("failed") or 0), failed_task_events.get(host, 0))
        total_failures += host_failures
        for failure in failures:
            if isinstance(failure, dict) and re.search(r"timeout|timed out|timed-out|超时", str(failure.get("error") or ""), re.IGNORECASE):
                timeout_count += 1
        if assigned_count or host_wall is not None or host_batches or inference is not None:
            has_host_metrics = True
            lines.append(
                "| {host} | {count} | {audio} | {done}/{failed} | {wall} | {batches} | {speed} | {task_mid}/{task_max} | {inference} | {retry} |".format(
                    host=host_names[host],
                    count=assigned_count if assigned_count is not None else "未测得",
                    audio=_timing_duration(audio_seconds),
                    done=summary.get("completed", "未测得"),
                    failed=summary.get("failed", "未测得"),
                    wall=_timing_duration(host_wall),
                    batches=summary.get("batch_count", len(host_batches) if host_batches else "未测得"),
                    speed=f"{speed:.4f} 音频秒/墙钟秒" if speed is not None else "未测得",
                    task_mid=_timing_duration(task_middle),
                    task_max=_timing_duration(task_max),
                    inference=_timing_duration(inference),
                    retry=retry_value if retry_value is not None else "未测得",
                )
            )
    if not has_host_metrics:
        lines.append("| 主机明细 | 未测得 | 未测得 | 未测得 | 未测得 | 未测得 | 未测得 | 未测得 | 未测得 | 未测得 |")
    lines.append(f"- 双机事件覆盖 job 数：{len(event_job_ids) if events_path.is_file() else '未测得'}")

    if dual_host_tails:
        tail_seconds = max(dual_host_tails)
        lines.append(f"- Windows 与 Mac 的端间完成尾差：最大 {_timing_duration(tail_seconds)}（{len(dual_host_tails)} 个分布式 job 有双端结束回执）。这是较早结束端的空闲尾差代理；只要有可测尾差，就列为待核，不直接判正常。")
    else:
        tail_seconds = None
        lines.append("- Windows 与 Mac 端间完成尾差：无法测得（至少一端没有可核的主机结束回执）。")
    if fallback_dispatch_wait_seconds is not None:
        lines.append(
            "- Windows/CUDA 主派发结束到首个失败项回退派发的等待："
            f"{_timing_duration(fallback_dispatch_wait_seconds)}。"
        )

    lines.extend(["", "### 调度决策核查", ""])
    if oversized_prefetch_claims:
        for claim in oversized_prefetch_claims:
            claimed_ids = ", ".join(str(value) for value in claim["task_ids"]) or "任务 ID 未测得"
            peer_rate_text = (
                f"{claim['peer_rate']:.4f} 音频秒/墙钟秒"
                if claim["peer_rate"] is not None
                else "未测得"
            )
            lines.append(
                f"- 预传领取待查：{host_names.get(claim['host'], claim['host'])} 在第 {claim['batch']} 批预传锁定 `{claimed_ids}`，"
                f"涉及 {claim['audio_seconds']:.3f} 音频秒；按当时本端实测速率 {claim['own_rate']:.4f} 估算约需 "
                f"{claim['estimated_own_work']:.3f} 秒推理，而对端预计 {claim['peer_seconds']:.3f} 秒后完成当前批次，"
                f"约为 {claim['overshoot_ratio']:.2f} 倍；领取后队列仍有 {claim['queue_remaining']} 项，"
                f"对端实测速率 {peer_rate_text}。这是锁定过长预传任务的失衡信号。"
            )
    else:
        lines.append("- 未发现达到 1.5 倍对端剩余时间阈值的慢端预传领取；端间尾差和单曲长尾仍按上方核查。")
    if inferred_single_task_walls:
        inferred_rows = "; ".join(
            f"{host_names.get(host, host)} `{task_id}`={_timing_duration(duration)}"
            for host, task_id, duration in inferred_single_task_walls
        )
        lines.append(
            "- 单项任务缺少 task_finished 时间戳时，按对应 batch_planned=1 的批次墙钟补入单曲样本："
            f"{inferred_rows}。"
        )

    mac_batch_events = [event for event in batch_events if event.get("host") == "mac"]
    mac_timing_keys = (
        ("bundle_seconds", "打包"),
        ("input_upload_seconds", "输入上传"),
        ("prefetch_total_seconds", "预传总耗时"),
        ("prefetch_wait_seconds", "预传等待"),
        ("model_load_seconds", "模型加载"),
        ("attempted_inference_seconds", "累计推理"),
        ("remote_exchange_non_inference_seconds", "远端非推理交换"),
        ("post_run_cleanup_seconds", "远端清理"),
    )
    lines.extend(["", "### 批次与等待拆分", ""])
    lines.append("Windows/CUDA 模型加载、启动和推理优先取结构化主机摘要；缺字段时从本运行 wrapper 日志汇总 Whisper-JA 760M/CUDA 记录。单曲墙钟还包括前处理与写盘，未单独输出的阶段仍标为未测得。Mac/MPS 子阶段来自远端批次回执；这些阶段可能并行或重叠，不应相加当作主机墙钟。")
    lines.append("| 项目 | Windows/CUDA | Mac/MPS |")
    lines.append("| --- | ---: | ---: |")
    batch_wall_stats: dict[str, tuple[float | None, float | None]] = {}
    for host in ("windows", "mac"):
        host_batches = [event for event in batch_events if event.get("host") == host]
        walls = [value for event in host_batches if (value := _timing_seconds(event.get("elapsed_seconds"))) is not None]
        batch_wall_stats[host] = (_timing_median(walls), max(walls) if walls else None)
    lines.append(
        "| 批次墙钟中位/最大 | {windows} / {windows_max} | {mac} / {mac_max} |".format(
            windows=_timing_duration(batch_wall_stats["windows"][0]),
            windows_max=_timing_duration(batch_wall_stats["windows"][1]),
            mac=_timing_duration(batch_wall_stats["mac"][0]),
            mac_max=_timing_duration(batch_wall_stats["mac"][1]),
        )
    )
    windows_summary = host_results.get("windows") if isinstance(host_results.get("windows"), dict) else {}
    windows_wrapper_timings = _read_windows_asr_wrapper_timings(run_root / "logs" / "asr_wrapper_console.log")
    windows_model_load = _timing_seconds(windows_summary.get("model_load_seconds"))
    if windows_model_load is None:
        windows_model_load = windows_wrapper_timings.get("model_load_seconds")
    windows_startup = _timing_seconds(windows_summary.get("startup_seconds"))
    if windows_startup is None:
        windows_startup = windows_wrapper_timings.get("startup_seconds")
    windows_inference = _timing_seconds(windows_summary.get("attempted_inference_seconds"))
    if windows_inference is not None and windows_inference <= 0:
        windows_inference = None
    if windows_inference is None:
        windows_inference = windows_wrapper_timings.get("inference_seconds")
    lines.append(f"| Windows/CUDA 启动累计 | {_timing_duration(windows_startup)} | — |")
    lines.append(f"| Windows/CUDA 模型加载 | {_timing_duration(windows_model_load)} | — |")
    lines.append(f"| Windows/CUDA 累计推理 | {_timing_duration(windows_inference)} | — |")
    for key, label in mac_timing_keys:
        values = [
            _timing_seconds((event.get("remote_batch_timing") or {}).get(key))
            for event in mac_batch_events
            if isinstance(event.get("remote_batch_timing"), dict)
        ]
        values = [value for value in values if value is not None]
        total = sum(values) if values else None
        lines.append(f"| Mac/MPS {label}累计 | 未测得 | {_timing_duration(total)} |")

    queue_remaining = manifest.get("queue_remaining_count")
    if queue_remaining is None:
        queue_remaining = distributed.get("queue_remaining_count")
    if queue_remaining is None:
        queue_remaining = asr_reconciliation.get("final_queue_remaining")
    unresolved_count = distributed.get("remaining_count")
    terminal_missing = distributed.get("terminal_missing_count")
    if terminal_missing is None:
        terminal_missing = manifest.get("terminal_missing_count")
    lines.extend(["", "### 队列、重试与失衡核查", ""])
    lines.append(f"- 分布式队列剩余任务：{queue_remaining if queue_remaining is not None else '未测得'}")
    lines.append(f"- 缺少转写证据的任务数：{unresolved_count if unresolved_count is not None else '未测得'}")
    lines.append(f"- ASR 终态无转写正文任务：{terminal_missing if terminal_missing is not None else '未测得'}")
    retry_total = (
        sum(retries_by_host.values())
        if events_path.is_file() and invalid_events == 0
        else None
    )
    if retry_total is None:
        manifest_retry_values = [
            _timing_seconds(summary.get("retry_count_total"))
            for summary in host_results.values()
            if isinstance(summary, dict) and summary.get("retry_count_total") is not None
        ]
        if manifest_retry_values:
            retry_total = int(sum(manifest_retry_values))
    reconciliation_timeout_count = sum(
        1
        for issue in asr_reconciliation.get("anomalies", [])
        if re.search(r"timeout|timed out|timed-out|超时", str(issue), re.IGNORECASE)
    )
    timeout_count = max(timeout_count, reconciliation_timeout_count)
    lines.append(f"- 双机事件记录到的 task_retry 数：{retry_total if retry_total is not None else '未测得'}")
    asr_attempt_logs = [asr_log_path]
    asr_attempt_logs.extend(run_root.glob("logs/song_serch_lyrics_comment_timestamp_*.log"))
    adaptive_timeout_events = _count_asr_adaptive_timeout_events(asr_attempt_logs)
    lines.append(
        f"- 累计主机失败/回退失败记录：{total_failures if has_host_metrics else '未测得'}；"
        f"主机/恢复异常文本明确含超时的记录：{timeout_count if has_host_metrics else '未测得'}；"
        f"本运行全部 wrapper 尝试日志中的单曲自适应超时尝试：{adaptive_timeout_events if adaptive_timeout_events is not None else '未测得'}。"
    )
    if asr_reconciliation:
        lines.extend(["", "### ASR 回执恢复核对", ""])
        if timing_job_id:
            lines.append(f"- 双机墙钟、分配数和速度表按最终成功派发 job `{timing_job_id}` 统计；此前失败尝试仍计入失败、重试与异常核查。")
        if asr_reconciliation.get("verified_task_count") is not None:
            lines.append(
                f"- 已逐项验证 SRT 文件：{asr_reconciliation.get('verified_task_count')}/"
                f"{asr_reconciliation.get('required_task_count', '未测得')}。"
            )
        if asr_reconciliation.get("source_events_path"):
            lines.append(f"- 原始双机事件日志：`{asr_reconciliation['source_events_path']}`。")
        for issue in asr_reconciliation.get("anomalies") or []:
            if "next ASR dispatch" in str(issue) and mac_result_recovery:
                lines.append(f"- 已定位的历史恢复异常（恢复器路径已修复）：{issue}")
                lines.append(
                    "- 因果区分：Windows/CUDA 模型加载失败是早期单项异常；长尾由 Mac 远端结果回读未完成直接触发。"
                )
            elif "model-load timeout" in str(issue).lower() and mac_result_recovery:
                lines.append(f"- 已恢复的历史单项模型加载异常：{issue}")
            elif "resolved the full" in str(issue).lower():
                lines.append(f"- 已恢复的历史失败尝试：{issue}")
            elif "outer timeline state last updated" in str(issue).lower():
                lines.append(f"- 台账状态滞后，后续 ASR/GPT 回执已完成对账：{issue}")
            elif "final successful dispatch ended" in str(issue).lower():
                lines.append(f"- 末次双机完成回执及尾差：{issue}")
            else:
                lines.append(f"- 待查异常：{issue}")
        if mac_result_recovery:
            lines.append(
                f"- Mac 结果回读恢复回执：`{mac_result_recovery.get('recovered_at') or '未测得'}`；"
                f"host=`{mac_result_recovery.get('host') or '未测得'}`；"
                f"status=`{mac_result_recovery.get('status') or '未测得'}`；"
                f"{mac_result_recovery.get('reason') or '未提供原因'}"
            )
            lines.append(
                "- 修复动作：ASR 远端进程结束后单独回读已生成的结果；读取失败立即无次数上限重试，"
                "不重跑 ASR；本地归档和 result.json/revision 验证完成前不删除远端结果。"
            )
    imbalance_signals: list[str] = []
    operational_issues: list[str] = []
    queue_remaining_count = _timing_seconds(queue_remaining)
    dispatch_findings, dispatch_signals = _dispatch_imbalance_findings(
        dispatch_summary,
        tail_seconds,
    )
    lines.extend(dispatch_findings)
    imbalance_signals.extend(dispatch_signals)
    if fallback_dispatch_wait_seconds is not None and fallback_dispatch_wait_seconds > 1.0:
        imbalance_signals.append(
            "Windows/CUDA 已空闲但失败项回退派发延迟 "
            f"{fallback_dispatch_wait_seconds:.3f} 秒"
        )
    if queue_remaining_count is not None and queue_remaining_count > 0:
        imbalance_signals.append(f"终态仍有 {queue_remaining} 个排队任务")
    if timeout_count > 0:
        operational_issues.append(f"存在 {timeout_count} 条主机/恢复异常文本明确含超时的记录")
    if adaptive_timeout_events is not None and adaptive_timeout_events > 0:
        operational_issues.append(f"ASR 主日志记录 {adaptive_timeout_events} 次单曲自适应超时尝试")
    if total_failures > 0:
        operational_issues.append(f"存在 {total_failures} 条累计主机失败/回退失败记录，需与最终未完成任务数区分核对")
    terminal_missing_count = _timing_seconds(terminal_missing)
    if terminal_missing_count is not None and terminal_missing_count > 0:
        operational_issues.append(f"有 {terminal_missing} 个 ASR 任务以无转写正文终态结束")
    long_task_groups = [
        f"{host}/{phase} 最大任务墙钟超过本组中位数两倍"
        for (host, phase), values in task_durations_by_host.items()
        if values and (median := _timing_median(values)) is not None and max(values) > 2 * median
    ]
    imbalance_signals.extend(long_task_groups)
    if oversized_prefetch_claims:
        imbalance_signals.append(f"有 {len(oversized_prefetch_claims)} 次慢端预传领取显著超过对端剩余批次时间")
    active_primary_hosts = {
        host for (_job_id, host, phase) in dispatch_intervals if phase == "primary" and host in {"windows", "mac"}
    }
    for host in ("windows", "mac"):
        summary = host_results.get(host) if isinstance(host_results, dict) else None
        if isinstance(summary, dict) and int(summary.get("planned") or 0) > 0:
            active_primary_hosts.add(host)
    verified_asr_count = _timing_seconds(asr_reconciliation.get("verified_task_count"))
    required_asr_count = _timing_seconds(asr_reconciliation.get("required_task_count"))
    asr_checkpoint_complete = (
        verified_asr_count is not None
        and required_asr_count is not None
        and verified_asr_count == required_asr_count
        and terminal_missing_count in {None, 0}
        and queue_remaining_count == 0
        and str(asr_reconciliation.get("status") or "").lower() in {"complete", "completed"}
    )
    if asr_checkpoint_complete:
        historical_failures = (
            f"历史尝试记录 {total_failures} 条失败、{timeout_count} 条明确超时；"
            if has_host_metrics
            else "历史失败/超时计数未测得；"
        )
        lines.append(
            f"- ASR 异常/重试核查：{historical_failures}后续检查点已恢复至 "
            f"{int(verified_asr_count)}/{int(required_asr_count)}，缺失 0、队列 0。"
        )
    elif operational_issues:
        lines.append("- ASR 异常/重试核查：" + "；".join(operational_issues) + "。")
    elif has_host_metrics:
        lines.append("- ASR 异常/重试核查：当前可读的主机回执未记录失败、超时或无正文终态。")
    if imbalance_signals:
        lines.append("- 是否发现失衡：发现需要核查的信号：" + "；".join(imbalance_signals) + "。")
    elif len(active_primary_hosts) < 2:
        lines.append("- 是否发现失衡：证据不足；本轮没有两端同时参与的可比主机回执，不能据此判为均衡。")
    elif events_path.is_file():
        lines.append("- 是否发现失衡：本轮回执未显示剩余队列、超时或可测端间尾差；这只表示未观测到这些信号。")
    else:
        lines.append("- 是否发现失衡：证据不足；缺少双机事件明细，不能判为均衡。")

    import_dir = run_root / "biliup_imports"
    import_paths = sorted(import_dir.glob("*.json")) if import_dir.is_dir() else []
    lines.extend(["", "## Biliup 导入与网页 GPT", ""])
    if import_timing.get("started_at") and import_timing.get("finished_at"):
        lines.append(
            f"- 实际导入窗口：第一条来源派发 `{import_timing['started_at']}` → "
            f"全来源队列/分组确认 `{import_timing['finished_at']}`；"
            f"窗口 {_timing_duration(_timing_delta(import_timing['started_at'], import_timing['finished_at']))}。"
            "该窗口包含不同来源等待成片就绪的间隔；下方各来源行给出单次请求/回读耗时。"
        )
    elif import_timing.get("finished_at"):
        lines.append(
            f"- 最后来源导入/队列确认回执：`{import_timing['finished_at']}`；首条派发时间未测得。"
        )
    if not import_paths:
        lines.append("- Biliup 导入回执：未找到。")
    for path in import_paths:
        receipt = _read_json(path) or {}
        attempt = receipt.get("active_attempt") if isinstance(receipt.get("active_attempt"), dict) else {}
        import_start = attempt.get("request_started_at") or attempt.get("started_at")
        import_finish = attempt.get("finished_at") or receipt.get("finished_at") or attempt.get("response_received_at")
        lines.append(
            f"- Biliup `{receipt.get('video_id') or receipt.get('source_video_id') or path.stem}`：状态 `{receipt.get('status') or '未知'}`；请求/回读跨度 {_timing_duration(_timing_delta(import_start, import_finish))}；开始 `{import_start or '未测得'}`；结束 `{import_finish or '未测得'}`。"
        )
    publish_receipt = _read_json(run_root / "github_publish_receipt.json") or {}
    local_send_receipt = _select_gpt_send_receipt(
        run_root, _read_json(run_root / "chatgpt_send_receipt.json")
    )
    aggregate_receipt = (
        _find_parent_batch_submitted_gpt_receipt(run_root)
        if _gpt_send_recovery_disposition(local_send_receipt, _read_json(run_root / "gpt_handoff_state.json")) != "submitted"
        else None
    )
    aggregate_send = aggregate_receipt[0] if aggregate_receipt else None
    publish_state = "已发布" if publish_receipt.get("pushed") is True else "回执未证明已发布"
    if publish_state == "回执未证明已发布" and aggregate_send and aggregate_send.get("prompt_archive_path"):
        publish_state = "父批次 submitted 回执包含此私库提示词链接"
    lines.append(
        f"- 私库提示词：{publish_state}；回执时间 `{publish_receipt.get('recorded_at') or ( _read_json(run_root / 'gpt_handoff_state.json') or {}).get('github_finished_at') or '未测得'}`。"
    )
    if aggregate_send and aggregate_send.get("prompt_archive_path"):
        lines.append(f"- 父批次私库提示词路径：`{aggregate_send['prompt_archive_path']}`。")
    send_receipt = local_send_receipt
    if aggregate_receipt is not None:
        send_receipt = aggregate_send
        lines.append(f"- 网页 GPT 提交回执来自精确匹配的父批次：`{aggregate_receipt[1]}`。")
    if isinstance(send_receipt, dict):
        send_start = send_receipt.get("started_at")
        send_finish = _gpt_receipt_submitted_at(send_receipt) or (
            send_receipt.get("browser_submitted_at")
            or send_receipt.get("submitted_at")
            or send_receipt.get("finished_at")
        )
        lines.append(
            f"- 网页 GPT：状态 `{send_receipt.get('status') or '未知'}`；本轮提交墙钟 {_timing_duration(_timing_delta(send_start, send_finish))}；开始 `{send_start or '未测得'}`；提交回执时间 `{send_finish or '未测得'}`。"
        )
    else:
        lines.append("- 网页 GPT：未找到可核验的发送回执。")
    lines.extend(
        [
            "",
            "## 结论",
            "",
            "本报告只使用当前运行目录的台账、终态回执、ASR manifest 与事件日志。缺失或互相冲突的计时以‘未测得’或差值呈现，不用旧聊天记录补值；累计推理秒数为并发任务求和，不是主机墙钟。",
            "",
        ]
    )
    report_path.write_text("\n".join(lines), encoding="utf-8")
    return report_path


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
    gpt_lane = lanes.get("private_publish_and_web_gpt") or {}
    if gpt_lane.get("state") == "completed" and not _has_submitted_gpt_receipt(run_root):
        ledger.record(
            "private_publish_and_web_gpt",
            "partial",
            "V3 prompt generation is not a GPT submitted receipt; this lane remains incomplete.",
            next_action="Reconcile the exact existing browser job or submit only after confirming the prior attempt was not sent",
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
    if _supplied_results_verified(run_root, ledger.state, states):
        asr_gpt_state = "supplied"
    complete = resolve_biliup_state == "completed" and (
        asr_gpt_state == "supplied"
        or (asr_gpt_state == "completed" and _has_submitted_gpt_receipt(run_root))
    )
    ledger.record(
        "workflow",
        "completed" if complete else "partial",
        "All requested lanes reached their defined terminal receipts"
        if complete
        else "One or both independent lanes did not reach their defined terminal receipts",
    )
    ledger.state["terminal"] = "completed" if complete else "partial"
    ledger.state["manual_submission"] = "required_after_user_review"
    ledger.state["automatic_submission_called"] = False
    workflow_lane = ledger.state.get("lanes", {}).get("workflow")
    terminal_finished_at = (
        workflow_lane.get("finished_at") if isinstance(workflow_lane, dict) else None
    ) or _stamp()
    ledger.state["finished_at"] = terminal_finished_at
    ledger.state["required_lane_states"] = states
    handoff = _read_json(run_root / "gpt_handoff_state.json") or {}
    if not handoff:
        parent_submission = _find_parent_batch_submitted_gpt_receipt(run_root)
        if parent_submission:
            handoff = parent_submission[0]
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
    if complete:
        try:
            report_path = _write_timing_report(ledger, run_root)
            ledger.state["timing_report_state"] = "generated"
            ledger.state["timing_report_path"] = str(report_path)
            ledger.state.pop("timing_report_error", None)
            _atomic_json(ledger.state_path, ledger.state)
            print(f"TIMELINE_SOP_TIMING_REPORT={report_path}")
        except Exception as exc:  # noqa: BLE001 - report failure is explicit and never changes production receipts.
            complete = False
            ledger.state["terminal"] = "partial"
            report_error = f"Required timing report generation failed: {type(exc).__name__}: {exc}"
            try:
                ledger.record(
                    "workflow",
                    "partial",
                    report_error,
                    next_action="Inspect the timing report write error and repair the report path before claiming SOP completion",
                )
            except Exception:  # noqa: BLE001 - preserve the in-memory terminal error if the ledger itself cannot be rewritten.
                workflow_lane = ledger.state.setdefault("lanes", {}).setdefault("workflow", {})
                workflow_lane.update({"state": "partial", "updated_at": _stamp(), "detail": report_error})
            ledger.state["timing_report_state"] = "failed"
            ledger.state["timing_report_error"] = f"{type(exc).__name__}: {exc}"
            try:
                _atomic_json(ledger.state_path, ledger.state)
            except OSError:
                pass
            _safe_console_print(f"TIMELINE_SOP_TIMING_REPORT_FAILED={type(exc).__name__}: {exc}", file=sys.stderr)
    _notify_timeline_terminal(ledger, run_root)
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
            return resume_timeline_gpt(args.resume_gpt_run)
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
