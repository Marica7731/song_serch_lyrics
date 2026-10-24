"""Shared dependency-free helpers for the MOSS C API workers."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any


_MARKER_RE = re.compile(r"\[(?P<start>\d+(?:\.\d+)?)\]\[(?P<marker>(?!\d+(?:\.\d+)?\])[^\]]+)\]")
_TIME_RE = re.compile(r"\[(\d+(?:\.\d+)?)\]")


def adaptive_timeout_budget(
    audio_seconds: float,
    completed_samples: list[dict[str, float]],
    *,
    multiplier: float = 2.0,
    minimum_history: int = 1,
    cold_start_timeout_seconds: float = 300.0,
) -> dict[str, float | int | str]:
    """Return a bounded per-song budget from same-runtime completed samples.

    The baseline is a weighted real-time factor (sum of inference seconds divided
    by sum of input-audio seconds). Timed-out and retried attempts must not be
    passed in this list. Model loading and queue/idle time are excluded by the
    caller. Before enough samples exist, use an explicit cold-start cap.
    """
    duration = max(0.0, float(audio_seconds))
    valid = [
        item
        for item in completed_samples
        if float(item.get("audio_seconds") or 0.0) > 0
        and float(item.get("inference_seconds") or 0.0) > 0
    ]
    if len(valid) >= max(1, int(minimum_history)):
        total_audio = sum(float(item["audio_seconds"]) for item in valid)
        total_inference = sum(float(item["inference_seconds"]) for item in valid)
        rtf = total_inference / total_audio if total_audio > 0 else 0.0
        expected = duration * rtf
        return {
            "baseline_samples": len(valid),
            "rtf": rtf,
            "expected_seconds": expected,
            "timeout_seconds": max(1.0, expected * max(1.0, float(multiplier))),
            "source": "same_runtime_completed_samples",
        }
    return {
        "baseline_samples": len(valid),
        "rtf": 0.0,
        "expected_seconds": 0.0,
        "timeout_seconds": max(1.0, float(cold_start_timeout_seconds)),
        "source": "bounded_cold_start",
    }


def parse_moss_transcript(transcript: str) -> list[dict[str, Any]]:
    """Parse speech and speakerless acoustic-event markers into timed segments."""
    starts = list(_MARKER_RE.finditer(transcript or ""))
    segments: list[dict[str, Any]] = []
    for index, match in enumerate(starts):
        region_end = starts[index + 1].start() if index + 1 < len(starts) else len(transcript)
        region = transcript[match.end() : region_end]
        end_match = _TIME_RE.search(region)
        if end_match is None:
            continue
        start = float(match.group("start"))
        end = float(end_match.group(1))
        marker = match.group("marker").strip()
        is_speaker = re.fullmatch(r"S\d+", marker) is not None
        text = region[: end_match.start()].strip() if is_speaker else marker
        if end <= start:
            continue
        if is_speaker:
            if text:
                segments.append({"start": start, "end": end, "speaker": marker, "text": text})
            else:
                segments.append({"start": start, "end": end, "speaker": marker, "text": "", "kind": "empty_transcription"})
        elif text:
            segments.append({"start": start, "end": end, "speaker": None, "text": text, "kind": "acoustic_event"})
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


def write_transcript_diagnostic(
    root: Path,
    task_id: str,
    *,
    source_name: str,
    model: str,
    attempts: list[dict[str, Any]],
    error: str,
) -> dict[str, Any]:
    """Persist raw model output when it cannot be turned into timestamped SRT."""
    root = Path(root).resolve()
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(task_id)).strip("._") or "unknown"
    target = root / "asr_diagnostics" / f"{safe_id}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    normalized_attempts: list[dict[str, Any]] = []
    raw_output_characters = 0
    parsed_segment_count = 0
    raw_output_present = False
    for attempt in attempts:
        markers = str(attempt.get("transcript_markers") or "")
        segments = attempt.get("segments") or []
        raw_output_present = raw_output_present or bool(markers.strip())
        raw_output_characters += len(markers)
        parsed_segment_count += len(segments)
        normalized_attempts.append(
            {
                "language": str(attempt.get("language") or ""),
                "raw_output_present": bool(markers.strip()),
                "raw_output_characters": len(markers),
                "raw_output_sha256": hashlib.sha256(markers.encode("utf-8")).hexdigest(),
                "transcript_markers": markers,
                "parsed_segment_count": len(segments),
                "inference_seconds": attempt.get("inference_seconds"),
            }
        )
    payload = {
        "schema_version": 1,
        "task_id": str(task_id),
        "source_name": str(source_name),
        "model": str(model),
        "error": str(error),
        "raw_output_present": raw_output_present,
        "raw_output_characters": raw_output_characters,
        "parsed_segment_count": parsed_segment_count,
        "attempts": normalized_attempts,
    }
    encoded = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(encoded, encoding="utf-8")
    temporary.replace(target)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    return {
        "diagnostic_path": target.relative_to(root).as_posix(),
        "diagnostic_sha256": digest,
        "raw_output_present": raw_output_present,
        "raw_output_characters": raw_output_characters,
        "parsed_segment_count": parsed_segment_count,
    }


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
