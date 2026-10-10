from __future__ import annotations

import subprocess
from pathlib import Path

from app.utils.io import ensure_dir


def get_media_duration(media_path: str) -> float:
    try:
        output = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                media_path,
            ],
            text=True,
            encoding="utf-8",
            errors="ignore",
        ).strip()
        return max(0.0, float(output))
    except Exception:
        return 0.0


def _sample_points(duration: float, interval_sec: int, max_samples: int) -> list[float]:
    if duration <= 0:
        return [0.0]
    points = sorted({point for point in (0.0, 2.0, 5.0, 10.0, 20.0, 30.0) if point < duration})
    points = points[:max_samples]
    tail = max(0.0, duration - 2.0)
    include_tail = duration > 5 and len(points) < max_samples and all(
        abs(point - tail) > 1.0 for point in points
    )
    regular_limit = max_samples - (1 if include_tail else 0)
    current = float(interval_sec)
    while current < duration and len(points) < regular_limit:
        point = round(current, 2)
        if point not in points:
            points.append(point)
        current += interval_sec
    if include_tail and len(points) < max_samples:
        points.append(round(tail, 2))
    return sorted(set(points))[:max_samples]


def _ts_slug(seconds: float) -> str:
    total = int(seconds)
    hours = total // 3600
    minutes = (total % 3600) // 60
    secs = total % 60
    return f"{hours:02d}{minutes:02d}{secs:02d}"


def extract_video_screenshots(
    video_path: str,
    out_dir: str | Path,
    interval_sec: int = 40,
    max_samples: int = 12,
) -> list[str]:
    video = Path(video_path)
    output_dir = ensure_dir(out_dir)
    duration = get_media_duration(str(video))
    points = _sample_points(duration, interval_sec=interval_sec, max_samples=max_samples)
    shots: list[str] = []
    for idx, point in enumerate(points, start=1):
        shot_path = output_dir / f"{video.stem}.shot_{idx:03d}_{_ts_slug(point)}.jpg"
        if not shot_path.exists():
            command = [
                "ffmpeg",
                "-y",
                "-ss",
                str(point),
                "-i",
                str(video),
                "-frames:v",
                "1",
                "-update",
                "1",
                str(shot_path),
            ]
            subprocess.run(command, check=True, capture_output=True)
        if shot_path.exists():
            shots.append(str(shot_path.resolve()))
    return shots


def extract_video_screenshots_for_range(
    video_path: str,
    out_dir: str | Path,
    *,
    start_seconds: float,
    duration_seconds: float,
    interval_sec: int = 40,
    max_samples: int = 12,
    name_prefix: str = "",
    ffmpeg_path: str = "ffmpeg",
) -> list[str]:
    """Extract evidence frames from a time range of the original video."""
    video = Path(video_path)
    start = max(0.0, float(start_seconds))
    duration = float(duration_seconds)
    if duration <= 0:
        raise ValueError("duration_seconds must be positive")
    if interval_sec <= 0 or max_samples <= 0:
        raise ValueError("interval_sec and max_samples must be positive")
    output_dir = ensure_dir(out_dir)
    points = _sample_points(duration, interval_sec=interval_sec, max_samples=max_samples)
    shots: list[str] = []
    prefix = f"{name_prefix}_" if name_prefix else ""
    for idx, relative_point in enumerate(points, start=1):
        absolute_point = start + relative_point
        shot_path = output_dir / (
            f"{prefix}{video.stem}.shot_{idx:03d}_{_ts_slug(absolute_point)}.jpg"
        )
        command = [
            ffmpeg_path,
            "-y",
            "-accurate_seek",
            "-ss",
            str(absolute_point),
            "-i",
            str(video),
            "-frames:v",
            "1",
            "-update",
            "1",
            str(shot_path),
        ]
        subprocess.run(command, check=True, capture_output=True, timeout=90)
        if shot_path.is_file() and shot_path.stat().st_size > 0:
            shots.append(str(shot_path.resolve()))
    return shots
