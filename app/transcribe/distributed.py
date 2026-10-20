"""Crash-resumable Windows + Mac ASR coordination for materialized WAVs."""
from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import tarfile
import threading
import time
import wave
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable

from app.config import load_config, override_config
from app.transcribe.multi_model import (
    _is_resume_srt_usable,
    _is_srt_evidence_available,
    _primary_srt_path,
    _process_video_for_compare,
    parse_model_specs,
)
from app.utils.logger import setup_logger


RUN_MANIFEST_NAME = "distributed_asr_run.json"
LOCK_NAME = "distributed_asr_run.lock"
TRANSFER_ROOT_NAME = "_distributed_transfer"
THROUGHPUT_METRICS_NAME = "asr_host_throughput.json"
REMOTE_RUNTIME_PACKAGE = "mlx-whisper==0.4.3"
# pypi.org 直连在 Mac 家庭网络下会被 SSL 重置（SSLEOFError，2026-09-10 复现），
# 默认源失败后回退到国内镜像重试一次。
REMOTE_PIP_MIRROR_INDEX = "https://pypi.tuna.tsinghua.edu.cn/simple"
DEFAULT_REMOTE_MODEL = "moss:q4mix-v2"
REMOTE_MOSS_LIBRARY = "/Users/be/codex-temp/song-serch-lyrics-moss-runtime-5ad56ad2/build/libmoss_td.dylib"
REMOTE_MOSS_LIBRARY_ROOT = "/Users/be/codex-temp/song-serch-lyrics-moss-runtime-5ad56ad2/build"
REMOTE_MOSS_MODEL = "/Users/be/codex-temp/song-serch-lyrics-models/moss-transcribe-base-q4mix-v2.gguf"
MOSS_MODEL_SHA256 = "e78bb1427fb78367e4d8c465724b61131f8c53099f0e21afb54b172a11778eb2"
DEFAULT_REMOTE_TASK_ROOT = "/Users/be/codex-temp/song-serch-lyrics-tasks"
# 旧 MLX Whisper 运行时的模型缓存保留给显式指定的兼容路径；默认 MOSS Q4Mix-v2
# 使用下方固定模型文件，并在 Mac 侧校验 SHA256 后直接运行。
REMOTE_MODEL_CACHE_ROOT = "/Users/be/codex-temp/song-serch-lyrics-models/hf-hub"
TASK_ID_RE = re.compile(r"^[0-9a-f]{16}$")
REMOTE_EVENT_PREFIX = "SONG_ASR_EVENT "
REMOTE_HEARTBEAT_SECONDS = 15.0
REMOTE_RESULT_FETCH_TIMEOUT_SECONDS = 30
_HOST_METRICS_LOCK = threading.Lock()

# Calibrated from 2026-10-15 four-song official-lyrics runs of the same Q4Mix-v2
# weights: Windows WSL2 CUDA (RTX 5070 Ti) and Mac M5 Metal. The Windows rate
# uses the production worker's measured inference time; one-time worker startup
# is modeled separately. Recalibrate when either runtime or weights change.
WINDOWS_AUDIO_PER_WALL_SECOND = 945.6499 / 54.9452
MAC_AUDIO_PER_WALL_SECOND = 945.6499 / 186.4644
COMBINED_AUDIO_PER_WALL_SECOND = WINDOWS_AUDIO_PER_WALL_SECOND + MAC_AUDIO_PER_WALL_SECOND
DEFAULT_REMOTE_SHARE = MAC_AUDIO_PER_WALL_SECOND / COMBINED_AUDIO_PER_WALL_SECOND
WINDOWS_FIXED_STARTUP_SECONDS = 8.528
MAC_FIXED_STARTUP_SECONDS = 7.453


class DistributedAsrError(RuntimeError):
    pass


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


@contextmanager
def distributed_run_lock(work_root: Path):
    lock_path = work_root / LOCK_NAME
    work_root.mkdir(parents=True, exist_ok=True)
    payload = {"pid": os.getpid(), "created_at": time.time()}
    while True:
        try:
            descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                existing = json.loads(lock_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing = {}
            existing_pid = int(existing.get("pid") or 0)
            if _pid_is_alive(existing_pid):
                raise DistributedAsrError(
                    f"同一音频工作区已有 ASR 任务运行：pid={existing_pid} lock={lock_path}"
                )
            lock_path.unlink(missing_ok=True)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        yield lock_path
    finally:
        try:
            current = json.loads(lock_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            current = {}
        if int(current.get("pid") or 0) == os.getpid():
            lock_path.unlink(missing_ok=True)


def _wav_duration_seconds(path: Path) -> float:
    if path.suffix.lower() != ".wav":
        return 0.0
    try:
        with wave.open(str(path), "rb") as source:
            rate = source.getframerate()
            return source.getnframes() / rate if rate else 0.0
    except (OSError, wave.Error):
        return 0.0


def _task_id(video_id: str, path: Path) -> str:
    stat = path.stat()
    payload = f"{video_id}\0{path.resolve()}\0{stat.st_size}\0{stat.st_mtime_ns}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def build_required_tasks(
    files_by_video_id: dict[str, list[str]],
    primary_label: str,
) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for video_id, values in files_by_video_id.items():
        for order, value in enumerate(values, 1):
            path = Path(value).resolve()
            if not path.is_file():
                raise DistributedAsrError(f"ASR 输入不存在：{path}")
            artifact_root = path.parent / "_lyrics_compare"
            srt_path = _primary_srt_path(artifact_root / "srt", path, primary_label)
            tasks.append(
                {
                    "task_id": _task_id(video_id, path),
                    "video_id": video_id,
                    "order": order,
                    "file_path": str(path),
                    "source_name": path.name,
                    "bytes": path.stat().st_size,
                    "duration_seconds": round(_wav_duration_seconds(path), 3),
                    "artifact_root": str(artifact_root.resolve()),
                    "srt_path": str(srt_path.resolve()),
                }
            )
    return tasks


def required_task_fingerprint(tasks: Iterable[dict[str, Any]], primary_label: str) -> str:
    payload = {
        "primary_label": primary_label,
        "tasks": [
            {
                "task_id": task["task_id"],
                "video_id": task["video_id"],
                "source_name": task["source_name"],
                "bytes": task["bytes"],
                "duration_seconds": task["duration_seconds"],
            }
            for task in tasks
        ],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def pending_tasks(tasks: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [task for task in tasks if not _is_resume_srt_usable(Path(task["srt_path"]))]


def _terminal_no_transcript_task_ids(host_results: dict[str, Any]) -> set[str]:
    marker = "MOSS returned no timestamped transcription segments after one language=auto review"
    task_ids: set[str] = set()
    for host_result in host_results.values():
        if not isinstance(host_result, dict):
            continue
        for failure in host_result.get("failures") or []:
            if not isinstance(failure, dict) or marker not in str(failure.get("error") or ""):
                continue
            task_id = str(failure.get("task_id") or "").strip()
            if task_id:
                task_ids.add(task_id)
    return task_ids


def _windows_fallback_tasks(
    required: Iterable[dict[str, Any]],
    carried_low_quality_task_ids: set[str],
    host_results: dict[str, Any],
) -> list[dict[str, Any]]:
    terminal_no_transcript_ids = _terminal_no_transcript_task_ids(host_results)
    return [
        task
        for task in pending_tasks(required)
        if task["task_id"] not in carried_low_quality_task_ids
        and task["task_id"] not in terminal_no_transcript_ids
    ]


def _previous_terminal_low_quality_task_ids(
    previous: dict[str, Any],
    fingerprint: str,
    required: Iterable[dict[str, Any]],
) -> set[str]:
    """Recover bounded-retry failures only when their SRT evidence still exists.

    Older manifests used ``status=incomplete`` after the Windows fallback had
    already exhausted every remaining task.  Recognising that exact state lets
    an interrupted button run publish the retained weak evidence instead of
    transcribing the same slices forever.
    """

    if str(previous.get("task_fingerprint") or "") != fingerprint:
        return set()
    candidate_ids: set[str] = set()
    if previous.get("status") == "complete_with_low_quality":
        candidate_ids.update(str(value) for value in previous.get("low_quality_evidence_task_ids", []))
    elif previous.get("status") == "incomplete" and previous.get("finished_at"):
        # A run can be incomplete because one task produced no SRT even though
        # other tasks already have retained weak-evidence SRTs. Carry those
        # outputs forward instead of spending another pass on them.
        candidate_ids.update(str(value) for value in previous.get("low_quality_evidence_task_ids", []))
        remaining_ids = {str(value) for value in previous.get("remaining_task_ids", [])}
        fallback = (previous.get("hosts") or {}).get("windows_fallback") or {}
        fallback_planned = int(fallback.get("planned") or 0)
        fallback_failed = int(fallback.get("failed") or 0)
        if remaining_ids and fallback_planned >= len(remaining_ids) and fallback_failed >= len(remaining_ids):
            candidate_ids.update(remaining_ids)
    required_by_id = {str(task["task_id"]): task for task in required}
    return {
        task_id
        for task_id in candidate_ids
        if task_id in required_by_id
        and _is_srt_evidence_available(Path(required_by_id[task_id]["srt_path"]))
        and not _is_resume_srt_usable(Path(required_by_id[task_id]["srt_path"]))
    }


def partition_tasks_by_duration(
    tasks: list[dict[str, Any]],
    remote_share: float,
) -> dict[str, list[dict[str, Any]]]:
    share = min(0.95, max(0.05, float(remote_share)))
    rates = {
        "windows": COMBINED_AUDIO_PER_WALL_SECOND * (1.0 - share),
        "mac": COMBINED_AUDIO_PER_WALL_SECOND * share,
    }
    startup = {
        "windows": WINDOWS_FIXED_STARTUP_SECONDS,
        "mac": MAC_FIXED_STARTUP_SECONDS,
    }
    loads = {"windows": 0.0, "mac": 0.0}
    result: dict[str, list[dict[str, Any]]] = {"windows": [], "mac": []}
    for task in sorted(tasks, key=lambda item: (-float(item.get("duration_seconds") or 0.0), item["task_id"])):
        duration = max(float(task.get("duration_seconds") or 0.0), 1.0)
        host = min(
            ("windows", "mac"),
            key=lambda name: (
                startup[name] + (loads[name] + duration) / rates[name],
                name,
            ),
        )
        result[host].append(task)
        loads[host] += duration
    for values in result.values():
        values.sort(key=lambda item: (item["video_id"], int(item["order"])))
    return result


def _record_host_throughput(
    work_root: Path,
    host: str,
    elapsed_seconds: float,
    completed_duration_seconds: float,
    model: str = "",
) -> None:
    """Persist one host's measured throughput for the next allocation.

    The next run in the same work root re-partitions remaining tasks with
    ``remote_share`` derived from these real rates ("能者多劳") instead of the
    static calibration defaults.
    """
    if host not in {"windows", "mac"}:
        return
    with _HOST_METRICS_LOCK:
        path = work_root / THROUGHPUT_METRICS_NAME
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            payload = {}
        elapsed = max(0.0, float(elapsed_seconds))
        duration = max(0.0, float(completed_duration_seconds))
        payload[host] = {
            "model": str(model),
            "elapsed_seconds": round(elapsed, 3),
            "completed_duration_seconds": round(duration, 3),
            "audio_seconds_per_wall_second": round(duration / elapsed, 4) if elapsed > 0 else 0.0,
            "recorded_at": time.time(),
        }
        _atomic_write_json(path, payload)


def _measured_remote_share(work_root: Path, model: str | None = None) -> float | None:
    """Remote share implied by the last completed runs on both hosts."""
    path = work_root / THROUGHPUT_METRICS_NAME
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None
    win = payload.get("windows") or {}
    mac = payload.get("mac") or {}
    if model and (str(win.get("model") or "") != model or str(mac.get("model") or "") != model):
        return None
    win_elapsed = float(win.get("elapsed_seconds") or 0.0)
    win_duration = float(win.get("completed_duration_seconds") or 0.0)
    mac_elapsed = float(mac.get("elapsed_seconds") or 0.0)
    mac_duration = float(mac.get("completed_duration_seconds") or 0.0)
    if win_elapsed <= 0 or mac_elapsed <= 0:
        return None
    win_rate = win_duration / win_elapsed
    mac_rate = mac_duration / mac_elapsed
    if win_rate <= 0 or mac_rate <= 0:
        return None
    return min(0.9, max(0.1, mac_rate / (mac_rate + win_rate)))


def _throughput_model_key(primary_label: str, remote_model: str) -> str:
    """Keep old CPU calibration from overriding the CUDA/Metal profile."""
    if primary_label == "moss.q4mix-v2" and remote_model == DEFAULT_REMOTE_MODEL:
        return "moss.q4mix-v2|windows-wsl2-cuda|mac-metal"
    return primary_label


# 每台主机初始只领走这个比例的任务，其余进共享池；先完成的一方从池中
# 领取下一批，实现"能者多劳"的动态分配，无需等手动干预。
POOL_RESERVE_FRACTION = 0.22
POOL_TINY_TOTAL_SECONDS = 600.0


def _split_pool_batch(tasks: list[dict[str, Any]], pool: list[dict[str, Any]], keep_fraction: float) -> list[dict[str, Any]]:
    """Keep the front of a host batch; push the trailing tail into the shared pool."""
    if not tasks:
        return []
    ordered = sorted(tasks, key=lambda item: -float(item.get("duration_seconds") or 0.0))
    total = sum(max(float(item.get("duration_seconds") or 0.0), 1.0) for item in ordered)
    keep_budget = total * float(keep_fraction)
    keep: list[dict[str, Any]] = []
    rest: list[dict[str, Any]] = []
    acc = 0.0
    for item in ordered:
        duration = max(float(item.get("duration_seconds") or 0.0), 1.0)
        if keep and acc + duration > keep_budget:
            rest.append(item)
        else:
            keep.append(item)
            acc += duration
    if not keep:
        keep = ordered[:1]
        rest = ordered[1:]
    pool.extend(rest)
    return keep


def _take_pool_batch(pool: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Take the next batch from the shared pool: half by duration, all when tiny."""
    if not pool:
        return []
    total = sum(max(float(item.get("duration_seconds") or 0.0), 1.0) for item in pool)
    budget = total if total < POOL_TINY_TOTAL_SECONDS else total / 2.0
    ordered = sorted(pool, key=lambda item: -float(item.get("duration_seconds") or 0.0))
    chosen: list[dict[str, Any]] = []
    rest: list[dict[str, Any]] = []
    acc = 0.0
    for item in ordered:
        duration = max(float(item.get("duration_seconds") or 0.0), 1.0)
        if chosen and acc + duration > budget:
            rest.append(item)
        else:
            chosen.append(item)
            acc += duration
    if not chosen:
        chosen, rest = ordered, []
    pool[:] = rest
    return chosen


def _merge_batch_results(merged: dict[str, Any] | None, batch: dict[str, Any]) -> dict[str, Any]:
    """Fold one host's per-batch report into its cumulative report."""
    if merged is None:
        return batch
    for key in (
        "planned",
        "completed",
        "failed",
        "remote_completed",
        "remote_failed",
        "quality_checked",
        "quality_passed",
        "quality_failed",
    ):
        merged[key] = int(merged.get(key) or 0) + int(batch.get(key) or 0)
    for key in ("completed_task_ids", "imported_task_ids", "failures", "prompts"):
        merged[key] = list(merged.get(key) or []) + list(batch.get(key) or [])
    merged["elapsed_seconds"] = round(
        float(merged.get("elapsed_seconds") or 0.0) + float(batch.get("elapsed_seconds") or 0.0),
        3,
    )
    merged["completed_duration_seconds"] = round(
        float(merged.get("completed_duration_seconds") or 0.0)
        + float(batch.get("completed_duration_seconds") or 0.0),
        3,
    )
    merged["cleanup_verified"] = bool(batch.get("cleanup_verified", merged.get("cleanup_verified")))
    return merged


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    if os.name == "nt":
        # wsl.exe 默认用 UTF-16 打印自身诊断，混进 SSH stderr 后变成乱码尾巴。
        env.setdefault("WSL_UTF8", "1")
    return env


def _is_wsl_warning_line(line: str) -> bool:
    value = (line or "").replace("\x00", "")
    return bool(
        re.match(r"(?i)^\s*wsl[：:]", value)
        or "localhost 代理" in value
        or "localhost proxy" in value.lower()
    )


def _ssh_stderr_text(stderr: bytes | str | None) -> str:
    value = stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else (stderr or "")
    value = value.replace("\x00", "")
    return "\n".join(line for line in value.splitlines() if not _is_wsl_warning_line(line)).strip()


def _remote_runtime_log_tail(extracted: Path, limit: int = 800) -> str:
    """Collect remote setup/worker log tails from the returned tar for errors."""
    parts: list[str] = []
    output_dir = extracted / "output"
    for name in ("runtime.stderr.log", "runtime.stdout.log", "worker.stderr.log"):
        log_path = output_dir / name
        try:
            if log_path.is_file():
                text = log_path.read_text(encoding="utf-8", errors="replace").strip()
                if text:
                    parts.append(f"{name} tail: {text[-limit:]}")
        except OSError:
            continue
    return (" | ".join(parts) + " | ") if parts else ""


def _ssh_base(host: str, connect_timeout_seconds: int) -> list[str]:
    # The authoritative aliases and credentials for this repository live in
    # WSL ~/.ssh/config.  Calling Windows OpenSSH directly can resolve the same
    # host name without the matching identity and produce a false
    # "Permission denied" result.  PowerShell is only the Codex launcher on
    # Windows; the SSH process itself must run inside WSL.
    ssh_command = ["wsl.exe", "--exec", "ssh"] if os.name == "nt" else ["ssh"]
    return [
        *ssh_command,
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={max(1, int(connect_timeout_seconds))}",
        host,
    ]


def probe_remote_mac(host: str, connect_timeout_seconds: int = 8) -> dict[str, Any]:
    command = [*_ssh_base(host, connect_timeout_seconds), "uname -s; uname -m; hostname"]
    completed = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=max(5, connect_timeout_seconds + 5),
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_subprocess_env(),
    )
    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    available = completed.returncode == 0 and len(lines) >= 2 and lines[0] == "Darwin" and lines[1] == "arm64"
    return {
        "host": host,
        "available": available,
        "os": lines[0] if lines else "",
        "arch": lines[1] if len(lines) > 1 else "",
        "hostname": lines[2] if len(lines) > 2 else "",
        "error": "" if available else _ssh_stderr_text(completed.stderr)[-500:],
    }


def _validate_remote_root(value: str, expected_leaf: str) -> str:
    normalized = value.rstrip("/")
    if not normalized.startswith("/Users/") or expected_leaf not in normalized or ".." in normalized.split("/"):
        raise DistributedAsrError(f"不安全的远端路径：{value}")
    return normalized


def _run_ssh(
    host: str,
    remote_command: str,
    *,
    connect_timeout_seconds: int,
    timeout_seconds: int,
    stdin=None,
    stdout=subprocess.PIPE,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [*_ssh_base(host, connect_timeout_seconds), remote_command],
        stdin=stdin,
        stdout=stdout,
        stderr=subprocess.PIPE,
        timeout=timeout_seconds,
        check=False,
        env=_subprocess_env(),
    )


def _fetch_remote_session_result_archive(
    host: str,
    execution_dir: str,
    result_tar: Path,
    *,
    connect_timeout_seconds: int,
    job_id: str,
    batch_number: int | None,
    progress_callback: Callable[[dict[str, Any]], None] | None,
) -> tuple[subprocess.CompletedProcess, int]:
    """Retry only the readback of a terminal Mac result; never rerun its ASR batch."""
    remote_command = f"tar -cf - -C {shlex.quote(execution_dir)} output"
    attempt = 0
    while True:
        attempt += 1
        fetch: subprocess.CompletedProcess | None = None
        error = ""
        try:
            with result_tar.open("wb") as destination:
                fetch = _run_ssh(
                    host,
                    remote_command,
                    connect_timeout_seconds=connect_timeout_seconds,
                    timeout_seconds=REMOTE_RESULT_FETCH_TIMEOUT_SECONDS,
                    stdout=destination,
                )
            size = result_tar.stat().st_size
            if fetch.returncode == 0 and size > 0:
                if progress_callback:
                    progress_callback(
                        {
                            "schema_version": 1,
                            "job_id": job_id,
                            "event": "remote_result_readback_complete",
                            "host": "mac",
                            "phase": "result_readback",
                            "batch_number": batch_number,
                            "readback_attempts": attempt,
                            "bytes": size,
                            "retry_policy": "immediate_unbounded_readback_only",
                        }
                    )
                return fetch, attempt
            if fetch.returncode != 0:
                error = f"ssh_exit={fetch.returncode}: {_ssh_stderr_text(fetch.stderr)[-600:]}"
            else:
                error = f"empty_result_archive={size} bytes"
        except (OSError, subprocess.SubprocessError) as exc:
            error = f"{type(exc).__name__}: {exc}"

        if progress_callback:
            progress_callback(
                {
                    "schema_version": 1,
                    "job_id": job_id,
                    "event": "remote_result_readback_retry",
                    "host": "mac",
                    "phase": "result_readback",
                    "batch_number": batch_number,
                    "readback_attempt": attempt,
                    "timeout_seconds": REMOTE_RESULT_FETCH_TIMEOUT_SECONDS,
                    "retry_after_seconds": 0,
                    "retry_policy": "immediate_unbounded_readback_only",
                    "remote_task_preserved": True,
                    "error": error[-1000:],
                }
            )


def _run_ssh_streaming(
    host: str,
    remote_command: str,
    *,
    connect_timeout_seconds: int,
    timeout_seconds: int,
    stdout,
    job_id: str,
    planned: int,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    heartbeat_seconds: float = REMOTE_HEARTBEAT_SECONDS,
) -> subprocess.CompletedProcess:
    """Run remote SSH while forwarding structured stderr events and heartbeats.

    Stdout carries a tar only in legacy stream mode; recovery mode redirects it.  The
    remote worker writes ``SONG_ASR_EVENT`` JSON lines to stderr; all other
    diagnostics are retained only as a bounded tail for error reporting.
    """

    command = [*_ssh_base(host, connect_timeout_seconds), remote_command]
    process = subprocess.Popen(
        command,
        stdout=stdout,
        stderr=subprocess.PIPE,
        env=_subprocess_env(),
    )
    stderr_events: queue.Queue[bytes | None] = queue.Queue()

    def read_stderr() -> None:
        assert process.stderr is not None
        for line in iter(process.stderr.readline, b""):
            stderr_events.put(line)
        stderr_events.put(None)

    reader = threading.Thread(target=read_stderr, name="mac-asr-stderr", daemon=True)
    reader.start()
    started = time.monotonic()
    last_visible_event = started
    diagnostics: list[str] = []
    stderr_closed = False
    heartbeat_interval = max(0.1, float(heartbeat_seconds))
    latest_state: dict[str, Any] = {
        "phase": "runtime_setup",
        "completed": 0,
        "failed_attempts": 0,
        "current_task_ids": [],
    }

    def emit(payload: dict[str, Any]) -> None:
        nonlocal last_visible_event
        last_visible_event = time.monotonic()
        for key in ("phase", "completed", "failed_attempts", "current_task_ids", "task_id", "source_name"):
            if key in payload:
                latest_state[key] = payload[key]
        if progress_callback:
            event = dict(payload)
            event.setdefault("schema_version", 1)
            event.setdefault("job_id", job_id)
            event.setdefault("host", "mac")
            event.setdefault("planned", planned)
            event.setdefault("elapsed_seconds", round(last_visible_event - started, 1))
            progress_callback(event)

    try:
        while True:
            elapsed = time.monotonic() - started
            if elapsed > timeout_seconds:
                process.kill()
                process.wait(timeout=10)
                raise subprocess.TimeoutExpired(command, timeout_seconds)
            try:
                raw_line = stderr_events.get(timeout=min(1.0, heartbeat_interval))
            except queue.Empty:
                raw_line = b""
            if raw_line is None:
                stderr_closed = True
            elif raw_line:
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if line.startswith(REMOTE_EVENT_PREFIX):
                    try:
                        event = json.loads(line[len(REMOTE_EVENT_PREFIX) :])
                    except json.JSONDecodeError:
                        diagnostics.append(line[-1000:])
                    else:
                        if isinstance(event, dict):
                            emit(event)
                elif line and not _is_wsl_warning_line(line):
                    diagnostics.append(line[-1000:])
                    diagnostics[:] = diagnostics[-40:]
            now = time.monotonic()
            if now - last_visible_event >= heartbeat_interval and process.poll() is None:
                emit(
                    {
                        **latest_state,
                        "event": "heartbeat",
                        "last_event_age_seconds": round(now - last_visible_event, 1),
                    }
                )
            if process.poll() is not None and stderr_closed and stderr_events.empty():
                break
        reader.join(timeout=2)
        stderr_text = "\n".join(diagnostics[-40:]).encode("utf-8", errors="replace")
        return subprocess.CompletedProcess(command, process.returncode, stderr=stderr_text)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)


def _safe_extract_tar(archive: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    with tarfile.open(archive, "r") as bundle:
        for member in bundle.getmembers():
            resolved = (destination / member.name).resolve()
            if resolved != root and root not in resolved.parents:
                raise DistributedAsrError(f"远端结果包含越界路径：{member.name}")
        bundle.extractall(destination)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_atomic(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    shutil.copy2(source, temp)
    os.replace(temp, target)


def _build_remote_bundle(
    staging: Path,
    tasks: list[dict[str, Any]],
    worker_script: Path,
    *,
    model: str,
    language: str,
    primary_label: str,
    job_id: str,
    runtime: dict[str, str] | None = None,
) -> tuple[Path, dict[str, Any]]:
    staging.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []
    for task in tasks:
        suffix = Path(task["file_path"]).suffix.lower()
        if suffix != ".wav":
            raise DistributedAsrError(f"Mac worker 只接受物化 WAV：{task['file_path']}")
        items.append(
            {
                "task_id": task["task_id"],
                "video_id": task["video_id"],
                "source_name": task["source_name"],
                "input": f"audio/{task['task_id']}.wav",
            }
        )
    manifest = {
        "schema_version": 1,
        "job_id": job_id,
        "model": model,
        "language": language,
        "primary_label": primary_label,
        "runtime": dict(runtime or {}),
        "items": items,
    }
    manifest_path = staging / "job.json"
    _atomic_write_json(manifest_path, manifest)
    archive = staging / "input.tar"
    with tarfile.open(archive, "w") as bundle:
        bundle.add(manifest_path, arcname="job.json")
        bundle.add(worker_script, arcname="remote_worker.py")
        if worker_script.name == "moss_capi_worker.py":
            bundle.add(worker_script.with_name("moss_capi_common.py"), arcname="moss_capi_common.py")
        for task in tasks:
            bundle.add(task["file_path"], arcname=f"audio/{task['task_id']}.wav", recursive=False)
    return archive, manifest


def _cleanup_remote_task(
    host: str,
    remote_task_dir: str,
    *,
    connect_timeout_seconds: int,
) -> bool:
    task_dir = _validate_remote_root(remote_task_dir, "song-serch-lyrics-tasks")
    task_root = _validate_remote_root(
        str(PurePosixPath(task_dir).parent),
        "song-serch-lyrics-tasks",
    )
    command = (
        f"rm -rf -- {shlex.quote(task_dir)}; "
        f"rmdir {shlex.quote(task_root)} 2>/dev/null || true; "
        f"test ! -e {shlex.quote(task_dir)}; test ! -e {shlex.quote(task_root)}"
    )
    completed = _run_ssh(
        host,
        command,
        connect_timeout_seconds=connect_timeout_seconds,
        timeout_seconds=30,
    )
    return completed.returncode == 0


def _remote_ephemeral_run_command(
    remote_task_dir: str,
    runtime_kind: str = "mlx_whisper",
    *,
    preserve_output: bool = False,
) -> str:
    """Build a stdout-clean command whose every writable path is task-scoped."""
    task_dir = _validate_remote_root(remote_task_dir, "song-serch-lyrics-tasks")
    task_root = _validate_remote_root(
        str(PurePosixPath(task_dir).parent),
        "song-serch-lyrics-tasks",
    )
    cleanup_trap = "" if preserve_output else "trap cleanup EXIT; "
    archive_stdout = "" if preserve_output else "tar -cf - output; "
    if runtime_kind == "moss_capi":
        library = shlex.quote(REMOTE_MOSS_LIBRARY)
        model = shlex.quote(REMOTE_MOSS_MODEL)
        library_root = shlex.quote(REMOTE_MOSS_LIBRARY_ROOT)
        return (
            "set -u; "
            f"task={shlex.quote(task_dir)}; root={shlex.quote(task_root)}; "
            "cleanup(){ rm -rf -- \"$task\"; rmdir \"$root\" 2>/dev/null || true; }; "
            f"{cleanup_trap}trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM; "
            "cd \"$task\" || exit 70; tar -xf input.tar || exit 71; "
            "mkdir -p output home tmp; "
            "export HOME=\"$task/home\" TMPDIR=\"$task/tmp\" PYTHONNOUSERSITE=1 PYTHONUNBUFFERED=1; "
            f"export DYLD_LIBRARY_PATH={library_root}:${{DYLD_LIBRARY_PATH:-}}; "
            "export MTD_THREADS=8 OMP_NUM_THREADS=8 MT_KV_F16=1 MT_KV_EVICT_S=45; "
            "mkfifo \"$task/worker.stderr.pipe\"; "
            "tee output/worker.stderr.log <\"$task/worker.stderr.pipe\" >&2 & tee_pid=$!; "
            f"python3 remote_worker.py --manifest job.json --output-dir output --library {library} --model {model} --threads 8 --kv-evict-seconds 45 "
            ">output/worker.stdout.log 2>\"$task/worker.stderr.pipe\"; code=$?; "
            "wait \"$tee_pid\" || true; rm -f -- \"$task/worker.stderr.pipe\"; "
            f"{archive_stdout}exit $code"
        )
    package = shlex.quote(REMOTE_RUNTIME_PACKAGE)
    mirror = shlex.quote(REMOTE_PIP_MIRROR_INDEX)
    pip_install = (
        '"$task/venv/bin/python" -m pip install --no-cache-dir --disable-pip-version-check '
        f"--no-input {package} >>output/runtime.stdout.log 2>>output/runtime.stderr.log || "
        '"$task/venv/bin/python" -m pip install --no-cache-dir --disable-pip-version-check '
        f"--no-input -i {mirror} {package} >>output/runtime.stdout.log 2>>output/runtime.stderr.log"
    )
    return (
        "set -u; "
        f"task={shlex.quote(task_dir)}; root={shlex.quote(task_root)}; "
        "cleanup(){ rm -rf -- \"$task\"; rmdir \"$root\" 2>/dev/null || true; }; "
        f"{cleanup_trap}"
        "trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM; "
        "cd \"$task\" || exit 70; tar -xf input.tar || exit 71; "
        "mkdir -p output home hf cache tmp pycache pip-cache mlx-cache; "
        f"model_cache={shlex.quote(REMOTE_MODEL_CACHE_ROOT)}; "
        "if [ -d \"$model_cache/hub\" ]; then "
        "export HOME=\"$task/home\" HF_HOME=\"$model_cache\" "
        "HUGGINGFACE_HUB_CACHE=\"$model_cache/hub\" TRANSFORMERS_CACHE=\"$model_cache/transformers\" "
        "HF_HUB_OFFLINE=1; "
        "else "
        "export HOME=\"$task/home\" HF_HOME=\"$task/hf\" "
        "HUGGINGFACE_HUB_CACHE=\"$task/hf/hub\" TRANSFORMERS_CACHE=\"$task/hf/transformers\"; "
        "fi; "
        "export XDG_CACHE_HOME=\"$task/cache\" PIP_CACHE_DIR=\"$task/pip-cache\" "
        "PYTHONPYCACHEPREFIX=\"$task/pycache\" TMPDIR=\"$task/tmp\" "
        "MLX_METAL_CACHE_DIR=\"$task/mlx-cache\" PYTHONNOUSERSITE=1 PYTHONUNBUFFERED=1; "
        "set +e; code=0; "
        "if python3 -m venv \"$task/venv\" >output/runtime.stdout.log 2>output/runtime.stderr.log && "
        f"{pip_install}; then "
        "mkfifo \"$task/worker.stderr.pipe\"; "
        "tee output/worker.stderr.log <\"$task/worker.stderr.pipe\" >&2 & tee_pid=$!; "
        "\"$task/venv/bin/python\" remote_worker.py --manifest job.json --output-dir output "
        ">output/worker.stdout.log 2>\"$task/worker.stderr.pipe\"; code=$?; "
        "wait \"$tee_pid\" || true; rm -f -- \"$task/worker.stderr.pipe\"; "
        "else code=$?; fi; set -e; "
        f"{archive_stdout}exit $code"
    )


def _run_remote_mac_tasks_impl(
    tasks: list[dict[str, Any]],
    *,
    host: str,
    work_root: Path,
    repo_root: Path,
    job_id: str,
    primary_label: str,
    model: str = DEFAULT_REMOTE_MODEL,
    language: str = "auto",
    task_root: str = DEFAULT_REMOTE_TASK_ROOT,
    connect_timeout_seconds: int = 8,
    timeout_seconds: int = 7200,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    def emit(event: str, **payload: Any) -> None:
        if progress_callback:
            progress_callback(
                {
                    "schema_version": 1,
                    "job_id": job_id,
                    "event": event,
                    "host": "mac",
                    "planned": len(tasks),
                    "timestamp": time.time(),
                    **payload,
                }
            )

    if not tasks:
        return {
            "planned": 0,
            "completed": 0,
            "failed": 0,
            "remote_completed": 0,
            "remote_failed": 0,
            "quality_checked": 0,
            "quality_passed": 0,
            "quality_failed": 0,
            "cleanup_verified": True,
            "prompts": [],
        }
    task_root = _validate_remote_root(task_root, "song-serch-lyrics-tasks")
    remote_task_dir = f"{task_root}/song-asr-{job_id}"
    staging = work_root / TRANSFER_ROOT_NAME / job_id / "mac"
    if staging.exists():
        shutil.rmtree(staging)
    emit("remote_stage", phase="bundle")
    runtime_kind = "moss_capi" if model == "moss:q4mix-v2" else "mlx_whisper"
    worker_script = repo_root / "scripts" / (
        "moss_capi_worker.py" if runtime_kind == "moss_capi" else "remote_mlx_whisper_worker.py"
    )
    runtime = (
        {"kind": runtime_kind, "library": REMOTE_MOSS_LIBRARY, "model": REMOTE_MOSS_MODEL}
        if runtime_kind == "moss_capi"
        else {"kind": runtime_kind}
    )
    archive, _manifest = _build_remote_bundle(
        staging,
        tasks,
        worker_script,
        model=model,
        language=language,
        primary_label=primary_label,
        job_id=job_id,
        runtime=runtime,
    )
    emit("remote_stage", phase="cleanup_previous")
    _cleanup_remote_task(host, remote_task_dir, connect_timeout_seconds=connect_timeout_seconds)
    upload_command = (
        f"mkdir -p {shlex.quote(remote_task_dir)} && "
        f"cat > {shlex.quote(remote_task_dir + '/input.tar')}"
    )
    emit("remote_stage", phase="upload", bytes=archive.stat().st_size)
    with archive.open("rb") as source:
        uploaded = _run_ssh(
            host,
            upload_command,
            connect_timeout_seconds=connect_timeout_seconds,
            timeout_seconds=max(300, int(archive.stat().st_size / (1024 * 1024)) * 10),
            stdin=source,
        )
    if uploaded.returncode != 0:
        cleanup_verified = _cleanup_remote_task(
            host,
            remote_task_dir,
            connect_timeout_seconds=connect_timeout_seconds,
        )
        emit(
            "cleanup_finished",
            phase="cleanup_after_upload_failure",
            cleanup_verified=cleanup_verified,
        )
        emit("host_failed", phase="upload", return_code=uploaded.returncode)
        raise DistributedAsrError(
            "上传 Mac ASR 任务失败："
            + _ssh_stderr_text(uploaded.stderr)[-1000:]
        )
    result_tar = staging / "result.tar"
    run_command = _remote_ephemeral_run_command(
        remote_task_dir, runtime_kind=runtime_kind, preserve_output=True
    )
    remote_completed: subprocess.CompletedProcess | None = None
    emit("remote_stage", phase="runtime_setup")
    remote_exchange_started = time.monotonic()
    try:
        remote_completed = _run_ssh_streaming(
            host,
            run_command,
            connect_timeout_seconds=connect_timeout_seconds,
            timeout_seconds=timeout_seconds,
            stdout=subprocess.DEVNULL,
            job_id=job_id,
            planned=len(tasks),
            progress_callback=progress_callback,
        )
        _fetch_remote_session_result_archive(
            host,
            remote_task_dir,
            result_tar,
            connect_timeout_seconds=connect_timeout_seconds,
            job_id=job_id,
            batch_number=None,
            progress_callback=progress_callback,
        )
    finally:
        remote_exchange_seconds = round(time.monotonic() - remote_exchange_started, 4)
        if not result_tar.is_file() or result_tar.stat().st_size <= 0:
            emit(
                "remote_result_preserved_for_recovery",
                phase="result_readback",
                remote_task_dir=remote_task_dir,
                reason="no non-empty local result archive was received",
                remote_task_preserved=True,
                remote_exchange_seconds=remote_exchange_seconds,
            )
    emit(
        "remote_stage",
        phase="return",
        return_code=remote_completed.returncode if remote_completed is not None else -1,
        bytes=result_tar.stat().st_size if result_tar.is_file() else 0,
    )
    if not result_tar.is_file() or result_tar.stat().st_size <= 0:
        raise DistributedAsrError("Mac ASR 没有回传结果归档")
    extracted = staging / "returned"
    _safe_extract_tar(result_tar, extracted)
    result_path = extracted / "output" / "result.json"
    if not result_path.is_file():
        runtime_tail = _remote_runtime_log_tail(extracted)
        stderr = _ssh_stderr_text(remote_completed.stderr)[-800:] if remote_completed is not None else ""
        raise DistributedAsrError(f"Mac ASR 结果缺少 result.json：{runtime_tail}ssh_stderr={stderr}")
    result = json.loads(result_path.read_text(encoding="utf-8"))
    if runtime_kind == "moss_capi" and str(result.get("model_sha256") or "").lower() != MOSS_MODEL_SHA256:
        raise DistributedAsrError("Mac MOSS model hash does not match the deployed Q4Mix v2 weights")
    cleanup_started = time.monotonic()
    cleanup_verified = _cleanup_remote_task(
        host,
        remote_task_dir,
        connect_timeout_seconds=connect_timeout_seconds,
    )
    emit(
        "cleanup_finished",
        phase="cleanup",
        cleanup_verified=cleanup_verified,
        cleanup_seconds=round(time.monotonic() - cleanup_started, 4),
        remote_exchange_seconds=remote_exchange_seconds,
    )
    result_items = list(result.get("items", []))
    remote_completed_count = sum(1 for row in result_items if row.get("status") == "complete")
    remote_failed_count = max(0, len(tasks) - remote_completed_count)
    emit(
        "remote_finished",
        phase="return",
        remote_completed=remote_completed_count,
        remote_failed=remote_failed_count,
        return_code=remote_completed.returncode if remote_completed is not None else -1,
    )
    tasks_by_id = {task["task_id"]: task for task in tasks}
    imported: list[str] = []
    prompt_paths: list[str] = []
    failed: list[dict[str, str]] = []
    quality_checked = 0
    quality_passed = 0
    quality_failed = 0
    for row in result_items:
        task_id = str(row.get("task_id") or "")
        task = tasks_by_id.get(task_id)
        if task is None or row.get("status") != "complete":
            failed.append({"task_id": task_id, "error": str(row.get("error") or "remote failure")})
            continue
        srt_source = (extracted / "output" / str(row.get("srt") or "")).resolve()
        prompt_source = (extracted / "output" / str(row.get("prompt") or "")).resolve()
        if not srt_source.is_file() or _sha256_file(srt_source) != str(row.get("srt_sha256") or ""):
            failed.append({"task_id": task_id, "error": "SRT missing or checksum mismatch"})
            continue
        quality_checked += 1
        srt_target = Path(task["srt_path"])
        if not _is_resume_srt_usable(srt_target):
            _copy_atomic(srt_source, srt_target)
        provenance = {
            "schema_version": 1,
            "engine": runtime_kind,
            "model": model,
            "remote_host": host,
            "job_id": job_id,
            "task_id": task_id,
            "source_name": task["source_name"],
        }
        _atomic_write_json(srt_target.with_suffix(srt_target.suffix + ".provenance.json"), provenance)
        if prompt_source.is_file():
            prompt_target = (
                Path(task["artifact_root"])
                / "remote_prompts"
                / f"{Path(task['source_name']).stem}.txt"
            )
            _copy_atomic(prompt_source, prompt_target)
            prompt_paths.append(str(prompt_target.resolve()))
        if _is_resume_srt_usable(srt_target):
            imported.append(task_id)
            quality_passed += 1
        else:
            failed.append({"task_id": task_id, "error": "returned SRT failed Windows quality gate"})
            quality_failed += 1
        emit(
            "quality_progress",
            phase="quality_gate",
            checked=quality_checked,
            passed=quality_passed,
            quality_failed=quality_failed,
            task_id=task_id,
            source_name=task["source_name"],
        )
    emit(
        "quality_finished",
        phase="quality_gate",
        checked=quality_checked,
        passed=quality_passed,
        quality_failed=quality_failed,
    )
    report = {
        "planned": len(tasks),
        "completed": len(imported),
        "failed": len(tasks) - len(imported),
        "remote_completed": remote_completed_count,
        "remote_failed": remote_failed_count,
        "quality_checked": quality_checked,
        "quality_passed": quality_passed,
        "quality_failed": quality_failed,
        "imported_task_ids": imported,
        "failures": failed,
        "prompts": prompt_paths,
        "cleanup_verified": cleanup_verified,
        "remote_task_dir": remote_task_dir,
        "runtime": {
            "scope": "persistent_model_and_runtime" if runtime_kind == "moss_capi" else "single_task_ephemeral",
            "package": "RapidSpeech.cpp MOSS C API" if runtime_kind == "moss_capi" else REMOTE_RUNTIME_PACKAGE,
            "model_sha256": result.get("model_sha256", ""),
            "cache_root": remote_task_dir,
        },
        "return_code": remote_completed.returncode if remote_completed is not None else -1,
    }
    shutil.rmtree(staging, ignore_errors=True)
    return report


def run_remote_mac_tasks(
    tasks: list[dict[str, Any]],
    *,
    host: str,
    work_root: Path,
    repo_root: Path,
    job_id: str,
    primary_label: str,
    model: str = DEFAULT_REMOTE_MODEL,
    language: str = "auto",
    task_root: str = DEFAULT_REMOTE_TASK_ROOT,
    connect_timeout_seconds: int = 8,
    timeout_seconds: int = 7200,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run one Mac batch and always remove its Windows transfer staging."""
    staging = work_root / TRANSFER_ROOT_NAME / job_id / "mac"
    try:
        return _run_remote_mac_tasks_impl(
            tasks,
            host=host,
            work_root=work_root,
            repo_root=repo_root,
            job_id=job_id,
            primary_label=primary_label,
            model=model,
            language=language,
            task_root=task_root,
            connect_timeout_seconds=connect_timeout_seconds,
            timeout_seconds=timeout_seconds,
            progress_callback=progress_callback,
        )
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        for empty_parent in (staging.parent, staging.parent.parent):
            try:
                empty_parent.rmdir()
            except OSError:
                pass


def run_windows_tasks(
    tasks: list[dict[str, Any]],
    *,
    model_specs: list[dict] | None,
    device: str,
    config_path: str | None,
    config_overrides: dict | None,
    primary_label: str,
    num_workers: int,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    phase: str = "primary",
) -> dict[str, Any]:
    if not tasks:
        return {"planned": 0, "completed": 0, "failed": 0, "failures": []}
    config = override_config(load_config(config_path), config_overrides)
    specs = model_specs or parse_model_specs(None)
    logger = setup_logger(Path(config["paths"]["output_root"]) / "music_id_local.log")
    failures: list[dict[str, str]] = []
    completed_ids: list[str] = []
    active_ids: set[str] = set()
    state_lock = threading.Lock()

    def emit(event: str, task: dict[str, Any] | None = None, *, success: bool | None = None) -> None:
        if not progress_callback:
            return
        with state_lock:
            payload: dict[str, Any] = {
                "schema_version": 1,
                "event": event,
                "host": "windows",
                "phase": phase,
                "planned": len(tasks),
                "completed": len(completed_ids),
                "failed": len(failures),
                "failed_attempts": len(failures),
                "current_task_ids": sorted(active_ids),
                "timestamp": time.time(),
            }
            if task is not None:
                payload.update(
                    {
                        "task_id": task["task_id"],
                        "source_name": task["source_name"],
                    }
                )
            if success is not None:
                payload["success"] = success
        progress_callback(payload)

    def process(task: dict[str, Any]) -> tuple[str, str]:
        with state_lock:
            active_ids.add(task["task_id"])
        emit("task_started", task)
        artifact_root = Path(task["artifact_root"])
        srt_root = artifact_root / "srt"
        srt_root.mkdir(parents=True, exist_ok=True)
        _process_video_for_compare(
            task["file_path"],
            specs,
            config,
            device,
            primary_label,
            artifact_root / "_cache",
            artifact_root / "screenshots",
            srt_root,
            logger,
        )
        if not _is_resume_srt_usable(Path(task["srt_path"])):
            raise DistributedAsrError("Windows ASR 未产生可用 SRT")
        return task["task_id"], task["source_name"]

    emit("host_started")
    with ThreadPoolExecutor(max_workers=max(1, int(num_workers))) as executor:
        future_map = {executor.submit(process, task): task for task in tasks}
        for future in as_completed(future_map):
            task = future_map[future]
            success = False
            try:
                task_id, _source_name = future.result()
                with state_lock:
                    completed_ids.append(task_id)
                success = True
            except Exception as exc:  # noqa: BLE001 - retain remaining slices for resume.
                with state_lock:
                    failures.append({"task_id": task["task_id"], "error": f"{type(exc).__name__}: {exc}"})
            finally:
                with state_lock:
                    active_ids.discard(task["task_id"])
            emit("task_finished", task, success=success)
    emit("host_finished")
    return {
        "planned": len(tasks),
        "completed": len(completed_ids),
        "failed": len(tasks) - len(completed_ids),
        "completed_task_ids": completed_ids,
        "failures": failures,
    }


def run_distributed_audio_asr(
    files_by_video_id: dict[str, list[str]],
    *,
    work_root: Path,
    repo_root: Path,
    model_specs: list[dict] | None,
    device: str,
    config_path: str | None,
    config_overrides: dict | None,
    primary_label: str,
    windows_workers: int,
    remote_mode: str = "auto",
    remote_host: str = "daily-song-list-mac",
    remote_share: float = DEFAULT_REMOTE_SHARE,
    remote_model: str = DEFAULT_REMOTE_MODEL,
    language: str = "auto",
    remote_task_root: str = DEFAULT_REMOTE_TASK_ROOT,
    connect_timeout_seconds: int = 8,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    workflow_started_at = datetime.now(timezone.utc)
    workflow_started_monotonic = time.monotonic()
    # Retained for callers during migration; visual evidence now runs independently.
    if remote_mode not in {"auto", "off", "required"}:
        raise ValueError(f"unsupported remote ASR mode: {remote_mode}")
    work_root = work_root.resolve()
    manifest_path = work_root / RUN_MANIFEST_NAME
    with distributed_run_lock(work_root):
        required = build_required_tasks(files_by_video_id, primary_label)
        fingerprint = required_task_fingerprint(required, primary_label)
        previous: dict[str, Any] = {}
        if manifest_path.is_file():
            try:
                previous = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                previous = {}
        previous_job_id = str(previous.get("job_id") or "")
        previous_remote_dir = str(previous.get("remote_task_dir") or "")
        previous_transfer = str(previous.get("local_transfer_dir") or "")
        if previous.get("status") != "complete" and previous_transfer:
            transfer = Path(previous_transfer)
            if TRANSFER_ROOT_NAME in transfer.parts and work_root in transfer.resolve().parents:
                shutil.rmtree(transfer, ignore_errors=True)

        carried_low_quality_task_ids = _previous_terminal_low_quality_task_ids(
            previous,
            fingerprint,
            required,
        )
        pending = [
            task
            for task in pending_tasks(required)
            if task["task_id"] not in carried_low_quality_task_ids
        ]
        throughput_model = _throughput_model_key(primary_label, remote_model)
        probe = {"host": remote_host, "available": False, "error": "remote disabled"}
        if remote_mode != "off" and pending:
            probe = probe_remote_mac(remote_host, connect_timeout_seconds)
            if not probe["available"] and remote_mode == "required":
                raise DistributedAsrError(f"Mac ASR 为 required 但不可用：{probe.get('error', '')}")
        if previous_job_id and previous_remote_dir and probe.get("available"):
            _cleanup_remote_task(
                remote_host,
                previous_remote_dir,
                connect_timeout_seconds=connect_timeout_seconds,
            )

        measured_share = _measured_remote_share(work_root, model=throughput_model)
        effective_share = (
            measured_share if measured_share is not None else remote_share
        )
        assignments = (
            partition_tasks_by_duration(pending, effective_share)
            if probe.get("available")
            else {"windows": list(pending), "mac": []}
        )
        job_id = hashlib.sha256(f"{fingerprint}:{time.time_ns()}".encode("utf-8")).hexdigest()[:16]
        if not TASK_ID_RE.fullmatch(job_id):
            raise DistributedAsrError("internal job id validation failed")
        remote_task_dir = (
            f"{_validate_remote_root(remote_task_root, 'song-serch-lyrics-tasks')}/song-asr-{job_id}"
            if assignments["mac"]
            else ""
        )
        run_manifest: dict[str, Any] = {
            "schema_version": 1,
            "status": "running",
            "task_fingerprint": fingerprint,
            "job_id": job_id,
            "primary_label": primary_label,
            "required_count": len(required),
            "resumed_count": len(required) - len(pending),
            "pending_count": len(pending),
            "carried_low_quality_task_ids": sorted(carried_low_quality_task_ids),
            "required_tasks": required,
            "assignments": {
                host: [task["task_id"] for task in tasks]
                for host, tasks in assignments.items()
            },
            "assignment_seconds": {
                host: round(sum(float(task.get("duration_seconds") or 0.0) for task in tasks), 3)
                for host, tasks in assignments.items()
            },
            "remote_probe": probe,
            "remote_task_dir": remote_task_dir,
            "local_transfer_dir": str((work_root / TRANSFER_ROOT_NAME / job_id).resolve()),
            "started_at": time.time(),
            "remote_share_used": effective_share,
            "remote_share_measured": measured_share,
            "throughput_model_key": throughput_model,
            "hosts": {
                host: {
                    "planned": len(tasks),
                    "completed": 0,
                    "failed": 0,
                    "phase": "primary",
                    "status": "allocated",
                    "current_task_ids": [],
                }
                for host, tasks in assignments.items()
                if tasks
            },
        }
        manifest_lock = threading.Lock()

        def emit_progress(payload: dict[str, Any]) -> None:
            event = dict(payload)
            event.setdefault("schema_version", 1)
            event.setdefault("job_id", job_id)
            event.setdefault("timestamp", time.time())
            host = str(event.get("host") or "coordinator")
            with manifest_lock:
                run_manifest["last_event_at"] = event["timestamp"]
                run_manifest["last_event"] = event
                if host in assignments:
                    snapshot = run_manifest.setdefault("hosts", {}).setdefault(host, {})
                    snapshot.update(
                        {
                            key: value
                            for key, value in event.items()
                            if key
                            in {
                                "phase",
                                "planned",
                                "completed",
                                "failed",
                                "failed_attempts",
                                "current_task_ids",
                                "task_id",
                                "source_name",
                                "elapsed_seconds",
                                "last_event_age_seconds",
                                "remote_completed",
                                "remote_failed",
                                "return_code",
                                "checked",
                                "passed",
                                "quality_failed",
                                "cleanup_verified",
                            }
                        }
                    )
                    snapshot["status"] = str(event.get("event") or "running")
                    snapshot["last_event_at"] = event["timestamp"]
                _atomic_write_json(manifest_path, run_manifest)
            if progress_callback:
                progress_callback(event)

        _atomic_write_json(manifest_path, run_manifest)
        emit_progress(
            {
                "event": "allocation",
                "host": "coordinator",
                "required": len(required),
                "resumed": len(required) - len(pending),
                "assignments": {host: len(tasks) for host, tasks in assignments.items()},
                "assignment_seconds": run_manifest["assignment_seconds"],
                "remote_share_used": effective_share,
                "remote_share_measured": measured_share,
            }
        )

        host_results: dict[str, Any] = {}
        required_by_id = {str(task["task_id"]): task for task in required}

        def _timed_host_run(fn: Callable, *args: Any, **kwargs: Any) -> dict[str, Any]:
            started = time.monotonic()
            result = fn(*args, **kwargs)
            result["elapsed_seconds"] = round(time.monotonic() - started, 3)
            return result

        def _record_host_metrics(host: str, result: dict[str, Any]) -> None:
            done_ids = result.get("completed_task_ids") or result.get("imported_task_ids") or []
            done_duration = sum(
                float(required_by_id.get(str(task_id), {}).get("duration_seconds") or 0.0)
                for task_id in done_ids
            )
            result["completed_duration_seconds"] = round(done_duration, 3)
            _record_host_throughput(
                work_root,
                host,
                elapsed_seconds=float(result.get("elapsed_seconds") or 0.0),
                completed_duration_seconds=done_duration,
                model=throughput_model,
            )

        pool: list[dict[str, Any]] = []
        initial_batches: dict[str, list[dict[str, Any]]] = {
            host: _split_pool_batch(tasks, pool, POOL_RESERVE_FRACTION)
            for host, tasks in assignments.items()
            if tasks
        }
        pool_lock = threading.Lock()

        def _take_pool_locked() -> list[dict[str, Any]]:
            with pool_lock:
                return _take_pool_batch(pool)

        def _run_windows_batch(batch: list[dict[str, Any]]) -> dict[str, Any]:
            return run_windows_tasks(
                batch,
                model_specs=model_specs,
                device=device,
                config_path=config_path,
                config_overrides=config_overrides,
                primary_label=primary_label,
                num_workers=windows_workers,
                progress_callback=emit_progress,
                phase="primary",
            )

        def _run_mac_batch(batch: list[dict[str, Any]]) -> dict[str, Any]:
            return run_remote_mac_tasks(
                batch,
                host=remote_host,
                work_root=work_root,
                repo_root=repo_root,
                job_id=job_id,
                primary_label=primary_label,
                model=remote_model,
                language=language,
                task_root=remote_task_root,
                connect_timeout_seconds=connect_timeout_seconds,
                progress_callback=emit_progress,
            )

        def _host_worker(
            host: str,
            runner: Callable[[list[dict[str, Any]]], dict[str, Any]],
            first_batch: list[dict[str, Any]],
        ) -> dict[str, Any]:
            merged: dict[str, Any] | None = None
            batch = list(first_batch)
            while batch:
                result = _timed_host_run(runner, batch)
                merged = _merge_batch_results(merged, result)
                # 先完成的一方继续从共享池领取下一批，直到池空。
                batch = _take_pool_locked()
            assert merged is not None
            _record_host_metrics(host, merged)
            return merged

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = {}
            if initial_batches.get("windows"):
                futures[
                    executor.submit(
                        _host_worker,
                        "windows",
                        _run_windows_batch,
                        initial_batches["windows"],
                    )
                ] = "windows"
            if initial_batches.get("mac"):
                futures[
                    executor.submit(
                        _host_worker,
                        "mac",
                        _run_mac_batch,
                        initial_batches["mac"],
                    )
                ] = "mac"
            for future in as_completed(futures):
                host = futures[future]
                try:
                    host_results[host] = future.result()
                except Exception as exc:  # noqa: BLE001 - Mac failures fall back to Windows.
                    host_results[host] = {
                        "planned": len(assignments[host]),
                        "completed": 0,
                        "failed": len(assignments[host]),
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                    emit_progress(
                        {
                            "event": "host_failed",
                            "host": host,
                            "phase": "primary",
                            "planned": len(assignments[host]),
                            "completed": 0,
                            "failed": len(assignments[host]),
                        }
                    )
                with manifest_lock:
                    run_manifest.setdefault("hosts", {})[host] = host_results[host]
                    _atomic_write_json(manifest_path, run_manifest)

        terminal_no_transcript_ids = _terminal_no_transcript_task_ids(host_results)
        still_pending = _windows_fallback_tasks(required, carried_low_quality_task_ids, host_results)
        if terminal_no_transcript_ids:
            emit_progress(
                {
                    "event": "terminal_no_transcript_fallback_suppressed",
                    "host": "coordinator",
                    "phase": "fallback",
                    "planned": len(terminal_no_transcript_ids),
                    "task_ids": sorted(terminal_no_transcript_ids),
                }
            )
        fallback_result: dict[str, Any] = {"planned": 0, "completed": 0, "failed": 0}
        if still_pending:
            emit_progress(
                {
                    "event": "fallback_scheduled",
                    "host": "windows",
                    "phase": "fallback",
                    "planned": len(still_pending),
                    "completed": 0,
                    "failed": 0,
                    "current_task_ids": [],
                }
            )
            fallback_result = run_windows_tasks(
                still_pending,
                model_specs=model_specs,
                device=device,
                config_path=config_path,
                config_overrides=config_overrides,
                primary_label=primary_label,
                num_workers=windows_workers,
                progress_callback=emit_progress,
                phase="fallback",
            )
            host_results["windows_fallback"] = fallback_result
        remote_cleanup_verified = True
        cleanup_attempts = 0
        if assignments["mac"]:
            remote_cleanup_verified = bool(host_results.get("mac", {}).get("cleanup_verified"))
            while not remote_cleanup_verified and cleanup_attempts < 3 and probe.get("available"):
                cleanup_attempts += 1
                time.sleep(3)  # bounded backoff before retrying the rm -rf
                remote_cleanup_verified = _cleanup_remote_task(
                    remote_host,
                    remote_task_dir,
                    connect_timeout_seconds=connect_timeout_seconds,
                )
                emit_progress(
                    {
                        "event": "cleanup_finished",
                        "host": "mac",
                        "phase": f"cleanup_retry_{cleanup_attempts}",
                        "planned": len(assignments["mac"]),
                        "cleanup_verified": remote_cleanup_verified,
                    }
                )
            host_results.setdefault("mac", {})["cleanup_verified"] = remote_cleanup_verified
        quality_pending = pending_tasks(required)
        low_quality_evidence = [
            task
            for task in quality_pending
            if _is_srt_evidence_available(Path(task["srt_path"]))
        ]
        low_quality_evidence_ids = {
            *carried_low_quality_task_ids,
            *(task["task_id"] for task in low_quality_evidence),
        }
        remaining = [
            task
            for task in quality_pending
            if task["task_id"] not in low_quality_evidence_ids
        ]
        quality_passed_count = len(required) - len(remaining) - len(low_quality_evidence_ids)
        remote_cleanup_state = "clean" if remote_cleanup_verified else "dirty"
        if assignments["mac"]:
            emit_progress(
                {
                    "event": "final_cleanup_result",
                    "host": "mac",
                    "phase": "finalize",
                    "cleanup_state": remote_cleanup_state,
                    "cleanup_verified": remote_cleanup_verified,
                    "cleanup_attempts": cleanup_attempts,
                    "required": len(required),
                    "completed": len(required) - len(remaining),
                    "remaining": len(remaining),
                }
            )
        if low_quality_evidence_ids:
            emit_progress(
                {
                    "event": "terminal_low_quality_evidence",
                    "host": "coordinator",
                    "phase": "finalize",
                    "planned": len(required),
                    "completed": len(required) - len(remaining),
                    "quality_passed": quality_passed_count,
                    "low_quality_evidence": len(low_quality_evidence_ids),
                    "task_ids": sorted(low_quality_evidence_ids),
                }
            )
        with manifest_lock:
            run_manifest.update(
                {
                    "hosts": host_results,
                    "completed_count": len(required) - len(remaining),
                    "quality_passed_count": quality_passed_count,
                    "low_quality_evidence_count": len(low_quality_evidence_ids),
                    "low_quality_evidence_task_ids": sorted(low_quality_evidence_ids),
                    "remaining_task_ids": [task["task_id"] for task in remaining],
                    "terminal_no_transcript_task_ids": sorted(terminal_no_transcript_ids),
                    "status": (
                        "complete_with_low_quality"
                        if not remaining and remote_cleanup_verified and low_quality_evidence_ids
                        else "complete"
                        if not remaining and remote_cleanup_verified
                        else "incomplete_cleanup"
                        if not remaining
                        else "incomplete"
                    ),
                    "finished_at": time.time(),
                }
            )
            _atomic_write_json(manifest_path, run_manifest)
        transfer_root = work_root / TRANSFER_ROOT_NAME / job_id
        shutil.rmtree(transfer_root, ignore_errors=True)
        if remaining:
            raise DistributedAsrError(
                f"分布式 ASR 仍有 {len(remaining)} 个切片未完成；再次点击按钮将只续跑这些切片。"
            )
        if not remote_cleanup_verified:
            raise DistributedAsrError(
                "Mac ASR 结果已回传，但无法确认本次远端任务目录已清空；下次启动会先按 manifest 清理该精确目录。"
            )
        result = {
            "manifest": str(manifest_path.resolve()),
            "task_fingerprint": fingerprint,
            "required": len(required),
            "resumed": len(required) - len(pending),
            "newly_completed": len(pending),
            "quality_passed": quality_passed_count,
            "low_quality_evidence": len(low_quality_evidence_ids),
            "assignments": run_manifest["assignments"],
            "assignment_seconds": run_manifest["assignment_seconds"],
            "remote_probe": probe,
            "hosts": host_results,
            "remote_cleanup_verified": remote_cleanup_verified,
        }
        # 主动释放 CUDA 资源再返回：faster-whisper 的 CUDA context 在 Python
        # 退出阶段清理时容易触发 0xC0000409（STATUS_STACK_BUFFER_OVERRUN）teardown
        # 崩溃。显式同步 + 清空缓存 + 触发 GC 能显著降低该崩溃率，避免每次收尾
        # 都依赖 wrapper 续跑兜底。
        try:
            import torch  # noqa: PLC0415

            if torch.cuda.is_available():
                torch.cuda.synchronize()
                torch.cuda.empty_cache()
        except Exception:  # noqa: BLE001 - cleanup must never break the result
            pass
        try:
            import gc  # noqa: PLC0415

            gc.collect()
        except Exception:  # noqa: BLE001
            pass
        return result
