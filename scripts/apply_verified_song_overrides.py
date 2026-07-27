"""Apply verified song overrides to a comment-precheck JSON by EDL event number."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def apply_overrides(source: Path, overrides_path: Path, output: Path) -> tuple[int, int]:
    payload = json.loads(source.read_text(encoding="utf-8-sig"))
    overrides = json.loads(overrides_path.read_text(encoding="utf-8-sig"))
    applied = 0
    videos = 0
    for video_id, event_map in overrides.items():
        item = next((item for item in payload["items"] if item.get("video_id") == video_id), None)
        if item is None:
            raise ValueError(f"video not found: {video_id}")
        rows = {str(row["event_number"]): row for row in item["slice_decisions"]}
        for event_number, values in event_map.items():
            if event_number not in rows:
                raise ValueError(f"{video_id}: event not found: {event_number}")
            row = rows[event_number]
            row["song"] = values["song"]
            row["artist"] = values["artist"]
            row["decision"] = "verified_asr"
            row["reason"] = values.get("reason", "ASR 连续歌词与可靠线上资料交叉核对")
            applied += 1
        item["decision"] = "needs_asr"
        item["reasons"] = ["已应用按 EDL 事件号核实的曲名覆盖；未覆盖条目继续保留原状态"]
        videos += 1
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return videos, applied


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("overrides", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    videos, applied = apply_overrides(args.source, args.overrides, args.output)
    print(f"OVERRIDES_OK videos={videos} applied={applied} output={args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
