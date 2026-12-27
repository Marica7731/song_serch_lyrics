from __future__ import annotations

import argparse
import csv
import json
import math
import os
import shutil
import subprocess
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any


RENDER_TIMEOUT_SECONDS = 12 * 60 * 60
POLL_SECONDS = 3
RESOLVE_ACTIVE_RENDER_WAIT_SECONDS = 30 * 60
RENDERED_MP4_DECODE_TIMEOUT_SECONDS = 15 * 60
FFMPEG_FALLBACK = Path(r"G:\ffmpeg-2025-09-08-git-45db6945e9-essentials_build\bin\ffmpeg.exe")
FFPROBE_FALLBACK = Path(r"G:\ffmpeg-2025-09-08-git-45db6945e9-essentials_build\bin\ffprobe.exe")


def _stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _get_render_job_status(project: Any, job_id: str) -> dict[str, Any]:
    """Read a Resolve render status and turn a dropped API handle into a recoverable error."""
    getter = getattr(project, "GetRenderJobStatus", None)
    if not callable(getter):
        raise RuntimeError(
            f"Resolve API disconnected while reading render job {job_id}: GetRenderJobStatus is unavailable"
        )
    try:
        status = getter(job_id)
    except Exception as exc:  # noqa: BLE001 - Resolve's scripting proxy can fail after its app disconnects.
        raise RuntimeError(
            f"Resolve API disconnected while reading render job {job_id}: {type(exc).__name__}: {exc}"
        ) from exc
    return status if isinstance(status, dict) else {}


def _timeline_job_status(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    """A later Ready range must not mask the active range in the timeline receipt."""
    pending = None
    active = None
    for job in jobs:
        status = job["status"]
        name = str(status.get("JobStatus") or "").lower().replace("_", " ")
        if name in {"failed", "cancelled", "canceled"}:
            return status
        if name in {"complete", "completed", "render complete"}:
            continue
        if "render" in name or "progress" in name:
            active = status
        elif pending is None:
            pending = status
    if active is not None:
        return active
    return pending if pending is not None else jobs[-1]["status"]


def _read_observed_render_status(
    project: Any, job_id: str, *, dvr: Any, project_name: str
) -> tuple[Any, dict[str, Any], bool]:
    """Reattach a dropped scripting proxy before declaring an observed job lost.

    This path only reads the current project. It never loads a project, adds,
    starts or cancels a render. A real crash still goes to checkpoint recovery.
    """
    from scripts.resolve_timeline_sop_worker import _job_values

    try:
        status = _get_render_job_status(project, job_id)
        rendering = getattr(project, "IsRenderingInProgress", None)
        stale_render = (
            str(status.get("JobStatus") or "").lower() in {"rendering", "in progress"}
            and callable(rendering)
            and rendering() is False
        )
        if status.get("JobStatus") and not stale_render:
            return project, status, False
    except Exception:  # noqa: BLE001 - stale Resolve proxies can fail on any API call.
        pass

    last_error = "no status returned"
    for attempt in range(3):
        try:
            resolve = dvr.scriptapp("Resolve")
            manager = resolve.GetProjectManager() if resolve else None
            fresh = manager.GetCurrentProject() if manager else None
            actual_name = str(fresh.GetName() or "") if fresh else ""
            if not fresh or actual_name != project_name:
                raise RuntimeError(f"current project {actual_name!r} differs from {project_name!r}")
            jobs = _job_values(fresh.GetRenderJobs())
            if not any(str(job.get("JobId") or "") == job_id for job in jobs):
                raise RuntimeError("recorded job is absent from the current project")
            status = _get_render_job_status(fresh, job_id)
            if not status.get("JobStatus"):
                raise RuntimeError("recorded job status is unavailable")
            if str(status["JobStatus"]).lower() in {"rendering", "in progress"} and not fresh.IsRenderingInProgress():
                raise RuntimeError("job reports rendering but Resolve has no active render")
            return fresh, status, True
        except Exception as exc:  # noqa: BLE001 - Resolve may disconnect during startup.
            last_error = f"{type(exc).__name__}: {exc}"
        if attempt < 2:
            time.sleep(1)
    raise RuntimeError(f"Resolve job {job_id} could not be reattached: {last_error}")


def _render_state_from_observed_status(status_name: str, current_state: str) -> str:
    normalized = status_name.strip().lower()
    if normalized in {"ready", "queued", "pending"}:
        return "queued"
    if "render" in normalized or "progress" in normalized:
        return "running"
    return current_state if current_state in {"queued", "running"} else "running"


def _clear_stale_observer_errors(receipt: dict[str, Any]) -> None:
    """A fresh Resolve status supersedes stale observer/reconnect errors."""
    previous = {
        key: receipt.pop(key)
        for key in ("render_error", "error")
        if receipt.get(key)
    }
    if previous:
        receipt.setdefault("reconciled_observer_errors", []).append(
            {"timestamp": _stamp(), "superseded_by": "fresh Resolve job status", **previous}
        )


def _mark_render_started_from_observed_status(
    receipt: dict[str, Any],
    status_name: str,
    *,
    timestamp: str | None = None,
    epoch: float | None = None,
) -> bool:
    """Persist the first live render observation so source imports can proceed."""
    normalized = status_name.strip().lower()
    if "render" not in normalized and "progress" not in normalized:
        return False
    if receipt.get("render_started_at") and receipt.get("render_started_epoch") is not None:
        return False
    observed_epoch = float(epoch if epoch is not None else time.time())
    receipt["render_started_at"] = timestamp or datetime.fromtimestamp(observed_epoch).astimezone().isoformat(timespec="milliseconds")
    receipt["render_started_epoch"] = observed_epoch
    return True


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for attempt in range(8):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(0.05 * (attempt + 1))


def _append_run_recovery_log(run_root: Path, payload: dict[str, Any]) -> None:
    record = {"timestamp": _stamp(), **payload}
    path = run_root / "logs" / "resolve_automatic_recovery.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _render_output_progress(timeline_state: dict[str, Any]) -> dict[str, Any]:
    sources: list[dict[str, Any]] = []
    for group in timeline_state.get("render_source_groups") or []:
        if not isinstance(group, dict):
            continue
        folder = Path(str(group.get("target_dir") or ""))
        try:
            files = [path for path in folder.glob("V1-*.mp4") if path.is_file()]
            newest = max((path.stat().st_mtime for path in files), default=None)
        except OSError:
            files = []
            newest = None
        sources.append(
            {
                "video_id": str(group.get("video_id") or ""),
                "expected_count": int(group.get("expected_count") or 0),
                "observed_count": len(files),
                "newest_file_mtime": newest,
            }
        )
    return {
        "checked_at": _stamp(),
        "expected_total": sum(item["expected_count"] for item in sources),
        "observed_total": sum(item["observed_count"] for item in sources),
        "sources": sources,
    }


def _verified_short_clip_event_numbers(run_root: Path) -> set[int]:
    """Exclude only short events whose receipts prove their rendered files were deleted."""
    plan = _read_json(run_root / "source_import_plan.json") or {}
    excluded: set[int] = set()
    for source in plan.get("sources") or []:
        if not isinstance(source, dict):
            continue
        video_id = str(source.get("video_id") or "")
        try:
            threshold = float(source.get("short_slice_threshold_seconds") or 15)
        except (TypeError, ValueError):
            continue
        planned: dict[int, float] = {}
        for item in source.get("short_slice_events") or []:
            if not isinstance(item, dict):
                continue
            try:
                number = int(item.get("event_number") or 0)
                duration = float(item.get("edl_duration_seconds"))
            except (TypeError, ValueError):
                continue
            if number > 0 and 0 <= duration < threshold:
                planned[number] = duration
        if not video_id or not planned:
            continue
        cleanup = _read_json(run_root / "short_clip_cleanup" / f"{video_id}.json") or {}
        if cleanup.get("status") != "completed":
            continue
        deleted: set[int] = set()
        for clip in cleanup.get("clips") or []:
            if not isinstance(clip, dict) or clip.get("state") != "deleted" or not clip.get("deleted_at"):
                continue
            try:
                number = int(clip.get("event_number") or 0)
                duration = float(clip.get("edl_duration_seconds"))
            except (TypeError, ValueError):
                continue
            filename = str(clip.get("file_name") or "")
            if (
                number in planned
                and duration == planned[number]
                and filename.startswith(f"V1-{number:04d}_")
                and f"[{video_id}]" in filename
            ):
                deleted.add(number)
        if planned.keys() <= deleted:
            excluded.update(planned)
    return excluded


def _media_tool_path(tool: str, env_name: str, fallback: Path) -> str | None:
    configured = os.environ.get(env_name)
    if configured:
        return configured
    discovered = shutil.which(tool)
    if discovered:
        return discovered
    return str(fallback) if fallback.is_file() else None


def _ffprobe_rendered_mp4(path: Path) -> bool | None:
    """Check that an MP4 has readable audio and video stream headers."""
    executable = os.environ.get("FFPROBE_PATH") or shutil.which("ffprobe")
    if not executable:
        executable = str(FFPROBE_FALLBACK) if FFPROBE_FALLBACK.is_file() else None
    if not executable:
        return None
    try:
        result = subprocess.run(
            [
                executable,
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type",
                "-of",
                "json",
                str(path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=45,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return False
    try:
        payload = json.loads(result.stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return False
    stream_types = {
        str(item.get("codec_type") or "")
        for item in payload.get("streams", [])
        if isinstance(item, dict)
    }
    return {"video", "audio"}.issubset(stream_types)


def _decode_validate_rendered_mp4(path: Path) -> bool | None:
    """Fully decode an existing output only while recovering a failed Resolve render.

    None means a required verifier was unavailable or timed out, so recovery
    must leave the existing output untouched until it can be checked.
    """
    ffprobe = _media_tool_path("ffprobe", "FFPROBE_PATH", FFPROBE_FALLBACK)
    ffmpeg = _media_tool_path("ffmpeg", "FFMPEG_PATH", FFMPEG_FALLBACK)
    if not ffprobe or not ffmpeg:
        return None
    try:
        probe = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,codec_name,width,height:format=duration,size",
                "-of",
                "json",
                str(path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=45,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if probe.returncode != 0:
        return False
    try:
        payload = json.loads(probe.stdout.decode("utf-8", errors="replace"))
    except (AttributeError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(payload, dict):
        return False
    raw_streams = payload.get("streams")
    format_info = payload.get("format")
    if not isinstance(raw_streams, list) or not isinstance(format_info, dict):
        return False
    streams = [item for item in raw_streams if isinstance(item, dict)]
    video_streams = [item for item in streams if item.get("codec_type") == "video"]
    audio_streams = [item for item in streams if item.get("codec_type") == "audio"]
    try:
        format_duration = float(format_info.get("duration"))
        video_width = int(video_streams[0].get("width") or 0)
        video_height = int(video_streams[0].get("height") or 0)
    except (IndexError, TypeError, ValueError):
        return False
    if (
        not audio_streams
        or not video_streams
        or not math.isfinite(format_duration)
        or format_duration <= 0
        or not video_streams[0].get("codec_name")
        or not audio_streams[0].get("codec_name")
        or video_width <= 0
        or video_height <= 0
    ):
        return False

    try:
        decoded = subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-err_detect",
                "explode",
                "-i",
                str(path),
                "-map",
                "0:v:0",
                "-map",
                "0:a",
                "-progress",
                "pipe:1",
                "-stats_period",
                "0.1",
                "-f",
                "null",
                "-",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=RENDERED_MP4_DECODE_TIMEOUT_SECONDS,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if decoded.returncode != 0:
        return False
    progress: dict[str, str] = {}
    for line in decoded.stdout.decode("utf-8", errors="replace").splitlines():
        key, separator, value = line.partition("=")
        if separator:
            progress[key.strip()] = value.strip()
    try:
        decoded_frames = int(progress.get("frame") or 0)
        decoded_duration = int(progress.get("out_time_us") or 0) / 1_000_000
    except ValueError:
        decoded_frames = 0
        decoded_duration = 0.0
    duration_tolerance = max(1.0, format_duration * 0.01)
    return (
        decoded_frames > 0
        and progress.get("progress") == "end"
        and decoded_duration > 0
        and abs(decoded_duration - format_duration) <= duration_tolerance
    )


def _resolve_application_alive() -> bool | None:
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
    return b"RESOLVE.EXE" in completed.stdout.upper()


def _connect_resolve_project(
    dvr: Any,
    expected_project_name: str,
    *,
    recovery_run_root: Path | None = None,
) -> tuple[Any, Any, Any]:
    install_root = Path(os.environ.get("RESOLVE_INSTALL_ROOT") or r"G:\DaVinci Resolve")
    executable = Path(os.environ.get("RESOLVE_EXECUTABLE") or install_root / "Resolve.exe")
    if _resolve_application_alive() is False:
        if not executable.is_file():
            raise FileNotFoundError(f"Resolve executable is missing: {executable}")
        subprocess.Popen([str(executable)], cwd=str(install_root))
    connect_deadline = time.monotonic() + 30.0
    last_connect_error = ""
    resolve = None
    manager = None
    connect_attempts = 0
    while time.monotonic() < connect_deadline:
        connect_attempts += 1
        try:
            resolve = dvr.scriptapp("Resolve")
            manager = resolve.GetProjectManager() if resolve is not None else None
            if resolve is not None and manager is not None:
                break
            last_connect_error = (
                "Resolve scripting API returned no app connection"
                if resolve is None
                else "Resolve project manager is unavailable"
            )
        except Exception as exc:  # noqa: BLE001 - reconnect to transient local scripting API startup failures.
            last_connect_error = f"{type(exc).__name__}: {exc}"
        time.sleep(min(1.0, max(0.0, connect_deadline - time.monotonic())))
    if resolve is None or manager is None:
        raise RuntimeError(
            "Resolve scripting API did not become available within "
            f"30s after {connect_attempts} attempts: {last_connect_error}"
        )
    project = manager.GetCurrentProject()
    if project is None:
        if not expected_project_name:
            raise RuntimeError("Resolve is open but no project is loaded and the run has no saved project name")
        project = manager.LoadProject(expected_project_name)
    if project is None:
        raise RuntimeError(f"Resolve could not open saved project {expected_project_name!r}")
    actual_name = str(project.GetName() or "")
    if expected_project_name and actual_name != expected_project_name:
        timeline_count = getattr(project, "GetTimelineCount", None)
        pool = project.GetMediaPool()
        root_folder = pool.GetRootFolder() if pool else None
        root_clip_list = getattr(root_folder, "GetClipList", None) if root_folder else None
        root_folder_list = getattr(root_folder, "GetSubFolderList", None) if root_folder else None
        is_empty_project = (
            callable(timeline_count)
            and int(timeline_count() or 0) == 0
            and callable(root_clip_list)
            and not (root_clip_list() or [])
            and callable(root_folder_list)
            and not (root_folder_list() or [])
        )
        if not is_empty_project:
            raise RuntimeError(
                f"Resolve is open on project {actual_name!r}; saved Timeline SOP checkpoint belongs to "
                f"{expected_project_name!r}, and the current project contains user data so it was left untouched"
            )
        if recovery_run_root:
            _append_run_recovery_log(
                recovery_run_root,
                {
                    "event": "empty_resolve_project_replaced_with_saved_timeline_project",
                    "previous_project": actual_name,
                    "target_project": expected_project_name,
                    "verified_empty": True,
                },
            )
        project = manager.LoadProject(expected_project_name)
        if project is None or str(project.GetName() or "") != expected_project_name:
            raise RuntimeError(f"Resolve failed to load saved Timeline SOP project {expected_project_name!r}")
    return resolve, manager, project


def _plan_interrupted_render_ranges(
    timeline_items: list[dict[str, Any]],
    source_groups: list[dict[str, Any]],
    *,
    render_output_root: Path,
    imported_video_ids: set[str],
    excluded_event_numbers: set[int] | None = None,
    probe_output: Any = _ffprobe_rendered_mp4,
) -> dict[str, Any]:
    """Keep verified clips and return only missing/corrupt, not-yet-imported event ranges."""
    root = render_output_root.resolve()
    groups = {str(item.get("video_id") or ""): item for item in source_groups if isinstance(item, dict)}
    if not timeline_items or not groups:
        raise ValueError("Recovery requires the exact saved timeline items and source groups")
    missing: list[dict[str, Any]] = []
    invalid_paths: list[Path] = []
    valid_paths: list[Path] = []
    excluded = excluded_event_numbers or set()

    for event_number, item in enumerate(timeline_items, start=1):
        if event_number in excluded:
            continue
        video_id = str(item.get("video_id") or "")
        group = groups.get(video_id)
        if not video_id or group is None:
            raise ValueError(f"Timeline event {event_number} has no matching saved source group")
        # The live Resolve API can return a shortened clip name even when the
        # ALE/EDL source group and rendered filename retain the full Source Name.
        # Build recovery paths from the saved EDL-backed group metadata first.
        raw_source_name = str(group.get("source_name") or item.get("source_name") or "").strip()
        source_path = Path(raw_source_name)
        # Saved source groups store an already-extensionless Source Name. Do
        # not run Path.stem on that value again: titles often contain periods
        # before hashtags (for example "song. #vtuber"), and a second stem
        # pass silently truncates everything after that period.
        source_name = (
            source_path.stem
            if source_path.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".flv"}
            else source_path.name
        )
        if not source_name:
            raise ValueError(f"Timeline event {event_number} has no source name")
        target_dir = Path(str(group.get("target_dir") or "")).resolve()
        if target_dir.parent != root:
            raise ValueError(f"Saved Source Name directory escapes the render root: {target_dir}")
        expected_path = target_dir / f"V1-{event_number:04d}_{source_name}.mp4"
        if video_id in imported_video_ids:
            if not expected_path.is_file() or expected_path.stat().st_size <= 0:
                raise RuntimeError(
                    f"Source {video_id} already has an import receipt; refusing to replace or render its missing clip {expected_path}"
                )
            valid_paths.append(expected_path)
            continue
        if expected_path.exists():
            valid = probe_output(expected_path)
            if valid is None:
                raise RuntimeError(
                    f"Required render validation was unavailable; existing render was left untouched: {expected_path}"
                )
            if valid:
                valid_paths.append(expected_path)
                continue
            invalid_paths.append(expected_path)
        same_index = sorted(target_dir.glob(f"V1-{event_number:04d}_*.mp4")) if target_dir.is_dir() else []
        unexpected = [path for path in same_index if path.resolve() != expected_path.resolve()]
        if unexpected:
            raise RuntimeError(
                f"Conflicting numbered output exists for event {event_number}; no output was changed: "
                + ", ".join(str(path) for path in unexpected)
            )
        missing.append(
            {
                **item,
                "event_number": event_number,
                "video_id": video_id,
                "source_name": source_name,
                "output_path": str(expected_path),
            }
        )

    ranges: list[dict[str, Any]] = []
    for event in missing:
        if (
            ranges
            and event["event_number"] == ranges[-1]["end_index"] + 1
            and event["video_id"] == ranges[-1]["video_id"]
        ):
            current = ranges[-1]
            current["end_index"] = event["event_number"]
            current["last_item"] = event
            current["output_paths"].append(event["output_path"])
        else:
            ranges.append(
                {
                    "start_index": event["event_number"],
                    "end_index": event["event_number"],
                    "video_id": event["video_id"],
                    "source_name": event["source_name"],
                    "first_item": event,
                    "last_item": event,
                    "output_paths": [event["output_path"]],
                }
            )
    return {
        "valid_outputs": [str(path) for path in valid_paths],
        "invalid_outputs": [str(path) for path in invalid_paths],
        "missing_outputs": [str(item["output_path"]) for item in missing],
        "ranges": ranges,
    }


def _observe_existing(state_path: Path, render_output_root: Path) -> int:
    """Reconnect to recorded Resolve job IDs and observe them without queueing or changing jobs."""
    repo_root = Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from scripts.resolve_timeline_sop_worker import _verify_render_output_files

    state = _read_json(state_path)
    if not state or not isinstance(state.get("jobs"), list) or not state["jobs"]:
        raise ValueError(f"No recorded Resolve jobs are available to observe: {state_path}")
    batch_id = str(state.get("batch_id") or "")
    active: list[tuple[dict[str, Any], Path, dict[str, Any], str]] = []
    for item in state["jobs"]:
        if not isinstance(item, dict):
            continue
        run_root = Path(str(item.get("run_root") or "")).resolve()
        receipt_path = run_root / "resolve_render_state.json"
        receipt = _read_json(receipt_path)
        job_id = str(item.get("job_id") or "")
        if (
            not receipt
            or not job_id
            or str(receipt.get("batch_id") or "") != batch_id
            or str(receipt.get("render_job_id") or "") != job_id
        ):
            raise RuntimeError(f"Recorded Resolve job identity does not match its run receipt: {receipt_path}")
        # A timed_out receipt means observation stopped, not that the Resolve
        # job stopped. Reconnect before ever considering a new render.
        if receipt.get("render_state") in {"completed", "failed"}:
            continue
        active.append((item, receipt_path, receipt, job_id))
    if not active:
        _event(state_path, timeline_number=None, state="already_terminal", detail="all recorded Resolve jobs have terminal receipts")
        return 0

    resolve_install_root = Path(os.environ.get("RESOLVE_INSTALL_ROOT") or r"G:\DaVinci Resolve")
    resolve_modules = Path(
        os.environ.get("RESOLVE_SCRIPT_API")
        or resolve_install_root / "ResolvePython" / "lib" / "modules"
    )
    if not resolve_modules.is_dir():
        raise FileNotFoundError(f"Resolve scripting module directory not found: {resolve_modules}")
    sys.path.insert(0, str(resolve_modules))
    import DaVinciResolveScript as dvr

    resolve = dvr.scriptapp("Resolve")
    manager = resolve.GetProjectManager() if resolve else None
    project = manager.GetCurrentProject() if manager else None
    if not resolve or not project:
        raise RuntimeError("Resolve is not running with an open project; existing jobs were not changed")
    expected_projects = {str(receipt.get("project_name") or "") for _, _, receipt, _ in active}
    current_project = str(project.GetName() or "")
    if expected_projects != {current_project}:
        raise RuntimeError(
            f"Resolve is open on project {current_project!r}, expected {sorted(expected_projects)!r}; existing jobs were not changed"
        )

    now = _stamp()
    state.update(
        state="observing_existing_render",
        recovery_observer_started_at=now,
        recovery_observer_pid=os.getpid(),
        recovered_from_error=state.get("error"),
        updated_at=now,
    )
    _write_json(state_path, state)
    _event(
        state_path,
        timeline_number=None,
        state="observer_started",
        detail=f"reattached to {len(active)} recorded Resolve job(s); no render was added, restarted, or cancelled",
    )

    deadline = time.monotonic() + RENDER_TIMEOUT_SECONDS
    remaining = {job_id for _, _, _, job_id in active}
    last_report = time.monotonic()
    while remaining and time.monotonic() < deadline:
        for item, receipt_path, receipt, job_id in active:
            if job_id not in remaining:
                continue
            project, status, reattached = _read_observed_render_status(
                project, job_id, dvr=dvr, project_name=current_project
            )
            if reattached:
                _event(state_path, timeline_number=int(item["timeline_number"]), state="reattached", detail=f"same job {job_id}; no render restarted")
            _clear_stale_observer_errors(receipt)
            receipt["render_job_status"] = status
            receipt["render_progress"] = status.get("CompletionPercentage")
            jobs = receipt.get("render_jobs") or []
            if jobs and isinstance(jobs[0], dict):
                jobs[0]["status"] = status
            progress = _render_output_progress(receipt)
            receipt["render_output_progress"] = progress
            receipt["updated_at"] = _stamp()
            status_name = str(status.get("JobStatus") or "").lower()
            _mark_render_started_from_observed_status(receipt, status_name)
            if status_name in {"complete", "completed", "render complete"}:
                sources_receipt = _read_json(Path(str(item["run_root"])) / "timeline_sources.json") or {}
                started_epoch = float(receipt.get("render_batch_started_epoch") or receipt.get("render_started_epoch") or 0)
                audit = _verify_render_output_files(
                    render_output_root,
                    sources_receipt.get("sources") or [],
                    started_epoch,
                )
                receipt["render_output_audit"] = audit
                receipt["render_finished_at"] = _stamp()
                if audit["status"] == "passed":
                    receipt.update(render_state="completed", terminal="completed", render_final_status=status)
                    event_state = "completed"
                else:
                    receipt.update(
                        render_state="failed",
                        terminal="partial",
                        render_final_status=status,
                        render_output_error="Rendered files do not match Source Name folders and ALE/EDL counts",
                    )
                    event_state = "partial"
                remaining.remove(job_id)
            elif status_name in {"failed", "cancelled", "canceled"}:
                receipt.update(
                    render_state="failed",
                    terminal="partial",
                    render_final_status=status,
                    render_error=f"Resolve render job reached terminal state {status.get('JobStatus')!r}",
                    render_finished_at=_stamp(),
                )
                remaining.remove(job_id)
                event_state = "failed"
            else:
                receipt["render_state"] = _render_state_from_observed_status(
                    status_name,
                    str(receipt.get("render_state") or "running"),
                )
                event_state = "progress"
            _write_json(receipt_path, receipt)
            if event_state != "progress":
                _event(
                    state_path,
                    timeline_number=int(item["timeline_number"]),
                    state=event_state,
                    detail=f"job={job_id}; status={status.get('JobStatus')}; output_files={progress['observed_total']}/{progress['expected_total']}; audit={receipt.get('render_output_audit', {}).get('status', 'pending')}",
                )

        if time.monotonic() - last_report >= 30 and remaining:
            last_report = time.monotonic()
            summaries = []
            for item, _, receipt, job_id in active:
                if job_id not in remaining:
                    continue
                status = receipt.get("render_job_status") or {}
                progress = receipt.get("render_output_progress") or {}
                summaries.append(
                    f"Timeline {item['timeline_number']}={status.get('JobStatus')} {status.get('CompletionPercentage')}%; "
                    f"files={progress.get('observed_total')}/{progress.get('expected_total')}"
                )
            _event(state_path, timeline_number=None, state="progress", detail="; ".join(summaries))
        if remaining:
            time.sleep(POLL_SECONDS)

    if remaining:
        state.update(
            state="timed_out",
            error="Resolve observation timed out; existing jobs were not cancelled",
            updated_at=_stamp(),
        )
        _write_json(state_path, state)
        _event(state_path, timeline_number=None, state="timed_out", detail="recorded Resolve jobs remain untouched")
        return 3

    complete = all(receipt.get("render_state") == "completed" for _, _, receipt, _ in active)
    state.update(
        state="completed" if complete else "partial",
        updated_at=_stamp(),
        finished_at=_stamp(),
    )
    if not complete:
        state["error"] = "At least one observed Resolve job ended without a passing Source Name output audit"
    _write_json(state_path, state)
    _event(state_path, timeline_number=None, state=state["state"], detail=f"observed_jobs={len(active)}")
    return 0 if complete else 3


def _event(state_path: Path, *, timeline_number: int | None, state: str, detail: str) -> None:
    timestamp = _stamp()
    record = {
        "timestamp": timestamp,
        "lane": "resolve_queue",
        "timeline_number": timeline_number,
        "state": state,
        "detail": detail,
    }
    log_path = state_path.parent / "resolve_batch_queue_events.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
    suffix = f" Timeline {timeline_number}" if timeline_number is not None else ""
    print(f"[{timestamp}]{suffix} [resolve_queue] {state} | {detail}", flush=True)


def _can_recover_as_one_full_timeline_job(
    recovery_plan: dict[str, Any],
    *,
    imported_video_ids: set[str],
    excluded_event_numbers: set[int],
) -> bool:
    """Use a full timeline job only when there are no valid or corrupt outputs to preserve."""
    return (
        bool(recovery_plan.get("missing_outputs"))
        and not recovery_plan.get("valid_outputs")
        and not recovery_plan.get("invalid_outputs")
        and not imported_video_ids
        and not excluded_event_numbers
    )


def _run(plan_path: Path, render_output_root: Path, state_path: Path) -> int:
    repo_root = Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from scripts.resolve_timeline_sop_worker import (
        _find_timeline_by_number,
        _job_values,
        _render_settings_for_timeline,
        _resolve_sources,
        _timeline_source_items,
        _verify_render_job,
        _verify_render_output_files,
    )

    plan = _read_json(plan_path)
    if not plan or not isinstance(plan.get("timelines"), list) or not plan["timelines"]:
        raise ValueError(f"Invalid or empty Resolve batch plan: {plan_path}")
    entries = plan["timelines"]
    state: dict[str, Any] = {
        "schema": "timeline-resolve-queue/v1",
        "batch_id": plan.get("batch_id"),
        "state": "preparing",
        "started_at": _stamp(),
        "updated_at": _stamp(),
        "worker_pid": os.getpid(),
        "jobs": [],
    }
    _write_json(state_path, state)
    _event(state_path, timeline_number=None, state="preparing", detail=f"timelines={len(entries)}")
    run_states: dict[int, tuple[Path, dict[str, Any]]] = {}
    previous_render_states: dict[int, dict[str, Any]] = {}
    for entry in entries:
        number = int(entry["timeline_number"])
        run_root = Path(str(entry["run_root"])).resolve()
        run_root.mkdir(parents=True, exist_ok=True)
        render_state_path = run_root / "resolve_render_state.json"
        previous_render_state = _read_json(render_state_path) or {}
        previous_render_states[number] = previous_render_state
        timeline_state: dict[str, Any] = {
            **previous_render_state,
            "timeline_number": number,
            "timeline_name": f"Timeline {number}",
            "started_at": _stamp(),
            "updated_at": _stamp(),
            "export_state": "starting",
            "render_state": "starting",
            "terminal": "running",
            "batch_id": state.get("batch_id"),
            "render_attempt": int(previous_render_state.get("render_attempt") or 0) + 1,
            "previous_render_state": previous_render_state.get("render_state") or "none",
        }
        run_states[number] = (render_state_path, timeline_state)
        _write_json(render_state_path, timeline_state)
    added_job_ids: list[str] = []
    started = False
    resolve = None
    project = None
    previous_timeline = None
    previous_page = None
    previous_timecode = ""
    try:
        resolve_install_root = Path(os.environ.get("RESOLVE_INSTALL_ROOT") or r"G:\DaVinci Resolve")
        resolve_modules = Path(
            os.environ.get("RESOLVE_SCRIPT_API")
            or resolve_install_root / "ResolvePython" / "lib" / "modules"
        )
        if not resolve_modules.is_dir():
            raise FileNotFoundError(f"Resolve scripting module directory not found: {resolve_modules}")
        sys.path.insert(0, str(resolve_modules))
        import DaVinciResolveScript as dvr

        expected_projects = {
            str((previous_render_states.get(int(entry["timeline_number"])) or {}).get("project_name") or "")
            for entry in entries
        }
        expected_projects.discard("")
        if len(expected_projects) > 1:
            raise RuntimeError(f"Recovery batch does not resolve to exactly one saved project: {sorted(expected_projects)}")
        resolve, manager, project = _connect_resolve_project(
            dvr,
            next(iter(expected_projects)) if expected_projects else "",
            recovery_run_root=Path(str(entries[0]["run_root"])) if expected_projects else None,
        )
        if project.IsRenderingInProgress():
            raise RuntimeError("Resolve already has an active render; batch jobs were not added")
        if "4500" not in (project.GetRenderPresetList() or []):
            raise RuntimeError("The Resolve render preset '4500' is unavailable")

        previous_timeline = project.GetCurrentTimeline()
        previous_page = resolve.GetCurrentPage()
        if previous_timeline:
            try:
                previous_timecode = str(previous_timeline.GetCurrentTimecode() or "")
            except Exception:  # noqa: BLE001
                previous_timecode = ""

        source_output_owners: dict[str, int] = {}
        queued: list[dict[str, Any]] = []
        recovery_plans: dict[int, dict[str, Any]] = {}
        for entry in entries:
            number = int(entry["timeline_number"])
            _event(state_path, timeline_number=number, state="exporting", detail="matching project timeline and exporting ALE/EDL")
            run_root = Path(str(entry["run_root"])).resolve()
            render_state_path, timeline_state = run_states[number]
            ready_path = run_root / "resolve_export_ready.json"

            timeline, match = _find_timeline_by_number(project, number)
            name = str(timeline.GetName() or "")
            ale_path = run_root / f"Timeline {number}.ale"
            edl_path = run_root / f"Timeline {number}.edl"
            prior = previous_render_states.get(number) or {}
            prior_ready = _read_json(ready_path) or {}
            expected_timeline_uid = str(prior.get("timeline_unique_id") or prior_ready.get("timeline_unique_id") or "")
            actual_timeline_uid = str(timeline.GetUniqueId() or "")
            if expected_timeline_uid and actual_timeline_uid != expected_timeline_uid:
                raise RuntimeError(
                    f"Timeline {number} identity changed: Resolve={actual_timeline_uid!r}; checkpoint={expected_timeline_uid!r}"
                )
            exports_present = all(path.is_file() and path.stat().st_size > 0 for path in (ale_path, edl_path))
            exports_reused = False
            sources: list[dict[str, Any]] = []
            if (
                exports_present
                and int(prior_ready.get("timeline_number") or 0) == number
                and int(prior_ready.get("source_count") or 0) > 0
            ):
                try:
                    sources = _resolve_sources(run_root)
                    exports_reused = len(sources) == int(prior_ready["source_count"])
                except Exception as exc:  # noqa: BLE001 - preserve the failed export and rebuild from Resolve.
                    _append_run_recovery_log(
                        run_root,
                        {
                            "event": "saved_ale_edl_recovery_required",
                            "timeline_number": number,
                            "error": f"{type(exc).__name__}: {exc}"[:1200],
                        },
                    )
            if not exports_reused:
                if ale_path.exists() or edl_path.exists():
                    archive_dir = run_root / "logs" / "resolve_export_attempts" / _stamp().replace(":", "-")
                    archive_dir.mkdir(parents=True, exist_ok=True)
                    for path in (ale_path, edl_path):
                        if path.exists():
                            path.replace(archive_dir / path.name)
                    _append_run_recovery_log(
                        run_root,
                        {
                            "event": "incomplete_ale_edl_archived_before_retry",
                            "timeline_number": number,
                            "archived_to": str(archive_dir),
                            "prior_render_state": prior.get("render_state") or "none",
                        },
                    )
                ale_type = getattr(resolve, "EXPORT_ALE", None)
                edl_type = getattr(resolve, "EXPORT_EDL", None)
                none_type = getattr(resolve, "EXPORT_NONE", None)
                if ale_type is None or edl_type is None or none_type is None:
                    raise RuntimeError("Resolve ALE/EDL export constants are unavailable")
                for path, export_type in ((ale_path, ale_type), (edl_path, edl_type)):
                    if not timeline.Export(str(path), export_type, none_type) or not path.is_file() or path.stat().st_size == 0:
                        raise RuntimeError(f"Resolve did not produce a complete export: {path.name}")
                sources = _resolve_sources(run_root)
            elif prior.get("render_state") in {"failed", "timed_out"}:
                _append_run_recovery_log(
                    run_root,
                    {
                        "event": "existing_ale_edl_reused_for_render_retry",
                        "timeline_number": number,
                        "source_count": len(sources),
                        "prior_render_state": prior.get("render_state"),
                    },
                )
            _write_json(
                run_root / "timeline_sources.json",
                {
                    "timeline_number": number,
                    "project_name": str(project.GetName()),
                    "timeline_unique_id": str(timeline.GetUniqueId()),
                    "exports": [
                        {"path": str(ale_path), "bytes": ale_path.stat().st_size},
                        {"path": str(edl_path), "bytes": edl_path.stat().st_size},
                    ],
                    "sources": sources,
                },
            )
            ready_payload = {
                "timestamp": _stamp(),
                "timeline_number": number,
                "timeline_name": name,
                "project_name": str(project.GetName()),
                "timeline_unique_id": str(timeline.GetUniqueId()),
                **match,
                "ale_path": str(ale_path),
                "edl_path": str(edl_path),
                "source_count": len(sources),
                "event_count": sum(int(item["expected_count"]) for item in sources),
            }
            _write_json(ready_path, ready_payload)
            _event(
                state_path,
                timeline_number=number,
                state="export_reused" if exports_reused else "exported",
                detail=f"sources={len(sources)} events={sum(int(item['expected_count']) for item in sources)}",
            )

            if not project.SetCurrentTimeline(timeline):
                raise RuntimeError(f"Could not select {name}")
            items = _timeline_source_items(timeline, sources)
            first = items[0]
            first_item = first["item"]
            first_frame = int(first["start_frame"])
            mark_out = int(timeline.GetEndFrame()) - 1
            if mark_out < first_frame:
                raise RuntimeError(f"Timeline end frame {mark_out} precedes its first source frame {first_frame}")
            fps = max(1, int(round(float(timeline.GetSetting("timelineFrameRate")))))
            timecode = f"{first_frame // (fps * 3600):02d}:{(first_frame // (fps * 60)) % 60:02d}:{(first_frame // fps) % 60:02d}:{first_frame % fps:02d}"
            if not timeline.SetCurrentTimecode(timecode):
                raise RuntimeError(f"Could not move the playhead to the first clip of {name}")
            media_pool = project.GetMediaPool()
            media = first_item.GetMediaPoolItem()
            if not media_pool or not media or not media_pool.SetSelectedClip(media):
                raise RuntimeError("Could not select the first timeline source clip in the media pool")
            if not resolve.OpenPage("deliver"):
                raise RuntimeError("Could not open Resolve Deliver page")
            if not project.SetCurrentRenderMode(0) or not project.LoadRenderPreset("4500") or project.GetCurrentRenderMode() != 0:
                raise RuntimeError("Resolve did not apply preset 4500 in Individual Clips mode")

            root = render_output_root.expanduser().resolve()
            root.mkdir(parents=True, exist_ok=True)
            target_template, settings = _render_settings_for_timeline(root, first_frame, mark_out)
            directories: list[str] = []
            groups: list[dict[str, Any]] = []
            for source in sources:
                source_name = Path(str(source.get("source_name") or "")).stem
                output_dir = (root / source_name).resolve()
                if not source_name or output_dir.parent != root:
                    raise RuntimeError(f"Invalid Source Name output folder: {output_dir}")
                owner = source_output_owners.get(str(output_dir).casefold())
                if owner is not None:
                    raise RuntimeError(
                        f"Timelines {owner} and {number} resolve to the same Source Name output folder: {output_dir}"
                    )
                source_output_owners[str(output_dir).casefold()] = number
                existing_files = sorted(path for path in output_dir.glob("V1-*.mp4") if path.is_file()) if output_dir.is_dir() else []
                if existing_files:
                    previous = previous_render_states.get(number) or {}
                    previous_groups = {
                        str(group.get("video_id") or ""): str(group.get("target_dir") or "")
                        for group in previous.get("render_source_groups") or []
                        if isinstance(group, dict)
                    }
                    video_id = str(source.get("video_id") or "")
                    import_receipt = run_root / "biliup_imports" / f"{video_id}.json"
                    if (
                        previous.get("render_state") not in {"failed", "timed_out"}
                        or Path(previous_groups.get(video_id) or "").resolve() != output_dir
                    ):
                        raise RuntimeError(
                            f"Source output folder already contains V1 media and is not safe to retry: {output_dir} "
                            f"({len(existing_files)} files); prior_state={previous.get('render_state')}; "
                            f"import_receipt={import_receipt.exists()}"
                        )
                    if import_receipt.is_file():
                        receipt = _read_json(import_receipt) or {}
                        if receipt.get("status") not in {"completed", "completed_all_parts_excluded"}:
                            raise RuntimeError(
                                f"A source has an unfinished Biliup import receipt; output recovery will preserve it: {import_receipt}"
                            )
                directories.append(str(output_dir))
                groups.append(
                    {
                        "video_id": str(source.get("video_id") or ""),
                        "source_name": source_name,
                        "target_dir": str(output_dir),
                        "expected_count": int(source.get("expected_count") or 0),
                    }
                )

            timeline_state.update(
                project_name=str(project.GetName()),
                timeline_unique_id=str(timeline.GetUniqueId()),
                timeline_match=match,
                render_output_root=str(root),
                render_target_dir_template=str(target_template),
                render_source_directories=directories,
                render_source_groups=groups,
                render_mark_in=first_frame,
                render_mark_out=mark_out,
                render_jobs=[],
                export_state="completed",
            )
            _write_json(render_state_path, timeline_state)

            previous_state = previous_render_states.get(number) or {}
            if previous_state.get("render_state") in {"failed", "timed_out"}:
                import_plan = _read_json(run_root / "source_import_plan.json") or {}
                excluded_events = {
                    int(item.get("event_number") or 0)
                    for source in import_plan.get("sources") or []
                    if isinstance(source, dict)
                    for item in source.get("short_slice_events") or []
                    if isinstance(item, dict) and int(item.get("event_number") or 0) > 0
                }
                imported_video_ids: set[str] = set()
                import_receipt_dir = run_root / "biliup_imports"
                if import_receipt_dir.is_dir():
                    for receipt_path in import_receipt_dir.glob("*.json"):
                        receipt = _read_json(receipt_path) or {}
                        if receipt.get("status") in {"completed", "completed_all_parts_excluded"}:
                            imported_video_ids.add(str(receipt.get("video_id") or receipt_path.stem))
                recovery_plan = _plan_interrupted_render_ranges(
                    items,
                    groups,
                    render_output_root=root,
                    imported_video_ids=imported_video_ids,
                    excluded_event_numbers=excluded_events,
                    probe_output=_decode_validate_rendered_mp4,
                )
                for invalid_path_raw in recovery_plan["invalid_outputs"]:
                    invalid_path = Path(invalid_path_raw).resolve()
                    source_group = next(
                        (group for group in groups if Path(str(group["target_dir"])).resolve() == invalid_path.parent),
                        None,
                    )
                    if source_group is None:
                        raise RuntimeError(f"Corrupt output is outside its saved Source Name folder: {invalid_path}")
                    suffix = _stamp().replace(":", "-").replace("+", "-")
                    archive_root = Path(root.anchor) / "_timeline_sop_recovery_archive"
                    archive_dir = archive_root / run_root.name / str(source_group["video_id"])
                    archive_dir.mkdir(parents=True, exist_ok=True)
                    archive_path = archive_dir / invalid_path.name
                    if archive_path.exists():
                        archive_path = archive_dir / f"{invalid_path.stem}.corrupt-{suffix}{invalid_path.suffix}"
                    _append_run_recovery_log(
                        run_root,
                        {
                            "event": "corrupt_render_output_archive_pending",
                            "timeline_number": number,
                            "path": str(invalid_path),
                            "archive_path": str(archive_path),
                            "video_id": source_group["video_id"],
                        },
                    )
                    invalid_path.replace(archive_path)
                    _append_run_recovery_log(
                        run_root,
                        {
                            "event": "corrupt_render_output_archived",
                            "timeline_number": number,
                            "path": str(invalid_path),
                            "archive_path": str(archive_path),
                        },
                    )
                _append_run_recovery_log(
                    run_root,
                    {
                        "event": "partial_render_recovery_plan",
                        "timeline_number": number,
                        "attempt": timeline_state.get("render_attempt"),
                        "valid_outputs": len(recovery_plan["valid_outputs"]),
                        "corrupt_outputs": len(recovery_plan["invalid_outputs"]),
                        "missing_outputs": len(recovery_plan["missing_outputs"]),
                        "excluded_short_event_numbers": sorted(excluded_events),
                        "already_imported_video_ids": sorted(imported_video_ids),
                        "ranges": [
                            {
                                "start_index": item["start_index"],
                                "end_index": item["end_index"],
                                "video_id": item["video_id"],
                            }
                            for item in recovery_plan["ranges"]
                        ],
                    },
                )
                if not recovery_plan["ranges"]:
                    audit = {"status": "passed", **recovery_plan}
                    timeline_state.update(
                        render_state="completed",
                        terminal="completed",
                        render_output_audit=audit,
                        render_finished_at=_stamp(),
                        render_recovery="existing outputs verified; no additional Resolve job required",
                    )
                    _write_json(render_state_path, timeline_state)
                    _event(state_path, timeline_number=number, state="completed", detail="verified existing clips; no recovery render required")
                    continue

                if _can_recover_as_one_full_timeline_job(
                    recovery_plan,
                    imported_video_ids=imported_video_ids,
                    excluded_event_numbers=excluded_events,
                ):
                    recovery_archive_root = root.parent / f"_{run_root.name}_full_timeline_recovery"
                    archived_outputs: list[dict[str, Any]] = []
                    for output_path_raw in recovery_plan["valid_outputs"]:
                        output_path = Path(str(output_path_raw)).resolve()
                        source_group = next(
                            (group for group in groups if Path(str(group["target_dir"])).resolve() == output_path.parent),
                            None,
                        )
                        if source_group is None:
                            raise RuntimeError(f"Verified recovery output is outside its run-owned source folder: {output_path}")
                        archive_dir = recovery_archive_root / str(source_group["video_id"])
                        archive_dir.mkdir(parents=True, exist_ok=True)
                        archive_path = archive_dir / output_path.name
                        if archive_path.exists():
                            raise RuntimeError(f"Full-timeline recovery archive destination already exists: {archive_path}")
                        size_bytes = output_path.stat().st_size
                        output_path.replace(archive_path)
                        archived_outputs.append(
                            {
                                "source": str(output_path),
                                "archive": str(archive_path),
                                "bytes": size_bytes,
                            }
                        )
                    expected_output_paths = sorted(
                        set(recovery_plan["valid_outputs"] + recovery_plan["missing_outputs"])
                    )
                    if archived_outputs:
                        archive_manifest_path = run_root / "logs" / f"full_timeline_recovery_archive_attempt{timeline_state.get('render_attempt')}.json"
                        _write_json(
                            archive_manifest_path,
                            {
                                "created_at": _stamp(),
                                "archive_root": str(recovery_archive_root),
                                "files": archived_outputs,
                                "file_count": len(archived_outputs),
                                "total_bytes": sum(int(item["bytes"]) for item in archived_outputs),
                            },
                        )
                        _append_run_recovery_log(
                            run_root,
                            {
                                "event": "unimported_partial_outputs_archived_for_full_timeline_retry",
                                "timeline_number": number,
                                "manifest": str(archive_manifest_path),
                                "archive_root": str(recovery_archive_root),
                                "files": len(archived_outputs),
                                "bytes": sum(int(item["bytes"]) for item in archived_outputs),
                            },
                        )
                    if not project.SetRenderSettings(settings):
                        raise RuntimeError(f"Resolve rejected full-timeline recovery settings for Timeline {number}")
                    job_id = project.AddRenderJob()
                    if not job_id:
                        raise RuntimeError(f"Resolve did not add one full-timeline recovery job for Timeline {number}")
                    job_id = str(job_id)
                    added_job_ids.append(job_id)
                    job = next(
                        (value for value in _job_values(project.GetRenderJobs()) if str(value.get("JobId") or "") == job_id),
                        None,
                    )
                    status = _get_render_job_status(project, job_id)
                    mismatches = _verify_render_job(
                        job,
                        status,
                        timeline_name=name,
                        source_names=[str(item.get("source_name") or "") for item in sources],
                        expected_target_dir=str(target_template),
                        acceptable_target_dirs=[str(root), str(root / Path(str(sources[0]["source_name"])).stem)],
                    )
                    if job and job.get("MarkIn") != first_frame:
                        mismatches.append("recovery MarkIn differs from the first timeline clip")
                    if job and job.get("MarkOut") != mark_out:
                        mismatches.append("recovery MarkOut does not cover the full timeline")
                    if mismatches:
                        if str(status.get("JobStatus") or "").lower() == "ready":
                            project.DeleteRenderJob(job_id)
                            added_job_ids.remove(job_id)
                        raise RuntimeError(
                            f"Timeline {number} full-timeline recovery readback mismatch: " + "; ".join(mismatches)
                        )
                    recovered_job = {
                        "job_id": job_id,
                        "video_ids": [str(item.get("video_id") or "") for item in sources],
                        "source_names": [Path(str(item.get("source_name") or "")).stem for item in sources],
                        "target_dir_template": str(target_template),
                        "mark_in": first_frame,
                        "mark_out": mark_out,
                        "range_start_index": 1,
                        "range_end_index": len(items),
                        "expected_output_paths": expected_output_paths,
                        "readback": job,
                        "status": status,
                    }
                    recovered_jobs = [recovered_job]
                    queued.append(
                        {
                            "timeline_number": number,
                            "run_root": str(run_root),
                            "job_id": job_id,
                            "render_job_index": 0,
                            "recovery": True,
                            "expected_output_paths": expected_output_paths,
                        }
                    )
                    recovery_plans[number] = {
                        "items": items,
                        "groups": groups,
                        "imported_video_ids": imported_video_ids,
                        "excluded_event_numbers": excluded_events,
                    }
                    timeline_state.update(
                        render_state="queued",
                        render_job_id=job_id,
                        render_job_ids=[job_id],
                        render_error=None,
                        render_target_directory=str(target_template),
                        render_settings_applied=settings,
                        render_job_readback=job,
                        render_jobs=recovered_jobs,
                        render_recovery_plan={
                            "valid_outputs": [],
                            "invalid_outputs": [],
                            "missing_outputs": expected_output_paths,
                            "mode": "one_full_timeline_individual_clips_job",
                        },
                    )
                    _write_json(render_state_path, timeline_state)
                    state.update(jobs=queued, updated_at=_stamp())
                    _write_json(state_path, state)
                    _event(
                        state_path,
                        timeline_number=number,
                        state="recovery_queued",
                        detail=f"jobs=1; mode=full-timeline Individual Clips; outputs={len(recovery_plan['missing_outputs'])}",
                    )
                    continue

                recovered_jobs: list[dict[str, Any]] = []
                for range_index, missing_range in enumerate(recovery_plan["ranges"]):
                    first_missing = missing_range["first_item"]
                    last_missing = missing_range["last_item"]
                    range_start = int(first_missing["start_frame"])
                    range_end = int(last_missing["end_frame"]) - 1
                    if range_end < range_start:
                        raise RuntimeError(f"Recovery range has invalid Resolve marks: {range_start}:{range_end}")
                    hours = range_start // (fps * 3600)
                    minutes = (range_start // (fps * 60)) % 60
                    seconds = (range_start // fps) % 60
                    frames = range_start % fps
                    range_timecode = f"{hours:02d}:{minutes:02d}:{seconds:02d}:{frames:02d}"
                    if not timeline.SetCurrentTimecode(range_timecode):
                        raise RuntimeError(f"Could not move the playhead to recovery clip {missing_range['start_index']}")
                    media = first_missing["item"].GetMediaPoolItem()
                    if not media_pool.SetSelectedClip(media):
                        raise RuntimeError(f"Could not select recovery source for event {missing_range['start_index']}")
                    range_target, range_settings = _render_settings_for_timeline(root, range_start, range_end)
                    if not project.SetRenderSettings(range_settings):
                        raise RuntimeError(f"Resolve rejected recovery range {missing_range['start_index']}-{missing_range['end_index']}")
                    job_id = project.AddRenderJob()
                    if not job_id:
                        raise RuntimeError(f"Resolve did not add recovery range {missing_range['start_index']}-{missing_range['end_index']}")
                    job_id = str(job_id)
                    added_job_ids.append(job_id)
                    job = next(
                        (value for value in _job_values(project.GetRenderJobs()) if str(value.get("JobId") or "") == job_id),
                        None,
                    )
                    status = _get_render_job_status(project, job_id)
                    source_name = str(missing_range["source_name"])
                    mismatches = _verify_render_job(
                        job,
                        status,
                        timeline_name=name,
                        source_names=[source_name],
                        expected_target_dir=str(range_target),
                        acceptable_target_dirs=[str(root), str(root / source_name)],
                    )
                    if job and job.get("MarkIn") != range_start:
                        mismatches.append("recovery MarkIn differs from the first missing clip")
                    if job and job.get("MarkOut") != range_end:
                        mismatches.append("recovery MarkOut differs from the last missing clip")
                    if mismatches:
                        if str(status.get("JobStatus") or "").lower() == "ready":
                            project.DeleteRenderJob(job_id)
                            added_job_ids.remove(job_id)
                        raise RuntimeError(
                            f"Timeline {number} recovery range {missing_range['start_index']}-{missing_range['end_index']} readback mismatch: "
                            + "; ".join(mismatches)
                        )
                    job_index = len(recovered_jobs)
                    recovered_jobs.append(
                        {
                            "job_id": job_id,
                            "video_ids": [missing_range["video_id"]],
                            "source_names": [source_name],
                            "target_dir_template": str(range_target),
                            "mark_in": range_start,
                            "mark_out": range_end,
                            "range_start_index": missing_range["start_index"],
                            "range_end_index": missing_range["end_index"],
                            "expected_output_paths": missing_range["output_paths"],
                            "readback": job,
                            "status": status,
                        }
                    )
                    queued.append(
                        {
                            "timeline_number": number,
                            "run_root": str(run_root),
                            "job_id": job_id,
                            "render_job_index": job_index,
                            "recovery": True,
                            "expected_output_paths": missing_range["output_paths"],
                        }
                    )
                recovery_plans[number] = {
                    "items": items,
                    "groups": groups,
                    "imported_video_ids": imported_video_ids,
                    "excluded_event_numbers": excluded_events,
                }
                timeline_state.update(
                    render_state="queued",
                    render_job_id=recovered_jobs[0]["job_id"],
                    render_job_ids=[item["job_id"] for item in recovered_jobs],
                    render_error=None,
                    render_target_directory=str(target_template),
                    render_jobs=recovered_jobs,
                    render_recovery_plan={
                        "valid_outputs": len(recovery_plan["valid_outputs"]),
                        "invalid_outputs": recovery_plan["invalid_outputs"],
                        "missing_outputs": recovery_plan["missing_outputs"],
                    },
                )
                _write_json(render_state_path, timeline_state)
                state.update(jobs=queued, updated_at=_stamp())
                _write_json(state_path, state)
                _event(
                    state_path,
                    timeline_number=number,
                    state="recovery_queued",
                    detail=f"jobs={len(recovered_jobs)}; ranges="
                    + ",".join(f"{item['range_start_index']}-{item['range_end_index']}" for item in recovered_jobs),
                )
                continue

            if not project.SetRenderSettings(settings):
                raise RuntimeError(f"Resolve rejected Source Name output template {target_template}")
            job_id = project.AddRenderJob()
            if not job_id:
                raise RuntimeError(f"Resolve did not add the full-timeline job for {name}")
            job_id = str(job_id)
            added_job_ids.append(job_id)
            job = next((value for value in _job_values(project.GetRenderJobs()) if str(value.get("JobId") or "") == job_id), None)
            status = _get_render_job_status(project, job_id)
            mismatches = _verify_render_job(
                job,
                status,
                timeline_name=name,
                source_names=[str(item.get("source_name") or "") for item in sources],
                expected_target_dir=str(target_template),
                acceptable_target_dirs=[str(root), str(root / Path(str(sources[0]["source_name"])).stem)],
            )
            if job and job.get("MarkIn") != first_frame:
                mismatches.append("MarkIn differs from the timeline's earliest source clip")
            if job and job.get("MarkOut") != mark_out:
                mismatches.append("MarkOut does not cover the full timeline")
            if job and job.get("FormatWidth") != int(timeline.GetSetting("timelineResolutionWidth")):
                mismatches.append("render width differs from timeline resolution")
            if job and job.get("FormatHeight") != int(timeline.GetSetting("timelineResolutionHeight")):
                mismatches.append("render height differs from timeline resolution")
            if mismatches:
                if str(status.get("JobStatus") or "").lower() == "ready":
                    project.DeleteRenderJob(job_id)
                    added_job_ids.remove(job_id)
                raise RuntimeError(f"Timeline {number} render readback mismatch: " + "; ".join(mismatches))
            timeline_state.update(
                render_state="queued",
                render_job_id=job_id,
                render_job_ids=[job_id],
                render_error=None,
                render_target_directory=str(target_template),
                render_settings_applied=settings,
                render_job_readback=job,
                render_job_status=status,
                render_jobs=[
                    {
                        "job_id": job_id,
                        "video_ids": [str(item.get("video_id") or "") for item in sources],
                        "source_names": [Path(str(item.get("source_name") or "")).stem for item in sources],
                        "target_dir_template": str(target_template),
                        "mark_in": first_frame,
                        "mark_out": mark_out,
                        "readback": job,
                        "status": status,
                    }
                ],
            )
            _write_json(render_state_path, timeline_state)
            queued.append({"timeline_number": number, "run_root": str(run_root), "job_id": job_id})
            state.update(jobs=queued, updated_at=_stamp())
            _write_json(state_path, state)
            _event(state_path, timeline_number=number, state="queued", detail=f"job={job_id}; queue_depth={len(queued)}")

        if not queued:
            completed = all(value[1].get("render_state") == "completed" for value in run_states.values())
            state.update(
                state="completed" if completed else "partial",
                updated_at=_stamp(),
                finished_at=_stamp(),
            )
            _write_json(state_path, state)
            _event(state_path, timeline_number=None, state=state["state"], detail="no Resolve jobs were needed")
            return 0 if completed else 3

        job_ids = [str(item["job_id"]) for item in queued]
        if not project.StartRendering(job_ids):
            statuses = {job_id: _get_render_job_status(project, job_id) for job_id in job_ids}
            changed = any(
                str(value.get("JobStatus") or "").lower()
                not in {"ready", "queued", "pending"}
                for value in statuses.values()
            )
            if not changed:
                for job_id in list(added_job_ids):
                    status = _get_render_job_status(project, job_id)
                    if str(status.get("JobStatus") or "").lower() == "ready":
                        project.DeleteRenderJob(job_id)
                added_job_ids.clear()
                raise RuntimeError(f"Resolve refused to start the verified batch queue; statuses={statuses}")
            _event(state_path, timeline_number=None, state="start_readback", detail=f"StartRendering returned false; observed statuses={statuses}")
        started = True
        started_at = _stamp()
        started_epoch = time.time()
        state.update(state="running", started_rendering_at=started_at, updated_at=started_at, jobs=queued)
        _write_json(state_path, state)
        _event(state_path, timeline_number=None, state="running", detail=f"Resolve accepted {len(job_ids)} verified jobs in one queue")
        for number, (render_state_path, timeline_state) in run_states.items():
            timeline_state.update(
                render_state="queued",
                render_queue_started_at=started_at,
                render_batch_started_epoch=started_epoch,
                updated_at=started_at,
            )
            _write_json(render_state_path, timeline_state)

        deadline = time.monotonic() + RENDER_TIMEOUT_SECONDS
        remaining = set(range(len(queued)))
        last_progress_report = time.monotonic()
        while remaining and time.monotonic() < deadline:
            for index in list(remaining):
                item = queued[index]
                number = int(item["timeline_number"])
                job_id = str(item["job_id"])
                render_state_path, timeline_state = run_states[number]
                project, status, reattached = _read_observed_render_status(
                    project, job_id, dvr=dvr, project_name=str(timeline_state.get("project_name") or "")
                )
                if reattached:
                    _event(state_path, timeline_number=number, state="reattached", detail=f"same job {job_id}; no render restarted")
                status_name = str(status.get("JobStatus") or "")
                render_job_index = int(item.get("render_job_index") or 0)
                timeline_state["render_jobs"][render_job_index]["status"] = status
                summary = _timeline_job_status(timeline_state["render_jobs"])
                timeline_state["render_job_status"] = summary
                timeline_state["render_progress"] = summary.get("CompletionPercentage")
                output_progress = _render_output_progress(timeline_state)
                timeline_state["render_output_progress"] = output_progress
                if status_name.lower() in {"complete", "completed", "render complete"}:
                    timeline_state.setdefault("render_started_at", started_at)
                    timeline_state.setdefault("render_started_epoch", started_epoch)
                    expected_outputs = [Path(str(value)) for value in item.get("expected_output_paths") or []]
                    if expected_outputs:
                        output_checks = []
                        for output_path in expected_outputs:
                            valid = _ffprobe_rendered_mp4(output_path) if output_path.is_file() else False
                            output_checks.append({"path": str(output_path), "status": "passed" if valid is True else "failed" if valid is False else "unverified"})
                        job_output_passed = bool(output_checks) and all(check["status"] == "passed" for check in output_checks)
                        timeline_state["render_jobs"][render_job_index]["output_audit"] = {
                            "status": "passed" if job_output_passed else "failed",
                            "files": output_checks,
                        }
                    else:
                        job_output_passed = True
                    remaining.remove(index)
                    pending_for_timeline = any(
                        pending_index in remaining
                        and int(queued[pending_index].get("timeline_number") or 0) == number
                        for pending_index in remaining
                    )
                    if not job_output_passed:
                        timeline_state.update(
                            render_state="failed",
                            terminal="partial",
                            render_final_status=status,
                            render_output_error="One or more recovered output files did not pass ffprobe",
                            render_finished_at=_stamp(),
                        )
                    elif not pending_for_timeline:
                        if number in recovery_plans:
                            current_plan = recovery_plans[number]
                            final_plan = _plan_interrupted_render_ranges(
                                current_plan["items"],
                                current_plan["groups"],
                                render_output_root=render_output_root,
                                imported_video_ids=current_plan["imported_video_ids"],
                                excluded_event_numbers=current_plan["excluded_event_numbers"],
                                probe_output=_ffprobe_rendered_mp4,
                            )
                            output_audit = {
                                "status": "passed" if not final_plan["ranges"] and not final_plan["invalid_outputs"] else "failed",
                                **final_plan,
                            }
                        else:
                            run_root = Path(item["run_root"])
                            source_receipt = _read_json(run_root / "timeline_sources.json") or {}
                            excluded_short_events = _verified_short_clip_event_numbers(run_root)
                            output_audit = _verify_render_output_files(
                                render_output_root,
                                source_receipt.get("sources") or [],
                                started_epoch,
                                excluded_event_numbers=excluded_short_events,
                            )
                            output_audit["excluded_short_clip_events"] = sorted(excluded_short_events)
                        timeline_state["render_output_audit"] = output_audit
                        timeline_state["render_finished_at"] = _stamp()
                        if output_audit["status"] == "passed":
                            timeline_state.update(render_state="completed", terminal="completed", render_final_status=status, render_error=None)
                        else:
                            timeline_state.update(
                                render_state="failed",
                                terminal="partial",
                                render_final_status=status,
                                render_output_error="Required rendered files remain missing or invalid after recovery",
                            )
                    else:
                        timeline_state["render_state"] = "running"
                    _write_json(render_state_path, timeline_state)
                    _event(
                        state_path,
                        timeline_number=number,
                        state=timeline_state["render_state"],
                        detail=f"job={job_id}; pending_for_timeline={pending_for_timeline}; "
                        f"output_audit={timeline_state.get('render_output_audit', {}).get('status', 'pending')}",
                    )
                elif status_name.lower() in {"failed", "cancelled", "canceled"}:
                    timeline_state.update(
                        render_state="failed",
                        terminal="partial",
                        render_final_status=status,
                        render_error=f"Resolve render job reached terminal state {status_name!r}",
                        render_finished_at=_stamp(),
                    )
                    _write_json(render_state_path, timeline_state)
                    _event(state_path, timeline_number=number, state="failed", detail=f"job={job_id}; status={status_name}")
                    remaining.remove(index)
                else:
                    normalized_status = status_name.lower().replace("_", " ")
                    is_running = "render" in normalized_status or "progress" in normalized_status
                    if is_running:
                        timeline_state["render_state"] = "running"
                        if not timeline_state.get("render_started_at"):
                            timeline_state["render_started_at"] = _stamp()
                            timeline_state["render_started_epoch"] = time.time()
                    _write_json(render_state_path, timeline_state)
            state["jobs"] = queued
            state["updated_at"] = _stamp()
            _write_json(state_path, state)
            if time.monotonic() - last_progress_report >= 30 and remaining:
                last_progress_report = time.monotonic()
                summaries = []
                for index in sorted(remaining):
                    item = queued[index]
                    status = _get_render_job_status(project, str(item["job_id"]))
                    output_progress = _render_output_progress(run_states[int(item["timeline_number"])][1])
                    summaries.append(
                        f"Timeline {item['timeline_number']}={status.get('JobStatus')} {status.get('CompletionPercentage')}%; "
                        f"files={output_progress['observed_total']}/{output_progress['expected_total']}"
                    )
                _event(state_path, timeline_number=None, state="progress", detail="; ".join(summaries))
            if remaining:
                time.sleep(POLL_SECONDS)

        if remaining:
            for index in remaining:
                item = queued[index]
                render_state_path, timeline_state = run_states[int(item["timeline_number"])]
                timeline_state.update(
                    render_state="timed_out",
                    terminal="partial",
                    render_timeout_seconds=RENDER_TIMEOUT_SECONDS,
                    render_error="Resolve queue observation timed out; no render job was cancelled",
                )
                _write_json(render_state_path, timeline_state)
            state.update(state="timed_out", error="Resolve queue observation timed out; jobs were not cancelled")
            _write_json(state_path, state)
            _event(state_path, timeline_number=None, state="timed_out", detail="jobs remain in Resolve; none were cancelled")
            return 3
        state.update(state="completed" if all(value[1].get("render_state") == "completed" for value in run_states.values()) else "partial")
        state["updated_at"] = _stamp()
        state["finished_at"] = state["updated_at"]
        _write_json(state_path, state)
        _event(state_path, timeline_number=None, state=state["state"], detail=f"jobs={len(queued)}")
        return 0 if state["state"] == "completed" else 3
    except Exception as exc:  # noqa: BLE001 - preserve queue ownership and per-timeline failures.
        error = f"{type(exc).__name__}: {exc}"
        resolve_alive = _resolve_application_alive()
        for render_state_path, timeline_state in run_states.values():
            if timeline_state.get("render_state") in {"starting", "queued", "running"}:
                timeline_state.update(
                    export_state=(
                        "completed"
                        if timeline_state.get("export_state") == "completed"
                        else "failed"
                    ),
                    render_state=("timed_out" if started and resolve_alive is not False else "failed"),
                    terminal="partial",
                    render_error=error,
                    updated_at=_stamp(),
                )
                _write_json(render_state_path, timeline_state)
        state.update(state="partial" if started else "failed", error=error, traceback=traceback.format_exc(), updated_at=_stamp())
        _write_json(state_path, state)
        _event(state_path, timeline_number=None, state=state["state"], detail=error)
        return 3
    finally:
        if not started and project is not None:
            for job_id in list(added_job_ids):
                try:
                    status = _get_render_job_status(project, job_id)
                    if str(status.get("JobStatus") or "").lower() == "ready":
                        project.DeleteRenderJob(job_id)
                except Exception:  # noqa: BLE001
                    pass
        if project is not None and previous_timeline is not None:
            try:
                project.SetCurrentTimeline(previous_timeline)
                if previous_timecode:
                    previous_timeline.SetCurrentTimecode(previous_timecode)
            except Exception:  # noqa: BLE001
                pass
        if resolve is not None and previous_page:
            try:
                resolve.OpenPage(previous_page)
            except Exception:  # noqa: BLE001
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Queue and render a batch of numbered Resolve timelines.")
    parser.add_argument("--batch-plan", type=Path)
    parser.add_argument("--render-output-root", type=Path, default=Path(r"E:\clip\a"))
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--observe-existing", action="store_true", help="observe recorded Resolve job IDs without starting or changing jobs")
    args = parser.parse_args(argv)
    if args.observe_existing:
        return _observe_existing(args.state, args.render_output_root)
    if not args.batch_plan:
        parser.error("--batch-plan is required unless --observe-existing is set")
    return _run(args.batch_plan, args.render_output_root, args.state)


if __name__ == "__main__":
    raise SystemExit(main())
