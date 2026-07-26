from __future__ import annotations

import argparse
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
DEFAULT_FFMPEG = Path(
    r"G:\ffmpeg-2025-09-08-git-45db6945e9-essentials_build\bin\ffmpeg.exe"
)
MAX_DURATION_DRIFT_SECONDS = 0.1
SUPPORTED_AUDIO_FORMATS = {"wav", "flac", "mkv"}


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


def build_slice_plan(
    root: Path,
    edl_path: Path,
    ale_path: Path,
    selected_video_ids: set[str],
    output_root: Path | None = None,
    audio_format: str = "wav",
    require_all_selected: bool = True,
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
    for event, row in zip(events, rows, strict=True):
        name = row.get("Name") or row.get("Display Name") or ""
        video_id = _video_id(name)
        if video_id not in selected_video_ids:
            continue
        source = row.get("Source File Path") or row.get("UNC") or ""
        if not source:
            source = _local_source_fallback(root, int(event["index"]), video_id)
        if not source:
            raise MaterializeError(
                f"事件 {event['index']} ({video_id}) 缺少 Source File Path"
            )
        start = timecode_to_seconds(event["src_in_timecode"], fps)
        end = timecode_to_seconds(event["src_out_timecode"], fps)
        if end <= start:
            raise MaterializeError(
                f"事件 {event['index']} 起止时间无效: "
                f"{event['src_in_timecode']} -> {event['src_out_timecode']}"
            )
        output_dir = (output_root or root) / f"[{_date(name)}][{video_id}]恢复切片"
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
        raise MaterializeError(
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
        raise MaterializeError(f"输出没有音频流: {output}")
    duration = float(payload.get("format", {}).get("duration") or 0.0)
    duration_error = duration - expected_duration
    if duration <= 0 or abs(duration_error) > MAX_DURATION_DRIFT_SECONDS:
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


def _write_manifest(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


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
        "status": "running",
        "ffmpeg": str(ffmpeg),
        "ffprobe": str(ffprobe),
        "planned": len(plan),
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
            probe = _probe_output(ffprobe, output, item.duration_seconds)
            result = {**asdict(item), "status": "existing", **probe}
        else:
            command = [
                str(ffmpeg),
                "-hide_banner",
                "-loglevel",
                "error",
                "-y" if overwrite else "-n",
                "-i",
                str(source),
                "-ss",
                f"{item.start_seconds:.6f}",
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
            probe = _probe_output(ffprobe, output, item.duration_seconds)
            result = {**asdict(item), "status": "created", **probe}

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
    return report


def main(argv: list[str] | None = None) -> int:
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
        plan = build_slice_plan(
            root=root,
            edl_path=args.edl.resolve(),
            ale_path=args.ale.resolve(),
            selected_video_ids=set(args.video_id),
            output_root=output_dir,
            audio_format=args.audio_format,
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
        ffmpeg = _resolve_ffmpeg(args.ffmpeg)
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
