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
PROJECT_THROUGHPUT_PROFILE_PATH = (
    Path(__file__).resolve().parents[2] / "run_artifacts" / "asr_host_throughput_profiles.json"
)
REMOTE_RUNTIME_PACKAGE = "mlx-whisper==0.4.3"
# pypi.org 直连在 Mac 家庭网络下会被 SSL 重置（SSLEOFError，2026-09-10 复现），
# 默认源失败后回退到国内镜像重试一次。
REMOTE_PIP_MIRROR_INDEX = "https://pypi.tuna.tsinghua.edu.cn/simple"
DEFAULT_REMOTE_MODEL = "whisper_transformers:ja_760m"
COHERE_ASR_JA_REVISION = "8f1794e22b802731bdbf8ce53ff08f96a5af2bb4"
COHERE_ASR_JA_REMOTE_MODEL = f"/Users/be/asr_candidate_bench/models/cohere_asr_ja_{COHERE_ASR_JA_REVISION}"
COHERE_ASR_JA_REMOTE_PROCESSOR = "/Users/be/asr_candidate_bench/models/cohere_asr_processor_d114f701a80b2150943f5dbae71458f4d1fcb37b"
COHERE_ASR_JA_REMOTE_PYTHON = "/Users/be/asr_candidate_bench/venvs/moss_transcribe_diarize_mps_py311/bin/python"
WHISPER_JA_760M_REVISION = "00daeaf3b79a85c5c52474147cc80b4370deae7f"
WHISPER_JA_760M_REMOTE_MODEL = f"/Users/be/codex-temp/song-serch-lyrics-models/whisper-ja-760m-{WHISPER_JA_760M_REVISION}"
WHISPER_JA_760M_REMOTE_PYTHON = "/Users/be/asr_candidate_bench/venvs/moss_transcribe_diarize_mps_py311/bin/python"
REMOTE_MOSS_LIBRARY = "/Users/be/codex-temp/song-serch-lyrics-moss-runtime-5ad56ad2/build/libmoss_td.dylib"
REMOTE_MOSS_LIBRARY_ROOT = "/Users/be/codex-temp/song-serch-lyrics-moss-runtime-5ad56ad2/build"
REMOTE_MOSS_MODEL = "/Users/be/codex-temp/song-serch-lyrics-models/moss-transcribe-base-q4mix-v2.gguf"
MOSS_MODEL_SHA256 = "e78bb1427fb78367e4d8c465724b61131f8c53099f0e21afb54b172a11778eb2"
DEFAULT_REMOTE_TASK_ROOT = "/Users/be/codex-temp/song-serch-lyrics-tasks"
# Whisper MLX 和 MOSS C API 运行时保留给显式兼容路径。默认 Cohere-ASR-JA
# 复用已安装的固定 Transformers 环境、模型与 processor，不把模型权重逐轮传输。
REMOTE_MODEL_CACHE_ROOT = "/Users/be/codex-temp/song-serch-lyrics-models/hf-hub"
TASK_ID_RE = re.compile(r"^[0-9a-f]{16}$")
REMOTE_EVENT_PREFIX = "SONG_ASR_EVENT "
REMOTE_HEARTBEAT_SECONDS = 15.0
REMOTE_RESULT_FETCH_TIMEOUT_SECONDS = 30
_HOST_METRICS_LOCK = threading.Lock()
_ATOMIC_JSON_WRITE_LOCK = threading.Lock()

# Runtime scheduling uses a shared task queue. These bounds balance amortized
# throughput against how long unstarted work stays locked in a host's batch.
DYNAMIC_BATCH_MIN_WALL_SECONDS = 120.0
DYNAMIC_BATCH_MAX_WALL_SECONDS = 300.0
DYNAMIC_BATCH_MIN_WORK_SECONDS = 60.0
DYNAMIC_BATCH_MAX_TASKS = 64
DYNAMIC_BATCH_SETUP_AMORTIZATION = 5.0
DYNAMIC_RATE_EWMA_ALPHA = 0.5
DYNAMIC_INITIAL_TARGET_WALL_SECONDS = 120.0
DYNAMIC_COLD_START_AUDIO_SECONDS = 120.0
DYNAMIC_INITIAL_MAX_TASKS = 8
DYNAMIC_THROUGHPUT_PROFILE_MAX_AGE_SECONDS = 30 * 24 * 60 * 60
MAC_PREFLIGHT_RETRY_INTERVAL_SECONDS = 2.0
MAC_PREFLIGHT_RECOVERY_WINDOW_SECONDS = 30.0


class DistributedAsrError(RuntimeError):
    pass


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _ATOMIC_JSON_WRITE_LOCK:
        temp = path.with_name(
            f".{path.name}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp"
        )
        try:
            temp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            replace_deadline = time.monotonic() + 5.0
            while True:
                try:
                    os.replace(temp, path)
                    break
                except PermissionError:
                    if time.monotonic() >= replace_deadline:
                        raise
                    time.sleep(0.05)
        finally:
            temp.unlink(missing_ok=True)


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


def _decode_profile_fingerprint(
    *,
    primary_label: str,
    model_specs: list[dict] | None,
    device: str,
    config_path: str | None,
    config_overrides: dict | None,
    remote_mode: str,
    remote_model: str,
    language: str,
) -> str:
    config_file_hash = ""
    config_file_identity = ""
    if config_path:
        config_file = Path(config_path).expanduser()
        config_file_identity = str(config_file.resolve(strict=False))
        try:
            config_file_hash = hashlib.sha256(config_file.read_bytes()).hexdigest()
        except OSError:
            pass
    payload = {
        "primary_label": primary_label,
        "model_specs": model_specs or [],
        "device": str(device),
        "config_file_identity": config_file_identity,
        "config_file_sha256": config_file_hash,
        "config_overrides": config_overrides or {},
        "remote_mode": str(remote_mode),
        "remote_model": str(remote_model),
        "language": str(language),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def pending_tasks(tasks: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return only tasks with no timestamped transcript evidence.

    Quality labels are useful for ranking and follow-up, but they are not a
    proxy for whether ASR produced a transcript. Re-running a weak transcript
    used to make every resume spend time on the same completed audio again.
    """
    return [task for task in tasks if not _is_srt_evidence_available(Path(task["srt_path"]))]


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
    # Do not retry a Windows-primary no-output immediately on that same Windows
    # worker in the same invocation. A failed Mac task may use the one CUDA
    # fallback, and every still-missing task is eligible again on the next run.
    windows_primary_terminal_ids = _terminal_no_transcript_task_ids(
        {"windows": host_results.get("windows") or {}}
    )
    return [
        task
        for task in pending_tasks(required)
        if task["task_id"] not in carried_low_quality_task_ids
        and task["task_id"] not in windows_primary_terminal_ids
    ]


def _failed_primary_task_ids(host_results: dict[str, Any]) -> set[str]:
    """Return missing tasks from completed primary-host results only.

    The caller invokes this only after a host future has returned, so these
    tasks are no longer running. Other hosts that are still processing are
    absent from ``host_results`` and cannot be accidentally redispatched.
    """
    failed_ids: set[str] = set()
    for host in ("windows", "mac"):
        result = host_results.get(host)
        if not isinstance(result, dict):
            continue
        assigned = {
            str(value)
            for value in (
                result.get("assigned_task_ids")
                or result.get("attempted_task_ids")
                or []
            )
            if value
        }
        completed = {
            str(value)
            for key in ("completed_task_ids", "evidence_task_ids", "imported_task_ids")
            for value in (result.get(key) or [])
            if value
        }
        failures = result.get("failures") if isinstance(result.get("failures"), list) else []
        failed_ids.update(
            str(item.get("task_id"))
            for item in failures
            if isinstance(item, dict) and item.get("task_id")
        )
        try:
            failed_count = int(result.get("failed") or 0)
        except (TypeError, ValueError):
            failed_count = 0
        if failed_count > 0 or result.get("error"):
            failed_ids.update(assigned - completed)
    return failed_ids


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


def _task_audio_seconds(task: dict[str, Any]) -> float:
    return max(float(task.get("duration_seconds") or 0.0), 1.0)


def _same_model_host_throughput_rates(model: str) -> dict[str, float]:
    """Return fresh rates only for this exact model/device profile.

    These rates size the first batches only. They never partition the run or
    replace the rates measured under the current run's Resolve load.
    """
    try:
        payload = json.loads(PROJECT_THROUGHPUT_PROFILE_PATH.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    models = payload.get("models") if isinstance(payload, dict) else None
    profile = models.get(model) if isinstance(models, dict) else None
    if not isinstance(profile, dict):
        return {}
    now = time.time()
    rates: dict[str, float] = {}
    for host in ("windows", "mac"):
        metric = profile.get(host)
        if not isinstance(metric, dict) or str(metric.get("model") or "") != model:
            continue
        try:
            rate = _audio_rate_from_metric(metric)
            recorded_at = float(metric.get("recorded_at") or 0.0)
        except (TypeError, ValueError):
            continue
        if (
            rate > 0
            and recorded_at > 0
            and 0 <= now - recorded_at <= DYNAMIC_THROUGHPUT_PROFILE_MAX_AGE_SECONDS
        ):
            rates[host] = rate
    return rates


def _audio_rate_from_metric(metric: dict[str, Any]) -> float:
    if str(metric.get("metric_basis") or "") == "attempted_inference_seconds":
        return float(
            metric.get("profiled_audio_seconds_per_second")
            or metric.get("audio_seconds_per_inference_second")
            or 0.0
        )
    return float(metric.get("audio_seconds_per_wall_second") or 0.0)


def _same_model_host_setup_overheads(model: str) -> dict[str, float]:
    """Return recent per-batch setup costs for the exact model/host profile."""
    try:
        payload = json.loads(PROJECT_THROUGHPUT_PROFILE_PATH.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    models = payload.get("models") if isinstance(payload, dict) else None
    profile = models.get(model) if isinstance(models, dict) else None
    if not isinstance(profile, dict):
        return {}
    now = time.time()
    overheads: dict[str, float] = {}
    for host in ("windows", "mac"):
        metric = profile.get(host)
        if not isinstance(metric, dict) or str(metric.get("model") or "") != model:
            continue
        try:
            rate = float(metric.get("audio_seconds_per_wall_second") or 0.0)
            recorded_at = float(metric.get("recorded_at") or 0.0)
            overhead = float(metric.get("setup_overhead_seconds") or 0.0)
        except (TypeError, ValueError):
            continue
        if (
            rate > 0
            and recorded_at > 0
            and 0 <= now - recorded_at <= DYNAMIC_THROUGHPUT_PROFILE_MAX_AGE_SECONDS
            and overhead >= 0
        ):
            overheads[host] = overhead
    return overheads


def _take_initial_batches(
    pool: list[dict[str, Any]],
    same_model_rates: dict[str, float] | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
    """Take amortized concurrent startup batches while preserving a shared tail.

    A fresh exact-model/exact-host profile targets about two minutes of
    predicted wall work. The Mac starts with one task so its sequential remote
    lane can be measured before it reserves more shared work; Windows keeps an
    amortized startup batch. Without a profile, Windows gets roughly two
    minutes of audio and at least two tasks when the queue is large enough.
    The audio target is capped at one quarter of the initial queue per host;
    the minimum-two-task floor can exceed that cap in a tiny queue. Remaining
    tasks stay shared for live rebalancing. Middle-duration tasks avoid locking
    unusually long clips to an unmeasured device.
    """
    if len(pool) < 2:
        raise ValueError("two startup tasks are required")
    same_model_rates = same_model_rates or {}
    original_task_count = len(pool)
    original_audio = sum(_task_audio_seconds(task) for task in pool)
    task_cap = (
        max(2, min(DYNAMIC_INITIAL_MAX_TASKS, original_task_count // 4))
        if original_task_count >= 4
        else 1
    )
    min_tasks = 2 if task_cap >= 2 else 1
    initial_audio_cap = max(1.0, original_audio * 0.25)
    median_durations = sorted(_task_audio_seconds(task) for task in pool)
    median_duration = median_durations[len(median_durations) // 2]
    batches: dict[str, list[dict[str, Any]]] = {"windows": [], "mac": []}
    sources: dict[str, str] = {}

    def take_nearest_middle() -> dict[str, Any]:
        index = min(
            range(len(pool)),
            key=lambda value: (
                abs(_task_audio_seconds(pool[value]) - median_duration),
                -_task_audio_seconds(pool[value]),
                str(pool[value].get("video_id") or ""),
                int(pool[value].get("order") or 0),
                str(pool[value].get("task_id") or ""),
            ),
        )
        return pool.pop(index)

    for host in ("windows", "mac"):
        if not pool:
            break
        rate = float(same_model_rates.get(host) or 0.0)
        host_task_cap = task_cap
        host_min_tasks = min_tasks
        if host == "mac":
            host_task_cap = 1
            host_min_tasks = 1
        if rate > 0:
            target_audio_seconds = min(
                initial_audio_cap,
                rate * DYNAMIC_INITIAL_TARGET_WALL_SECONDS,
            )
            sources[host] = "same_model_same_host_profile"
        else:
            target_audio_seconds = min(
                initial_audio_cap,
                DYNAMIC_COLD_START_AUDIO_SECONDS,
            )
            sources[host] = "cold_start_audio_budget"

        batch: list[dict[str, Any]] = []
        batch_audio = 0.0
        while pool and len(batch) < host_task_cap:
            # Keep enough items for the other host's startup batch whenever
            # the queue is large enough to support multi-task startup batches.
            if host == "windows" and len(pool) <= min_tasks:
                break
            task = take_nearest_middle()
            batch.append(task)
            batch_audio += _task_audio_seconds(task)
            if len(batch) >= host_min_tasks and batch_audio >= target_audio_seconds:
                break
        batches[host] = batch
    return batches, sources


def _dynamic_batch_work_budget_seconds(setup_overhead_seconds: float | None) -> float:
    """Choose useful work per batch to amortize observed setup without long lock-in.

    Target two to five minutes of total wall time. When a Mac batch's measured
    transfer/startup/model-load/result overhead is known, leave it out of the
    processing budget and size useful work to amortize that overhead. If setup
    itself exceeds the wall cap, retain at least one minute of useful work; the
    setup cost alone already exceeds the cap.
    """
    overhead = max(0.0, float(setup_overhead_seconds or 0.0))
    total_wall_target = min(
        DYNAMIC_BATCH_MAX_WALL_SECONDS,
        max(
            DYNAMIC_BATCH_MIN_WALL_SECONDS,
            overhead * DYNAMIC_BATCH_SETUP_AMORTIZATION,
        ),
    )
    return max(DYNAMIC_BATCH_MIN_WORK_SECONDS, total_wall_target - overhead)


def _work_budget_until_peer_finishes(
    setup_overhead_seconds: float | None,
    peer_remaining_wall_seconds: float | None,
) -> float:
    """Bound the next batch by both setup amortization and the peer's finish ETA."""
    if peer_remaining_wall_seconds is None:
        return _dynamic_batch_work_budget_seconds(setup_overhead_seconds)
    overhead = max(0.0, float(setup_overhead_seconds or 0.0))
    peer_remaining = max(0.0, float(peer_remaining_wall_seconds))
    wall_cap = max(0.0, DYNAMIC_BATCH_MAX_WALL_SECONDS - overhead)
    return min(wall_cap, max(0.0, peer_remaining - overhead))


def _prefetch_work_budget_seconds(
    setup_overhead_seconds: float | None,
    peer_remaining_wall_seconds: float | None,
    own_remaining_wall_seconds: float | None,
    max_work_seconds: float,
) -> float | None:
    """Return prefetch work that fits after this host's active batch and before its peer finishes."""
    if peer_remaining_wall_seconds is None or own_remaining_wall_seconds is None:
        return None
    peer_remaining = max(0.0, float(peer_remaining_wall_seconds))
    own_remaining = max(0.0, float(own_remaining_wall_seconds))
    if own_remaining >= peer_remaining:
        return None
    remaining_window = peer_remaining - own_remaining
    return min(
        max(0.0, float(max_work_seconds)),
        _work_budget_until_peer_finishes(setup_overhead_seconds, remaining_window),
    )


def _balanced_audio_share(
    total_audio_seconds: float,
    host_rate: float | None,
    peer_rate: float | None,
    host_setup_seconds: float | None = None,
    peer_setup_seconds: float | None = None,
) -> float | None:
    """Audio workload for this host that equalizes predicted finish times.

    Rates are always from this exact model and device, or from this run. Setup
    is charged once per next batch, so a slow/expensive lane can correctly get
    zero work when starting it cannot shorten the makespan.
    """
    total = max(0.0, float(total_audio_seconds))
    rate = float(host_rate or 0.0)
    other_rate = float(peer_rate or 0.0)
    if total <= 0 or rate <= 0 or other_rate <= 0:
        return None
    own_setup = max(0.0, float(host_setup_seconds or 0.0))
    peer_setup = max(0.0, float(peer_setup_seconds or 0.0))
    numerator = total / other_rate + peer_setup - own_setup
    denominator = (1.0 / rate) + (1.0 / other_rate)
    return min(total, max(0.0, numerator / denominator))


def _active_batch_eta_seconds(
    state: dict[str, Any],
    required_by_id: dict[str, dict[str, Any]],
    *,
    fallback_rate: float | None = None,
    now: float | None = None,
) -> float | None:
    """Estimate an active lane's remaining batch time from unfinished tasks."""
    batch_ids = {str(value) for value in state.get("batch_task_ids", [])}
    completed_ids = {str(value) for value in state.get("batch_completed_task_ids", [])}
    remaining_ids = batch_ids - completed_ids
    if not remaining_ids:
        return 0.0
    rate = float(state.get("rate") or fallback_rate or 0.0)
    if rate <= 0:
        return None
    remaining_audio = sum(
        _task_audio_seconds(required_by_id[task_id])
        for task_id in remaining_ids
        if task_id in required_by_id
    )
    current_time = time.monotonic() if now is None else float(now)
    started = state.get("batch_started_monotonic")
    inference_started = bool(state.get("batch_inference_started"))
    rate_basis = str(state.get("rate_basis") or "")
    if rate_basis in {"same_model_same_host_profile", "batch_wall_seconds"}:
        if started is None:
            return remaining_audio / rate
        batch_audio = float(state.get("batch_audio_seconds") or remaining_audio)
        elapsed = max(0.0, current_time - float(started))
        return max(0.0, batch_audio / rate - elapsed)
    setup_remaining = 0.0
    if started is not None and not inference_started:
        elapsed = max(0.0, current_time - float(started))
        setup_remaining = max(0.0, float(state.get("setup_overhead_seconds") or 0.0) - elapsed)
    current_task_id = str(state.get("current_task_id") or "")
    task_started = state.get("current_task_started_monotonic")
    if (
        current_task_id in remaining_ids
        and task_started is not None
    ):
        task_audio = _task_audio_seconds(required_by_id.get(current_task_id, {}))
        active_elapsed = max(0.0, current_time - float(task_started))
        remaining_audio = max(0.0, remaining_audio - min(task_audio, active_elapsed * rate))
    return setup_remaining + remaining_audio / rate


def _idle_host_peer_drain_decision(
    unstarted_tasks: list[dict[str, Any]],
    host_rate: float | None,
    peer_rate: float | None,
    peer_remaining_wall_seconds: float | None,
    *,
    host_setup_seconds: float | None = None,
    peer_setup_seconds: float | None = None,
) -> dict[str, float] | None:
    """Estimate whether the active peer could drain the queue before this host's shortest task."""
    if not unstarted_tasks or peer_remaining_wall_seconds is None:
        return None
    own_rate = float(host_rate or 0.0)
    other_rate = float(peer_rate or 0.0)
    if own_rate <= 0.0 or other_rate <= 0.0:
        return None

    task_audio = [_task_audio_seconds(task) for task in unstarted_tasks]
    queue_audio_seconds = sum(task_audio)
    shortest_audio_seconds = min(task_audio, default=0.0)
    if queue_audio_seconds <= 0.0 or shortest_audio_seconds <= 0.0:
        return None

    idle_host_shortest_eta = max(0.0, float(host_setup_seconds or 0.0)) + shortest_audio_seconds / own_rate
    peer_queue_eta = (
        max(0.0, float(peer_remaining_wall_seconds))
        + max(0.0, float(peer_setup_seconds or 0.0))
        + queue_audio_seconds / other_rate
    )
    margin = max(1.0, idle_host_shortest_eta * 0.05)
    if peer_queue_eta + margin >= idle_host_shortest_eta:
        return None
    return {
        "queue_audio_seconds": queue_audio_seconds,
        "shortest_task_audio_seconds": shortest_audio_seconds,
        "idle_host_shortest_eta_seconds": idle_host_shortest_eta,
        "peer_queue_eta_seconds": peer_queue_eta,
        "decision_margin_seconds": margin,
    }


def _whole_queue_work_budget(
    unstarted_tasks: list[dict[str, Any]],
    host_rate: float | None,
    peer_rate: float | None,
    host_setup_seconds: float | None,
    peer_setup_seconds: float | None,
) -> float | None:
    """Take a bounded tail when any whole task left to the peer would finish later."""
    if len(unstarted_tasks) > DYNAMIC_BATCH_MAX_TASKS:
        return None
    estimate = _idle_host_peer_drain_decision(
        unstarted_tasks,
        peer_rate,
        host_rate,
        0.0,
        host_setup_seconds=peer_setup_seconds,
        peer_setup_seconds=host_setup_seconds,
    )
    limit = _dynamic_batch_work_budget_seconds(host_setup_seconds)
    if estimate is not None and estimate["queue_audio_seconds"] <= limit * float(host_rate or 0.0):
        return limit
    return None


def _claim_shared_batch(
    pool: list[dict[str, Any]],
    audio_seconds_per_second: float | None,
    *,
    other_host_active: bool,
    target_work_seconds: float = DYNAMIC_BATCH_MIN_WALL_SECONDS,
    max_tasks: int = DYNAMIC_BATCH_MAX_TASKS,
    allow_overshoot: bool = True,
) -> list[dict[str, Any]]:
    """Claim a bounded LPT batch from the common queue using this run's measured rate.

    Startup work is dispatched as an amortized batch. Later claims target a
    bounded amount of useful processing based on that host's current-run measured rate.
    The target is a finish-time budget, not a fixed task-count split. A host may
    claim more than half when its predicted completion is still earlier than its
    peer; a slow lane can claim less or nothing when its setup cost would extend
    the makespan. There is no cross-model rate input.
    """
    if not pool:
        return []
    pool.sort(
        key=lambda item: (
            -_task_audio_seconds(item),
            str(item.get("video_id") or ""),
            int(item.get("order") or 0),
            str(item.get("task_id") or ""),
        )
    )
    total_remaining = sum(_task_audio_seconds(task) for task in pool)
    if not other_host_active:
        budget = total_remaining
    elif float(target_work_seconds) <= 0:
        if allow_overshoot:
            # An idle lane must keep drawing unstarted work from the shared
            # queue. A zero makespan budget means take exactly the shortest
            # available task, then recalculate after it completes; it does not
            # justify leaving one host idle while its peer drains the queue.
            budget = 0.0
        else:
            return []
    elif audio_seconds_per_second is None or audio_seconds_per_second <= 0:
        # With no usable rate, use a middle-sized probe instead of pinning the
        # longest clip to an unmeasured worker.
        middle = sorted(_task_audio_seconds(task) for task in pool)
        budget = middle[len(middle) // 2]
    else:
        budget = max(1.0, float(audio_seconds_per_second) * max(1.0, float(target_work_seconds)))

    chosen: list[dict[str, Any]] = []
    accumulated = 0.0
    task_limit = max(1, int(max_tasks))
    while pool and len(chosen) < task_limit:
        remaining_budget = max(0.0, budget - accumulated)
        if not other_host_active or accumulated == 0 and budget >= total_remaining:
            index = 0
        else:
            fitting = [
                (duration, index)
                for index, candidate in enumerate(pool)
                if (duration := _task_audio_seconds(candidate)) <= remaining_budget
            ]
            if fitting:
                # Fill the budget without forcing a long clip onto the slower
                # lane when shorter work can be scheduled before the peer ends.
                _duration, index = max(fitting, key=lambda item: (item[0], -item[1]))
            elif not chosen and allow_overshoot:
                # If every unclaimed item exceeds the target, take the smallest
                # overshoot so the rest of the queue remains available.
                index, _task = min(
                    enumerate(pool),
                    key=lambda item: (_task_audio_seconds(item[1]), item[0]),
                )
            elif not chosen:
                return []
            else:
                break
        task = pool.pop(index)
        chosen.append(task)
        accumulated += _task_audio_seconds(task)
        if accumulated >= budget and chosen:
            break
    return chosen


def _updated_throughput_rate(
    previous_rate: float | None,
    attempted_audio_seconds: float,
    wall_seconds: float,
    *,
    alpha: float = DYNAMIC_RATE_EWMA_ALPHA,
) -> float | None:
    if attempted_audio_seconds <= 0 or wall_seconds <= 0:
        return previous_rate
    measured_rate = float(attempted_audio_seconds) / float(wall_seconds)
    if previous_rate is None or previous_rate <= 0:
        return measured_rate
    weight = min(1.0, max(0.0, float(alpha)))
    return weight * measured_rate + (1.0 - weight) * previous_rate


def _host_rate_after_batch(
    previous_rate: float | None,
    previous_basis: str | None,
    attempted_audio_seconds: float,
    elapsed_wall_seconds: float,
    attempted_inference_seconds: float,
) -> tuple[float | None, str]:
    """Keep valid steady-state rates through setup-only batches; learn live rate from inference."""
    if attempted_inference_seconds > 0:
        # A wall-only sample includes setup or transfer time, so it is not a useful
        # EWMA seed for an inference-only measurement.
        inference_rate_seed = (
            None if previous_basis == "batch_wall_seconds" else previous_rate
        )
        rate = _updated_throughput_rate(
            inference_rate_seed,
            attempted_audio_seconds,
            attempted_inference_seconds,
            # Short inference samples are noisy. Give a few seconds of work
            # proportionally less influence than a full scheduling window.
            alpha=DYNAMIC_RATE_EWMA_ALPHA * min(
                1.0, attempted_inference_seconds / DYNAMIC_BATCH_MIN_WORK_SECONDS
            ),
        )
        return rate, "attempted_inference_seconds"

    if (
        previous_basis in {"same_model_same_host_profile", "attempted_inference_seconds"}
        and previous_rate
        and previous_rate > 0
    ):
        # A setup-only batch measures startup/wait time, not steady-state ASR speed.
        return previous_rate, str(previous_basis)

    return (
        _updated_throughput_rate(
            previous_rate,
            attempted_audio_seconds,
            elapsed_wall_seconds,
        ),
        "batch_wall_seconds",
    )


def partition_tasks_by_duration(
    tasks: list[dict[str, Any]],
    remote_share: float,
) -> dict[str, list[dict[str, Any]]]:
    """Offline projection helper only; production dispatch uses the shared queue."""
    share = min(0.95, max(0.05, float(remote_share)))
    rates = {"windows": 1.0 - share, "mac": share}
    loads = {"windows": 0.0, "mac": 0.0}
    result: dict[str, list[dict[str, Any]]] = {"windows": [], "mac": []}
    for task in sorted(tasks, key=lambda item: (-_task_audio_seconds(item), str(item["task_id"]))):
        duration = _task_audio_seconds(task)
        host = min(("windows", "mac"), key=lambda name: loads[name] / rates[name])
        result[host].append(task)
        loads[host] += duration
    for values in result.values():
        values.sort(key=lambda item: (item["video_id"], int(item["order"])))
    return result


def _record_host_throughput(
    work_root: Path,
    host: str,
    elapsed_seconds: float,
    attempted_duration_seconds: float,
    model: str = "",
    completed_duration_seconds: float | None = None,
    setup_overhead_seconds: float | None = None,
    attempted_inference_seconds: float | None = None,
    profiled_audio_seconds_per_second: float | None = None,
) -> None:
    """Persist one host's measured throughput for the next allocation.

    The per-run receipt preserves this run's evidence. A small project-level
    profile also carries the latest paired rates across fresh work roots so a
    new Timeline run does not silently fall back to stale static calibration.
    """
    if host not in {"windows", "mac"}:
        return
    elapsed = max(0.0, float(elapsed_seconds))
    attempted_duration = max(0.0, float(attempted_duration_seconds))
    completed_duration = max(0.0, float(completed_duration_seconds or 0.0))
    attempted_inference = max(0.0, float(attempted_inference_seconds or 0.0))
    if elapsed <= 0 or attempted_duration <= 0:
        # No task reached this host's decoder, so there is no measured rate.
        return
    with _HOST_METRICS_LOCK:
        path = work_root / THROUGHPUT_METRICS_NAME
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            payload = {}
        metric = {
            "model": str(model),
            "run_id": work_root.name,
            "elapsed_seconds": round(elapsed, 3),
            "metric_basis": "attempted_inference_seconds"
            if attempted_inference > 0
            else "batch_wall_seconds",
            "attempted_duration_seconds": round(attempted_duration, 3),
            "completed_duration_seconds": round(completed_duration, 3),
            "audio_seconds_per_wall_second": round(attempted_duration / elapsed, 4),
            "usable_audio_seconds_per_wall_second": round(completed_duration / elapsed, 4),
            "recorded_at": time.time(),
        }
        if attempted_inference > 0:
            metric["attempted_inference_seconds"] = round(attempted_inference, 4)
            metric["audio_seconds_per_inference_second"] = round(
                attempted_duration / attempted_inference, 4
            )
            metric["profiled_audio_seconds_per_second"] = round(
                max(
                    0.0,
                    float(
                        profiled_audio_seconds_per_second
                        or metric["audio_seconds_per_inference_second"]
                    ),
                ),
                4,
            )
        if setup_overhead_seconds is not None:
            metric["setup_overhead_seconds"] = round(
                max(0.0, float(setup_overhead_seconds)), 3
            )
        payload[host] = metric
        _atomic_write_json(path, payload)
        if model:
            profile_path = PROJECT_THROUGHPUT_PROFILE_PATH
            try:
                profile = json.loads(profile_path.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError):
                profile = {}
            if not isinstance(profile, dict):
                profile = {}
            models = profile.get("models")
            if not isinstance(models, dict):
                models = {}
            model_profile = models.get(str(model))
            if not isinstance(model_profile, dict):
                model_profile = {}
            previous = model_profile.get(host)
            preserve_previous = False
            if attempted_inference <= 0 and isinstance(previous, dict):
                try:
                    previous_rate = _audio_rate_from_metric(previous)
                    previous_recorded_at = float(previous.get("recorded_at") or 0.0)
                except (TypeError, ValueError):
                    previous_rate = 0.0
                    previous_recorded_at = 0.0
                preserve_previous = (
                    str(previous.get("model") or "") == model
                    and previous_rate > 0
                    and previous_recorded_at > 0
                    and 0 <= time.time() - previous_recorded_at
                    <= DYNAMIC_THROUGHPUT_PROFILE_MAX_AGE_SECONDS
                )
            if not preserve_previous:
                model_profile[host] = metric
                models[str(model)] = model_profile
                _atomic_write_json(profile_path, {"schema_version": 1, "models": models})


def _remote_share_from_metrics(
    payload: dict[str, Any],
    model: str | None,
) -> float | None:
    if not isinstance(payload, dict):
        return None
    win = payload.get("windows") or {}
    mac = payload.get("mac") or {}
    if not isinstance(win, dict) or not isinstance(mac, dict):
        return None
    if model and (str(win.get("model") or "") != model or str(mac.get("model") or "") != model):
        return None
    win_run = str(win.get("run_id") or "")
    mac_run = str(mac.get("run_id") or "")
    if win_run and mac_run and win_run != mac_run:
        return None
    win_elapsed = float(win.get("elapsed_seconds") or 0.0)
    win_duration = float(
        win.get("attempted_duration_seconds")
        or win.get("completed_duration_seconds")
        or 0.0
    )
    mac_elapsed = float(mac.get("elapsed_seconds") or 0.0)
    mac_duration = float(
        mac.get("attempted_duration_seconds")
        or mac.get("completed_duration_seconds")
        or 0.0
    )
    if win_elapsed <= 0 or mac_elapsed <= 0:
        return None
    win_rate = _audio_rate_from_metric(win) or win_duration / win_elapsed
    mac_rate = _audio_rate_from_metric(mac) or mac_duration / mac_elapsed
    if win_rate <= 0 or mac_rate <= 0:
        return None
    return min(0.95, max(0.05, mac_rate / (mac_rate + win_rate)))


def _measured_remote_share(work_root: Path, model: str | None = None) -> float | None:
    """Remote share from the latest same-model, same-run measurements."""
    path = work_root / THROUGHPUT_METRICS_NAME
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        payload = {}
    share = _remote_share_from_metrics(payload, model)
    if share is not None or not model:
        return share
    try:
        profile = json.loads(PROJECT_THROUGHPUT_PROFILE_PATH.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None
    models = profile.get("models") if isinstance(profile, dict) else None
    model_profile = models.get(model) if isinstance(models, dict) else None
    if not isinstance(model_profile, dict):
        return None
    return _remote_share_from_metrics(model_profile, model)


def _throughput_model_key(primary_label: str, remote_model: str) -> str:
    """Keep old CPU calibration from overriding the CUDA/Metal profile."""
    if primary_label == "whisper_transformers.ja_760m" and remote_model == DEFAULT_REMOTE_MODEL:
        return f"whisper_transformers.ja_760m@{WHISPER_JA_760M_REVISION}|windows-cuda|mac-mps"
    if primary_label == "cohere_asr.ja" and remote_model == "cohere_asr:ja":
        return f"cohere_asr.ja@{COHERE_ASR_JA_REVISION}|windows-cuda|mac-mps"
    if primary_label == "moss.q4mix-v2" and remote_model == "moss:q4mix-v2":
        return "moss.q4mix-v2|windows-wsl2-cuda|mac-metal"
    return primary_label


def _merge_batch_results(merged: dict[str, Any] | None, batch: dict[str, Any]) -> dict[str, Any]:
    if merged is None:
        result = dict(batch)
        observation = result.pop("remote_batch_timing", None)
        if observation is not None:
            result["remote_batch_timings"] = [observation]
        return result
    for key in (
        "planned",
        "completed",
        "failed",
        "remote_completed",
        "remote_failed",
        "quality_checked",
        "quality_passed",
        "quality_failed",
        "retry_count_total",
    ):
        merged[key] = int(merged.get(key) or 0) + int(batch.get(key) or 0)
    for key in (
        "completed_task_ids",
        "evidence_task_ids",
        "attempted_task_ids",
        "imported_task_ids",
        "quality_failed_task_ids",
        "failures",
        "prompts",
    ):
        merged[key] = list(merged.get(key) or []) + list(batch.get(key) or [])
    for key in (
        "elapsed_seconds",
        "completed_duration_seconds",
        "attempted_inference_seconds",
        "inference_seconds",
        "model_load_seconds",
        "startup_seconds",
        "task_wall_seconds",
    ):
        merged[key] = round(
            float(merged.get(key) or 0.0) + float(batch.get(key) or 0.0),
            3,
        )
    observation = batch.get("remote_batch_timing")
    if observation is not None:
        merged.setdefault("remote_batch_timings", []).append(observation)
    if "cleanup_verified" in batch:
        merged["cleanup_verified"] = bool(merged.get("cleanup_verified", True) and batch["cleanup_verified"])
    if batch.get("error"):
        merged["error"] = batch["error"]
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


def _prepare_remote_session_input(
    host: str,
    execution_dir: str,
    *,
    connect_timeout_seconds: int,
    on_reprobe: Callable[[dict[str, Any]], None],
) -> subprocess.CompletedProcess:
    directory = shlex.quote(execution_dir)
    archive = shlex.quote(f"{execution_dir}/input.tar")
    output = shlex.quote(f"{execution_dir}/output")
    command = f"tar -xf {archive} -C {directory} && mkdir -p {output}"
    options = {"connect_timeout_seconds": connect_timeout_seconds, "timeout_seconds": 30}
    prepare = _run_ssh(host, command, **options)
    # A DNS failure happens before dispatch. Other SSH errors may follow execution.
    if _is_ssh_dns_failure(prepare):
        for attempt in range(3):
            if attempt:
                time.sleep(MAC_PREFLIGHT_RETRY_INTERVAL_SECONDS)
            probe = probe_remote_mac(host, connect_timeout_seconds)
            on_reprobe(probe)
            if probe.get("available"):
                prepare = _run_ssh(host, command, **options)
                if not _is_ssh_dns_failure(prepare):
                    break
    return prepare


def _is_ssh_dns_failure(result: subprocess.CompletedProcess) -> bool:
    return result.returncode == 255 and bool(re.search(
        r"(?im)^\s*ssh:\s+Could not resolve hostname\s+", _ssh_stderr_text(result.stderr)
    ))


class _MacInputDnsUnavailable(DistributedAsrError):
    """The reserved batch never reached the remote inference worker."""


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


def _cleanup_remote_path(host: str, remote_path: str, *, connect_timeout_seconds: int) -> bool:
    """Remove and verify one exact task-owned path without requiring its parent to be empty."""
    target = _validate_remote_root(remote_path, "song-serch-lyrics-tasks")
    completed = _run_ssh(
        host,
        f"rm -rf -- {shlex.quote(target)}; test ! -e {shlex.quote(target)}",
        connect_timeout_seconds=connect_timeout_seconds,
        timeout_seconds=30,
    )
    return completed.returncode == 0


class _MacWhisperSession:
    """One SSH/model session per distributed run; batches reuse the loaded MPS model."""

    def __init__(
        self,
        host: str,
        job_id: str,
        task_root: str,
        *,
        connect_timeout_seconds: int,
    ) -> None:
        self.host = host
        self.job_id = job_id
        self.task_root = _validate_remote_root(task_root, "song-serch-lyrics-tasks")
        self.remote_root = f"{self.task_root}/song-asr-{job_id}"
        self.remote_session_dir = f"{self.task_root}/song-asr-session-{job_id}"
        self.connect_timeout_seconds = connect_timeout_seconds
        self.process: subprocess.Popen[str] | None = None
        self.stdout_lines: queue.Queue[str | None] = queue.Queue()
        self.stderr_lines: queue.Queue[str | None] = queue.Queue()
        self.stderr_tail: list[str] = []
        self.ready = False
        self.remote_created = False
        self.current_progress_callback: Callable[[dict[str, Any]], None] | None = None
        self.current_batch_number: int | None = None
        self.task_batch_numbers: dict[str, int] = {}
        self.reported_task_finished_ids: set[str] = set()

    def start(self, worker_script: Path) -> None:
        if self.process is not None and self.process.poll() is None:
            return
        self.remote_created = False
        stale_session_removed = _cleanup_remote_path(
            self.host,
            self.remote_session_dir,
            connect_timeout_seconds=self.connect_timeout_seconds,
        )
        if not stale_session_removed:
            raise DistributedAsrError("Mac Whisper 常驻会话的旧目录未能安全清理")
        create = _run_ssh(
            self.host,
            f"mkdir -p {shlex.quote(self.remote_session_dir)}",
            connect_timeout_seconds=self.connect_timeout_seconds,
            timeout_seconds=30,
        )
        if create.returncode != 0:
            raise DistributedAsrError("无法创建 Mac Whisper 会话目录：" + _ssh_stderr_text(create.stderr)[-800:])
        self.remote_created = True
        script_path = f"{self.remote_session_dir}/remote_worker.py"
        with worker_script.open("rb") as script:
            copied = _run_ssh(
                self.host,
                f"cat > {shlex.quote(script_path)}",
                connect_timeout_seconds=self.connect_timeout_seconds,
                timeout_seconds=30,
                stdin=script,
                stdout=subprocess.DEVNULL,
            )
        if copied.returncode != 0:
            raise DistributedAsrError("无法部署 Mac Whisper 会话 worker：" + _ssh_stderr_text(copied.stderr)[-800:])
        python = shlex.quote(WHISPER_JA_760M_REMOTE_PYTHON)
        model = shlex.quote(WHISPER_JA_760M_REMOTE_MODEL)
        session = shlex.quote(self.remote_session_dir)
        command = (
            f"cd {session} && mkdir -p home tmp pycache && "
            f"export HOME={session}/home TMPDIR={session}/tmp PYTHONPYCACHEPREFIX={session}/pycache "
            "PYTHONNOUSERSITE=1 PYTHONUNBUFFERED=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 && "
            f"{python} -u {shlex.quote(script_path)} --session-server --model-dir {model} --device mps"
        )
        self.stdout_lines = queue.Queue()
        self.stderr_lines = queue.Queue()
        self.stderr_tail = []
        self.ready = False
        self.process = subprocess.Popen(
            [*_ssh_base(self.host, self.connect_timeout_seconds), command],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=_subprocess_env(),
        )

        def pump(stream, target: queue.Queue[str | None]) -> None:
            assert stream is not None
            for line in iter(stream.readline, ""):
                target.put(line.rstrip("\r\n"))
            target.put(None)

        threading.Thread(
            target=pump,
            args=(self.process.stdout, self.stdout_lines),
            name=f"mac-whisper-session-stdout-{self.job_id}",
            daemon=True,
        ).start()
        threading.Thread(
            target=pump,
            args=(self.process.stderr, self.stderr_lines),
            name=f"mac-whisper-session-stderr-{self.job_id}",
            daemon=True,
        ).start()

    def _drain_stderr(self) -> None:
        while True:
            try:
                line = self.stderr_lines.get_nowait()
            except queue.Empty:
                return
            if line is None:
                return
            if line.startswith(REMOTE_EVENT_PREFIX):
                try:
                    event = json.loads(line[len(REMOTE_EVENT_PREFIX) :])
                except json.JSONDecodeError:
                    self.stderr_tail.append(line[-1000:])
                else:
                    if isinstance(event, dict) and self.current_progress_callback:
                        event.setdefault("job_id", self.job_id)
                        event.setdefault("host", "mac")
                        task_id = str(event.get("task_id") or "")
                        event_batch_number = self.task_batch_numbers.get(task_id)
                        if event_batch_number is None:
                            event_batch_number = self.current_batch_number
                        if event_batch_number is not None:
                            event.setdefault("batch_number", event_batch_number)
                        if (
                            event.get("event") == "task_finished"
                            and task_id in self.reported_task_finished_ids
                        ):
                            continue
                        try:
                            self.current_progress_callback(event)
                        except Exception:  # noqa: BLE001 - telemetry must not break inference.
                            pass
                        else:
                            if event.get("event") == "task_finished" and task_id:
                                self.reported_task_finished_ids.add(task_id)
            elif line and not _is_wsl_warning_line(line):
                self.stderr_tail.append(line[-1000:])
                del self.stderr_tail[:-40]

    def _read_control(self, timeout_seconds: float) -> dict[str, Any]:
        if self.process is None:
            raise DistributedAsrError("Mac Whisper 会话尚未启动")
        deadline = time.monotonic() + max(1.0, float(timeout_seconds))
        last_heartbeat = time.monotonic()
        while True:
            self._drain_stderr()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.stop()
                raise DistributedAsrError("Mac Whisper 常驻会话超过本批有界时限")
            try:
                line = self.stdout_lines.get(timeout=min(1.0, remaining))
            except queue.Empty:
                if self.process.poll() is not None:
                    self._drain_stderr()
                    raise DistributedAsrError(
                        f"Mac Whisper 常驻会话退出，code={self.process.returncode}: "
                        + " | ".join(self.stderr_tail[-8:])
                    )
                now = time.monotonic()
                if now - last_heartbeat >= REMOTE_HEARTBEAT_SECONDS and self.current_progress_callback:
                    try:
                        self.current_progress_callback(
                            {
                                "schema_version": 1,
                                "event": "heartbeat",
                                "job_id": self.job_id,
                                "host": "mac",
                                "batch_number": self.current_batch_number,
                                "phase": "model_load" if not self.ready else "inference_or_transfer",
                            }
                        )
                    except Exception:  # noqa: BLE001 - telemetry must not break inference.
                        pass
                    last_heartbeat = now
                continue
            if line is None:
                raise DistributedAsrError("Mac Whisper 常驻会话关闭了标准输出")
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                self.stderr_tail.append(line[-1000:])
                del self.stderr_tail[:-40]
                continue
            if isinstance(payload, dict):
                return payload

    def ensure_ready(self, timeout_seconds: float) -> None:
        if self.ready:
            return
        ready = self._read_control(timeout_seconds)
        if ready.get("event") != "READY" or not ready.get("ok"):
            raise DistributedAsrError(
                "Mac Whisper 常驻模型启动失败：" + str(ready.get("error") or ready)
            )
        if str(ready.get("revision") or "") != WHISPER_JA_760M_REVISION:
            raise DistributedAsrError("Mac Whisper 常驻模型 revision 与生产 revision 不符")
        self.ready = True

    def submit_batch(
        self,
        *,
        batch_number: int,
        manifest_path: str,
        output_dir: str,
        timeout_seconds: int,
        progress_callback: Callable[[dict[str, Any]], None] | None,
    ) -> dict[str, Any]:
        self.ensure_ready(timeout_seconds)
        if self.process is None or self.process.stdin is None:
            raise DistributedAsrError("Mac Whisper 常驻会话没有可用输入管道")
        self.current_progress_callback = progress_callback
        self.current_batch_number = batch_number
        request_id = f"{self.job_id}-{batch_number}"
        request = {
            "id": request_id,
            "manifest_path": manifest_path,
            "output_dir": output_dir,
        }
        try:
            self.process.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
            self.process.stdin.flush()
        except Exception as exc:  # noqa: BLE001
            self.stop()
            raise DistributedAsrError(f"Mac Whisper 会话请求发送失败：{type(exc).__name__}: {exc}") from exc
        response = self._read_control(timeout_seconds)
        if response.get("id") != request_id:
            self.stop()
            raise DistributedAsrError("Mac Whisper 会话响应批次 ID 不匹配")
        if not response.get("ok"):
            raise DistributedAsrError("Mac Whisper 会话批次失败：" + str(response.get("error") or response))
        payload = response.get("payload")
        if not isinstance(payload, dict):
            raise DistributedAsrError("Mac Whisper 会话未返回批次结果清单")
        result_items = payload.get("items")
        if isinstance(result_items, list):
            for row in result_items:
                if not isinstance(row, dict):
                    continue
                task_id = str(row.get("task_id") or "")
                if task_id:
                    self.task_batch_numbers[task_id] = batch_number
            completed = 0
            failed = 0
            for row in result_items:
                if not isinstance(row, dict):
                    continue
                task_id = str(row.get("task_id") or "")
                if not task_id:
                    continue
                if row.get("status") == "complete":
                    completed += 1
                else:
                    failed += 1
                if task_id in self.reported_task_finished_ids:
                    continue
                event = {
                    "schema_version": 1,
                    "job_id": self.job_id,
                    "event": "task_finished",
                    "host": "mac",
                    "batch_number": batch_number,
                    "task_id": task_id,
                    "source_name": row.get("source_name"),
                    "status": row.get("status"),
                    "completed": completed,
                    "failed": failed,
                    "reconciled_from_worker_result": True,
                    "timestamp": time.time(),
                }
                for field in (
                    "audio_seconds",
                    "inference_seconds",
                    "attempted_inference_seconds",
                    "retry_count",
                    "device",
                ):
                    if field in row:
                        event[field] = row[field]
                try:
                    self.current_progress_callback(event)
                except Exception:  # noqa: BLE001 - telemetry must not break inference.
                    pass
                else:
                    self.reported_task_finished_ids.add(task_id)
        self.current_progress_callback = None
        return {"return_code": int(response.get("return_code") or 0), "payload": payload}

    def stop(self) -> None:
        process, self.process = self.process, None
        if process is None:
            return
        try:
            if process.poll() is None and process.stdin is not None:
                process.stdin.write('{"command":"shutdown"}\n')
                process.stdin.flush()
                process.stdin.close()
                process.wait(timeout=10)
        except Exception:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        finally:
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass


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

    Stdout remains byte-for-byte reserved for the returned tar archive.  The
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
    include_worker_script: bool = True,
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
        if include_worker_script:
            bundle.add(worker_script, arcname="remote_worker.py")
        if include_worker_script and worker_script.name == "moss_capi_worker.py":
            bundle.add(worker_script.with_name("moss_capi_common.py"), arcname="moss_capi_common.py")
        for task in tasks:
            bundle.add(task["file_path"], arcname=f"audio/{task['task_id']}.wav", recursive=False)
    return archive, manifest


def _prepare_remote_mac_whisper_batch(
    tasks: list[dict[str, Any]],
    *,
    host: str,
    work_root: Path,
    repo_root: Path,
    job_id: str,
    primary_label: str,
    language: str,
    task_root: str,
    connect_timeout_seconds: int,
    batch_number: int,
    session: _MacWhisperSession,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Package and upload one future batch while the Mac's current batch is transcribing."""
    started = time.monotonic()
    if session.task_root != _validate_remote_root(task_root, "song-serch-lyrics-tasks"):
        raise DistributedAsrError("Mac 预传目标与常驻会话任务根目录不一致")
    staging = work_root / TRANSFER_ROOT_NAME / job_id / "mac" / f"batch-{batch_number:04d}"
    if staging.exists():
        shutil.rmtree(staging)
    worker_script = repo_root / "scripts" / "whisper_ja_760m_worker.py"
    runtime = {
        "kind": "whisper_transformers",
        "revision": WHISPER_JA_760M_REVISION,
        "model": WHISPER_JA_760M_REMOTE_MODEL,
        "python": WHISPER_JA_760M_REMOTE_PYTHON,
    }
    execution_dir = ""
    try:
        bundle_started = time.monotonic()
        archive, _manifest = _build_remote_bundle(
            staging,
            tasks,
            worker_script,
            model="whisper_transformers:ja_760m",
            language=language,
            primary_label=primary_label,
            job_id=job_id,
            runtime=runtime,
            include_worker_script=False,
        )
        bundle_seconds = round(time.monotonic() - bundle_started, 4)
        archive_bytes = archive.stat().st_size
        session.start(worker_script)
        execution_dir = _validate_remote_root(
            f"{session.remote_root}/batch-{batch_number:04d}",
            "song-serch-lyrics-tasks",
        )
        upload_command = (
            f"mkdir -p {shlex.quote(execution_dir)} && "
            f"cat > {shlex.quote(execution_dir + '/input.tar')}"
        )
        upload_started = time.monotonic()
        with archive.open("rb") as source:
            uploaded = _run_ssh(
                host,
                upload_command,
                connect_timeout_seconds=connect_timeout_seconds,
                timeout_seconds=max(300, int(archive_bytes / (1024 * 1024)) * 10),
                stdin=source,
            )
        upload_seconds = round(time.monotonic() - upload_started, 4)
        if uploaded.returncode != 0:
            raise DistributedAsrError(
                "Mac 预传下一批 WAV 失败：" + _ssh_stderr_text(uploaded.stderr)[-800:]
            )
    except Exception:
        if execution_dir:
            _cleanup_remote_path(host, execution_dir, connect_timeout_seconds=connect_timeout_seconds)
        shutil.rmtree(staging, ignore_errors=True)
        raise
    prepared = {
        "batch_number": batch_number,
        "task_ids": [str(task["task_id"]) for task in tasks],
        "language": language,
        "staging": str(staging),
        "archive": str(archive),
        "execution_dir": execution_dir,
        "bundle_seconds": bundle_seconds,
        "input_archive_bytes": archive_bytes,
        "input_upload_seconds": upload_seconds,
        "input_upload_mib_per_second": round(
            archive_bytes / (1024 * 1024) / upload_seconds, 4
        )
        if upload_seconds > 0
        else None,
        "prefetch_seconds": round(time.monotonic() - started, 4),
    }
    if progress_callback:
        progress_callback(
            {
                "schema_version": 1,
                "event": "remote_prefetch_finished",
                "host": "mac",
                "job_id": job_id,
                "batch_number": batch_number,
                "task_count": len(tasks),
                "input_archive_bytes": archive_bytes,
                "input_upload_seconds": upload_seconds,
                "prefetch_seconds": prepared["prefetch_seconds"],
            }
        )
    return prepared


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
    if runtime_kind == "cohere_asr":
        python = shlex.quote(COHERE_ASR_JA_REMOTE_PYTHON)
        model = shlex.quote(COHERE_ASR_JA_REMOTE_MODEL)
        processor = shlex.quote(COHERE_ASR_JA_REMOTE_PROCESSOR)
        return (
            "set -u; "
            f"task={shlex.quote(task_dir)}; root={shlex.quote(task_root)}; "
            "cleanup(){ rm -rf -- \"$task\"; rmdir \"$root\" 2>/dev/null || true; }; "
            f"{cleanup_trap}trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM; "
            "cd \"$task\" || exit 70; tar -xf input.tar || exit 71; "
            "mkdir -p output home tmp pycache; "
            "export HOME=\"$task/home\" TMPDIR=\"$task/tmp\" PYTHONPYCACHEPREFIX=\"$task/pycache\" "
            "PYTHONNOUSERSITE=1 PYTHONUNBUFFERED=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1; "
            "mkfifo \"$task/worker.stderr.pipe\"; "
            "tee output/worker.stderr.log <\"$task/worker.stderr.pipe\" >&2 & tee_pid=$!; "
            f"{python} remote_worker.py --manifest job.json --output-dir output "
            f"--model-dir {model} --processor-dir {processor} --device mps "
            ">output/worker.stdout.log 2>\"$task/worker.stderr.pipe\"; code=$?; "
            "wait \"$tee_pid\" || true; rm -f -- \"$task/worker.stderr.pipe\"; "
            f"{archive_stdout}exit $code"
        )
    if runtime_kind == "whisper_transformers":
        python = shlex.quote(WHISPER_JA_760M_REMOTE_PYTHON)
        model = shlex.quote(WHISPER_JA_760M_REMOTE_MODEL)
        return (
            "set -u; "
            f"task={shlex.quote(task_dir)}; root={shlex.quote(task_root)}; "
            "cleanup(){ rm -rf -- \"$task\"; rmdir \"$root\" 2>/dev/null || true; }; "
            f"{cleanup_trap}trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM; "
            "cd \"$task\" || exit 70; tar -xf input.tar || exit 71; "
            "mkdir -p output home tmp pycache; "
            "export HOME=\"$task/home\" TMPDIR=\"$task/tmp\" PYTHONPYCACHEPREFIX=\"$task/pycache\" "
            "PYTHONNOUSERSITE=1 PYTHONUNBUFFERED=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1; "
            "mkfifo \"$task/worker.stderr.pipe\"; "
            "tee output/worker.stderr.log <\"$task/worker.stderr.pipe\" >&2 & tee_pid=$!; "
            f"{python} remote_worker.py --manifest job.json --output-dir output "
            f"--model-dir {model} --device mps >output/worker.stdout.log 2>\"$task/worker.stderr.pipe\"; code=$?; "
            "wait \"$tee_pid\" || true; rm -f -- \"$task/worker.stderr.pipe\"; "
            f"{archive_stdout}exit $code"
        )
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
    cleanup_before_upload: bool = True,
    batch_number: int | None = None,
    session: _MacWhisperSession | None = None,
    prepared_batch: dict[str, Any] | None = None,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    batch_started_monotonic = time.monotonic()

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
                    "batch_number": batch_number,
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
            "evidence_task_ids": [],
            "quality_failed_task_ids": [],
            "cleanup_verified": True,
            "prompts": [],
        }
    task_root = _validate_remote_root(task_root, "song-serch-lyrics-tasks")
    remote_task_dir = f"{task_root}/song-asr-{job_id}"
    execution_dir = (
        f"{remote_task_dir}/batch-{max(1, int(batch_number or 1)):04d}"
        if session is not None
        else remote_task_dir
    )
    staging = (
        Path(str(prepared_batch["staging"]))
        if prepared_batch is not None
        else work_root
        / TRANSFER_ROOT_NAME
        / job_id
        / "mac"
        / (f"batch-{max(1, int(batch_number or 1)):04d}" if session is not None else "")
    )
    if prepared_batch is not None:
        if session is None:
            raise DistributedAsrError("Mac 预传批次只能交给对应常驻模型会话执行")
        expected_ids = [str(task["task_id"]) for task in tasks]
        if int(prepared_batch.get("batch_number") or -1) != max(1, int(batch_number or 1)):
            raise DistributedAsrError("Mac 预传批次号与待执行批次不一致")
        if list(prepared_batch.get("task_ids") or []) != expected_ids:
            raise DistributedAsrError("Mac 预传任务清单与待执行共享队列不一致")
        execution_dir = _validate_remote_root(
            str(prepared_batch["execution_dir"]), "song-serch-lyrics-tasks"
        )
        expected_remote_dir = f"{remote_task_dir}/batch-{max(1, int(batch_number or 1)):04d}"
        if execution_dir != expected_remote_dir:
            raise DistributedAsrError("Mac 预传远端目录与当前运行及批次不一致")
        archive = Path(str(prepared_batch["archive"]))
        if not archive.is_file():
            raise DistributedAsrError("Mac 预传归档在本机不存在")
        bundle_seconds = float(prepared_batch.get("bundle_seconds") or 0.0)
        archive_bytes = int(prepared_batch.get("input_archive_bytes") or archive.stat().st_size)
    elif staging.exists():
        shutil.rmtree(staging)
    emit("remote_stage", phase="bundle")
    if model == "cohere_asr:ja":
        runtime_kind = "cohere_asr"
        worker_script = repo_root / "scripts" / "cohere_asr_worker.py"
        runtime = {
            "kind": runtime_kind,
            "revision": COHERE_ASR_JA_REVISION,
            "model": COHERE_ASR_JA_REMOTE_MODEL,
            "processor": COHERE_ASR_JA_REMOTE_PROCESSOR,
            "python": COHERE_ASR_JA_REMOTE_PYTHON,
        }
    elif model == "whisper_transformers:ja_760m":
        runtime_kind = "whisper_transformers"
        worker_script = repo_root / "scripts" / "whisper_ja_760m_worker.py"
        runtime = {
            "kind": runtime_kind,
            "revision": WHISPER_JA_760M_REVISION,
            "model": WHISPER_JA_760M_REMOTE_MODEL,
            "python": WHISPER_JA_760M_REMOTE_PYTHON,
        }
    elif model == "moss:q4mix-v2":
        runtime_kind = "moss_capi"
        worker_script = repo_root / "scripts" / "moss_capi_worker.py"
        runtime = {"kind": runtime_kind, "library": REMOTE_MOSS_LIBRARY, "model": REMOTE_MOSS_MODEL}
    else:
        runtime_kind = "mlx_whisper"
        worker_script = repo_root / "scripts" / "remote_mlx_whisper_worker.py"
        runtime = {"kind": runtime_kind}
    if session is not None and runtime_kind != "whisper_transformers":
        raise DistributedAsrError("常驻 Mac 会话目前只支持生产默认 Whisper-JA 760M")
    if prepared_batch is None:
        bundle_started = time.monotonic()
        archive, _manifest = _build_remote_bundle(
            staging,
            tasks,
            worker_script,
            model=model,
            language=language,
            primary_label=primary_label,
            job_id=job_id,
            runtime=runtime,
            include_worker_script=session is None,
        )
        bundle_seconds = round(time.monotonic() - bundle_started, 4)
        archive_bytes = archive.stat().st_size
    emit(
        "remote_stage",
        phase="bundle_finished",
        bundle_seconds=bundle_seconds,
        input_archive_bytes=archive_bytes,
    )
    previous_cleanup_seconds = 0.0
    previous_cleanup_verified: bool | None = None
    if cleanup_before_upload:
        emit("remote_stage", phase="cleanup_previous")
        cleanup_started = time.monotonic()
        previous_cleanup_verified = (
            _cleanup_remote_path(host, remote_task_dir, connect_timeout_seconds=connect_timeout_seconds)
            if session is not None
            else _cleanup_remote_task(
                host,
                remote_task_dir,
                connect_timeout_seconds=connect_timeout_seconds,
            )
        )
        previous_cleanup_seconds = round(time.monotonic() - cleanup_started, 4)
        emit(
            "remote_stage",
            phase="cleanup_previous_finished",
            previous_cleanup_seconds=previous_cleanup_seconds,
            cleanup_verified=previous_cleanup_verified,
        )
    else:
        emit(
            "remote_stage",
            phase="cleanup_previous_skipped",
            reason="previous batch remote cleanup was verified",
        )
    if session is not None:
        # Model loading begins before this batch's audio transfer; the two costs overlap.
        session.start(worker_script)
    upload_command = (
        f"mkdir -p {shlex.quote(execution_dir)} && "
        f"cat > {shlex.quote(execution_dir + '/input.tar')}"
    )
    emit("remote_stage", phase="upload", bytes=archive_bytes)
    if prepared_batch is None:
        upload_started = time.monotonic()
        with archive.open("rb") as source:
            uploaded = _run_ssh(
                host,
                upload_command,
                connect_timeout_seconds=connect_timeout_seconds,
                timeout_seconds=max(300, int(archive_bytes / (1024 * 1024)) * 10),
                stdin=source,
            )
        upload_seconds = round(time.monotonic() - upload_started, 4)
    else:
        uploaded = subprocess.CompletedProcess(args=["prefetched-upload"], returncode=0, stdout=b"", stderr=b"")
        upload_seconds = float(prepared_batch.get("input_upload_seconds") or 0.0)
    upload_mib_per_second = round(archive_bytes / (1024 * 1024) / upload_seconds, 4) if upload_seconds > 0 else None
    emit(
        "remote_stage",
        phase="upload_finished",
        input_archive_bytes=archive_bytes,
        input_upload_seconds=upload_seconds,
        input_upload_mib_per_second=upload_mib_per_second,
    )
    if uploaded.returncode != 0:
        cleanup_started = time.monotonic()
        cleanup_verified = (
            _cleanup_remote_path(host, execution_dir, connect_timeout_seconds=connect_timeout_seconds)
            if session is not None
            else _cleanup_remote_task(
                host,
                remote_task_dir,
                connect_timeout_seconds=connect_timeout_seconds,
            )
        )
        cleanup_seconds = round(time.monotonic() - cleanup_started, 4)
        emit(
            "cleanup_finished",
            phase="cleanup_after_upload_failure",
            cleanup_verified=cleanup_verified,
            cleanup_seconds=cleanup_seconds,
        )
        emit("host_failed", phase="upload", return_code=uploaded.returncode)
        raise DistributedAsrError(
            "上传 Mac ASR 任务失败："
            + _ssh_stderr_text(uploaded.stderr)[-1000:]
        )
    result_tar = staging / "result.tar"
    run_command = (
        _remote_ephemeral_run_command(
            execution_dir,
            runtime_kind=runtime_kind,
            preserve_output=True,
        )
        if session is None
        else ""
    )
    remote_completed: subprocess.CompletedProcess | None = None
    emit("remote_stage", phase="runtime_setup")
    remote_exchange_started = time.monotonic()
    cleanup_verified = False
    try:
        if session is None:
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
                execution_dir,
                result_tar,
                connect_timeout_seconds=connect_timeout_seconds,
                job_id=job_id,
                batch_number=batch_number,
                progress_callback=progress_callback,
            )
        else:
            prepare = _prepare_remote_session_input(
                host,
                execution_dir,
                connect_timeout_seconds=connect_timeout_seconds,
                on_reprobe=lambda probe: emit(
                    "remote_prepare_ssh_reprobe",
                    phase="runtime_setup",
                    available=bool(probe.get("available")),
                    ssh_transport=probe.get("ssh_transport", ""),
                ),
            )
            if prepare.returncode != 0:
                error_type = _MacInputDnsUnavailable if _is_ssh_dns_failure(prepare) else DistributedAsrError
                raise error_type("Mac 常驻会话解包输入失败：" + _ssh_stderr_text(prepare.stderr)[-800:])
            session_result = session.submit_batch(
                batch_number=max(1, int(batch_number or 1)),
                manifest_path=f"{execution_dir}/job.json",
                output_dir=f"{execution_dir}/output",
                timeout_seconds=timeout_seconds,
                progress_callback=progress_callback,
            )
            _fetch_remote_session_result_archive(
                host,
                execution_dir,
                result_tar,
                connect_timeout_seconds=connect_timeout_seconds,
                job_id=job_id,
                batch_number=batch_number,
                progress_callback=progress_callback,
            )
            remote_completed = subprocess.CompletedProcess(
                args=["mac-whisper-session", str(batch_number or 1)],
                returncode=session_result["return_code"],
                stdout=None,
                stderr=b"",
            )
    finally:
        remote_exchange_seconds = round(time.monotonic() - remote_exchange_started, 4)
        if not result_tar.is_file() or result_tar.stat().st_size <= 0:
            emit(
                "remote_result_preserved_for_recovery",
                phase="result_readback",
                remote_task_dir=execution_dir,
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
    if runtime_kind == "cohere_asr" and str(result.get("revision") or "") != COHERE_ASR_JA_REVISION:
        raise DistributedAsrError("Mac Cohere-ASR-JA worker revision does not match the selected production weights")
    if runtime_kind == "whisper_transformers" and str(result.get("revision") or "") != WHISPER_JA_760M_REVISION:
        raise DistributedAsrError("Mac Whisper-JA 760M worker revision does not match the selected production weights")
    if runtime_kind == "moss_capi" and str(result.get("model_sha256") or "").lower() != MOSS_MODEL_SHA256:
        raise DistributedAsrError("Mac MOSS model hash does not match the deployed Q4Mix v2 weights")
    cleanup_started = time.monotonic()
    cleanup_verified = (
        _cleanup_remote_path(host, execution_dir, connect_timeout_seconds=connect_timeout_seconds)
        if session is not None
        else _cleanup_remote_task(
            host,
            remote_task_dir,
            connect_timeout_seconds=connect_timeout_seconds,
        )
    )
    cleanup_seconds = round(time.monotonic() - cleanup_started, 4)
    emit(
        "cleanup_finished",
        phase="cleanup",
        cleanup_verified=cleanup_verified,
        cleanup_seconds=cleanup_seconds,
        remote_exchange_seconds=remote_exchange_seconds,
    )
    result_items = list(result.get("items", []))
    remote_completed_count = sum(1 for row in result_items if row.get("status") == "complete")
    remote_failed_count = max(0, len(tasks) - remote_completed_count)
    retry_count_total = int(result.get("retry_count_total") or sum(int(row.get("retry_count") or 0) for row in result_items))
    attempted_inference_seconds = float(result.get("attempted_inference_seconds") or 0.0)
    model_load_seconds = sum(
        float(attempt.get("worker_load_seconds") or 0.0)
        for row in result_items
        for attempt in (row.get("attempts") or [])
        if isinstance(attempt, dict)
    )
    emit(
        "remote_finished",
        phase="return",
        remote_completed=remote_completed_count,
        remote_failed=remote_failed_count,
        retry_count_total=retry_count_total,
        attempted_inference_seconds=round(attempted_inference_seconds, 4),
        return_code=remote_completed.returncode if remote_completed is not None else -1,
    )
    tasks_by_id = {task["task_id"]: task for task in tasks}
    imported: list[str] = []
    attempted: list[str] = []
    prompt_paths: list[str] = []
    failed: list[dict[str, str]] = []
    failed_quality_ids: list[str] = []
    quality_checked = 0
    quality_passed = 0
    quality_failed = 0
    for row in result_items:
        task_id = str(row.get("task_id") or "")
        task = tasks_by_id.get(task_id)
        if task is not None:
            # The remote worker returns one row after attempting each task,
            # including rows that failed to produce a timestamped transcript.
            attempted.append(task_id)
        if task is None or row.get("status") != "complete":
            failure: dict[str, Any] = {"task_id": task_id, "error": str(row.get("error") or "remote failure")}
            for key in (
                "audio_seconds",
                "adaptive_timeout",
                "attempts",
                "retry_count",
                "attempted_inference_seconds",
                "worker_reload_seconds",
                "diagnostic_sha256",
                "raw_output_present",
                "raw_output_characters",
                "parsed_segment_count",
            ):
                if key in row:
                    failure[key] = row[key]
            diagnostic_rel = str(row.get("diagnostic_path") or "")
            if task is not None and diagnostic_rel:
                relative = PurePosixPath(diagnostic_rel)
                output_root = (extracted / "output").resolve()
                diagnostic_source = output_root.joinpath(*relative.parts).resolve()
                if not relative.is_absolute() and ".." not in relative.parts and diagnostic_source.is_relative_to(output_root) and diagnostic_source.is_file():
                    diagnostic_target = (
                        Path(task["artifact_root"])
                        / "asr_diagnostics"
                        / f"{task_id}.moss.json"
                    )
                    _copy_atomic(diagnostic_source, diagnostic_target)
                    failure["diagnostic_path"] = str(diagnostic_target.resolve())
                else:
                    failure["diagnostic_copy_error"] = "remote diagnostic path missing or outside returned output"
            failed.append(failure)
            continue
        srt_source = (extracted / "output" / str(row.get("srt") or "")).resolve()
        prompt_source = (extracted / "output" / str(row.get("prompt") or "")).resolve()
        if not srt_source.is_file() or _sha256_file(srt_source) != str(row.get("srt_sha256") or ""):
            failed.append({"task_id": task_id, "error": "SRT missing or checksum mismatch"})
            continue
        quality_checked += 1
        srt_target = Path(task["srt_path"])
        _copy_atomic(srt_source, srt_target)
        provenance = {
            "schema_version": 1,
            "engine": runtime_kind,
            "model": model,
            "remote_host": host,
            "job_id": job_id,
            "task_id": task_id,
            "source_name": task["source_name"],
            "model_revision": row.get("revision", ""),
            "timestamp_method": row.get("timestamp_method", ""),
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
        if _is_srt_evidence_available(srt_target):
            imported.append(task_id)
            if _is_resume_srt_usable(srt_target):
                quality_passed += 1
            else:
                quality_failed += 1
                failed_quality_ids.append(task_id)
        else:
            failed.append({"task_id": task_id, "error": "returned SRT has no timestamped transcript evidence"})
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
        "retry_count_total": retry_count_total,
        "attempted_inference_seconds": round(attempted_inference_seconds, 4),
        "quality_checked": quality_checked,
        "quality_passed": quality_passed,
        "quality_failed": quality_failed,
        "imported_task_ids": imported,
        "evidence_task_ids": imported,
        "attempted_task_ids": attempted,
        "quality_failed_task_ids": failed_quality_ids,
        "failures": failed,
        "prompts": prompt_paths,
        "cleanup_verified": cleanup_verified,
        "remote_task_dir": remote_task_dir,
        "remote_batch_timing": {
            "batch_number": batch_number,
            "task_count": len(tasks),
            "audio_seconds": round(sum(_task_audio_seconds(task) for task in tasks), 3),
            "bundle_seconds": bundle_seconds,
            "model_load_seconds": round(model_load_seconds, 4),
            "attempted_inference_seconds": round(attempted_inference_seconds, 4),
            "previous_cleanup_seconds": previous_cleanup_seconds,
            "previous_cleanup_verified": previous_cleanup_verified,
            "input_archive_bytes": archive_bytes,
            "input_upload_seconds": upload_seconds,
            "input_upload_mib_per_second": upload_mib_per_second,
            "prefetch_total_seconds": round(float((prepared_batch or {}).get("prefetch_seconds") or 0.0), 4),
            "prefetch_wait_seconds": round(float((prepared_batch or {}).get("prefetch_wait_seconds") or 0.0), 4),
            "remote_exchange_seconds": remote_exchange_seconds,
            "remote_exchange_non_inference_seconds": round(
                max(0.0, remote_exchange_seconds - attempted_inference_seconds - model_load_seconds),
                4,
            ),
            "returned_archive_bytes": result_tar.stat().st_size if result_tar.is_file() else 0,
            "post_run_cleanup_seconds": cleanup_seconds,
            "total_mac_batch_seconds": round(time.monotonic() - batch_started_monotonic, 4),
        },
        "runtime": {
            "scope": "persistent_model_and_runtime" if runtime_kind in {"moss_capi", "cohere_asr", "whisper_transformers"} else "single_task_ephemeral",
            "package": (
                "Transformers Cohere-ASR-JA MPS"
                if runtime_kind == "cohere_asr"
                else "Transformers Whisper-JA 760M MPS"
                if runtime_kind == "whisper_transformers"
                else "RapidSpeech.cpp MOSS C API"
                if runtime_kind == "moss_capi"
                else REMOTE_RUNTIME_PACKAGE
            ),
            "model_sha256": result.get("model_sha256", ""),
            "model_revision": result.get("revision", ""),
            "model_path": (
                COHERE_ASR_JA_REMOTE_MODEL
                if runtime_kind == "cohere_asr"
                else WHISPER_JA_760M_REMOTE_MODEL
                if runtime_kind == "whisper_transformers"
                else ""
            ),
            "processor_path": COHERE_ASR_JA_REMOTE_PROCESSOR if runtime_kind == "cohere_asr" else "",
            "python": (
                COHERE_ASR_JA_REMOTE_PYTHON
                if runtime_kind == "cohere_asr"
                else WHISPER_JA_760M_REMOTE_PYTHON
                if runtime_kind == "whisper_transformers"
                else ""
            ),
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
    cleanup_before_upload: bool = True,
    batch_number: int | None = None,
    session: _MacWhisperSession | None = None,
    prepared_batch: dict[str, Any] | None = None,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run one Mac batch and always remove its Windows transfer staging."""
    batch_started = time.monotonic()
    staging = (
        Path(str(prepared_batch["staging"]))
        if prepared_batch is not None
        else work_root
        / TRANSFER_ROOT_NAME
        / job_id
        / "mac"
        / (f"batch-{max(1, int(batch_number or 1)):04d}" if session is not None else "")
    )
    result: dict[str, Any] | None = None
    try:
        result = _run_remote_mac_tasks_impl(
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
            cleanup_before_upload=cleanup_before_upload,
            batch_number=batch_number,
            session=session,
            prepared_batch=prepared_batch,
            progress_callback=progress_callback,
        )
    finally:
        local_cleanup_started = time.monotonic()
        shutil.rmtree(staging, ignore_errors=True)
        # Persistent sessions can have the next batch packaging into the same
        # job parent concurrently. Remove only this exact batch staging path.
        if session is None:
            for empty_parent in (staging.parent, staging.parent.parent):
                try:
                    empty_parent.rmdir()
                except OSError:
                    pass
        local_cleanup_seconds = round(time.monotonic() - local_cleanup_started, 4)
        if result is not None:
            timing = result.get("remote_batch_timing")
            if isinstance(timing, dict):
                timing["local_staging_cleanup_seconds"] = local_cleanup_seconds
                timing["total_mac_batch_seconds"] = round(time.monotonic() - batch_started, 4)
    if result is None:
        raise DistributedAsrError("Mac ASR 返回了空批次结果")
    return result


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
    attempted_ids: list[str] = []
    quality_failed_ids: list[str] = []
    quality_passed_count = 0
    attempted_inference_seconds = 0.0
    model_load_seconds = 0.0
    startup_seconds = 0.0
    task_wall_seconds = 0.0
    active_ids: set[str] = set()
    state_lock = threading.Lock()

    def emit(
        event: str,
        task: dict[str, Any] | None = None,
        *,
        success: bool | None = None,
        task_metrics: dict[str, float] | None = None,
    ) -> None:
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
                "quality_passed": quality_passed_count,
                "quality_failed": len(quality_failed_ids),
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
            if task_metrics:
                payload.update(task_metrics)
        progress_callback(payload)

    def process(task: dict[str, Any]) -> tuple[str, str, bool, dict[str, float]]:
        task_started_monotonic = time.monotonic()
        with state_lock:
            active_ids.add(task["task_id"])
            attempted_ids.append(task["task_id"])
        emit("task_started", task)
        artifact_root = Path(task["artifact_root"])
        srt_root = artifact_root / "srt"
        srt_root.mkdir(parents=True, exist_ok=True)
        output = _process_video_for_compare(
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
        srt_path = Path(task["srt_path"])
        if not _is_srt_evidence_available(srt_path):
            raise DistributedAsrError("Windows ASR 未产生带时间戳的转写证据")
        summary_rows = output.get("summary_rows") if isinstance(output, dict) else None
        summary_rows = summary_rows if isinstance(summary_rows, list) else []
        metrics = {
            "inference_seconds": round(
                sum(float(row.get("inference_seconds") or 0.0) for row in summary_rows if isinstance(row, dict)),
                4,
            ),
            "attempted_inference_seconds": round(
                sum(
                    float(row.get("attempted_inference_seconds") or row.get("inference_seconds") or 0.0)
                    for row in summary_rows
                    if isinstance(row, dict)
                ),
                4,
            ),
            "model_load_seconds": round(
                sum(float(row.get("model_load_seconds") or 0.0) for row in summary_rows if isinstance(row, dict)),
                4,
            ),
            "startup_seconds": round(
                sum(float(row.get("startup_seconds") or 0.0) for row in summary_rows if isinstance(row, dict)),
                4,
            ),
            "task_elapsed_seconds": round(time.monotonic() - task_started_monotonic, 4),
        }
        return task["task_id"], task["source_name"], _is_resume_srt_usable(srt_path), metrics

    emit("host_started")
    with ThreadPoolExecutor(max_workers=max(1, int(num_workers))) as executor:
        future_map = {executor.submit(process, task): task for task in tasks}
        for future in as_completed(future_map):
            task = future_map[future]
            success = False
            try:
                task_id, _source_name, quality_passed, task_metrics = future.result()
                with state_lock:
                    completed_ids.append(task_id)
                    attempted_inference_seconds += task_metrics["attempted_inference_seconds"]
                    model_load_seconds += task_metrics["model_load_seconds"]
                    startup_seconds += task_metrics["startup_seconds"]
                    task_wall_seconds += task_metrics["task_elapsed_seconds"]
                    if quality_passed:
                        quality_passed_count += 1
                    else:
                        quality_failed_ids.append(task_id)
                success = True
            except Exception as exc:  # noqa: BLE001 - retain remaining slices for resume.
                with state_lock:
                    failures.append({"task_id": task["task_id"], "error": f"{type(exc).__name__}: {exc}"})
            finally:
                with state_lock:
                    active_ids.discard(task["task_id"])
            emit(
                "task_finished",
                task,
                success=success,
                task_metrics=task_metrics if success else None,
            )
    emit(
        "host_finished",
        task_metrics={
            "attempted_inference_seconds": round(attempted_inference_seconds, 4),
            "model_load_seconds": round(model_load_seconds, 4),
            "startup_seconds": round(startup_seconds, 4),
            "task_wall_seconds": round(task_wall_seconds, 4),
        },
    )
    return {
        "planned": len(tasks),
        "completed": len(completed_ids),
        "failed": len(tasks) - len(completed_ids),
        "completed_task_ids": completed_ids,
        "evidence_task_ids": completed_ids,
        "attempted_task_ids": attempted_ids,
        "quality_passed": quality_passed_count,
        "quality_failed": len(quality_failed_ids),
        "quality_failed_task_ids": quality_failed_ids,
        "inference_seconds": round(attempted_inference_seconds, 4),
        "attempted_inference_seconds": round(attempted_inference_seconds, 4),
        "model_load_seconds": round(model_load_seconds, 4),
        "startup_seconds": round(startup_seconds, 4),
        "task_wall_seconds": round(task_wall_seconds, 4),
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
    # Compatibility-only: runtime allocation ignores the former fixed share.
    remote_share: float | None = None,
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
    events_path = work_root / "distributed_asr_events.jsonl"
    with distributed_run_lock(work_root):
        required = build_required_tasks(files_by_video_id, primary_label)
        fingerprint = required_task_fingerprint(required, primary_label)
        decoder_fingerprint = _decode_profile_fingerprint(
            primary_label=primary_label,
            model_specs=model_specs,
            device=device,
            config_path=config_path,
            config_overrides=config_overrides,
            remote_mode=remote_mode,
            remote_model=remote_model,
            language=language,
        )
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
        required_task_ids = {str(task["task_id"]) for task in required}
        carried_terminal_no_transcript_ids = {
            str(task_id)
            for task_id in previous.get("terminal_no_transcript_task_ids", [])
            if str(task_id) in required_task_ids
        }
        # Missing transcript evidence always remains retryable. Historical
        # no-transcript markers are diagnostic only and never remove work.
        throughput_model = _throughput_model_key(primary_label, remote_model)
        srt_cache = None
        artifacts = repo_root.resolve() / "run_artifacts"
        if (work_root.name == "asr_work" and work_root.parent.parent == artifacts / "timeline_sop_runs"
                and primary_label == "whisper_transformers.ja_760m" and remote_model == DEFAULT_REMOTE_MODEL):
            from app.transcribe.timeline_srt_cache import TimelineSrtCache

            srt_cache = TimelineSrtCache(artifacts / "timeline_srt_cache", decoder_fingerprint, throughput_model)
            srt_cache.restore(required)
        pending = pending_tasks(required)
        cache_candidates = list(pending)
        reused_count = sum(
            1 for task in required if _is_srt_evidence_available(Path(task["srt_path"]))
        )
        probe = {"host": remote_host, "available": False, "error": "remote disabled"}
        defer_auto_probe = bool(remote_mode == "auto" and len(pending) > 1)
        if remote_mode == "required" and pending:
            probe = probe_remote_mac(remote_host, connect_timeout_seconds)
            if not probe["available"]:
                raise DistributedAsrError(f"Mac ASR 为 required 但不可用：{probe.get('error', '')}")
        elif defer_auto_probe:
            # Auto mode lets Windows start while the Mac is checked in its own
            # worker. A slow/offline Mac must not hold the local CUDA lane.
            probe = {
                "host": remote_host,
                "available": True,
                "deferred": True,
                "preflight": "deferred_to_mac_worker",
            }
        if previous_job_id and previous_remote_dir and probe.get("available") and not defer_auto_probe:
            _cleanup_remote_task(
                remote_host,
                previous_remote_dir,
                connect_timeout_seconds=connect_timeout_seconds,
            )

        dual_host_enabled = bool(probe.get("available") and len(pending) > 1)
        same_model_rates = (
            _same_model_host_throughput_rates(throughput_model)
            if dual_host_enabled
            else {}
        )
        same_model_setup_overheads = (
            _same_model_host_setup_overheads(throughput_model)
            if dual_host_enabled
            else {}
        )
        assignments: dict[str, list[str]] = {"windows": [], "mac": []}
        assignment_seconds: dict[str, float] = {"windows": 0.0, "mac": 0.0}
        shared_pool = sorted(
            pending,
            key=lambda item: (
                -_task_audio_seconds(item),
                str(item.get("video_id") or ""),
                int(item.get("order") or 0),
                str(item.get("task_id") or ""),
            ),
        )
        initial_batches: dict[str, list[dict[str, Any]]] = {}
        initial_batch_sources: dict[str, str] = {}
        if dual_host_enabled:
            # Start both hosts with amortized batches. Exact same-model/device
            # history only seeds the first dispatch and an initial ETA; live
            # rates from this run replace it after the first completed batch.
            # Never substitute another model's rate.
            initial_batches, initial_batch_sources = _take_initial_batches(
                shared_pool,
                same_model_rates,
            )
            initial_batches = {
                host: batch for host, batch in initial_batches.items() if batch
            }
        elif shared_pool and remote_mode == "required" and probe.get("available"):
            # Required remote mode keeps its explicit Mac execution contract even
            # when only one task remains; there is no useful two-host split then.
            initial_batches = {"mac": list(shared_pool)}
            shared_pool.clear()
        elif shared_pool:
            # A single available host avoids repeated batch setup overhead.
            initial_batches = {"windows": list(shared_pool)}
            shared_pool.clear()
        for host, batch in initial_batches.items():
            assignments[host].extend(str(task["task_id"]) for task in batch)
            assignment_seconds[host] += sum(_task_audio_seconds(task) for task in batch)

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
            "decoder_fingerprint": decoder_fingerprint,
            "job_id": job_id,
            "events_path": str(events_path.resolve()),
            "primary_label": primary_label,
            "required_count": len(required),
            "resumed_count": reused_count,
            "timeline_srt_cache": srt_cache.stats if srt_cache else None,
            "pending_count": len(pending),
            "pending_count_at_start": len(pending),
            "carried_low_quality_task_ids": sorted(carried_low_quality_task_ids),
            "carried_terminal_no_transcript_task_ids": [],
            "required_tasks": required,
            "allocation_strategy": "adaptive_makespan_shared_queue",
            "batch_min_wall_seconds": DYNAMIC_BATCH_MIN_WALL_SECONDS,
            "batch_max_wall_seconds": DYNAMIC_BATCH_MAX_WALL_SECONDS,
            "batch_min_work_seconds": DYNAMIC_BATCH_MIN_WORK_SECONDS,
            "batch_setup_amortization": DYNAMIC_BATCH_SETUP_AMORTIZATION,
            "batch_max_tasks": DYNAMIC_BATCH_MAX_TASKS,
            "rate_smoothing_alpha": DYNAMIC_RATE_EWMA_ALPHA,
            "seed_policy": (
                "amortized concurrent batches; exact same-model/device profile targets "
                "120s predicted wall work for startup sizing only; otherwise target "
                "120s audio per host; minimum 2 tasks when queue allows; each host "
                "gets a small startup batch; later batches target the peer's predicted "
                "remaining finish time, including exact-model/device setup overhead; "
                "no fixed share, no arbitrary half-queue cap, no cross-model profile, "
                "and no whole-run transfer barrier"
            ),
            "initial_batch_target_wall_seconds": DYNAMIC_INITIAL_TARGET_WALL_SECONDS,
            "cold_start_audio_budget_seconds": DYNAMIC_COLD_START_AUDIO_SECONDS,
            "initial_batch_max_tasks": DYNAMIC_INITIAL_MAX_TASKS,
            "initial_batch_min_tasks_when_available": 2,
            "initial_batch_sources": dict(initial_batch_sources),
            "legacy_remote_share_ignored": remote_share is not None,
            "assignments": {host: list(task_ids) for host, task_ids in assignments.items()},
            "assignment_seconds": {
                host: round(seconds, 3) for host, seconds in assignment_seconds.items()
            },
            "queue_remaining_count": len(shared_pool),
            "queue_remaining_task_ids": [str(task["task_id"]) for task in shared_pool],
            "remote_probe": probe,
            "remote_task_dir": remote_task_dir,
            "local_transfer_dir": str((work_root / TRANSFER_ROOT_NAME / job_id).resolve()),
            "started_at": time.time(),
            "throughput_model_key": throughput_model,
            "hosts": {
                host: {
                    "planned": len(batch),
                    "completed": 0,
                    "failed": 0,
                    "phase": "primary",
                    "status": "allocated",
                    "current_task_ids": [],
                    "assigned_task_ids": list(assignments[host]),
                }
                for host, batch in initial_batches.items()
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
                if host in assignments:
                    snapshot = run_manifest.setdefault("hosts", {}).setdefault(host, {})
                    for counter in ("completed", "failed"):
                        if event.get(counter) is not None:
                            event[counter] = max(
                                int(event[counter]), int(snapshot.get(counter) or 0)
                            )
                try:
                    with events_path.open("a", encoding="utf-8") as event_stream:
                        event_stream.write(json.dumps(event, ensure_ascii=False) + "\n")
                        event_stream.flush()
                except OSError as exc:
                    run_manifest["events_write_error"] = f"{type(exc).__name__}: {exc}"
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
                                "retry_count",
                                "retry_count_total",
                                "attempted_inference_seconds",
                                "inference_seconds",
                                "model_load_seconds",
                                "startup_seconds",
                                "task_wall_seconds",
                                "audio_seconds",
                                "expected_seconds",
                                "timeout_seconds",
                                "baseline_samples",
                                "rtf",
                                "attempt",
                                "retry",
                                "return_code",
                                "checked",
                                "passed",
                                "quality_failed",
                                "cleanup_verified",
                                "batch",
                                "batch_planned",
                                "batch_completed",
                                "assigned_task_ids",
                                "queue_remaining",
                                "queue_audio_seconds",
                                "estimated_audio_seconds_per_second",
                                "throughput_basis",
                                "estimated_batch_setup_overhead_seconds",
                                "audio_seconds_per_inference_second",
                                "chunk_min_wall_seconds",
                                "chunk_max_wall_seconds",
                                "chunk_min_work_seconds",
                                "chunk_work_target_seconds",
                                "peer_remaining_wall_seconds",
                                "makespan_decision",
                                "batch_number",
                                "bundle_seconds",
                                "previous_cleanup_seconds",
                                "input_archive_bytes",
                                "input_upload_seconds",
                                "input_upload_mib_per_second",
                                "remote_exchange_seconds",
                                "returned_archive_bytes",
                                "cleanup_seconds",
                                "remote_batch_timing",
                            }
                        }
                    )
                    snapshot["status"] = str(event.get("event") or "running")
                    snapshot["last_event_at"] = event["timestamp"]
                    if event.get("event") == "host_batch_finished":
                        timing = event.get("remote_batch_timing")
                        if isinstance(timing, dict):
                            snapshot.setdefault("remote_batch_timings", []).append(dict(timing))
                _atomic_write_json(manifest_path, run_manifest)
            if progress_callback:
                progress_callback(event)

        _atomic_write_json(manifest_path, run_manifest)
        emit_progress(
            {
                "event": "allocation",
                "host": "coordinator",
                "required": len(required),
                "resumed": reused_count,
                "assignments": {
                    host: len(initial_batches.get(host, [])) for host in ("windows", "mac")
                },
                "assignment_seconds": run_manifest["assignment_seconds"],
                "allocation_strategy": run_manifest["allocation_strategy"],
                "initial_batch_sources": dict(initial_batch_sources),
                "initial_batch_task_counts": {
                    host: len(batch) for host, batch in initial_batches.items()
                },
                "batch_min_wall_seconds": DYNAMIC_BATCH_MIN_WALL_SECONDS,
                "batch_max_wall_seconds": DYNAMIC_BATCH_MAX_WALL_SECONDS,
                "queue_remaining": len(shared_pool),
            }
        )

        host_results: dict[str, Any] = {}
        required_by_id = {str(task["task_id"]): task for task in required}

        def _record_host_metrics(host: str, result: dict[str, Any]) -> None:
            done_ids = (
                result.get("evidence_task_ids")
                or result.get("imported_task_ids")
                or result.get("completed_task_ids")
                or []
            )
            done_duration = sum(
                float(required_by_id.get(str(task_id), {}).get("duration_seconds") or 0.0)
                for task_id in done_ids
            )
            attempted_ids = result.get("attempted_task_ids") or done_ids
            attempted_duration = sum(
                float(required_by_id.get(str(task_id), {}).get("duration_seconds") or 0.0)
                for task_id in attempted_ids
            )
            result["completed_duration_seconds"] = round(done_duration, 3)
            result["attempted_duration_seconds"] = round(attempted_duration, 3)
            remote_batch_timings = result.get("remote_batch_timings") or []
            setup_samples = [
                max(
                    0.0,
                    float(item.get("total_mac_batch_seconds") or 0.0)
                    - float(item.get("attempted_inference_seconds") or 0.0),
                )
                + max(0.0, float(item.get("prefetch_wait_seconds") or 0.0))
                for item in remote_batch_timings
                if isinstance(item, dict) and float(item.get("total_mac_batch_seconds") or 0.0) > 0
            ]
            setup_overhead = (
                sum(setup_samples) / len(setup_samples)
                if host == "mac" and setup_samples
                else float(result["estimated_batch_setup_overhead_seconds"])
                if result.get("estimated_batch_setup_overhead_seconds") is not None
                else None
            )
            _record_host_throughput(
                work_root,
                host,
                elapsed_seconds=float(
                    result.get("dispatch_elapsed_seconds")
                    or result.get("elapsed_seconds")
                    or 0.0
                ),
                attempted_duration_seconds=attempted_duration,
                completed_duration_seconds=done_duration,
                model=throughput_model,
                setup_overhead_seconds=setup_overhead,
                attempted_inference_seconds=float(
                    result.get("attempted_inference_seconds") or 0.0
                ),
                profiled_audio_seconds_per_second=(
                    float(result["estimated_audio_seconds_per_second"])
                    if result.get("estimated_audio_seconds_per_second") is not None
                    else None
                ),
            )

        # Both hosts draw from one queue. A host's next batch size is based on
        # its throughput in this run, so Resolve load changes alter Windows'
        # claims instead of leaving a stale fixed share in place.
        # Prefetch can take a queue snapshot while already claiming under this lock.
        queue_lock = threading.RLock()
        active_hosts = set(initial_batches)
        host_runtime: dict[str, dict[str, Any]] = {
            host: {
                "planned": len(batch),
                "completed": 0,
                "failed": 0,
                "attempted_audio_seconds": 0.0,
                "rate": same_model_rates.get(host),
                "rate_basis": "same_model_same_host_profile" if host in same_model_rates else None,
                "setup_overhead_seconds": same_model_setup_overheads.get(host),
                "batch_count": 1,
                "batch_task_ids": [str(task["task_id"]) for task in batch],
                "batch_completed_task_ids": [],
                "batch_audio_seconds": sum(_task_audio_seconds(task) for task in batch),
                "batch_started_monotonic": None,
                "batch_inference_started": False,
                "current_task_id": "",
                "current_task_started_monotonic": None,
                "has_live_batch_measurement": False,
                "preflight_failures": [],
            }
            for host, batch in initial_batches.items()
        }

        def _queue_snapshot() -> tuple[int, float]:
            with queue_lock:
                return len(shared_pool), sum(_task_audio_seconds(task) for task in shared_pool)

        def _run_windows_batch(
            batch: list[dict[str, Any]],
            batch_progress: Callable[[dict[str, Any]], None],
        ) -> dict[str, Any]:
            return run_windows_tasks(
                batch,
                model_specs=model_specs,
                device=device,
                config_path=config_path,
                config_overrides=config_overrides,
                primary_label=primary_label,
                num_workers=windows_workers,
                progress_callback=batch_progress,
                phase="primary",
            )

        mac_batch_state = {
            "batch_number": 0,
            "cleanup_verified": False,
            "preflight_checked": not defer_auto_probe,
            "remote_batch_started": False,
        }
        mac_session_state: dict[str, _MacWhisperSession | None] = {"session": None}
        mac_prefetch_lock = threading.Lock()
        mac_prefetch_state: dict[str, Any] = {
            "reservation": None,
            "active_prepared": None,
            "starting": False,
            "started_for_batch": False,
        }
        mac_prefetch_executor: ThreadPoolExecutor | None = None

        def _run_mac_batch(
            batch: list[dict[str, Any]],
            batch_progress: Callable[[dict[str, Any]], None],
        ) -> dict[str, Any]:
            nonlocal probe
            if not mac_batch_state["preflight_checked"]:
                preflight_started = time.monotonic()
                try:
                    resolved_probe = probe_remote_mac(remote_host, connect_timeout_seconds)
                except Exception as exc:  # noqa: BLE001 - auto mode falls back to Windows.
                    resolved_probe = {
                        "host": remote_host,
                        "available": False,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                stale_cleanup_verified: bool | None = None
                stale_cleanup_error = ""
                if (
                    resolved_probe.get("available")
                    and previous_job_id
                    and previous_remote_dir
                ):
                    try:
                        stale_cleanup_verified = _cleanup_remote_task(
                            remote_host,
                            previous_remote_dir,
                            connect_timeout_seconds=connect_timeout_seconds,
                        )
                    except Exception as exc:  # noqa: BLE001 - stale cleanup is not a run gate.
                        stale_cleanup_verified = False
                        stale_cleanup_error = f"{type(exc).__name__}: {exc}"
                mac_batch_state["preflight_checked"] = bool(resolved_probe.get("available"))
                probe = dict(resolved_probe)
                with manifest_lock:
                    run_manifest["remote_probe"] = dict(probe)
                    run_manifest["remote_preflight_seconds"] = round(
                        time.monotonic() - preflight_started, 3
                    )
                    if stale_cleanup_verified is not None:
                        run_manifest["previous_remote_cleanup_verified"] = stale_cleanup_verified
                    _atomic_write_json(manifest_path, run_manifest)
                batch_progress(
                    {
                        "event": "remote_preflight_finished",
                        "host": "mac",
                        "phase": "preflight",
                        "available": bool(probe.get("available")),
                        "preflight_seconds": round(time.monotonic() - preflight_started, 3),
                        "previous_remote_cleanup_verified": stale_cleanup_verified,
                        "error": str(probe.get("error") or stale_cleanup_error),
                    }
                )
                if not probe.get("available"):
                    raise DistributedAsrError(
                        f"Mac ASR 自动模式预检失败：{probe.get('error', '')}"
                    )
            mac_batch_state["batch_number"] += 1
            mac_batch_state["remote_batch_started"] = True
            with mac_prefetch_lock:
                prepared_batch = mac_prefetch_state.get("active_prepared")
                mac_prefetch_state["active_prepared"] = None
            if remote_model == DEFAULT_REMOTE_MODEL and mac_session_state["session"] is None:
                mac_session_state["session"] = _MacWhisperSession(
                    remote_host,
                    job_id,
                    remote_task_root,
                    connect_timeout_seconds=connect_timeout_seconds,
                )
            try:
                result = run_remote_mac_tasks(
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
                    cleanup_before_upload=not mac_batch_state["cleanup_verified"],
                    batch_number=mac_batch_state["batch_number"],
                    session=mac_session_state["session"],
                    prepared_batch=prepared_batch,
                    progress_callback=batch_progress,
                )
            except Exception:
                mac_batch_state["cleanup_verified"] = False
                raise
            mac_batch_state["cleanup_verified"] = bool(result.get("cleanup_verified"))
            return result

        def _claim_next_batch(host: str, *, prefetch: bool = False) -> list[dict[str, Any]]:
            with queue_lock:
                if host not in active_hosts or not shared_pool:
                    return []
                state = host_runtime[host]
                active_batch_fields = {
                    key: state.get(key)
                    for key in (
                        "batch_task_ids",
                        "batch_completed_task_ids",
                        "batch_audio_seconds",
                        "batch_started_monotonic",
                        "batch_inference_started",
                        "current_task_id",
                        "current_task_started_monotonic",
                    )
                }
                peer_names = [name for name in active_hosts if name != host]
                other_host_active = bool(peer_names)
                target_work_seconds = _dynamic_batch_work_budget_seconds(
                    state["setup_overhead_seconds"]
                )
                peer_remaining_wall_seconds: float | None = None
                peer_rate: float | None = None
                peer_setup: float | None = None
                own_remaining_wall_seconds: float | None = None
                decision_reason = "only_active_host_takes_remaining_queue"
                rate = state.get("rate") or same_model_rates.get(host)
                if other_host_active:
                    peer = peer_names[0]
                    peer_state = host_runtime[peer]
                    peer_rate = peer_state.get("rate") or same_model_rates.get(peer)
                    peer_remaining_wall_seconds = _active_batch_eta_seconds(
                        peer_state,
                        required_by_id,
                        fallback_rate=same_model_rates.get(peer),
                    )
                    own_setup = (
                        0.0
                        if state.get("rate_basis") == "same_model_same_host_profile"
                        else state.get("setup_overhead_seconds")
                    )
                    peer_setup = (
                        0.0
                        if peer_state.get("rate_basis") == "same_model_same_host_profile"
                        else peer_state.get("setup_overhead_seconds")
                    )
                    if peer_remaining_wall_seconds is None:
                        # Cold start: do a bounded same-run probe batch, then
                        # replace this estimate with the observed device rate.
                        decision_reason = "peer_rate_unknown_bounded_probe"
                    elif peer_remaining_wall_seconds > 0.05:
                        target_work_seconds = _work_budget_until_peer_finishes(
                            own_setup,
                            peer_remaining_wall_seconds,
                        )
                        decision_reason = "match_peer_predicted_batch_finish"
                    else:
                        remaining_audio = sum(
                            _task_audio_seconds(task) for task in shared_pool
                        )
                        whole_queue_budget = None if prefetch else _whole_queue_work_budget(
                            shared_pool, rate, peer_rate, own_setup, peer_setup
                        )
                        desired_audio = _balanced_audio_share(
                            remaining_audio,
                            rate,
                            peer_rate,
                            own_setup,
                            peer_setup,
                        )
                        if whole_queue_budget is not None:
                            target_work_seconds = whole_queue_budget
                            decision_reason = "whole_queue_finishes_before_peer_shortest_task"
                        elif desired_audio is not None and rate and rate > 0:
                            target_work_seconds = min(
                                _dynamic_batch_work_budget_seconds(own_setup),
                                desired_audio / float(rate),
                            )
                            decision_reason = "balance_idle_lanes_by_predicted_makespan"
                        else:
                            decision_reason = "peer_batch_complete_rate_unavailable"
                idle_host_peer_drain_estimate: dict[str, float] | None = None
                if not prefetch and shared_pool and other_host_active:
                    idle_host_peer_drain_estimate = _idle_host_peer_drain_decision(
                        shared_pool,
                        rate,
                        peer_rate,
                        peer_remaining_wall_seconds,
                        host_setup_seconds=own_setup,
                        peer_setup_seconds=peer_setup,
                    )
                    if idle_host_peer_drain_estimate is not None:
                        # An idle host must take available unstarted work even
                        # when the peer is predicted to drain sooner. Limit this
                        # override to the shortest single item, then recalculate
                        # from fresh rates when the task completes.
                        target_work_seconds = 0.0
                        decision_reason = "idle_host_claimed_shortest_unstarted_task"
                if prefetch and shared_pool:
                    own_remaining_wall_seconds = _active_batch_eta_seconds(
                        active_batch_fields,
                        required_by_id,
                        fallback_rate=same_model_rates.get(host),
                    )
                    prefetch_work_seconds = _prefetch_work_budget_seconds(
                        own_setup,
                        peer_remaining_wall_seconds,
                        own_remaining_wall_seconds,
                        target_work_seconds,
                    )
                    if prefetch_work_seconds is None or prefetch_work_seconds <= 0:
                        queue_remaining, queue_audio_seconds = _queue_snapshot()
                        emit_progress(
                            {
                                "event": "host_pool_prefetch_deferred",
                                "host": host,
                                "phase": "prefetch",
                                "assigned_task_ids": list(assignments[host]),
                                "current_batch_task_ids": list(active_batch_fields.get("batch_task_ids") or []),
                                "queue_remaining": queue_remaining,
                                "queue_audio_seconds": round(queue_audio_seconds, 3),
                                "own_batch_remaining_wall_seconds": round(own_remaining_wall_seconds, 3)
                                if own_remaining_wall_seconds is not None
                                else None,
                                "peer_remaining_wall_seconds": round(peer_remaining_wall_seconds, 3)
                                if peer_remaining_wall_seconds is not None
                                else None,
                                "estimated_audio_seconds_per_second": rate,
                                "peer_estimated_audio_seconds_per_second": peer_rate,
                                "makespan_decision": "finish_current_batch_before_reserving_shared_work",
                            }
                        )
                        return []
                    target_work_seconds = prefetch_work_seconds
                    decision_reason = "prefetch_only_within_peer_finish_budget"
                elif not prefetch and shared_pool and target_work_seconds <= 0:
                    # Once this host is between batches, zero predicted window
                    # is not a reason to stand idle: it claims the shortest
                    # unstarted item below, then recomputes after completion.
                    decision_reason = "idle_host_claimed_shortest_unstarted_task"
                batch = _claim_shared_batch(
                    shared_pool,
                    rate,
                    other_host_active=other_host_active,
                    target_work_seconds=target_work_seconds,
                    allow_overshoot=not prefetch,
                )
                if not batch:
                    if prefetch:
                        queue_remaining, queue_audio_seconds = _queue_snapshot()
                        emit_progress(
                            {
                                "event": "host_pool_prefetch_deferred",
                                "host": host,
                                "phase": "prefetch",
                                "assigned_task_ids": list(assignments[host]),
                                "current_batch_task_ids": list(active_batch_fields.get("batch_task_ids") or []),
                                "queue_remaining": queue_remaining,
                                "queue_audio_seconds": round(queue_audio_seconds, 3),
                                "own_batch_remaining_wall_seconds": round(own_remaining_wall_seconds, 3)
                                if own_remaining_wall_seconds is not None
                                else None,
                                "peer_remaining_wall_seconds": round(peer_remaining_wall_seconds, 3)
                                if peer_remaining_wall_seconds is not None
                                else None,
                                "estimated_audio_seconds_per_second": rate,
                                "peer_estimated_audio_seconds_per_second": peer_rate,
                                "makespan_decision": "no_unclaimed_task_fits_prefetch_window",
                            }
                        )
                    return []
                ids = [str(task["task_id"]) for task in batch]
                durations = sum(_task_audio_seconds(task) for task in batch)
                assignments[host].extend(ids)
                assignment_seconds[host] += durations
                state["planned"] += len(batch)
                state["batch_count"] += 1
                if prefetch:
                    state.update(active_batch_fields)
                else:
                    state["batch_task_ids"] = ids
                    state["batch_completed_task_ids"] = []
                    state["batch_audio_seconds"] = durations
                    state["batch_started_monotonic"] = None
                    state["batch_inference_started"] = False
                    state["current_task_id"] = ""
                    state["current_task_started_monotonic"] = None
                with manifest_lock:
                    run_manifest["assignments"][host] = list(assignments[host])
                    run_manifest["assignment_seconds"][host] = round(assignment_seconds[host], 3)
                    run_manifest["queue_remaining_count"] = len(shared_pool)
                    run_manifest["queue_remaining_task_ids"] = [
                        str(task["task_id"]) for task in shared_pool
                    ]
                    host_snapshot = run_manifest.setdefault("hosts", {}).setdefault(host, {})
                    host_snapshot.update(
                        {
                            "planned": state["planned"],
                            "assigned_task_ids": list(assignments[host]),
                            "status": "running",
                            "batch_count": state["batch_count"],
                            "estimated_audio_seconds_per_second": state["rate"],
                            "throughput_basis": state["rate_basis"],
                        }
                    )
                    _atomic_write_json(manifest_path, run_manifest)
                claim_event = {
                    "event": "host_pool_claimed",
                    "host": host,
                    "phase": "prefetch" if prefetch else "primary",
                    "batch": state["batch_count"],
                    "planned": state["planned"],
                    "batch_planned": len(batch),
                    "batch_completed": 0,
                    "completed": state["completed"],
                    "failed": state["failed"],
                    "assigned_task_ids": list(assignments[host]),
                    "task_ids": ids,
                    "audio_seconds": round(durations, 3),
                    "queue_remaining": len(shared_pool),
                    "queue_audio_seconds": round(
                        sum(_task_audio_seconds(task) for task in shared_pool), 3
                    ),
                    "estimated_audio_seconds_per_second": state["rate"],
                    "peer_estimated_audio_seconds_per_second": peer_rate,
                    "throughput_basis": state["rate_basis"],
                    "chunk_work_target_seconds": round(target_work_seconds, 3),
                    "peer_remaining_wall_seconds": round(peer_remaining_wall_seconds, 3)
                    if peer_remaining_wall_seconds is not None
                    else None,
                    "makespan_decision": decision_reason,
                    "idle_host_peer_drain_estimate": {
                        key: round(value, 3)
                        for key, value in idle_host_peer_drain_estimate.items()
                    }
                    if idle_host_peer_drain_estimate is not None
                    else None,
                    "chunk_min_wall_seconds": DYNAMIC_BATCH_MIN_WALL_SECONDS,
                    "chunk_max_wall_seconds": DYNAMIC_BATCH_MAX_WALL_SECONDS,
                    "chunk_min_work_seconds": DYNAMIC_BATCH_MIN_WORK_SECONDS,
                }
            emit_progress(claim_event)
            return batch

        def _start_mac_prefetch() -> None:
            if remote_model != DEFAULT_REMOTE_MODEL or mac_prefetch_executor is None:
                return
            session = mac_session_state.get("session")
            if session is None or session.process is None or session.process.poll() is not None:
                return
            with mac_prefetch_lock:
                if (
                    mac_prefetch_state["starting"]
                    or mac_prefetch_state["reservation"] is not None
                    or mac_prefetch_state["started_for_batch"]
                ):
                    return
                mac_prefetch_state["starting"] = True
            try:
                tasks = _claim_next_batch("mac", prefetch=True)
                if not tasks:
                    with mac_prefetch_lock:
                        mac_prefetch_state["starting"] = False
                        mac_prefetch_state["started_for_batch"] = True
                    return
                batch_number = int(host_runtime["mac"]["batch_count"])
                emit_progress(
                    {
                        "schema_version": 1,
                        "event": "remote_prefetch_started",
                        "host": "mac",
                        "phase": "prefetch",
                        "batch": batch_number,
                        "planned": len(tasks),
                        "task_ids": [str(task["task_id"]) for task in tasks],
                    }
                )
                future = mac_prefetch_executor.submit(
                    _prepare_remote_mac_whisper_batch,
                    tasks,
                    host=remote_host,
                    work_root=work_root,
                    repo_root=repo_root,
                    job_id=job_id,
                    primary_label=primary_label,
                    language=language,
                    task_root=remote_task_root,
                    connect_timeout_seconds=connect_timeout_seconds,
                    batch_number=batch_number,
                    session=session,
                    progress_callback=emit_progress,
                )
                with mac_prefetch_lock:
                    mac_prefetch_state["reservation"] = {
                        "tasks": tasks,
                        "batch_number": batch_number,
                        "future": future,
                    }
                    mac_prefetch_state["starting"] = False
                    mac_prefetch_state["started_for_batch"] = True
            except Exception as exc:  # noqa: BLE001 - reserved work remains runnable without prefetch.
                with mac_prefetch_lock:
                    if (
                        "tasks" in locals()
                        and tasks
                        and mac_prefetch_state["reservation"] is None
                    ):
                        mac_prefetch_state["reservation"] = {
                            "tasks": tasks,
                            "batch_number": int(host_runtime["mac"]["batch_count"]),
                            "future": None,
                        }
                    mac_prefetch_state["starting"] = False
                    mac_prefetch_state["started_for_batch"] = True
                emit_progress(
                    {
                        "schema_version": 1,
                        "event": "remote_prefetch_failed",
                        "host": "mac",
                        "phase": "prefetch",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )

        def _next_mac_batch_or_claim(host: str) -> list[dict[str, Any]]:
            if host != "mac":
                return _claim_next_batch(host)
            with mac_prefetch_lock:
                reservation = mac_prefetch_state.get("reservation")
                mac_prefetch_state["reservation"] = None
            if reservation is None:
                return _claim_next_batch(host)
            prepared: dict[str, Any] | None = None
            wait_started = time.monotonic()
            try:
                future = reservation.get("future")
                if future is None:
                    raise DistributedAsrError("预传没有启动，转为批次开始时上传")
                prepared = future.result()
            except Exception as exc:  # noqa: BLE001 - use the reserved tasks through ordinary upload.
                emit_progress(
                    {
                        "schema_version": 1,
                        "event": "remote_prefetch_failed",
                        "host": "mac",
                        "phase": "prefetch",
                        "batch": reservation["batch_number"],
                        "task_ids": [str(task["task_id"]) for task in reservation["tasks"]],
                        "error": f"{type(exc).__name__}: {exc}",
                        "fallback": "upload_when_batch_starts",
                    }
                )
            wait_seconds = round(time.monotonic() - wait_started, 4)
            if prepared is not None:
                prepared["prefetch_wait_seconds"] = wait_seconds
            emit_progress(
                {
                    "schema_version": 1,
                    "event": "remote_prefetch_consumed",
                    "host": "mac",
                    "phase": "prefetch",
                    "batch": reservation["batch_number"],
                    "prefetch_wait_seconds": wait_seconds,
                    "prefetch_total_seconds": round(float((prepared or {}).get("prefetch_seconds") or 0.0), 4),
                    "prefetch_ready_before_current_batch_finished": wait_seconds <= 0.01,
                }
            )
            with mac_prefetch_lock:
                mac_prefetch_state["active_prepared"] = prepared
                mac_prefetch_state["started_for_batch"] = False
            return list(reservation["tasks"])

        def _return_unstarted_mac_batch(batch: list[dict[str, Any]]) -> list[str]:
            """Return only a preflight-rejected Mac batch to the shared queue."""
            released_ids: list[str] = []
            with queue_lock:
                queued_ids = {str(task.get("task_id") or "") for task in shared_pool}
                for task in reversed(batch):
                    task_id = str(task.get("task_id") or "")
                    if not task_id:
                        continue
                    if _is_srt_evidence_available(Path(task["srt_path"])):
                        released_ids.append(task_id)
                        continue
                    if task_id not in queued_ids:
                        shared_pool.insert(0, task)
                        queued_ids.add(task_id)
                    released_ids.append(task_id)

                if released_ids:
                    released = set(released_ids)
                    assignments["mac"] = [
                        task_id for task_id in assignments["mac"] if task_id not in released
                    ]
                    host_runtime["mac"]["planned"] = max(
                        0, int(host_runtime["mac"]["planned"]) - len(released_ids)
                    )
                    host_runtime["mac"]["batch_task_ids"] = []
                    host_runtime["mac"]["current_task_id"] = ""
                    host_runtime["mac"]["current_task_started_monotonic"] = None

            released_ids.reverse()
            if released_ids:
                queue_remaining, queue_audio_seconds = _queue_snapshot()
                emit_progress(
                    {
                        "event": "host_pool_returned",
                        "host": "mac",
                        "phase": "preflight_recovery",
                        "reason": "preflight_failed_before_inference",
                        "task_ids": released_ids,
                        "queue_remaining": queue_remaining,
                        "queue_audio_seconds": round(queue_audio_seconds, 3),
                    }
                )
            return released_ids

        def _retry_mac_preflight_and_claim() -> list[dict[str, Any]]:
            """Rejoin an idle Mac worker while unstarted shared work remains."""
            nonlocal probe
            recovery_started = time.monotonic()
            recovery_deadline = recovery_started + MAC_PREFLIGHT_RECOVERY_WINDOW_SECONDS
            attempt = 0
            while True:
                queue_remaining, queue_audio_seconds = _queue_snapshot()
                if queue_remaining <= 0:
                    outcome = "queue_empty"
                    break
                if time.monotonic() >= recovery_deadline:
                    outcome = "recovery_window_expired"
                    break

                attempt += 1
                preflight_started = time.monotonic()
                try:
                    resolved_probe = probe_remote_mac(remote_host, connect_timeout_seconds)
                except Exception as exc:  # noqa: BLE001 - keep the shared queue moving.
                    resolved_probe = {
                        "host": remote_host,
                        "available": False,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                probe = dict(resolved_probe)
                elapsed = round(time.monotonic() - preflight_started, 3)
                attempt_receipt = {
                    "attempt": attempt,
                    "checked_at_utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                    "available": bool(probe.get("available")),
                    "elapsed_seconds": elapsed,
                    "error": str(probe.get("error") or ""),
                }
                with manifest_lock:
                    run_manifest["remote_probe"] = dict(probe)
                    run_manifest.setdefault("remote_preflight_retries", []).append(
                        attempt_receipt
                    )
                    run_manifest["remote_preflight_seconds"] = round(
                        float(run_manifest.get("remote_preflight_seconds") or 0.0) + elapsed,
                        3,
                    )
                    _atomic_write_json(manifest_path, run_manifest)
                queue_remaining, queue_audio_seconds = _queue_snapshot()
                emit_progress(
                    {
                        "event": "remote_preflight_retried",
                        "host": "mac",
                        "phase": "preflight_recovery",
                        **attempt_receipt,
                        "queue_remaining": queue_remaining,
                        "queue_audio_seconds": round(queue_audio_seconds, 3),
                        "windows_rate": host_runtime.get("windows", {}).get("rate"),
                        "mac_rate": host_runtime.get("mac", {}).get("rate"),
                    }
                )
                if probe.get("available"):
                    mac_batch_state["preflight_checked"] = True
                    with queue_lock:
                        active_hosts.add("mac")
                    emit_progress(
                        {
                            "event": "host_pool_recovered",
                            "host": "mac",
                            "phase": "preflight_recovery",
                            "attempt": attempt,
                            "queue_remaining": queue_remaining,
                            "queue_audio_seconds": round(queue_audio_seconds, 3),
                            "windows_rate": host_runtime.get("windows", {}).get("rate"),
                            "mac_rate": host_runtime.get("mac", {}).get("rate"),
                        }
                    )
                    return _claim_next_batch("mac")

                if queue_remaining <= 0 or time.monotonic() >= recovery_deadline:
                    outcome = "queue_empty" if queue_remaining <= 0 else "recovery_window_expired"
                    break
                time.sleep(
                    min(
                        MAC_PREFLIGHT_RETRY_INTERVAL_SECONDS,
                        max(0.0, recovery_deadline - time.monotonic()),
                    )
                )

            with queue_lock:
                active_hosts.discard("mac")
            queue_remaining, queue_audio_seconds = _queue_snapshot()
            emit_progress(
                {
                    "event": "host_pool_recovery_finished",
                    "host": "mac",
                    "phase": "preflight_recovery",
                    "outcome": outcome,
                    "attempts": attempt,
                    "elapsed_seconds": round(time.monotonic() - recovery_started, 3),
                    "queue_remaining": queue_remaining,
                    "queue_audio_seconds": round(queue_audio_seconds, 3),
                }
            )
            return []

        def _host_worker(
            host: str,
            runner: Callable[
                [list[dict[str, Any]], Callable[[dict[str, Any]], None]],
                dict[str, Any],
            ],
            first_batch: list[dict[str, Any]],
        ) -> dict[str, Any]:
            started_at = datetime.now(timezone.utc)
            started_monotonic = time.monotonic()
            host_runtime[host]["dispatch_started_at_utc"] = started_at.isoformat(
                timespec="milliseconds"
            )
            host_runtime[host]["dispatch_started_monotonic"] = started_monotonic
            emit_progress(
                {
                    "event": "host_dispatch_started",
                    "host": host,
                    "phase": "primary",
                    "planned": host_runtime[host]["planned"],
                    "completed": 0,
                    "failed": 0,
                    "assigned_task_ids": list(assignments[host]),
                    "start_at_utc": started_at.isoformat(timespec="milliseconds"),
                }
            )
            merged: dict[str, Any] | None = None
            batch = list(first_batch)
            while batch:
                batch_number = host_runtime[host]["batch_count"]
                if host == "mac":
                    with mac_prefetch_lock:
                        mac_prefetch_state["started_for_batch"] = False
                batch_started_monotonic = time.monotonic()
                batch_started_at = datetime.now(timezone.utc)
                completed_before = int(host_runtime[host]["completed"])
                failed_before = int(host_runtime[host]["failed"])
                batch_planned = len(batch)
                batch_progress_floor = {"completed": 0, "failed": 0}
                active_batch_task_ids: set[str] = set()
                with queue_lock:
                    state = host_runtime[host]
                    state["batch_task_ids"] = [str(task["task_id"]) for task in batch]
                    state["batch_completed_task_ids"] = []
                    state["batch_audio_seconds"] = sum(
                        _task_audio_seconds(task) for task in batch
                    )
                    state["batch_started_monotonic"] = batch_started_monotonic
                    state["batch_inference_started"] = False
                    state["current_task_id"] = ""
                    state["current_task_started_monotonic"] = None

                def _batch_progress(payload: dict[str, Any]) -> None:
                    event = dict(payload)
                    event_name = str(event.get("event") or "")
                    event_task_id = str(event.get("task_id") or "")
                    if event_task_id and event_name in {"task_started", "task_retry", "task_finished"}:
                        with queue_lock:
                            state = host_runtime[host]
                            if event_name in {"task_started", "task_retry"}:
                                active_batch_task_ids.add(event_task_id)
                                state["current_task_id"] = event_task_id
                                state["current_task_started_monotonic"] = time.monotonic()
                                state["batch_inference_started"] = True
                            else:
                                active_batch_task_ids.discard(event_task_id)
                                if event_task_id not in state["batch_completed_task_ids"]:
                                    state["batch_completed_task_ids"].append(event_task_id)
                                if state.get("current_task_id") == event_task_id:
                                    state["current_task_id"] = ""
                                    state["current_task_started_monotonic"] = None
                    local_completed = int(event.get("completed") or 0)
                    local_failed = int(event.get("failed") or 0)
                    if local_completed > batch_planned:
                        local_completed = max(0, local_completed - completed_before)
                    if local_failed > batch_planned:
                        local_failed = max(0, local_failed - failed_before)
                    local_completed = min(batch_planned, max(0, local_completed))
                    local_failed = min(batch_planned, max(0, local_failed))
                    local_completed = max(batch_progress_floor["completed"], local_completed)
                    local_failed = max(batch_progress_floor["failed"], local_failed)
                    batch_progress_floor["completed"] = local_completed
                    batch_progress_floor["failed"] = local_failed
                    queue_remaining, queue_audio_seconds = _queue_snapshot()
                    event.update(
                        {
                            "batch": batch_number,
                            "batch_planned": batch_planned,
                            "batch_completed": local_completed,
                            "planned": int(host_runtime[host]["planned"]),
                            "completed": completed_before + local_completed,
                            "failed": failed_before + local_failed,
                            "assigned_task_ids": list(assignments[host]),
                            "current_task_ids": sorted(active_batch_task_ids),
                            "queue_remaining": queue_remaining,
                            "queue_audio_seconds": round(queue_audio_seconds, 3),
                            "estimated_audio_seconds_per_second": host_runtime[host]["rate"],
                            "chunk_work_target_seconds": round(
                                _dynamic_batch_work_budget_seconds(
                                    host_runtime[host]["setup_overhead_seconds"]
                                ),
                                3,
                            ),
                            "chunk_min_wall_seconds": DYNAMIC_BATCH_MIN_WALL_SECONDS,
                            "chunk_max_wall_seconds": DYNAMIC_BATCH_MAX_WALL_SECONDS,
                            "chunk_min_work_seconds": DYNAMIC_BATCH_MIN_WORK_SECONDS,
                        }
                    )
                    emit_progress(event)
                    if host == "mac" and event_name == "task_started":
                        _start_mac_prefetch()

                try:
                    result = runner(list(batch), _batch_progress)
                    result = dict(result or {})
                    result.setdefault("planned", len(batch))
                    result["planned"] = int(
                        result["planned"] if result.get("planned") is not None else len(batch)
                    )
                    result["completed"] = int(result.get("completed") or 0)
                    result["failed"] = int(
                        result.get("failed")
                        if result.get("failed") is not None
                        else max(0, len(batch) - result["completed"])
                    )
                    result.setdefault(
                        "attempted_task_ids",
                        result.get("completed_task_ids")
                        or result.get("evidence_task_ids")
                        or [],
                    )
                except Exception as exc:  # noqa: BLE001 - fallback handles missing outputs once.
                    error_text = f"{type(exc).__name__}: {exc}"
                    preflight_failed_before_inference = (
                        host == "mac"
                        and (
                            isinstance(exc, _MacInputDnsUnavailable)
                            or (
                                not mac_batch_state["preflight_checked"]
                                and not mac_batch_state["remote_batch_started"]
                                and "Mac ASR 自动模式预检失败" in error_text
                            )
                        )
                    )
                    requeued_ids = (
                        _return_unstarted_mac_batch(batch)
                        if preflight_failed_before_inference
                        else []
                    )
                    result = {
                        "planned": 0 if preflight_failed_before_inference else len(batch),
                        "completed": 0,
                        "failed": 0 if preflight_failed_before_inference else len(batch),
                        "attempted_task_ids": [],
                        "error": "" if preflight_failed_before_inference else error_text,
                        "preflight_error": error_text if preflight_failed_before_inference else "",
                        "preflight_requeued_task_ids": requeued_ids,
                        "failures": [
                            {
                                "task_id": str(task.get("task_id") or ""),
                                "error": error_text,
                            }
                            for task in batch
                            if not preflight_failed_before_inference
                        ],
                    }
                    if preflight_failed_before_inference:
                        host_runtime["mac"].setdefault("preflight_failures", []).append(
                            error_text
                        )
                    else:
                        with queue_lock:
                            active_hosts.discard(host)

                elapsed = round(time.monotonic() - batch_started_monotonic, 3)
                result["elapsed_seconds"] = elapsed
                result["batch_started_at_utc"] = batch_started_at.isoformat(timespec="milliseconds")
                result["batch_finished_at_utc"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
                merged = _merge_batch_results(merged, result)

                attempted_ids = (
                    result.get("attempted_task_ids")
                    or result.get("completed_task_ids")
                    or result.get("evidence_task_ids")
                    or []
                )
                attempted_audio = sum(
                    _task_audio_seconds(required_by_id[str(task_id)])
                    for task_id in attempted_ids
                    if str(task_id) in required_by_id
                )
                attempted_inference = max(
                    0.0, float(result.get("attempted_inference_seconds") or 0.0)
                )
                with queue_lock:
                    state = host_runtime[host]
                    state["completed"] += result["completed"]
                    state["failed"] += result["failed"]
                    state["attempted_audio_seconds"] += attempted_audio
                    state["batch_completed_task_ids"] = list(
                        dict.fromkeys(
                            list(state.get("batch_completed_task_ids") or [])
                            + [str(task_id) for task_id in attempted_ids]
                        )
                    )
                    state["batch_started_monotonic"] = None
                    state["batch_inference_started"] = False
                    state["current_task_id"] = ""
                    state["current_task_started_monotonic"] = None
                    previous_rate = state["rate"]
                    previous_rate_basis = state.get("rate_basis")
                    if attempted_inference > 0 and elapsed > 0:
                        remote_batch_timing = result.get("remote_batch_timing")
                        prefetch_wait_seconds = (
                            max(0.0, float(remote_batch_timing.get("prefetch_wait_seconds") or 0.0))
                            if isinstance(remote_batch_timing, dict)
                            else 0.0
                        )
                        measured_setup = max(0.0, elapsed - attempted_inference) + prefetch_wait_seconds
                        previous_setup = state["setup_overhead_seconds"]
                        state["setup_overhead_seconds"] = (
                            measured_setup
                            if not state["has_live_batch_measurement"]
                            or previous_setup is None
                            else DYNAMIC_RATE_EWMA_ALPHA * measured_setup
                            + (1.0 - DYNAMIC_RATE_EWMA_ALPHA) * previous_setup
                        )
                    state["rate"], state["rate_basis"] = _host_rate_after_batch(
                        previous_rate,
                        previous_rate_basis,
                        attempted_audio,
                        elapsed,
                        attempted_inference,
                    )
                    state["has_live_batch_measurement"] = True
                queue_remaining, queue_audio_seconds = _queue_snapshot()
                emit_progress(
                    {
                        "event": "host_batch_finished",
                        "host": host,
                        "phase": "primary",
                        "batch": batch_number,
                        "planned": state["planned"],
                        "batch_planned": len(batch),
                        "batch_completed": result["completed"],
                        "completed": state["completed"],
                        "failed": state["failed"],
                        "elapsed_seconds": elapsed,
                        "attempted_audio_seconds": round(attempted_audio, 3),
                        "attempted_inference_seconds": round(attempted_inference, 4),
                        "inference_seconds": round(attempted_inference, 4),
                        "model_load_seconds": round(
                            float(result.get("model_load_seconds") or 0.0), 4
                        ),
                        "startup_seconds": round(
                            float(result.get("startup_seconds") or 0.0), 4
                        ),
                        "task_wall_seconds": round(
                            float(result.get("task_wall_seconds") or 0.0), 4
                        ),
                        "audio_seconds_per_wall_second": round(attempted_audio / elapsed, 4)
                        if elapsed > 0
                        else None,
                        "audio_seconds_per_inference_second": round(
                            attempted_audio / attempted_inference, 4
                        )
                        if attempted_inference > 0
                        else None,
                        "estimated_batch_setup_overhead_seconds": round(
                            state["setup_overhead_seconds"], 3
                        )
                        if state["setup_overhead_seconds"] is not None
                        else None,
                        "estimated_audio_seconds_per_second": state["rate"],
                        "throughput_basis": state["rate_basis"],
                        "assigned_task_ids": list(assignments[host]),
                        "current_task_ids": [],
                        "queue_remaining": queue_remaining,
                        "queue_audio_seconds": round(queue_audio_seconds, 3),
                        "chunk_work_target_seconds": round(
                            _dynamic_batch_work_budget_seconds(
                                state["setup_overhead_seconds"]
                            ),
                            3,
                        ),
                        "chunk_min_wall_seconds": DYNAMIC_BATCH_MIN_WALL_SECONDS,
                        "chunk_max_wall_seconds": DYNAMIC_BATCH_MAX_WALL_SECONDS,
                        "chunk_min_work_seconds": DYNAMIC_BATCH_MIN_WORK_SECONDS,
                        "error": result.get("error", ""),
                        "remote_batch_timing": result.get("remote_batch_timing"),
                    }
                )
                if result.get("preflight_error"):
                    batch = _retry_mac_preflight_and_claim()
                else:
                    batch = _next_mac_batch_or_claim(host)

            with queue_lock:
                active_hosts.discard(host)
            if host == "mac" and mac_session_state["session"] is not None:
                mac_session_state["session"].stop()
            assert merged is not None
            finished_at = datetime.now(timezone.utc)
            dispatch_elapsed = round(time.monotonic() - started_monotonic, 3)
            merged["elapsed_seconds"] = round(float(merged.get("elapsed_seconds") or 0.0), 3)
            merged["dispatch_elapsed_seconds"] = dispatch_elapsed
            merged["dispatch_started_at_utc"] = started_at.isoformat(timespec="milliseconds")
            merged["dispatch_finished_at_utc"] = finished_at.isoformat(timespec="milliseconds")
            merged["planned"] = int(merged.get("planned") or 0)
            merged["completed"] = int(merged.get("completed") or 0)
            merged["failed"] = int(merged.get("failed") or 0)
            merged["assigned_task_ids"] = list(assignments[host])
            if host == "mac":
                merged["preflight_failures"] = list(
                    host_runtime[host].get("preflight_failures") or []
                )
            merged["batch_count"] = host_runtime[host]["batch_count"]
            merged["estimated_audio_seconds_per_second"] = host_runtime[host]["rate"]
            merged["throughput_basis"] = host_runtime[host]["rate_basis"]
            merged["estimated_batch_setup_overhead_seconds"] = host_runtime[host][
                "setup_overhead_seconds"
            ]
            merged["attempted_inference_seconds"] = round(
                float(merged.get("attempted_inference_seconds") or 0.0), 4
            )
            merged["model_load_seconds"] = round(
                float(merged.get("model_load_seconds") or 0.0), 4
            )
            merged["startup_seconds"] = round(
                float(merged.get("startup_seconds") or 0.0), 4
            )
            merged["task_wall_seconds"] = round(
                float(merged.get("task_wall_seconds") or 0.0), 4
            )
            emit_progress(
                {
                    "event": "host_dispatch_finished",
                    "host": host,
                    "phase": "primary",
                    "planned": merged["planned"],
                    "completed": merged["completed"],
                    "failed": merged["failed"],
                    "batch_count": merged["batch_count"],
                    "elapsed_seconds": dispatch_elapsed,
                    "runner_elapsed_seconds": merged["elapsed_seconds"],
                    "attempted_inference_seconds": merged["attempted_inference_seconds"],
                    "model_load_seconds": merged["model_load_seconds"],
                    "startup_seconds": merged["startup_seconds"],
                    "task_wall_seconds": merged["task_wall_seconds"],
                    "estimated_audio_seconds_per_second": merged[
                        "estimated_audio_seconds_per_second"
                    ],
                    "throughput_basis": merged["throughput_basis"],
                    "assigned_task_ids": list(assignments[host]),
                    "start_at_utc": merged["dispatch_started_at_utc"],
                    "finish_at_utc": merged["dispatch_finished_at_utc"],
                    "dispatch_status": "failed" if merged.get("error") else "finished",
                }
            )
            _record_host_metrics(host, merged)
            return merged

        fallback_result: dict[str, Any] = {"planned": 0, "completed": 0, "failed": 0}
        early_fallback_task_ids: set[str] = set()
        with ThreadPoolExecutor(max_workers=3) as executor:
            mac_prefetch_executor = executor
            futures = {}
            for host, first_batch in initial_batches.items():
                runner = _run_windows_batch if host == "windows" else _run_mac_batch
                futures[executor.submit(_host_worker, host, runner, first_batch)] = host
            windows_primary_future = next(
                (future for future, host in futures.items() if host == "windows"),
                None,
            )
            for future in as_completed(futures):
                host = futures[future]
                try:
                    host_results[host] = future.result()
                except Exception as exc:  # noqa: BLE001 - let the surviving host take the queue.
                    with queue_lock:
                        active_hosts.discard(host)
                    assigned_ids = list(assignments[host])
                    completed_ids = [
                        task_id
                        for task_id in assigned_ids
                        if task_id in required_by_id
                        and _is_srt_evidence_available(
                            Path(required_by_id[task_id]["srt_path"])
                        )
                    ]
                    completed_id_set = set(completed_ids)
                    failed_ids = [
                        task_id for task_id in assigned_ids if task_id not in completed_id_set
                    ]
                    host_state = host_runtime[host]
                    failed_at = datetime.now(timezone.utc)
                    started_at_text = str(host_state.get("dispatch_started_at_utc") or "")
                    started_monotonic = host_state.get("dispatch_started_monotonic")
                    dispatch_elapsed = (
                        round(time.monotonic() - float(started_monotonic), 3)
                        if started_monotonic is not None
                        else None
                    )
                    host_results[host] = {
                        "planned": len(assigned_ids),
                        "completed": len(completed_ids),
                        "failed": len(failed_ids),
                        "assigned_task_ids": assigned_ids,
                        "completed_task_ids": completed_ids,
                        "evidence_task_ids": completed_ids,
                        "attempted_task_ids": assigned_ids,
                        "dispatch_started_at_utc": started_at_text or None,
                        "dispatch_finished_at_utc": failed_at.isoformat(
                            timespec="milliseconds"
                        ),
                        "dispatch_elapsed_seconds": dispatch_elapsed,
                        "failures": [
                            {
                                "task_id": task_id,
                                "error": f"{type(exc).__name__}: {exc}",
                            }
                            for task_id in failed_ids
                        ],
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                    emit_progress(
                        {
                            "event": "host_failed",
                            "host": host,
                            "phase": "primary",
                            "planned": len(assigned_ids),
                            "completed": len(completed_ids),
                            "failed": len(failed_ids),
                            "completed_task_ids": completed_ids,
                            "failed_task_ids": failed_ids,
                            "assigned_task_ids": assigned_ids,
                            "start_at_utc": started_at_text or None,
                            "finish_at_utc": failed_at.isoformat(
                                timespec="milliseconds"
                            ),
                            "elapsed_seconds": dispatch_elapsed,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                with manifest_lock:
                    run_manifest.setdefault("hosts", {})[host] = host_results[host]
                    _atomic_write_json(manifest_path, run_manifest)
                # The Windows worker is now free. Retry only failed tasks from
                # hosts whose futures have returned; a Mac task still running
                # has no completed host result and cannot be selected here.
                if windows_primary_future is not None and windows_primary_future.done():
                    failed_ids = _failed_primary_task_ids(
                        {
                            name: result
                            for name, result in host_results.items()
                            if name in {"windows", "mac"}
                        }
                    )
                    windows_terminal_ids = _terminal_no_transcript_task_ids(
                        {"windows": host_results.get("windows") or {}}
                    )
                    pending_by_id = {
                        str(task["task_id"]): task for task in pending_tasks(required)
                    }
                    fallback_tasks = [
                        task
                        for task_id, task in pending_by_id.items()
                        if task_id in failed_ids
                        and task_id not in carried_low_quality_task_ids
                        and task_id not in windows_terminal_ids
                        and task_id not in early_fallback_task_ids
                    ]
                    if fallback_tasks:
                        fallback_ids = [str(task["task_id"]) for task in fallback_tasks]
                        emit_progress(
                            {
                                "event": "fallback_scheduled",
                                "host": "windows",
                                "phase": "fallback",
                                "planned": len(fallback_tasks),
                                "completed": 0,
                                "failed": 0,
                                "current_task_ids": [],
                                "task_ids": fallback_ids,
                                "dispatch_reason": "windows_primary_idle_while_other_host_active_or_reconciled",
                            }
                        )
                        fallback_started_at = datetime.now(timezone.utc)
                        fallback_started_monotonic = time.monotonic()
                        fallback_batch_result = run_windows_tasks(
                            fallback_tasks,
                            model_specs=model_specs,
                            device=device,
                            config_path=config_path,
                            config_overrides=config_overrides,
                            primary_label=primary_label,
                            num_workers=windows_workers,
                            progress_callback=emit_progress,
                            phase="fallback",
                        )
                        fallback_batch_result["dispatch_started_at_utc"] = (
                            fallback_started_at.isoformat(timespec="milliseconds")
                        )
                        fallback_batch_result["dispatch_finished_at_utc"] = (
                            datetime.now(timezone.utc).isoformat(timespec="milliseconds")
                        )
                        fallback_batch_result["dispatch_elapsed_seconds"] = round(
                            time.monotonic() - fallback_started_monotonic, 3
                        )
                        fallback_result = _merge_batch_results(
                            fallback_result if int(fallback_result.get("planned") or 0) else None,
                            fallback_batch_result,
                        )
                        host_results["windows_fallback"] = fallback_result
                        early_fallback_task_ids.update(fallback_ids)
                        with manifest_lock:
                            run_manifest.setdefault("hosts", {})[
                                "windows_fallback"
                            ] = fallback_result
                            _atomic_write_json(manifest_path, run_manifest)
        with queue_lock, manifest_lock:
            run_manifest["queue_remaining_count"] = len(shared_pool)
            run_manifest["queue_remaining_task_ids"] = [
                str(task["task_id"]) for task in shared_pool
            ]
            _atomic_write_json(manifest_path, run_manifest)

        terminal_no_transcript_ids = _terminal_no_transcript_task_ids(host_results)
        still_pending = _windows_fallback_tasks(
            required,
            carried_low_quality_task_ids,
            host_results,
        )
        windows_primary_terminal_ids = _terminal_no_transcript_task_ids(
            {"windows": host_results.get("windows") or {}}
        )
        if windows_primary_terminal_ids:
            emit_progress(
                {
                    "event": "terminal_no_transcript_same_host_retry_deferred",
                    "host": "coordinator",
                    "phase": "fallback",
                    "planned": len(windows_primary_terminal_ids),
                    "task_ids": sorted(windows_primary_terminal_ids),
                    "retry_on_next_checkpoint": True,
                }
            )
        still_pending = [
            task
            for task in still_pending
            if str(task["task_id"]) not in early_fallback_task_ids
        ]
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
            fallback_batch_result = run_windows_tasks(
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
            fallback_result = _merge_batch_results(
                fallback_result if int(fallback_result.get("planned") or 0) else None,
                fallback_batch_result,
            )
            fallback_result.setdefault("dispatch_started_at_utc", None)
            fallback_result["dispatch_finished_at_utc"] = datetime.now(
                timezone.utc
            ).isoformat(timespec="milliseconds")
            host_results["windows_fallback"] = fallback_result
        # A Mac no-output may receive one bounded Windows CUDA fallback. If
        # that fallback also confirms the MOSS terminal no-transcript marker,
        # include it before deciding whether the batch is complete or resumable.
        terminal_no_transcript_ids = (
            carried_terminal_no_transcript_ids
            | _terminal_no_transcript_task_ids(host_results)
        )
        remote_cleanup_verified = True
        cleanup_attempts = 0
        if assignments["mac"]:
            # If automatic-mode preflight failed, no current-run Mac task
            # directory was created, so there is nothing from this run to clean.
            persistent_remote_session = remote_model == DEFAULT_REMOTE_MODEL

            def cleanup_current_remote_run() -> bool:
                if not mac_batch_state["remote_batch_started"]:
                    return True
                if persistent_remote_session:
                    session = mac_session_state["session"]
                    if session is None or not session.remote_created:
                        return bool(host_results.get("mac", {}).get("cleanup_verified", True))
                    session_path = f"{_validate_remote_root(remote_task_root, 'song-serch-lyrics-tasks')}/song-asr-session-{job_id}"
                    task_clean = _cleanup_remote_path(
                        remote_host,
                        remote_task_dir,
                        connect_timeout_seconds=connect_timeout_seconds,
                    )
                    session_clean = _cleanup_remote_path(
                        remote_host,
                        session_path,
                        connect_timeout_seconds=connect_timeout_seconds,
                    )
                    return task_clean and session_clean
                return _cleanup_remote_task(
                    remote_host,
                    remote_task_dir,
                    connect_timeout_seconds=connect_timeout_seconds,
                )

            remote_cleanup_verified = cleanup_current_remote_run()
            while not remote_cleanup_verified and cleanup_attempts < 3 and probe.get("available"):
                cleanup_attempts += 1
                remote_cleanup_verified = cleanup_current_remote_run()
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
        if srt_cache:
            srt_cache.store(cache_candidates)
        evidence_tasks = [
            task
            for task in required
            if _is_srt_evidence_available(Path(task["srt_path"]))
        ]
        low_quality_evidence = [
            task
            for task in evidence_tasks
            if not _is_resume_srt_usable(Path(task["srt_path"]))
        ]
        low_quality_evidence_ids = {task["task_id"] for task in low_quality_evidence}
        quality_passed_count = len(evidence_tasks) - len(low_quality_evidence)
        remaining = [task for task in required if task not in evidence_tasks]
        remaining_ids = {task["task_id"] for task in remaining}
        terminal_no_transcript_ids &= remaining_ids
        workflow_finished_at = datetime.now(timezone.utc)
        workflow_elapsed = round(time.monotonic() - workflow_started_monotonic, 3)
        remote_cleanup_state = "clean" if remote_cleanup_verified else "dirty"
        if assignments["mac"]:
            emit_progress(
                {
                    "event": "final_cleanup_result",
                    # This is a whole-run summary, not a Mac worker counter.
                    "host": "coordinator",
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
                    "completed_count": len(evidence_tasks),
                    "resolved_count": len(evidence_tasks),
                    "pending_count": len(remaining),
                    "quality_passed_count": quality_passed_count,
                    "low_quality_evidence_count": len(low_quality_evidence_ids),
                    "low_quality_evidence_task_ids": sorted(low_quality_evidence_ids),
                    "remaining_task_ids": [task["task_id"] for task in remaining],
                    "terminal_no_transcript_task_ids": sorted(terminal_no_transcript_ids),
                    "terminal_missing_count": len(terminal_no_transcript_ids),
                    "elapsed_seconds": workflow_elapsed,
                    "finished_at_utc": workflow_finished_at.isoformat(timespec="milliseconds"),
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
                f"分布式 ASR 仍有 {len(remaining)} 个切片没有带时间戳转写证据；"
                "缺失任务保留在检查点并由外层自动重试。"
            )
        if not remote_cleanup_verified:
            raise DistributedAsrError(
                "Mac ASR 结果已回传，但无法确认本次远端任务目录已清空；下次启动会先按 manifest 清理该精确目录。"
            )
        result = {
            "manifest": str(manifest_path.resolve()),
            "events_path": str(events_path.resolve()),
            "task_fingerprint": fingerprint,
            "required": len(required),
            "resolved_count": len(evidence_tasks),
            "resumed": reused_count,
            "newly_completed": len(pending),
            "quality_passed": quality_passed_count,
            "low_quality_evidence": len(low_quality_evidence_ids),
            "remaining_count": len(remaining),
            "remaining_task_ids": [task["task_id"] for task in remaining],
            "terminal_missing_count": len(terminal_no_transcript_ids),
            "status": run_manifest["status"],
            "elapsed_seconds": workflow_elapsed,
            "started_at_utc": workflow_started_at.isoformat(timespec="milliseconds"),
            "finished_at_utc": workflow_finished_at.isoformat(timespec="milliseconds"),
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
