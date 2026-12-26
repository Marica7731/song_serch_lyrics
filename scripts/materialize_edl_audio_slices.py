from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.songfind.comment_precheck import parse_ale_frame_rate, parse_edl_events


VIDEO_ID_RE = re.compile(r"\[(?P<id>[A-Za-z0-9_-]{11})\]")
DATE_RE = re.compile(r"\[(?P<date>\d{4}-\d{2}-\d{2})\]")
EVENT_VIDEO_ID_RE = re.compile(
    r"(?i)(?:^|[^A-Za-z0-9_-])V1-\d{4}_([A-Za-z0-9_-]{11})(?=[._])"
)
LEGACY_AUDIO_WORK_ROOT_RE = re.compile(
    r"audio_timeline\d+_gaps_\d{8}",
    re.IGNORECASE,
)
LEGACY_ASR_WORK_ROOT_RE = re.compile(
    r"asr_results_[A-Za-z0-9_-]+_\d{8}",
    re.IGNORECASE,
)
LEGACY_RETRY_WORK_ROOT_RE = re.compile(
    r"retry_[A-Za-z0-9_.-]+_\d{8}",
    re.IGNORECASE,
)
DEFAULT_FFMPEG = Path(
    r"G:\ffmpeg-2025-09-08-git-45db6945e9-essentials_build\bin\ffmpeg.exe"
)
MAX_DURATION_DRIFT_SECONDS = 0.1
SUPPORTED_AUDIO_FORMATS = {"wav", "flac", "mkv"}
TEMP_SLICE_SUFFIXES = {".wav", ".flac", ".mkv"}
CURRENT_SLICE_DIR_SUFFIX = "ASR音频切片"
LEGACY_SLICE_DIR_SUFFIX = "恢复切片"
SLICE_DIR_SUFFIXES = (CURRENT_SLICE_DIR_SUFFIX, LEGACY_SLICE_DIR_SUFFIX)


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


@dataclass(frozen=True)
class SlicePlan:
    event_number: int
    video_id: str
    source: str
    output: str
    src_in_timecode: str
    src_out_timecode: str
    start_seconds: float
    duration_seconds: float


class MaterializeError(RuntimeError):
    pass


class CorruptOutputError(MaterializeError):
    """An existing output is a truncated/empty leftover, not a valid slice.

    An interrupted ffmpeg run can leave a WAV that is large enough to pass the
    workspace resume guard (> 44 bytes) but has no decodable audio.  Such a
    file must be regenerated instead of failing the whole batch.
    """


class _SHFileOpStructW(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("wFunc", ctypes.c_uint),
        ("pFrom", ctypes.c_wchar_p),
        ("pTo", ctypes.c_wchar_p),
        ("fFlags", ctypes.c_ushort),
        ("fAnyOperationsAborted", ctypes.c_bool),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", ctypes.c_wchar_p),
    ]


def parse_ale_rows(path: Path) -> list[dict[str, str]]:
    lines = path.read_text(encoding="utf-8-sig", errors="strict").splitlines()
    header: list[str] | None = None
    rows: list[dict[str, str]] = []
    in_data = False
    for line in lines:
        if line.strip() == "Column":
            header = None
            continue
        if header is None and "\t" in line and "Name" in line.split("\t"):
            header = line.split("\t")
            continue
        if line.strip() == "Data":
            in_data = True
            continue
        if not in_data or not header or not line.strip():
            continue
        cells = line.split("\t")
        rows.append(
            {
                name: cells[index] if index < len(cells) else ""
                for index, name in enumerate(header)
            }
        )
    if not rows:
        raise MaterializeError(f"ALE 没有 Data 行: {path}")
    return rows


def timecode_to_seconds(timecode: str, fps: float) -> float:
    if fps <= 0:
        raise MaterializeError(f"无效 FPS: {fps}")
    parts = timecode.split(":")
    if len(parts) != 4:
        raise MaterializeError(f"无效时间码: {timecode}")
    hours, minutes, seconds, frames = (int(part) for part in parts)
    if frames < 0 or frames >= fps:
        raise MaterializeError(f"帧号超出 FPS: {timecode} @ {fps:g}")
    return hours * 3600 + minutes * 60 + seconds + frames / fps


def _video_id(text: str) -> str:
    match = VIDEO_ID_RE.search(text or "")
    return match.group("id") if match else ""


def _date(text: str) -> str:
    match = DATE_RE.search(text or "")
    return match.group("date") if match else "unknown-date"


def _local_source_fallback(root: Path, event_number: int, video_id: str) -> str:
    """Resolve Resolve audio-only ALE rows whose source path was omitted.

    Some timelines contain an A1-only row with an empty ``Source File Path``
    even though the extracted V1 event file is present under ``root``.  Only
    accept an unambiguous event-number/video-id match; never guess from a
    generic video filename.
    """
    suffixes = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4a", ".wav"}
    pattern = f"V1-{event_number:04d}*{video_id}*"
    candidates = sorted(
        path
        for path in root.rglob(pattern)
        if path.is_file() and path.suffix.lower() in suffixes
    )
    if len(candidates) == 1:
        return str(candidates[0])
    return ""


def _probe_input_duration(ffprobe: Path, source: Path) -> float:
    """Return a valid source duration; used for composite slices that are
    transcoded whole because their EDL carries no real clip source."""
    completed = subprocess.run(
        [
            str(ffprobe),
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            str(source),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        check=False,
    )
    if completed.returncode != 0:
        raise MaterializeError(
            f"ffprobe 源文件失败: {source}: "
            f"{completed.stderr.decode('utf-8', errors='replace').strip()}"
        )
    payload = json.loads(completed.stdout.decode("utf-8"))
    duration = float(payload.get("format", {}).get("duration") or 0.0)
    if duration <= 0:
        raise MaterializeError(f"源文件时长无效: {source}: {duration:.3f}")
    return duration


def build_slice_plan(
    root: Path,
    edl_path: Path,
    ale_path: Path,
    selected_video_ids: set[str],
    output_root: Path | None = None,
    audio_format: str = "wav",
    require_all_selected: bool = True,
    ffprobe: Path | None = None,
) -> list[SlicePlan]:
    audio_format = audio_format.lower().lstrip(".")
    if audio_format not in SUPPORTED_AUDIO_FORMATS:
        raise MaterializeError(
            f"不支持的音频格式: {audio_format}；可选: {', '.join(sorted(SUPPORTED_AUDIO_FORMATS))}"
        )
    events = parse_edl_events(edl_path)
    rows = parse_ale_rows(ale_path)
    fps = parse_ale_frame_rate(ale_path)
    if len(events) != len(rows):
        raise MaterializeError(
            f"ALE/EDL 行数不一致: EDL={len(events)} ALE={len(rows)}"
        )
    if fps <= 0:
        raise MaterializeError(f"ALE 缺少有效 FPS: {ale_path}")

    plan: list[SlicePlan] = []
    # 预扫描：同一视频的 ALE 可能个别行漏掉 Source File Path（其余行有），
    # 而同视频所有事件共用同一个原片源（G:\\VTUBER 录像）。先建
    # video_id -> 首个有效 source 映射让缺源行补齐；同时收集普通行的
    # src/rec 偏移（offset = 源内 - 时间轴，普通行恒定），供复合片段
    # （src==rec、src_in 被填成时间轴时间）按上下文推算源内位置。
    video_source_by_id: dict[str, str] = {}
    video_offsets: dict[str, list[float]] = {}
    for row, event in zip(rows, events, strict=True):
        video_id = _video_id(row.get("Name") or row.get("Display Name") or "")
        if not video_id:
            continue
        source = row.get("Source File Path") or row.get("UNC") or ""
        if source and video_id not in video_source_by_id:
            video_source_by_id[video_id] = source
        src_in = timecode_to_seconds(event["src_in_timecode"], fps)
        rec_sec = sum(
            int(part) * mult
            for part, mult in zip(event["rec_in"].split(":"), (3600, 60, 1))
        )
        if abs(src_in - rec_sec) > 1.0:
            video_offsets.setdefault(video_id, []).append(src_in - rec_sec)
    for event, row in zip(events, rows, strict=True):
        name = row.get("Name") or row.get("Display Name") or ""
        video_id = _video_id(name)
        if video_id not in selected_video_ids:
            continue
        source = row.get("Source File Path") or row.get("UNC") or ""
        start = timecode_to_seconds(event["src_in_timecode"], fps)
        end = timecode_to_seconds(event["src_out_timecode"], fps)
        if not source:
            # 本地无渲染切片也无关：音频切片始终从原片切，缺源行用同视频原片补齐。
            source = video_source_by_id.get(video_id, "")
        if source and ffprobe is not None:
            # 复合/合并片段（src==rec，src_in 是时间轴位置而非源内位置）用同视频
            # 普通行的 src/rec 恒定偏移换算回源内位置（offset=源内-时间轴，
            # 故源内 = src_in + offset）。
            offsets = video_offsets.get(video_id) or []
            rec_sec = sum(
                int(part) * mult
                for part, mult in zip(event["rec_in"].split(":"), (3600, 60, 1))
            )
            is_composite = abs(start - rec_sec) <= 1.0 or start == 0.0
            if offsets and is_composite:
                median_offset = sorted(offsets)[len(offsets) // 2]
                duration = end - start
                corrected_start = start + median_offset
                source_duration = _probe_input_duration(ffprobe, Path(source))
                if 0 <= corrected_start and corrected_start + duration <= source_duration:
                    start = corrected_start
                    end = corrected_start + duration
        if not source:
            raise MaterializeError(
                f"事件 {event['index']} ({video_id}) 缺少 Source File Path"
            )
        if end <= start:
            raise MaterializeError(
                f"事件 {event['index']} 起止时间无效: "
                f"{event['src_in_timecode']} -> {event['src_out_timecode']}"
            )
        output_dir = (output_root or root) / f"[{_date(name)}][{video_id}]{CURRENT_SLICE_DIR_SUFFIX}"
        output = output_dir / f"V1-{int(event['index']):04d}_{video_id}.{audio_format}"
        plan.append(
            SlicePlan(
                event_number=int(event["index"]),
                video_id=video_id,
                source=source,
                output=str(output),
                src_in_timecode=event["src_in_timecode"],
                src_out_timecode=event["src_out_timecode"],
                start_seconds=start,
                duration_seconds=end - start,
            )
        )

    missing = selected_video_ids - {item.video_id for item in plan}
    if missing and require_all_selected:
        raise MaterializeError(
            f"ALE/EDL 没有找到目标视频: {', '.join(sorted(missing))}"
        )
    return plan


def _resolve_ffmpeg(value: Path | None) -> Path:
    if value:
        candidate = value
    elif shutil.which("ffmpeg"):
        candidate = Path(shutil.which("ffmpeg") or "")
    else:
        candidate = DEFAULT_FFMPEG
    if not candidate.is_file():
        raise MaterializeError(f"找不到 ffmpeg: {candidate}")
    return candidate.resolve()


def _probe_output(ffprobe: Path, output: Path, expected_duration: float) -> dict[str, Any]:
    completed = subprocess.run(
        [
            str(ffprobe),
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type",
            "-of",
            "json",
            str(output),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        check=False,
    )
    if completed.returncode != 0:
        raise CorruptOutputError(
            f"ffprobe 失败: {output}: "
            f"{completed.stderr.decode('utf-8', errors='replace').strip()}"
        )
    payload = json.loads(completed.stdout.decode("utf-8"))
    stream_types = {
        stream.get("codec_type")
        for stream in payload.get("streams", [])
        if stream.get("codec_type")
    }
    if "audio" not in stream_types:
        raise CorruptOutputError(f"输出没有音频流: {output}")
    duration = float(payload.get("format", {}).get("duration") or 0.0)
    duration_error = duration - expected_duration
    if duration <= 0:
        raise CorruptOutputError(
            f"输出时长为空: {output}: actual={duration:.3f}, "
            f"expected={expected_duration:.3f}, error={duration_error:+.3f}"
        )
    if abs(duration_error) > MAX_DURATION_DRIFT_SECONDS:
        raise MaterializeError(
            f"输出时长异常: {output}: actual={duration:.3f}, "
            f"expected={expected_duration:.3f}, error={duration_error:+.3f}"
        )
    return {
        "bytes": output.stat().st_size,
        "actual_duration_seconds": duration,
        "duration_error_seconds": duration_error,
        "audio_only": "video" not in stream_types,
    }


def _create_slice(
    ffmpeg: Path,
    ffprobe: Path,
    item: SlicePlan,
    output: Path,
    overwrite: bool,
    timeout_seconds: int,
) -> dict[str, Any]:
    """Cut one audio slice with ffmpeg and verify it by probing."""
    command = [
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y" if overwrite else "-n",
        "-ss",
        f"{item.start_seconds:.6f}",
        "-i",
        str(Path(item.source)),
        "-t",
        f"{item.duration_seconds:.6f}",
        "-map",
        "0:a:0",
        "-vn",
    ]
    if output.suffix.lower() == ".wav":
        command.extend(["-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le"])
    elif output.suffix.lower() == ".flac":
        command.extend(["-ac", "1", "-ar", "16000", "-c:a", "flac"])
    else:
        command.extend(["-c:a", "copy", "-avoid_negative_ts", "make_zero"])
    command.append(str(output))
    completed = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout_seconds,
        check=False,
    )
    if completed.returncode != 0:
        raise MaterializeError(
            f"ffmpeg 事件 {item.event_number} 失败: "
            f"{completed.stderr.decode('utf-8', errors='replace').strip()}"
        )
    return _probe_output(ffprobe, output, item.duration_seconds)


def _write_manifest(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _plan_identity(item: SlicePlan) -> dict[str, Any]:
    source = Path(item.source).resolve()
    try:
        stat = source.stat()
        source_size = stat.st_size
        source_mtime_ns = stat.st_mtime_ns
    except OSError:
        source_size = -1
        source_mtime_ns = -1
    return {
        "event_number": item.event_number,
        "video_id": item.video_id,
        "source": str(source),
        "source_size": source_size,
        "source_mtime_ns": source_mtime_ns,
        "output": str(Path(item.output).resolve()),
        "src_in_timecode": item.src_in_timecode,
        "src_out_timecode": item.src_out_timecode,
        "start_seconds": round(item.start_seconds, 6),
        "duration_seconds": round(item.duration_seconds, 6),
    }


def _identity_fingerprint(identity: dict[str, Any]) -> str:
    encoded = json.dumps(
        identity,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def plan_item_fingerprint(item: SlicePlan) -> str:
    return _identity_fingerprint(_plan_identity(item))


def materialization_task_fingerprint(plan: list[SlicePlan]) -> str:
    identities = sorted(
        (_plan_identity(item) for item in plan),
        key=lambda item: (
            str(item["video_id"]),
            int(item["event_number"]),
            str(item["output"]),
        ),
    )
    return _identity_fingerprint({"schema_version": 2, "events": identities})


def _legacy_result_matches_plan(result: dict[str, Any], item: SlicePlan) -> bool:
    try:
        return (
            int(result.get("event_number") or 0) == item.event_number
            and str(result.get("video_id") or "") == item.video_id
            and Path(str(result.get("source") or "")).resolve() == Path(item.source).resolve()
            and Path(str(result.get("output") or "")).resolve() == Path(item.output).resolve()
            and abs(float(result.get("start_seconds")) - item.start_seconds) <= 1e-6
            and abs(float(result.get("duration_seconds")) - item.duration_seconds) <= 1e-6
        )
    except (OSError, TypeError, ValueError):
        return False


def _legacy_result_matches_migrated_output(
    result: dict[str, Any],
    item: SlicePlan,
    legacy_output: Path,
) -> bool:
    try:
        return (
            int(result.get("event_number") or 0) == item.event_number
            and str(result.get("video_id") or "") == item.video_id
            and Path(str(result.get("source") or "")).resolve() == Path(item.source).resolve()
            and Path(str(result.get("output") or "")).resolve() == legacy_output.resolve()
            and abs(float(result.get("start_seconds")) - item.start_seconds) <= 1e-6
            and abs(float(result.get("duration_seconds")) - item.duration_seconds) <= 1e-6
        )
    except (OSError, TypeError, ValueError):
        return False


def _send_to_recycle_bin(path: Path) -> None:
    if os.name != "nt":
        raise MaterializeError("回收站清理目前只支持 Windows")
    resolved = path.resolve()
    if not resolved.exists():
        return
    operation = _SHFileOpStructW()
    operation.wFunc = 3  # FO_DELETE
    operation.pFrom = str(resolved) + "\0\0"
    operation.fFlags = 0x0040 | 0x0010 | 0x0004 | 0x0400
    result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))
    if result != 0 or operation.fAnyOperationsAborted:
        raise MaterializeError(
            f"移入回收站失败: {resolved}: result={result} "
            f"aborted={operation.fAnyOperationsAborted}"
        )


def prepare_materialization_workspace(
    work_root: Path,
    plan: list[SlicePlan],
    manifest_path: Path,
) -> dict[str, Any]:
    """Recycle stale slice media while preserving exact, resumable outputs."""
    root = work_root.resolve()
    manifest = manifest_path.resolve()
    if root == root.parent or len(root.parts) < 3:
        raise MaterializeError(f"拒绝清理过宽的工作目录: {root}")
    expected_by_output = {
        Path(item.output).resolve(): item
        for item in plan
    }
    for output in expected_by_output:
        try:
            output.relative_to(root)
        except ValueError as exc:
            raise MaterializeError(
                f"计划输出不在工作目录内: {output} not under {root}"
            ) from exc

    previous_results: dict[Path, dict[str, Any]] = {}
    if manifest.is_file():
        try:
            previous = json.loads(manifest.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            previous = {}
        for result in previous.get("results", []) if isinstance(previous, dict) else []:
            if not isinstance(result, dict) or not result.get("output"):
                continue
            previous_results[Path(str(result["output"])).resolve()] = result

    report: dict[str, Any] = {
        "schema_version": 1,
        "work_root": str(root),
        "task_fingerprint": materialization_task_fingerprint(plan),
        "expected_outputs": len(expected_by_output),
        "resumable": [],
        "migrated": [],
        "recycled": [],
    }
    cleanup_report_path = root / "workspace_cleanup.json"
    root.mkdir(parents=True, exist_ok=True)

    # A previous release used the misleading suffix “恢复切片”.  Preserve an
    # exact current-task workspace by renaming the whole directory, including
    # partial WAVs and its SRT/prompt cache.  Only a directory whose video/date
    # maps to a current planned output is eligible; unrelated roots remain
    # subject to the normal recycle-bin policy.
    expected_dirs = sorted({output.parent for output in expected_by_output})
    for current_dir in expected_dirs:
        if current_dir.exists() or not current_dir.name.endswith(CURRENT_SLICE_DIR_SUFFIX):
            continue
        legacy_dir = current_dir.with_name(
            current_dir.name[: -len(CURRENT_SLICE_DIR_SUFFIX)] + LEGACY_SLICE_DIR_SUFFIX
        )
        if not legacy_dir.is_dir() or legacy_dir.is_symlink():
            continue
        expected_items = [
            (output, item)
            for output, item in expected_by_output.items()
            if output.parent == current_dir
        ]
        migration_pairs: list[tuple[Path, Path, dict[str, Any]]] = []
        has_current_artifact = (legacy_dir / "_lyrics_compare").is_dir()
        for output, item in expected_items:
            legacy_output = legacy_dir / output.name
            previous = previous_results.get(legacy_output.resolve())
            has_current_artifact = has_current_artifact or legacy_output.is_file()
            if (
                not legacy_output.is_file()
                or legacy_output.stat().st_size <= 44
                or previous is None
                or not _legacy_result_matches_migrated_output(previous, item, legacy_output)
            ):
                continue
            migration_pairs.append((legacy_output.resolve(), output, previous))
        if not has_current_artifact:
            continue
        legacy_dir.replace(current_dir)
        for legacy_output, output, previous in migration_pairs:
            previous_results[output] = previous
        report["migrated"].append(
            {
                "from": str(legacy_dir),
                "to": str(current_dir),
                "reason": "same_task_workspace",
                "verified_complete_slices": len(migration_pairs),
                "planned_slices": len(expected_items),
            }
        )
        _write_manifest(cleanup_report_path, report)

    slice_dirs = sorted(
        (
            path
            for path in root.iterdir()
            if path.is_dir() and path.name.endswith(SLICE_DIR_SUFFIXES)
        ),
        key=lambda path: path.name.casefold(),
    )
    for directory in slice_dirs:
        try:
            directory.relative_to(root)
        except ValueError as exc:
            raise MaterializeError(f"清理目标越界: {directory}") from exc
        expected_in_dir = {
            output
            for output in expected_by_output
            if output.parent == directory.resolve()
        }
        if not expected_in_dir:
            _send_to_recycle_bin(directory)
            report["recycled"].append(
                {"path": str(directory), "reason": "not_in_current_task"}
            )
            _write_manifest(cleanup_report_path, report)
            continue
        media_files = sorted(
            (
                path
                for path in directory.iterdir()
                if path.is_file() and path.suffix.lower() in TEMP_SLICE_SUFFIXES
            ),
            key=lambda path: path.name.casefold(),
        )
        for media in media_files:
            resolved_media = media.resolve()
            item = expected_by_output.get(resolved_media)
            if item is None:
                _send_to_recycle_bin(resolved_media)
                report["recycled"].append(
                    {"path": str(resolved_media), "reason": "not_in_current_task"}
                )
                _write_manifest(cleanup_report_path, report)
                continue
            previous = previous_results.get(resolved_media)
            matches = bool(
                previous
                and (
                    previous.get("item_fingerprint") == plan_item_fingerprint(item)
                    or (
                        not previous.get("item_fingerprint")
                        and _legacy_result_matches_plan(previous, item)
                    )
                )
            )
            if matches or resolved_media.is_file() and resolved_media.stat().st_size > 44:
                report["resumable"].append(str(resolved_media))
                continue
            _send_to_recycle_bin(resolved_media)
            report["recycled"].append(
                {"path": str(resolved_media), "reason": "fingerprint_mismatch"}
            )
            _write_manifest(cleanup_report_path, report)
    _write_manifest(cleanup_report_path, report)
    return report


def _legacy_workspace_name_kind(name: str) -> str:
    if LEGACY_AUDIO_WORK_ROOT_RE.fullmatch(name):
        return "legacy_audio_timeline"
    if LEGACY_ASR_WORK_ROOT_RE.fullmatch(name):
        return "legacy_asr_results"
    if LEGACY_RETRY_WORK_ROOT_RE.fullmatch(name):
        return "legacy_retry"
    return ""


def _legacy_workspace_has_generated_structure(directory: Path, kind: str) -> bool:
    """Require strong tool-owned markers before a legacy root may be recycled."""
    if directory.is_symlink():
        return False
    if kind == "legacy_audio_timeline":
        manifest = directory / "materialized_audio_slices.json"
        cleanup = directory / "workspace_cleanup.json"
        if (
            not manifest.is_file()
            or manifest.is_symlink()
            or not cleanup.is_file()
            or cleanup.is_symlink()
        ):
            return False
        try:
            payload = json.loads(manifest.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            return False
        return isinstance(payload, dict) and isinstance(payload.get("results"), list)
    if kind == "legacy_asr_results":
        return (
            (directory / "run.log").is_file()
            and not (directory / "run.log").is_symlink()
            and (directory / "srt").is_dir()
            and not (directory / "srt").is_symlink()
            and (directory / "_cache").is_dir()
            and not (directory / "_cache").is_symlink()
        )
    if kind == "legacy_retry":
        srt_root = directory / "srt"
        cache_root = directory / "_cache"
        if (
            not srt_root.is_dir()
            or srt_root.is_symlink()
            or not cache_root.is_dir()
            or cache_root.is_symlink()
        ):
            return False
        try:
            return any(srt_root.iterdir()) or any(cache_root.iterdir())
        except OSError:
            return False
    return False


def _legacy_workspace_video_ids(directory: Path) -> tuple[set[str], bool]:
    """Collect IDs conservatively; an incomplete scan must fail closed."""
    video_ids: set[str] = set()
    try:
        for path in directory.rglob("*"):
            if path.is_symlink():
                return video_ids, False
            name = path.name
            for match in VIDEO_ID_RE.finditer(name):
                video_ids.add(match.group("id"))
            for match in EVENT_VIDEO_ID_RE.finditer(name):
                video_ids.add(match.group(1))
            if path.name != "materialized_audio_slices.json" or not path.is_file():
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError):
                return video_ids, False
            if not isinstance(payload, dict):
                return video_ids, False
            for result in payload.get("results", []):
                if not isinstance(result, dict):
                    continue
                video_id = str(result.get("video_id", "")).strip()
                if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                    video_ids.add(video_id)
    except OSError:
        return video_ids, False
    return video_ids, True


def recycle_unrelated_audio_slice_directories(
    work_root: Path,
    current_video_ids: set[str],
) -> dict[str, Any]:
    """Recycle stale tool-owned roots while preserving current and unknown data."""
    root = work_root.resolve()
    if root == root.parent or len(root.parts) < 3:
        raise MaterializeError(f"拒绝清理过宽的工作目录: {root}")
    root.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {
        "schema_version": 1,
        "work_root": str(root),
        "current_video_ids": sorted(current_video_ids),
        "recycled": [],
        "kept": [],
        "legacy_recycled": [],
        "legacy_kept": [],
        "ignored": [],
    }
    report_path = root / "workspace_batch_prune.json"
    for directory in sorted(root.iterdir(), key=lambda path: path.name.casefold()):
        if not directory.is_dir():
            continue
        if directory.name.endswith(SLICE_DIR_SUFFIXES):
            match = VIDEO_ID_RE.search(directory.name)
            video_id = match.group("id") if match else ""
            if video_id and video_id in current_video_ids:
                report["kept"].append(str(directory.resolve()))
                continue
            _send_to_recycle_bin(directory)
            report["recycled"].append(
                {
                    "path": str(directory),
                    "video_id": video_id,
                    "reason": "video_not_in_current_batch",
                }
            )
            _write_manifest(report_path, report)
            continue

        legacy_kind = _legacy_workspace_name_kind(directory.name)
        if not legacy_kind:
            continue
        if not _legacy_workspace_has_generated_structure(directory, legacy_kind):
            report["ignored"].append(
                {
                    "path": str(directory.resolve()),
                    "kind": legacy_kind,
                    "reason": "ownership_not_verified",
                }
            )
            _write_manifest(report_path, report)
            continue
        legacy_video_ids, scan_complete = _legacy_workspace_video_ids(directory)
        if not scan_complete:
            report["ignored"].append(
                {
                    "path": str(directory.resolve()),
                    "kind": legacy_kind,
                    "reason": "artifact_scan_incomplete",
                }
            )
            _write_manifest(report_path, report)
            continue
        current_casefold = {item.casefold() for item in current_video_ids}
        overlapping = sorted(
            item
            for item in legacy_video_ids
            if item.casefold() in current_casefold
        )
        if overlapping:
            report["legacy_kept"].append(
                {
                    "path": str(directory.resolve()),
                    "kind": legacy_kind,
                    "video_ids": sorted(legacy_video_ids),
                    "reason": "contains_current_video_id",
                }
            )
            _write_manifest(report_path, report)
            continue
        recycled_item = {
            "path": str(directory.resolve()),
            "kind": legacy_kind,
            "video_ids": sorted(legacy_video_ids),
            "reason": "verified_legacy_artifact_outside_current_batch",
        }
        _send_to_recycle_bin(directory)
        report["recycled"].append(recycled_item)
        report["legacy_recycled"].append(recycled_item)
        _write_manifest(report_path, report)
    _write_manifest(report_path, report)
    return report


def recycle_unrelated_recovery_directories(
    work_root: Path,
    current_video_ids: set[str],
) -> dict[str, Any]:
    """Compatibility alias for callers from releases that used the old name."""
    return recycle_unrelated_audio_slice_directories(work_root, current_video_ids)


def materialize(
    plan: list[SlicePlan],
    ffmpeg: Path,
    manifest_path: Path,
    timeout_seconds: int,
    overwrite: bool,
) -> dict[str, Any]:
    ffprobe = ffmpeg.with_name("ffprobe.exe" if ffmpeg.suffix.lower() == ".exe" else "ffprobe")
    if not ffprobe.is_file():
        raise MaterializeError(f"找不到 ffprobe: {ffprobe}")

    results: list[dict[str, Any]] = []
    report: dict[str, Any] = {
        "schema_version": 2,
        "status": "running",
        "ffmpeg": str(ffmpeg),
        "ffprobe": str(ffprobe),
        "planned": len(plan),
        "task_fingerprint": materialization_task_fingerprint(plan),
        "results": results,
    }
    _write_manifest(manifest_path, report)

    for position, item in enumerate(plan, start=1):
        source = Path(item.source)
        output = Path(item.output)
        if not source.is_file():
            raise MaterializeError(f"源文件不存在: {source}")
        output.parent.mkdir(parents=True, exist_ok=True)

        if output.exists() and not overwrite:
            try:
                probe = _probe_output(ffprobe, output, item.duration_seconds)
                status = "existing"
            except CorruptOutputError:
                # A leftover from an interrupted run (truncated WAV) must not
                # fail the whole batch; regenerate it from the source.
                output.unlink(missing_ok=True)
                probe = _create_slice(
                    ffmpeg,
                    ffprobe,
                    item,
                    output,
                    overwrite,
                    timeout_seconds,
                )
                status = "created"
        else:
            probe = _create_slice(
                ffmpeg,
                ffprobe,
                item,
                output,
                overwrite,
                timeout_seconds,
            )
            status = "created"
        result = {
            **asdict(item),
            "item_fingerprint": plan_item_fingerprint(item),
            "status": status,
            **probe,
        }

        results.append(result)
        report["completed"] = position
        _write_manifest(manifest_path, report)
        print(
            f"MATERIALIZE_PROGRESS {position}/{len(plan)} "
            f"video={item.video_id} event={item.event_number} "
            f"status={result['status']} bytes={result['bytes']}",
            flush=True,
        )

    report["status"] = "complete"
    report["created"] = sum(item["status"] == "created" for item in results)
    report["existing"] = sum(item["status"] == "existing" for item in results)
    report["total_bytes"] = sum(int(item["bytes"]) for item in results)
    duration_errors = [
        abs(float(item["duration_error_seconds"]))
        for item in results
    ]
    report["max_abs_duration_error_seconds"] = max(duration_errors, default=0.0)
    report["mean_abs_duration_error_seconds"] = (
        sum(duration_errors) / len(duration_errors) if duration_errors else 0.0
    )
    _write_manifest(manifest_path, report)
    if plan and manifest_path.name == "materialized_audio_slices.json":
        try:
            from app.songfind.music_boundary import SHA, edl_report

            audit = manifest_path.with_name("music_boundary_report.json")
            fingerprint = report["task_fingerprint"]
            try:
                cached = json.loads(audit.read_text(encoding="utf-8")) if audit.is_file() else {}
            except json.JSONDecodeError:
                cached = {}
            if (cached.get("task_fingerprint") != fingerprint or cached.get("model_sha256") != SHA
                    or not cached.get("complete")):
                events = edl_report(plan, ffmpeg)
                complete = all("error" not in event[k] for event in events for k in ("start", "end"))
                _write_manifest(audit, {"task_fingerprint": fingerprint, "model_sha256": SHA,
                                        "events": events, "complete": complete})
            print(f"EDL 歌曲边界偏差报告：{audit}", flush=True)
        except Exception as exc:
            print(f"EDL 边界分析跳过，保留原切片：{exc}", flush=True)
    return report


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(
        description="按 ALE Source File Path 与 EDL 源时间生成 ASR 音频切片。默认写入 root 外部的 WAV 工作区。"
    )
    parser.add_argument("root", type=Path)
    parser.add_argument("--edl", type=Path, required=True)
    parser.add_argument("--ale", type=Path, required=True)
    parser.add_argument("--video-id", action="append", required=True)
    parser.add_argument("--output-dir", type=Path, help="音频切片工作目录；默认 <root> 的同级 _asr_work/<root-name>。")
    parser.add_argument("--audio-format", choices=["wav", "flac", "mkv"], default="wav")
    parser.add_argument("--ffmpeg", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--timeout-seconds", type=int, default=180)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args(argv)

    try:
        root = args.root.resolve()
        output_dir = (args.output_dir or root.parent / "_asr_work" / root.name).resolve()
        ffmpeg = _resolve_ffmpeg(args.ffmpeg)
        ffprobe = ffmpeg.with_name(
            "ffprobe.exe" if ffmpeg.suffix.lower() == ".exe" else "ffprobe"
        )
        plan = build_slice_plan(
            root=root,
            edl_path=args.edl.resolve(),
            ale_path=args.ale.resolve(),
            selected_video_ids=set(args.video_id),
            output_root=output_dir,
            audio_format=args.audio_format,
            ffprobe=ffprobe,
        )
        manifest = args.manifest or output_dir / "materialized_audio_slices.json"
        if not args.execute:
            print(
                json.dumps(
                    {
                        "status": "dry_run",
                        "planned": len(plan),
                        "events": [asdict(item) for item in plan],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            print(f"MATERIALIZE_DRY_RUN_OK planned={len(plan)}")
            return 0
        cleanup = prepare_materialization_workspace(
            work_root=output_dir,
            plan=plan,
            manifest_path=manifest.resolve(),
        )
        print(
            "MATERIALIZE_WORKSPACE "
            f"resumable={len(cleanup['resumable'])} "
            f"recycled={len(cleanup['recycled'])} "
            f"task_fingerprint={cleanup['task_fingerprint']}"
        )
        report = materialize(
            plan=plan,
            ffmpeg=ffmpeg,
            manifest_path=manifest.resolve(),
            timeout_seconds=args.timeout_seconds,
            overwrite=args.overwrite,
        )
    except (MaterializeError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
        print(f"MATERIALIZE_FAILED: {exc}", file=sys.stderr)
        return 1

    print(
        f"MATERIALIZE_OK planned={report['planned']} "
        f"created={report['created']} existing={report['existing']} "
        f"bytes={report['total_bytes']} "
        f"max_duration_error={report['max_abs_duration_error_seconds']:.6f}s "
        f"mean_duration_error={report['mean_abs_duration_error_seconds']:.6f}s"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
