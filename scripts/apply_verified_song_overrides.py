"""Apply verified song overrides to a comment-precheck JSON by EDL event number."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.songfind.comment_precheck import (  # noqa: E402
    final_song_identity_error,
    has_independent_verification_evidence,
)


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
            title = str(values.get("song") or values.get("title") or "").strip()
            artist = str(values.get("artist") or "").strip()
            evidence = str(values.get("evidence") or "").strip()
            if not has_independent_verification_evidence(evidence):
                raise ValueError(
                    f"{video_id}: event {event_number} requires an independent http(s) evidence URL"
                )
            naming_error = final_song_identity_error(title, artist)
            if naming_error:
                raise ValueError(
                    f"{video_id}: event {event_number} invalid identity: {naming_error}"
                )
            row = rows[event_number]
            row["song"] = title
            row["artist"] = artist
            row["decision"] = "verified_asr"
            row["reason"] = f"独立来源核验：{evidence}"
            row["evidence"] = evidence
            applied += 1
        active_rows = [
            row
            for row in item["slice_decisions"]
            if row.get("decision") != "ignored_small_slice"
        ]
        item["use_comment_count"] = sum(
            row.get("decision") == "use_comment" for row in active_rows
        )
        item["needs_asr_slice_count"] = sum(
            row.get("decision") == "needs_asr" for row in active_rows
        )
        item["needs_title_review_slice_count"] = sum(
            row.get("decision") == "needs_title_review" for row in active_rows
        )
        item["decision"] = (
            "verified_complete"
            if active_rows
            and all(
                row.get("decision") in {"verified_asr", "verified_source"}
                for row in active_rows
            )
            else "needs_asr"
        )
        item["reasons"] = [
            "已应用按 EDL 事件号记录的独立核验结果；未覆盖条目仍禁止进入最终歌单"
        ]
        videos += 1
    payload["verified_complete_count"] = sum(
        item.get("decision") == "verified_complete" for item in payload["items"]
    )
    payload["comment_candidate_complete_count"] = sum(
        item.get("decision") == "comment_candidate_complete"
        for item in payload["items"]
    )
    payload["needs_asr_count"] = sum(
        item.get("decision") == "needs_asr" for item in payload["items"]
    )
    payload["needs_title_review_count"] = sum(
        item.get("decision") == "needs_title_review" for item in payload["items"]
    )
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
