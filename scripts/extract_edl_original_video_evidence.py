from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.media.original_video_visual_evidence import (
    extract_direct_original_video_evidence,
    extract_edl_original_video_evidence,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Extract independent visual evidence frames from original videos using ALE/EDL or a direct source range."
    )
    parser.add_argument(
        "root",
        type=Path,
        nargs="?",
        help="Directory containing same-stem ALE/EDL pairs; omit when using --video-path",
    )
    parser.add_argument("--output-root", type=Path, required=True, help="Writable evidence directory")
    parser.add_argument("--video-id", action="append", default=[], help="Full 11-character source ID; repeatable")
    parser.add_argument("--event-number", action="append", default=[], type=int, help="EDL event number; repeatable")
    parser.add_argument("--video-path", type=Path, help="Direct original video path for a source absent from ALE/EDL")
    parser.add_argument("--start-seconds", type=float, help="Absolute start time in the original video")
    parser.add_argument("--duration-seconds", type=float, help="Duration to capture from the original video")
    parser.add_argument("--time-source", help="Auditable basis for the direct source time range")
    parser.add_argument("--interval-sec", type=int, help="Screenshot interval; defaults to 5 seconds for a direct range")
    parser.add_argument("--max-samples", type=int, help="Maximum screenshot count; defaults to 48 for a direct range")
    args = parser.parse_args()

    if args.video_path:
        if len(args.video_id) != 1 or args.start_seconds is None or args.duration_seconds is None or not args.time_source:
            parser.error("--video-path requires one --video-id, --start-seconds, --duration-seconds, and --time-source")
        report = extract_direct_original_video_evidence(
            args.video_path,
            args.output_root,
            video_id=args.video_id[0],
            start_seconds=args.start_seconds,
            duration_seconds=args.duration_seconds,
            time_source=args.time_source,
            interval_sec=args.interval_sec if args.interval_sec is not None else 5,
            max_samples=args.max_samples if args.max_samples is not None else 48,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["status"] == "complete" else 2

    if args.root is None:
        parser.error("provide a timeline root or use --video-path with an absolute source time range")
    report = extract_edl_original_video_evidence(
        args.root,
        args.output_root,
        video_ids=args.video_id,
        event_numbers=args.event_number,
        interval_sec=args.interval_sec if args.interval_sec is not None else 40,
        max_samples=args.max_samples if args.max_samples is not None else 12,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
