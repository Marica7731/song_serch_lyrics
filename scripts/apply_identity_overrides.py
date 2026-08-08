"""Apply external identity evidence to a copy of the comment precheck JSON."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def _refresh_item_summary(item: dict[str, Any]) -> None:
    """Recompute row/item decisions after applying external evidence.

    The first version only updated individual rows and top-level counters.  That
    left the machine-readable precheck claiming that a now-complete video still
    needed ASR, which also kept stale rows in follow-up prompts.  Keep the
    decision contract aligned with ``_build_video_precheck`` without fetching
    comments or touching the source data.
    """
    rows = [
        row
        for row in item.get("slice_decisions", [])
        if row.get("decision") != "ignored_small_slice"
    ]
    verified = {"verified_source", "verified_asr"}
    complete_candidates = bool(rows) and all(
        row.get("decision") in {"use_comment", *verified} for row in rows
    ) and not str(item.get("fetch_error") or "").strip()
    verified_complete = complete_candidates and all(
        row.get("decision") in verified for row in rows
    )
    item["use_comment_count"] = sum(row.get("decision") == "use_comment" for row in rows)
    item["needs_asr_slice_count"] = sum(row.get("decision") == "needs_asr" for row in rows)
    item["needs_title_review_slice_count"] = sum(
        row.get("decision") == "needs_title_review" for row in rows
    )
    if verified_complete:
        item["decision"] = "verified_complete"
    elif complete_candidates:
        item["decision"] = "comment_candidate_complete"
    elif item["needs_title_review_slice_count"]:
        item["decision"] = "needs_title_review"
    else:
        item["decision"] = "needs_asr"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("precheck_json", type=Path)
    parser.add_argument("output_json", type=Path)
    parser.add_argument("--audit-json", action="append", required=True)
    parser.add_argument(
        "--manual",
        action="append",
        default=[],
        metavar="VIDEO_ID|INDEX|URL",
        help="one independently checked row; INDEX is the scene-local precheck index",
    )
    parser.add_argument("--asr-working-json", type=Path)
    args = parser.parse_args()

    payload = _load(args.precheck_json)
    by_key: dict[tuple[str, int], dict[str, Any]] = {}
    audit_files: list[str] = []
    for raw_path in args.audit_json:
        path = Path(raw_path)
        audit_files.append(str(path))
        audit = _load(path)
        for row in audit.get("row_overrides", []):
            if row.get("status") != "verified_source":
                continue
            by_key[(str(row.get("video_id")), int(row.get("index")))] = row
    for raw in args.manual:
        parts = raw.split("|", 4)
        video_id, index_text, url = parts[:3]
        by_key[(video_id, int(index_text))] = {
            "video_id": video_id,
            "index": int(index_text),
            "status": "verified_source",
            "evidence": f"独立来源核验：{url}",
        }
        if len(parts) >= 4 and parts[3]:
            by_key[(video_id, int(index_text))]["song"] = parts[3]
        if len(parts) >= 5 and parts[4]:
            by_key[(video_id, int(index_text))]["artist"] = parts[4]
    asr_by_key: dict[tuple[str, int], dict[str, Any]] = {}
    if args.asr_working_json:
        asr_payload = _load(args.asr_working_json)
        asr_by_key = {
            (str(row.get("video_id")), int(row.get("event_number"))): row
            for row in asr_payload.get("records", [])
        }

    applied = 0
    for item in payload.get("items", []):
        video_id = str(item.get("video_id") or "")
        for row in item.get("slice_decisions", []):
            key = (video_id, int(row.get("index")))
            override = by_key.get(key)
            asr_override = asr_by_key.get((video_id, int(row.get("event_number"))))
            if asr_override and not str(asr_override.get("status", "")).startswith("confirmed"):
                asr_override = None
            if asr_override:
                override = {
                    "video_id": video_id,
                    "index": row.get("index"),
                    "status": "verified_asr",
                    "song": asr_override.get("title"),
                    "artist": asr_override.get("artist"),
                    "evidence": (
                        f"ASR歌词命中：{asr_override.get('asr_match_summary', '')} | "
                        f"{asr_override.get('evidence_url', '')}"
                    ),
                }
            if not override:
                continue
            evidence = str(override.get("evidence") or "").strip()
            if not evidence:
                continue
            row["decision"] = override.get("status") or "verified_source"
            row["identity_status"] = "verified"
            if override.get("song"):
                row["song"] = override["song"]
            if override.get("artist"):
                row["artist"] = override["artist"]
            row["identity_evidence_url"] = evidence.rsplit("|", 1)[-1].strip()
            row["evidence"] = evidence
            if row["decision"] == "verified_asr":
                row["reason"] = "现有 SRT 歌词命中并完成独立来源核验"
                row["reason_code"] = "asr_verified_source"
            else:
                row["reason"] = "评论候选经独立来源核验"
                row["reason_code"] = "identity_verified_source"
            applied += 1

    for item in payload.get("items", []):
        _refresh_item_summary(item)

    output = dict(payload)
    output["source_precheck"] = str(args.precheck_json)
    output["identity_override_audits"] = audit_files
    output["identity_override_applied_count"] = applied
    output["identity_override_schema"] = "comment-identity-ytsearch-override-v1"
    output["verified_complete_count"] = sum(
        item.get("decision") == "verified_complete"
        for item in output.get("items", [])
    )
    output["comment_candidate_complete_count"] = sum(
        item.get("decision") == "comment_candidate_complete"
        for item in output.get("items", [])
    )
    output["needs_asr_count"] = sum(
        item.get("decision") == "needs_asr"
        for item in output.get("items", [])
    )
    output["needs_title_review_count"] = sum(
        item.get("decision") == "needs_title_review"
        for item in output.get("items", [])
    )
    output["use_comment_row_count"] = sum(
        1
        for item in output.get("items", [])
        for row in item.get("slice_decisions", [])
        if row.get("decision") == "use_comment"
    )
    output["verified_source_count"] = sum(
        1
        for item in output.get("items", [])
        for row in item.get("slice_decisions", [])
        if row.get("decision") == "verified_source"
    )
    _write(args.output_json, output)
    print(json.dumps({
        "output": str(args.output_json),
        "applied": applied,
        "remaining_use_comment": output["use_comment_row_count"],
        "verified_source": output["verified_source_count"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
