from __future__ import annotations

import re
from pathlib import Path

MINIMUM_ASR_SLICE_SECONDS = 15.0
VIDEO_ID_RE = re.compile(r"\[(?P<date>\d{4}-\d{2}-\d{2})\]\[(?P<id>[A-Za-z0-9_-]{11})\]")


def timeline_event_durations(
    root: Path,
    selected_video_ids: set[str] | None = None,
    *,
    require_all_selected: bool = False,
) -> dict[str, dict[int, float]]:
    """Read per-source EDL clip durations from the matching ALE/EDL pair."""
    from app.songfind.comment_precheck import (
        _resolve_timeline_pairs,
        parse_ale_frame_rate,
        parse_edl_events,
    )
    from scripts.materialize_edl_audio_slices import parse_ale_rows, timecode_to_seconds

    root = Path(root).expanduser().resolve()
    pairs = _resolve_timeline_pairs(root, None, None)
    if not pairs:
        if require_all_selected and selected_video_ids:
            raise RuntimeError(f"ALE/EDL pair not found for short-slice policy: {root}")
        return {}

    durations: dict[str, dict[int, float]] = {}
    for pair in pairs:
        rows = parse_ale_rows(pair.ale)
        events = parse_edl_events(pair.edl)
        if len(rows) != len(events):
            raise RuntimeError(
                f"ALE/EDL row mismatch while classifying short slices: {pair.ale}={len(rows)} {pair.edl}={len(events)}"
            )
        fps = parse_ale_frame_rate(pair.ale)
        if fps <= 0:
            raise RuntimeError(f"ALE has no valid FPS for short-slice policy: {pair.ale}")
        for row, event in zip(rows, events, strict=True):
            name = str(row.get("Name") or row.get("Display Name") or "")
            match = VIDEO_ID_RE.search(name)
            if not match:
                continue
            video_id = match.group("id")
            if selected_video_ids is not None and video_id not in selected_video_ids:
                continue
            try:
                start = timecode_to_seconds(event["src_in_timecode"], fps)
                end = timecode_to_seconds(event["src_out_timecode"], fps)
                event_number = int(event["index"])
            except (KeyError, TypeError, ValueError) as exc:
                raise RuntimeError(
                    f"Could not map EDL event for short-slice policy: {pair.edl} {name}"
                ) from exc
            duration = end - start
            if duration < 0:
                raise RuntimeError(
                    f"Negative EDL clip duration for {video_id} event {event_number}: {duration}"
                )
            durations.setdefault(video_id, {})[event_number] = duration

    missing = sorted((selected_video_ids or set()) - set(durations))
    if missing and require_all_selected:
        raise RuntimeError(
            "ALE/EDL source mapping missing while applying short-slice policy: " + ", ".join(missing)
        )
    return durations


def short_slice_details(
    durations_by_video_id: dict[str, dict[int, float]],
    *,
    threshold_seconds: float = MINIMUM_ASR_SLICE_SECONDS,
) -> dict[str, list[dict[str, float | int]]]:
    if threshold_seconds <= 0:
        raise ValueError("short-slice threshold must be positive")
    return {
        video_id: [
            {"event_number": event_number, "edl_duration_seconds": round(duration, 6)}
            for event_number, duration in sorted(events.items())
            if duration <= threshold_seconds
        ]
        for video_id, events in durations_by_video_id.items()
        if any(duration <= threshold_seconds for duration in events.values())
    }


def importable_event_numbers(
    durations_by_video_id: dict[str, dict[int, float]],
    video_id: str,
    *,
    threshold_seconds: float = MINIMUM_ASR_SLICE_SECONDS,
) -> set[int]:
    return {
        event_number
        for event_number, duration in durations_by_video_id.get(video_id, {}).items()
        if duration > threshold_seconds
    }
