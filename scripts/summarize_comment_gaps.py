"""Print a compact gap inventory from comment precheck JSON output."""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def main() -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser()
    parser.add_argument("precheck_json", type=Path)
    parser.add_argument("--events", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--video-id", action="append")
    args = parser.parse_args()

    payload = json.loads(args.precheck_json.read_text(encoding="utf-8-sig"))
    if args.video_id:
        selected_ids = set(args.video_id)
        pending = [item for item in payload["items"] if item["video_id"] in selected_ids]
    else:
        pending = [item for item in payload["items"] if item["decision"] == "needs_asr"]
    if args.as_json:
        result = []
        for item in pending:
            gaps = (
                item["slice_decisions"]
                if args.video_id
                else [
                    decision
                    for decision in item["slice_decisions"]
                    if decision["decision"] == "needs_asr"
                ]
            )
            result.append(
                {
                    "video_id": item["video_id"],
                    "expected_count": item["expected_count"],
                    "use_comment_count": item["use_comment_count"],
                    "needs_asr_slice_count": item["needs_asr_slice_count"],
                    "local_file_count": item["local_file_count"],
                    "gaps": gaps,
                }
            )
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0

    print("video_id\tevents\tuse_comment\tneeds_asr\tlocal_files\tgap_reasons")
    for item in pending:
        gaps = [decision for decision in item["slice_decisions"] if decision["decision"] == "needs_asr"]
        reasons = Counter(decision["reason"] for decision in gaps)
        reason_text = "; ".join(f"{reason}={count}" for reason, count in sorted(reasons.items()))
        print(
            f"{item['video_id']}\t{item['expected_count']}\t{item['use_comment_count']}\t"
            f"{item['needs_asr_slice_count']}\t{item['local_file_count']}\t{reason_text}"
        )
        if args.events:
            for decision in gaps:
                print(
                    f"  #{decision['event_number']}\t{decision['source_in']}~{decision['source_out']}\t"
                    f"{decision['reason']}\t{decision['matched_comment'] or '-'}\t"
                    f"{decision['local_file_path'] or '-'}"
                )
    print(
        f"TOTAL videos={len(pending)} "
        f"events={sum(item['expected_count'] for item in pending)} "
        f"use_comment={sum(item['use_comment_count'] for item in pending)} "
        f"needs_asr={sum(item['needs_asr_slice_count'] for item in pending)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
