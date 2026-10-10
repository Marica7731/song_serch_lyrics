from __future__ import annotations

import json
import os
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from app.media.edl_source_ranges import build_original_video_ranges
from app.media.video_screenshots import extract_video_screenshots_for_range

DEFAULT_FFMPEG = Path(
    r"G:\ffmpeg-2025-09-08-git-45db6945e9-essentials_build\bin\ffmpeg.exe"
)


def _now_local() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def extract_direct_original_video_evidence(
    video_path: str | Path,
    output_root: str | Path,
    *,
    video_id: str,
    start_seconds: float,
    duration_seconds: float,
    time_source: str,
    interval_sec: int = 5,
    max_samples: int = 48,
) -> dict[str, Any]:
    """Capture an original-video range without requiring any ALE/EDL files."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", str(video_id)):
        raise ValueError("视频 ID 必须是完整 11 位 YouTube ID")
    start = float(start_seconds)
    duration = float(duration_seconds)
    if start < 0 or duration <= 0:
        raise ValueError("原视频起点必须非负，时长必须为正数")
    if interval_sec <= 0 or max_samples <= 0:
        raise ValueError("截图间隔和最大截图数必须为正数")
    basis = str(time_source).strip()
    if not basis:
        raise ValueError("必须记录绝对时间范围的来源依据")

    source = Path(video_path).expanduser().resolve()
    destination = Path(output_root).expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)
    manifest_path = destination / f"original_video_visual_evidence_direct_{video_id}.json"
    started_at = _now_local()
    record: dict[str, Any] = {
        "timeline": "direct_original_video_range",
        "video_id": video_id,
        "event_number": None,
        "source_video": str(source),
        "source_start_seconds": round(start, 6),
        "source_duration_seconds": round(duration, 6),
        "source_time_basis": basis,
        "started_at": started_at,
        "screenshot_paths": [],
        "status": "not_started",
    }
    print(
        f"[{started_at}] original-video-frames-start video_id={video_id} "
        f"time_basis={basis} source={source} start={start:.3f} duration={duration:.3f}",
        flush=True,
    )
    try:
        if not source.is_file():
            record["status"] = "original_video_missing"
        else:
            stat = source.stat()
            record["source_size_bytes"] = stat.st_size
            record["source_mtime_ns"] = stat.st_mtime_ns
            ffmpeg_name = shutil.which("ffmpeg")
            ffmpeg_path = Path(ffmpeg_name) if ffmpeg_name else DEFAULT_FFMPEG
            record["screenshot_paths"] = extract_video_screenshots_for_range(
                str(source),
                destination / video_id / "direct_original_video_range",
                start_seconds=start,
                duration_seconds=duration,
                interval_sec=interval_sec,
                max_samples=max_samples,
                name_prefix="direct",
                ffmpeg_path=str(ffmpeg_path),
            )
            record["status"] = "complete" if record["screenshot_paths"] else "no_screenshots"
    except Exception as exc:  # noqa: BLE001 - visual evidence must not gate other lanes.
        record["status"] = "visual_processing_failed"
        record["error"] = f"{type(exc).__name__}: {exc}"
    record["finished_at"] = _now_local()
    failed = int(record["status"] != "complete")
    manifest = {
        "schema_version": 1,
        "status": "complete_with_gaps" if failed else "complete",
        "started_at": started_at,
        "finished_at": record["finished_at"],
        "output_root": str(destination),
        "source_of_truth": "original video path and caller-provided absolute source range",
        "inputs": ["original video", "caller-provided absolute source range"],
        "excluded_inputs": ["audio slices", "rendered clips", "ASR manifests", "ASR quality states"],
        "sampling": {"interval_sec": int(interval_sec), "max_samples": int(max_samples)},
        "planned_events": 1,
        "completed_events": 1 - failed,
        "failed_events": failed,
        "events": [record],
    }
    _write_json(manifest_path, manifest)
    print(
        f"[{record['finished_at']}] original-video-frames-finished video_id={video_id} "
        f"status={record['status']} screenshots={len(record['screenshot_paths'])} manifest={manifest_path}",
        flush=True,
    )
    return manifest


def extract_edl_original_video_evidence(
    root: str | Path,
    output_root: str | Path,
    *,
    video_ids: list[str] | None = None,
    event_numbers: list[int] | None = None,
    interval_sec: int = 40,
    max_samples: int = 12,
) -> dict[str, Any]:
    """Capture frames from original video sources listed by ALE/EDL.

    This lane reads no audio slice, render output, ASR manifest, or ASR status.
    Event numbers only select EDL source ranges.
    """
    timeline_root = Path(root).expanduser().resolve()
    destination = Path(output_root).expanduser().resolve()
    selected_ids = {str(value).strip() for value in (video_ids or []) if str(value).strip()}
    selected_events = {int(value) for value in (event_numbers or [])}
    if not selected_ids:
        raise ValueError("至少指定一个完整 11 位 YouTube 视频 ID")
    if any(not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) for video_id in selected_ids):
        raise ValueError("视频 ID 必须是完整 11 位 YouTube ID")
    if interval_sec <= 0 or max_samples <= 0:
        raise ValueError("截图间隔和最大截图数必须为正数")
    plans = build_original_video_ranges(timeline_root, selected_ids, selected_events)
    if not plans:
        raise ValueError("没有匹配到请求的视频来源和时间线事件")
    ffmpeg_name = shutil.which("ffmpeg")
    ffmpeg_path = Path(ffmpeg_name) if ffmpeg_name else DEFAULT_FFMPEG

    destination.mkdir(parents=True, exist_ok=True)
    manifest_path = destination / "original_video_visual_evidence.json"
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "status": "running",
        "started_at": _now_local(),
        "timeline_root": str(timeline_root),
        "output_root": str(destination),
        "source_of_truth": "original video path and source time from ALE/EDL",
        "inputs": ["ALE", "EDL", "original video"],
        "excluded_inputs": ["audio slices", "rendered clips", "ASR manifests", "ASR quality states"],
        "sampling": {"interval_sec": int(interval_sec), "max_samples": int(max_samples)},
        "planned_events": len(plans),
        "completed_events": 0,
        "failed_events": 0,
        "events": [],
    }
    _write_json(manifest_path, manifest)

    for plan in plans:
        source = Path(plan.source).expanduser()
        if not source.is_absolute():
            source = (timeline_root / source).resolve()
        event_started = _now_local()
        event_root = destination / plan.video_id / plan.timeline_stem / f"event-{plan.event_number:04d}"
        record: dict[str, Any] = {
            "timeline": plan.timeline_stem,
            "video_id": plan.video_id,
            "event_number": plan.event_number,
            "source_video": str(source),
            "source_start_seconds": round(float(plan.start_seconds), 6),
            "source_duration_seconds": round(float(plan.duration_seconds), 6),
            "source_in_timecode": plan.source_in_timecode,
            "source_out_timecode": plan.source_out_timecode,
            "started_at": event_started,
            "screenshot_paths": [],
            "status": "not_started",
        }
        print(
            f"[{event_started}] original-video-frames-start video_id={plan.video_id} "
            f"timeline={plan.timeline_stem} event={plan.event_number:04d} source={source}",
            flush=True,
        )
        try:
            if not plan.source:
                record["status"] = "original_source_path_missing"
            elif not source.is_file():
                record["status"] = "original_video_missing"
            else:
                stat = source.stat()
                record["source_size_bytes"] = stat.st_size
                record["source_mtime_ns"] = stat.st_mtime_ns
                record["screenshot_paths"] = extract_video_screenshots_for_range(
                    str(source),
                    event_root,
                    start_seconds=plan.start_seconds,
                    duration_seconds=plan.duration_seconds,
                    interval_sec=interval_sec,
                    max_samples=max_samples,
                    name_prefix=f"{plan.timeline_stem}_event-{plan.event_number:04d}",
                    ffmpeg_path=str(ffmpeg_path),
                )
                record["status"] = "complete" if record["screenshot_paths"] else "no_screenshots"
        except Exception as exc:  # noqa: BLE001 - visual evidence must not gate ASR or upload.
            record["status"] = "visual_processing_failed"
            record["error"] = f"{type(exc).__name__}: {exc}"
        record["finished_at"] = _now_local()
        manifest["events"].append(record)
        if record["status"] == "complete":
            manifest["completed_events"] += 1
        else:
            manifest["failed_events"] += 1
        _write_json(manifest_path, manifest)
        print(
            f"[{record['finished_at']}] original-video-frames-finished video_id={plan.video_id} "
            f"timeline={plan.timeline_stem} event={plan.event_number:04d} status={record['status']} "
            f"screenshots={len(record['screenshot_paths'])} manifest={manifest_path}",
            flush=True,
        )

    manifest["status"] = (
        "complete_with_gaps"
        if manifest["failed_events"] or manifest["completed_events"] < manifest["planned_events"]
        else "complete"
    )
    manifest["finished_at"] = _now_local()
    _write_json(manifest_path, manifest)
    print(
        f"[{manifest['finished_at']}] original-video-frames-summary status={manifest['status']} "
        f"planned={manifest['planned_events']} completed={manifest['completed_events']} "
        f"failed={manifest['failed_events']} manifest={manifest_path}",
        flush=True,
    )
    return manifest
