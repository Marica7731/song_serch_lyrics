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
from datetime import datetime
from pathlib import Path
from typing import Any, Callable


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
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


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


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
        self.state["updated_at"] = _stamp()
        self.state["elapsed_seconds"] = round(
            self.elapsed_offset_seconds + time.monotonic() - self.started_monotonic,
            3,
        )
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
        print(
            f"[{event['timestamp']}] +{event['elapsed_seconds']:.1f}s [{lane}] {state}{suffix}",
            flush=True,
        )


class TimelineRunLock:
    def __init__(self, timeline_number: int):
        self.path = RUNS_ROOT / ".locks" / "ActiveTimelineSop.lock"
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
    for line in lines:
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
    from app.cli import _build_edl_timeline_text, _merge_gpt_prompt
    from scripts.chatgpt_web_bridge import (
        ensure_default_browser_bridge,
        load_bridge_settings,
        prepare_background_chatgpt_tab,
        send_to_default_browser_chatgpt,
    )
    from scripts.publish_prompts_github import publish

    handoff_state: dict[str, Any] = dict(
        existing_handoff_state
        or {
            "updated_at": _stamp(),
            "github_state": "starting",
            "chatgpt_state": "waiting",
        }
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

    if existing_handoff_state is not None:
        merged_path = Path(str(handoff_state.get("prompt_path") or "")).resolve()
        raw_links = [str(item) for item in (handoff_state.get("github_raw_links") or [])]
        receipt_links = [str(item) for item in ((existing_publish_result or {}).get("raw_links") or [])]
        archive_root = str((existing_publish_result or {}).get("target") or "")
        archived_prompt_path = Path(archive_root) / merged_path.name if archive_root else Path()
        if (
            merged_path.parent != run_root.resolve()
            or not merged_path.is_file()
            or not existing_publish_result
            or existing_publish_result.get("pushed") is not True
            or not raw_links
            or raw_links != receipt_links
            or str(handoff_state.get("github_target") or "")
            != str(existing_publish_result.get("target") or "")
            or str(handoff_state.get("prompt_archive_path") or "")
            != str(archived_prompt_path)
        ):
            raise RuntimeError("saved pre-send GPT handoff does not match its completed private publish receipt")
        handoff_state.update(
            {
                "github_state": "completed",
                "chatgpt_state": "starting_bridge",
                "updated_at": _stamp(),
            }
        )
        _atomic_json(state_path, handoff_state)
    else:
        _atomic_json(state_path, handoff_state)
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
        merged_path = run_root / "网页版GPT大搜歌提示词.md"
        merge_result = _merge_gpt_prompt(
            [str(path) for path in prompt_paths],
            output=str(merged_path),
            timeline_text=timeline_text,
            biliup_context=None,
        )
        archive_target = publish(
            Path(str(merge_result["output"])),
            prompt_paths,
            run_root.name,
            comment_jsons=[run_root / "youtube_comment_raw" / f"{video_id}.info.json" for video_id in all_source_ids],
            allow_unverified_comments=True,
        )
        _atomic_json(run_root / "github_publish_receipt.json", archive_target)
        if not archive_target.get("pushed") or not archive_target.get("raw_links"):
            handoff_state.update(
                {
                    "prompt_path": str(merge_result["output"]),
                    "github_state": "failed",
                    "github_detail": str(archive_target.get("reason") or "private prompt push did not complete"),
                    "updated_at": _stamp(),
                }
            )
            _atomic_json(state_path, handoff_state)
            raise RuntimeError(handoff_state["github_detail"])
        raw_links = [str(item) for item in archive_target["raw_links"]]
        archived_prompt_path = Path(str(archive_target["target"])) / Path(str(merge_result["output"])).name
        handoff_state.update(
            {
                "prompt_path": str(merge_result["output"]),
                "prompt_count": len(prompt_paths),
                "prompt_archive_path": str(archived_prompt_path),
                "github_state": "completed",
                "github_target": str(archive_target.get("target") or ""),
                "github_raw_links": raw_links,
                "github_finished_at": _stamp(),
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
            and publish_done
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
            "github_publish_receipt.json", ("pushed", "published")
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
) -> int:
    if not 1 <= timeline_number <= 999:
        raise ValueError("timeline number must be between 1 and 999")
    attempt_started = datetime.now().astimezone()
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
    run_id = attempt_started.strftime("%Y%m%dT%H%M%S") + f"_Timeline{timeline_number}_{os.getpid()}"
    run_root = RUNS_ROOT / run_id
    run_root.mkdir(parents=False, exist_ok=False)
    log_dir = run_root / "logs"
    log_dir.mkdir()
    ledger = RunLedger(
        run_root,
        timeline_number,
        started_at=t0.isoformat(timespec="milliseconds"),
        elapsed_offset_seconds=elapsed_offset_seconds,
    )
    if _on_run_root is not None:
        _on_run_root(run_root)
    lock = TimelineRunLock(timeline_number)
    try:
        lock.acquire()
    except Exception as exc:
        ledger.record("workflow", "failed", f"{type(exc).__name__}: {exc}")
        lock.release()
        return _finish_run(ledger, run_root)
    executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix=f"timeline-{timeline_number}")
    future_account: Future[int] | None = None
    future_import: Future[dict[str, Any]] | None = None
    future_gpt: Future[dict[str, Any]] | None = None
    pending_import: dict[str, Any] | None = None
    import_receipts: dict[str, dict[str, Any]] = {}
    stability: dict[str, tuple[tuple[Any, ...], float]] = {}
    asr_summary: dict[str, Any] | None = None
    gpt_result: dict[str, Any] | None = None
    account_uid: int | None = None
    render_started_epoch: float | None = None
    resolve_console = run_root / "logs" / "resolve_render_worker.log"
    render_state_path = run_root / "resolve_render_state.json"
    asr_console = run_root / "logs" / "asr_wrapper_console.log"
    run_meta = {
        "run_id": run_id,
        "timeline_number": timeline_number,
        "started_at": ledger.state["started_at"],
        "attempt_started_at": attempt_started.isoformat(timespec="milliseconds"),
        "continued_from_run_ids": list(continued_from_run_ids or []),
        "run_root": str(run_root),
        "render_output_root": str(RENDER_OUTPUT_ROOT),
        "render_output_layout": "<render_output_root>/<Source Name without extension>",
        "manual_submission_required": True,
        "automatic_submission_called": False,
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
            if worker_exit_code is None:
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
            ledger.record("asr", "skipped", "ALE/EDL export is required to start the recognition lane")
            return _finish_run(ledger, run_root)

        sources = _read_source_manifest(run_root)
        if not sources:
            ledger.record("asr", "failed", "Export receipt exists but source manifest has no valid video IDs")
            return _finish_run(ledger, run_root)
        _atomic_json(run_root / "source_import_plan.json", {"sources": sources})
        ledger.record(
            "asr",
            "running",
            expected_checkpoint="full-folder-identify completes ASR and writes per-source web search prompts",
        )
        asr_process: subprocess.Popen[Any] | None = None
        asr_reader: threading.Thread | None = None
        asr_start_monotonic = time.monotonic()
        asr_done = False
        asr_error = ""
        try:
            asr_process, asr_reader = _start_asr(run_root, log_dir, asr_console)
        except Exception as exc:  # noqa: BLE001 - Resolve rendering and Biliup imports remain independent.
            asr_done = True
            asr_error = f"{type(exc).__name__}: {exc}"
            ledger.record("asr", "failed", asr_error)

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
        gpt_error = ""
        import_error = ""
        last_wait_report = time.monotonic()
        no_progress_since = time.monotonic()

        while True:
            now = time.monotonic()
            resolve_state = _read_json(render_state_path) or {}
            current_render_state = str(resolve_state.get("render_state") or "starting")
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
                asr_done = True
                try:
                    asr_summary = _read_asr_output_for_process(asr_process, asr_console, log_dir, run_root)
                    ledger.record(
                        "asr",
                        "completed",
                        f"elapsed={asr_summary.get('workflow_elapsed_seconds')}s; "
                        f"folders={asr_summary.get('folders')}; prompts={len(asr_summary.get('merged_markdown_prompts') or [])}",
                    )
                except Exception as exc:  # noqa: BLE001
                    asr_error = f"{type(exc).__name__}: {exc}"
                    ledger.record("asr", "failed", asr_error)
                no_progress_since = now
            elif not asr_done and asr_process and now - asr_start_monotonic > ASR_TIMEOUT_SECONDS:
                asr_done = True
                try:
                    _terminate_process_tree(asr_process)
                    asr_error = f"ASR wrapper exceeded {ASR_TIMEOUT_SECONDS}s and its process tree was stopped"
                except Exception as exc:  # noqa: BLE001 - keep timeout failure explicit in the ledger.
                    asr_error = (
                        f"ASR wrapper exceeded {ASR_TIMEOUT_SECONDS}s; process-tree stop failed: "
                        f"{type(exc).__name__}: {exc}"
                    )
                ledger.record("asr", "timed_out", asr_error)

            if future_account and future_account.done():
                try:
                    account_uid = future_account.result()
                    ledger.record("biliup_account_selection", "completed", f"selected eligible account uid={account_uid}")
                except Exception as exc:  # noqa: BLE001
                    account_error = f"{type(exc).__name__}: {exc}"
                    ledger.record("biliup_account_selection", "failed", account_error)
                future_account = None

            sources_by_id = {str(item["video_id"]): item for item in sources}
            if render_started_epoch is not None and account_uid is not None and future_import is None:
                for video_id, source in sources_by_id.items():
                    if video_id in import_receipts:
                        continue
                    snapshot, reason = _source_output_snapshot(
                        RENDER_OUTPUT_ROOT,
                        video_id,
                        str(source.get("source_name") or ""),
                        int(source.get("expected_count") or 0),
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
                    output_files = _source_output_files(RENDER_OUTPUT_ROOT, video_id, source_name)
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
                            "expected_count": int(source.get("expected_count") or 0),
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
                        _import_source_files,
                        account_uid,
                        video_id,
                        RENDER_OUTPUT_ROOT,
                        str(source.get("source_name") or ""),
                        int(source.get("expected_count") or 0),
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
                    import_receipts[source_id] = receipt
                    ledger.record(
                        "biliup_import",
                        "running",
                        f"source={source_id} imported; session={receipt.get('session_id')}; "
                        f"template={receipt.get('template_name')}; parts={receipt.get('part_count')}",
                    )
                except Exception as exc:  # noqa: BLE001 - continue other sources after a source-local failure.
                    import_error = f"{type(exc).__name__}: {exc}"
                    failed_receipt = {
                        "video_id": source_id,
                        "status": "failed_or_unknown",
                        "finished_at": _stamp(),
                        "error": import_error,
                        "automatic_retry": False,
                    }
                    import_receipts[source_id] = failed_receipt
                    _atomic_json(run_root / "biliup_imports" / f"{source_id}.json", failed_receipt)
                    ledger.record("biliup_import", "partial", f"source={source_id}: {import_error}")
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
            imports_terminal = len(import_receipts) >= len(sources)
            if (
                render_terminal
                and future_import is None
                and future_account is None
                and render_done_epoch is not None
                and now - render_done_epoch >= SOURCE_SETTLE_AFTER_RENDER_SECONDS
            ):
                for source in sources:
                    video_id = str(source.get("video_id") or "")
                    if video_id in import_receipts:
                        continue
                    import_receipts[video_id] = {
                        "video_id": video_id,
                        "status": "not_imported",
                        "finished_at": _stamp(),
                        "reason": "render ended but the Source Name output files did not reach the expected stable event count",
                        "automatic_retry": False,
                    }
                    ledger.record("biliup_import", "partial", f"source={video_id}: expected Source Name output files were incomplete")
                imports_terminal = True

            if asr_done and asr_summary and not future_gpt and gpt_result is None:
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

            if asr_done and asr_error and not future_gpt and gpt_result is None:
                ledger.record("private_publish_and_web_gpt", "skipped", "ASR did not produce source prompts")
                gpt_result = {"status": "skipped"}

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
                    lane_state = "unknown" if send_status == "unknown_or_failed" else "failed"
                    ledger.record("private_publish_and_web_gpt", lane_state, gpt_error)
                    gpt_result = {"status": send_status or "failed"}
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
            if asr_error and asr_terminal and imports_terminal and resolve_terminal:
                if "private_publish_and_web_gpt" not in ledger.state["lanes"]:
                    ledger.record("private_publish_and_web_gpt", "skipped", "ASR did not produce source prompts")
            gpt_state = (ledger.state["lanes"].get("private_publish_and_web_gpt") or {}).get("state")
            gpt_terminal = gpt_result is not None or gpt_state in {
                "completed",
                "failed",
                "partial",
                "skipped",
                "unknown",
            }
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
            good_count = sum(value.get("status") == "completed" for value in import_receipts.values())
            if good_count == len(sources):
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
    receipt.update(
        {
            "status": "dispatching",
            "dispatch_started_at": _stamp(),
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

    # Universal Import is allowed to queue uploads. This workflow never calls
    # submit_session or set_session_auto_submit; final submission remains manual.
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


def run_timeline_batch(
    timeline_numbers: list[int],
    *,
    original_t0: datetime | None = None,
    continued_from_run_ids: list[str] | None = None,
    requested_spec: str = "",
) -> int:
    if not timeline_numbers:
        raise ValueError("at least one timeline number is required")
    if any(not 1 <= number <= 999 for number in timeline_numbers):
        raise ValueError("timeline numbers must be between 1 and 999")
    if len(set(timeline_numbers)) != len(timeline_numbers):
        raise ValueError("timeline batch contains a duplicate number")

    batch_started = datetime.now().astimezone()
    batch_id = batch_started.strftime("%Y%m%dT%H%M%S_%f") + f"_TimelineBatch_{os.getpid()}"
    batch_root = RUNS_ROOT / "_batches" / batch_id
    batch_root.mkdir(parents=True, exist_ok=False)
    manifest_path = batch_root / "batch_manifest.json"
    manifest: dict[str, Any] = {
        "schema": "timeline-number-sop-batch/v1",
        "batch_id": batch_id,
        "requested_spec": requested_spec,
        "timeline_numbers": timeline_numbers,
        "started_at": batch_started.isoformat(timespec="milliseconds"),
        "updated_at": _stamp(),
        "state": "running",
        "manual_submission_required": True,
        "automatic_submission_called": False,
        "runs": [],
    }
    _atomic_json(manifest_path, manifest)

    for timeline_number in timeline_numbers:
        item: dict[str, Any] = {
            "timeline_number": timeline_number,
            "state": "running",
            "started_at": _stamp(),
            "exit_code": None,
        }
        manifest["runs"].append(item)
        manifest["updated_at"] = _stamp()
        _atomic_json(manifest_path, manifest)

        def record_run_root(path: Path, entry: dict[str, Any] = item) -> None:
            entry["run_root"] = str(path)
            manifest["updated_at"] = _stamp()
            _atomic_json(manifest_path, manifest)

        try:
            exit_code = run_timeline_sop(
                timeline_number,
                original_t0=original_t0,
                continued_from_run_ids=continued_from_run_ids,
                _on_run_root=record_run_root,
            )
            item["exit_code"] = int(exit_code)
            run_root = Path(str(item.get("run_root") or ""))
            state = _read_json(run_root / "timeline_sop_state.json") if str(run_root) else None
            item["terminal"] = str((state or {}).get("terminal") or "unknown")
            item["state"] = "completed" if exit_code == 0 else "partial"
            if state:
                item["required_lane_states"] = state.get("required_lane_states", {})
        except Exception as exc:  # noqa: BLE001 - continue later independent timeline runs.
            item["exit_code"] = 2
            item["state"] = "failed"
            item["error"] = f"{type(exc).__name__}: {exc}"
            _append_log(batch_root / f"Timeline {timeline_number} failure.log", traceback.format_exc())
        finally:
            item["finished_at"] = _stamp()
            manifest["updated_at"] = _stamp()
            _atomic_json(manifest_path, manifest)

    complete = all(item.get("exit_code") == 0 for item in manifest["runs"])
    manifest["state"] = "completed" if complete else "partial"
    manifest["finished_at"] = _stamp()
    manifest["elapsed_seconds"] = round(
        (datetime.fromisoformat(manifest["finished_at"]) - batch_started).total_seconds(),
        3,
    )
    _atomic_json(manifest_path, manifest)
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
        if args.timeline_spec is not None:
            timeline_numbers = parse_timeline_numbers(args.timeline_spec)
            return run_timeline_batch(
                timeline_numbers,
                original_t0=args.original_t0,
                continued_from_run_ids=args.continued_from,
                requested_spec=args.timeline_spec,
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
