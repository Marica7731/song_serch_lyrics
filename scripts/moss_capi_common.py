"""Shared dependency-free helpers for the MOSS C API workers."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any


_START_RE = re.compile(r"\[(?P<start>\d+(?:\.\d+)?)\]\[(?P<speaker>S\d+)\]")
_TIME_RE = re.compile(r"\[(\d+(?:\.\d+)?)\]")


def parse_moss_transcript(transcript: str) -> list[dict[str, Any]]:
    """Parse MOSS ``[start][speaker]text[end]`` markers into timed segments."""
    starts = list(_START_RE.finditer(transcript or ""))
    segments: list[dict[str, Any]] = []
    for index, match in enumerate(starts):
        region_end = starts[index + 1].start() if index + 1 < len(starts) else len(transcript)
        region = transcript[match.end() : region_end]
        end_match = _TIME_RE.search(region)
        if end_match is None:
            continue
        start = float(match.group("start"))
        end = float(end_match.group(1))
        text = region[: end_match.start()].strip()
        if not text or end <= start:
            continue
        segments.append({"start": start, "end": end, "speaker": match.group("speaker"), "text": text})
    return segments


def format_srt_time(seconds: float) -> str:
    total_ms = max(0, int(round(float(seconds) * 1000)))
    hours, remainder = divmod(total_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def write_srt(path: Path, segments: list[dict[str, Any]]) -> None:
    lines: list[str] = []
    for index, segment in enumerate(segments, 1):
        text = str(segment.get("text") or "").strip()
        if text:
            lines.extend([str(index), f"{format_srt_time(segment['start'])} --> {format_srt_time(segment['end'])}", text, ""])
    if not lines:
        raise ValueError("MOSS returned no timestamped text")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
