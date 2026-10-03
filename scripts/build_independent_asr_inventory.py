"""Build an ASR-only inventory from the merged raw identification prompt."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any


TIMELINE_RE = re.compile(
    r"(?ms)^### \[(?P<date>\d{4}-\d{2}-\d{2})\]\[(?P<video>[^\]]+)\]\s*$"
    r"(?P<body>.*?)(?=^### \[|^## 输入文件)"
)
ROW_RE = re.compile(
    r"(?m)^\| (?P<slice>V1-\d+) \| (?P<start>[^|]+) \| (?P<end>[^|]+) \| "
    r"(?P<duration>[^|]+) \| (?P<candidate>[^|]*) \|$"
)
ASR_RE = re.compile(
    r"(?ms)^文件: (?P<slice>V1-\d+)_(?P<video>[A-Za-z0-9_-]+)\.wav\s*$"
    r"(?P<body>.*?)(?=^文件: |^### |\Z)"
)


def _clean_cell(value: str) -> str:
    return value.strip()


def parse_prompt(
    path: Path,
    *,
    include_candidate_videos: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, str]]]]:
    text = path.read_text(encoding="utf-8")
    timeline: dict[str, list[dict[str, str]]] = {}
    order: list[str] = []
    for match in TIMELINE_RE.finditer(text):
        video = match.group("video")
        if video in timeline:
            continue
        order.append(video)
        rows: list[dict[str, str]] = []
        for row_match in ROW_RE.finditer(match.group("body")):
            rows.append({key: _clean_cell(value) for key, value in row_match.groupdict().items()})
        timeline[video] = rows

    asr: dict[tuple[str, str], dict[str, str]] = {}
    for match in ASR_RE.finditer(text):
        body = match.group("body")
        text_match = re.search(r"(?m)^\[existing_srt\.[^\]]+\] (.*)$", body)
        quality_match = re.search(r"(?ms)转写质量提示:\s*(.*?)\n\s*转写文本:", body)
        asr[(match.group("video"), match.group("slice"))] = {
            "text": text_match.group(1).strip() if text_match else "",
            "quality": quality_match.group(1).strip() if quality_match else "",
        }

    records: list[dict[str, Any]] = []
    for video in order:
        rows = timeline[video]
        has_candidates = any(_clean_cell(row["candidate"]) for row in rows)
        if has_candidates and not include_candidate_videos:
            continue
        for index, row in enumerate(rows, 1):
            key = (video, row["slice"])
            if key not in asr:
                raise ValueError(f"missing ASR block for {video} + {row['slice']}")
            records.append(
                {
                    "video_id": video,
                    "event_number": index,
                    "slice_id": row["slice"],
                    "start": row["start"],
                    "end": row["end"],
                    "duration": row["duration"],
                    "candidate": row["candidate"],
                    **asr[key],
                }
            )
    return records, timeline


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("prompt", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--all-videos", action="store_true")
    args = parser.parse_args()

    records, timeline = parse_prompt(
        args.prompt,
        include_candidate_videos=args.all_videos,
    )
    expected_videos = {
        video
        for video, rows in timeline.items()
        if args.all_videos
        or not any(_clean_cell(row["candidate"]) for row in rows)
    }
    found_videos = {str(row["video_id"]) for row in records}
    if found_videos != expected_videos:
        raise ValueError(
            f"ASR-only video mismatch: expected={sorted(expected_videos)} found={sorted(found_videos)}"
        )

    payload = {
        "schema": (
            "independent-asr-inventory-all-v1"
            if args.all_videos
            else "independent-asr-inventory-v1"
        ),
        "all_videos": args.all_videos,
        "source_prompt": str(args.prompt),
        "video_count": len(found_videos),
        "record_count": len(records),
        "records": records,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "output": str(args.output),
                "videos": len(found_videos),
                "records": len(records),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
