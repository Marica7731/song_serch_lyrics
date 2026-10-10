from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


VIDEO_ID_RE = re.compile(r"\[(?P<video_id>[A-Za-z0-9_-]{11})\]")
EVENT_NAME_ID_RE = re.compile(r"(?i)(?:^|[^A-Za-z0-9_-])V1-\d{4}_([A-Za-z0-9_-]{11})(?=[._])")
EDL_EVENT_RE = re.compile(
    r"^\s*(?P<number>\d{3,})\s+\S+\s+\S+\s+\S+\s+"
    r"(?P<source_in>\d{2}:\d{2}:\d{2}:\d{2})\s+"
    r"(?P<source_out>\d{2}:\d{2}:\d{2}:\d{2})\s+"
    r"(?P<timeline_in>\d{2}:\d{2}:\d{2}:\d{2})\s+"
    r"(?P<timeline_out>\d{2}:\d{2}:\d{2}:\d{2})"
)


@dataclass(frozen=True)
class OriginalVideoRange:
    timeline_stem: str
    event_number: int
    video_id: str
    source: str
    source_in_timecode: str
    source_out_timecode: str
    start_seconds: float
    duration_seconds: float


def _discover_pairs(root: Path) -> list[tuple[str, Path, Path]]:
    edls = {path.stem: path.resolve() for path in root.glob("*.edl")}
    ales = {path.stem: path.resolve() for path in root.glob("*.ale")}
    stems = sorted(set(edls) & set(ales))
    if not stems:
        raise FileNotFoundError(f"No same-stem ALE/EDL pairs found under {root}")
    return [(stem, edls[stem], ales[stem]) for stem in stems]


def _parse_ale_rows(path: Path) -> list[dict[str, str]]:
    lines = path.read_text(encoding="utf-8-sig", errors="strict").splitlines()
    header: list[str] | None = None
    in_data = False
    rows: list[dict[str, str]] = []
    for line in lines:
        if line.strip() == "Column":
            header = None
        elif line.strip() == "Data":
            in_data = True
        elif header is None and "\t" in line and "Name" in line.split("\t"):
            header = line.split("\t")
        elif in_data and header and line.strip():
            cells = line.split("\t")
            rows.append({column: cells[index] if index < len(cells) else "" for index, column in enumerate(header)})
    if not rows:
        raise ValueError(f"ALE has no data rows: {path}")
    return rows


def _parse_frame_rate(path: Path) -> float:
    for line in path.read_text(encoding="utf-8-sig", errors="strict").splitlines():
        if line.strip() == "Column":
            break
        key, separator, value = line.partition("\t")
        if separator and key.strip().upper() == "FPS":
            rate = float(value.strip())
            if rate > 0:
                return rate
            break
    raise ValueError(f"ALE has no valid FPS value: {path}")


def _parse_edl_events(path: Path) -> list[dict[str, str]]:
    events = []
    for line in path.read_text(encoding="utf-8-sig", errors="strict").splitlines():
        match = EDL_EVENT_RE.match(line)
        if match:
            events.append(match.groupdict())
    if not events:
        raise ValueError(f"EDL has no source events: {path}")
    return events


def _timecode_seconds(value: str, frame_rate: float) -> float:
    try:
        hours, minutes, seconds, frames = (int(part) for part in value.split(":"))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid source timecode: {value}") from exc
    if frames < 0 or frames >= frame_rate:
        raise ValueError(f"Frame number outside FPS range: {value} at {frame_rate:g} FPS")
    return hours * 3600 + minutes * 60 + seconds + frames / frame_rate


def _video_id(name: str) -> str:
    match = VIDEO_ID_RE.search(name or "")
    if match:
        return match.group("video_id")
    event_match = EVENT_NAME_ID_RE.search(name or "")
    return event_match.group(1) if event_match else ""


def build_original_video_ranges(
    root: str | Path,
    selected_video_ids: set[str],
    selected_event_numbers: set[int] | None = None,
) -> list[OriginalVideoRange]:
    """Resolve original-video paths and source time ranges from ALE/EDL only."""
    timeline_root = Path(root).expanduser().resolve()
    selected_events = selected_event_numbers or set()
    ranges: list[OriginalVideoRange] = []
    for stem, edl_path, ale_path in _discover_pairs(timeline_root):
        events = _parse_edl_events(edl_path)
        rows = _parse_ale_rows(ale_path)
        if len(events) != len(rows):
            raise ValueError(f"ALE/EDL row count mismatch for {stem}: {len(rows)} != {len(events)}")
        frame_rate = _parse_frame_rate(ale_path)
        source_by_id: dict[str, str] = {}
        for row in rows:
            name = row.get("Name") or row.get("Display Name") or ""
            video_id = _video_id(name)
            source = row.get("Source File Path") or row.get("UNC") or ""
            if video_id and source:
                source_by_id.setdefault(video_id, source)

        for event, row in zip(events, rows, strict=True):
            name = row.get("Name") or row.get("Display Name") or ""
            video_id = _video_id(name)
            if video_id not in selected_video_ids:
                continue
            event_number = int(event["number"])
            if selected_events and event_number not in selected_events:
                continue
            source = row.get("Source File Path") or row.get("UNC") or source_by_id.get(video_id, "")
            start = _timecode_seconds(event["source_in"], frame_rate)
            end = _timecode_seconds(event["source_out"], frame_rate)
            if end <= start:
                raise ValueError(
                    f"Invalid source range for {video_id} event {event_number}: "
                    f"{event['source_in']} -> {event['source_out']}"
                )
            ranges.append(
                OriginalVideoRange(
                    timeline_stem=stem,
                    event_number=event_number,
                    video_id=video_id,
                    source=source,
                    source_in_timecode=event["source_in"],
                    source_out_timecode=event["source_out"],
                    start_seconds=start,
                    duration_seconds=end - start,
                )
            )
    return ranges
