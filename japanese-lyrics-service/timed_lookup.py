"""Identify multiple works in one time-aligned ASR recording."""

import math

from catalogue import identify


def validate_cues(rows):
    if not isinstance(rows, list) or not rows:
        raise ValueError("timed_segments_must_be_cues")
    cues = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("text"), str):
            raise ValueError("timed_segments_must_be_cues")
        start, end = row.get("start"), row.get("end")
        if (type(start) not in (float, int) or type(end) not in (float, int)
                or not 0 <= start < end <= 6 * 60 * 60):
            raise ValueError("invalid_segment_times")
        cues.append((start, end, row["text"]))
    return sorted(cues)


def identify_timed(db, cues):
    duration = max(end for _, end, _ in cues)
    hop = 30
    window = hop * 2
    groups = []
    cursor = 0
    for start in range(0, math.ceil(duration), hop):
        end = min(start + window, duration)
        while cursor < len(cues) and cues[cursor][0] < start:
            cursor += 1
        segments = []
        for index in range(cursor, len(cues)):
            left, _, text = cues[index]
            if left >= end:
                break
            segments.append(text)
        if not segments:
            continue
        result = identify(db, segments)
        if "work" not in result:
            continue
        if groups and groups[-1]["work"]["id"] == result["work"]["id"] and groups[-1]["end"] >= start:
            previous = groups[-1]
            previous["end"] = end
            previous["supporting_windows"] += 1
            if result["lyric_evidence_segments"] > previous["lyric_evidence_segments"]:
                previous["lyric_evidence_segments"] = result["lyric_evidence_segments"]
                previous["lyric_reference"] = result["lyric_reference"]
        else:
            groups.append(result | {"start": start, "end": end, "supporting_windows": 1})
    matches = [group for group in groups if group["supporting_windows"] >= 2]
    if not matches and duration <= window:
        result = identify(db, [text for _, _, text in cues])
        if "work" in result:
            matches.append(result | {"start": cues[0][0], "end": duration, "supporting_windows": 1})
    return {"status": "matches_found" if matches else "needs_review", "matches": matches}
