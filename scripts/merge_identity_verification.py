"""Merge parallel web/ASR song identity evidence into event overrides.

Evidence files may be keyed by ``video_id`` and then EDL ``event_number`` or
use the structured 分控 result shape
``{"items": [{"video_id": ..., "event_number": ...}]}``.
Rows that are not confirmed with an independent URL remain out of the
override file; the final writer distinguishes those still pending from rows
that were searched and remain unresolved.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.songfind.comment_precheck import (
    final_song_identity_error,
    has_independent_verification_evidence,
)


METADATA_KEYS = {"schema_version", "generated_at", "scope"}
ACCEPTED_STATUSES = {"confirmed", "confirmed_comment_candidate"}


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _valid_events(precheck: dict[str, Any]) -> dict[str, set[str]]:
    return {
        str(item["video_id"]): {str(row["event_number"]) for row in item["slice_decisions"]}
        for item in precheck.get("items", [])
    }


def _iter_rows(payload: Any) -> Iterable[tuple[str, str, dict[str, Any]]]:
    if not isinstance(payload, dict):
        return
    # LUNA MAX 分控返回的是带 items 包装的逐事件结果；保留原有 keyed
    # 格式，同时在这里统一 evidence_urls，避免中间转换文件引入竞态。
    items = payload.get("items")
    if isinstance(items, list):
        for value in items:
            if not isinstance(value, dict):
                continue
            video_id = str(value.get("video_id") or "").strip()
            event_number = str(value.get("event_number") or "").strip()
            if not video_id or not event_number:
                continue
            normalized = dict(value)
            if not normalized.get("evidence") and isinstance(
                normalized.get("evidence_urls"), list
            ):
                normalized["evidence"] = " ".join(
                    str(url).strip()
                    for url in normalized["evidence_urls"]
                    if str(url).strip()
                )
            yield video_id, event_number, normalized
        return
    for video_id, event_map in payload.items():
        if video_id in METADATA_KEYS or not isinstance(event_map, dict):
            continue
        for event_number, value in event_map.items():
            if isinstance(value, dict):
                yield str(video_id), str(event_number), value


def merge_identity_verification(
    precheck_path: Path,
    evidence_paths: list[Path],
    output_path: Path,
    report_path: Path,
) -> dict[str, Any]:
    precheck = _load_json(precheck_path)
    valid_events = _valid_events(precheck)
    merged: dict[str, dict[str, dict[str, str]]] = {}
    report: dict[str, Any] = {
        "schema_version": 1,
        "sources": [str(path) for path in evidence_paths],
        "applied": [],
        "skipped": [],
        "conflicts": [],
    }

    for path in evidence_paths:
        for video_id, event_number, value in _iter_rows(_load_json(path)):
            status = str(value.get("status") or "").strip().casefold()
            title = str(value.get("title") or value.get("song") or "").strip()
            artist = str(value.get("artist") or "").strip()
            evidence_url = str(value.get("evidence_url") or "").strip()
            evidence = str(value.get("evidence") or "").strip()
            if evidence_url and evidence_url not in evidence:
                evidence = f"{evidence} {evidence_url}".strip()
            # The production naming rule has no space after feat.
            artist = re.sub(r"\bfeat\.\s+", "feat.", artist, flags=re.IGNORECASE)

            if video_id not in valid_events:
                report["skipped"].append(
                    {"video_id": video_id, "event_number": event_number, "reason": "video_not_in_precheck"}
                )
                continue
            if event_number not in valid_events[video_id]:
                report["skipped"].append(
                    {"video_id": video_id, "event_number": event_number, "reason": "event_not_in_precheck"}
                )
                continue
            if status not in ACCEPTED_STATUSES or not has_independent_verification_evidence(evidence):
                report["skipped"].append(
                    {
                        "video_id": video_id,
                        "event_number": event_number,
                        "reason": "not_confirmed_with_url",
                        "status": status,
                    }
                )
                continue
            naming_error = final_song_identity_error(title, artist)
            if naming_error:
                report["skipped"].append(
                    {
                        "video_id": video_id,
                        "event_number": event_number,
                        "reason": naming_error,
                        "title": title,
                        "artist": artist,
                    }
                )
                continue

            candidate = {"title": title, "artist": artist, "evidence": evidence}
            existing = merged.setdefault(video_id, {}).get(event_number)
            if existing and (existing["title"], existing["artist"]) != (title, artist):
                report["conflicts"].append(
                    {
                        "video_id": video_id,
                        "event_number": event_number,
                        "first": existing,
                        "second": candidate,
                    }
                )
                continue
            merged.setdefault(video_id, {})[event_number] = candidate
            report["applied"].append(
                {
                    "video_id": video_id,
                    "event_number": event_number,
                    "title": title,
                    "artist": artist,
                    "status": status,
                    "evidence_url": evidence_url,
                }
            )

    if report["conflicts"]:
        raise ValueError(f"identity evidence conflicts: {len(report['conflicts'])}")
    report["applied_count"] = len(report["applied"])
    report["skipped_count"] = len(report["skipped"])
    output_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("precheck_json", type=Path)
    parser.add_argument("output_json", type=Path)
    parser.add_argument("--evidence", type=Path, action="append", required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    report = merge_identity_verification(
        args.precheck_json,
        args.evidence,
        args.output_json,
        args.report,
    )
    print(
        f"MERGE_IDENTITY_OK applied={report['applied_count']} "
        f"skipped={report['skipped_count']} output={args.output_json}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
