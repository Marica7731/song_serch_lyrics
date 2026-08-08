"""Union yt-dlp and MusicBrainz identity audits by real EDL event number."""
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("precheck_json", type=Path)
    parser.add_argument("output_json", type=Path)
    parser.add_argument("--yt-audit", action="append", default=[])
    parser.add_argument("--musicbrainz-json", type=Path, required=True)
    parser.add_argument("--video-id", action="append", default=[])
    args = parser.parse_args()

    payload = _load(args.precheck_json)
    yt_by_key: dict[tuple[str, int], dict[str, Any]] = {}
    yt_sources: list[str] = []
    for raw_path in args.yt_audit:
        path = Path(raw_path)
        yt_sources.append(str(path))
        audit = _load(path)
        results_by_key = {str(row.get("key")): row for row in audit.get("results", [])}
        for row in audit.get("row_overrides", []):
            key = (str(row.get("video_id")), int(row.get("index")))
            enriched = dict(row)
            search_result = results_by_key.get(str(row.get("search_key")), {})
            for field in ("url", "reason", "result", "query"):
                if field in search_result:
                    enriched[field] = search_result[field]
            current = yt_by_key.get(key)
            if current is None or enriched.get("status") == "verified_source":
                yt_by_key[key] = enriched

    mb = _load(args.musicbrainz_json)
    mb_by_key: dict[tuple[str, int], dict[str, Any]] = {}
    for row in mb.get("verified", []):
        key = (str(row.get("video_id")), int(row.get("event_number")))
        mb_by_key[key] = row

    overrides: list[dict[str, Any]] = []
    needs_review: list[dict[str, Any]] = []
    comment_rows = 0
    union_verified = 0
    for item in payload.get("items", []):
        video_id = str(item.get("video_id") or "")
        if args.video_id and video_id not in set(args.video_id):
            continue
        for row in item.get("slice_decisions", []):
            if row.get("decision") != "use_comment":
                continue
            comment_rows += 1
            index = int(row.get("index"))
            event_number = int(row.get("event_number"))
            key = (video_id, index)
            yt = yt_by_key.get(key, {})
            mb_row = mb_by_key.get((video_id, event_number))
            if yt.get("status") == "verified_source":
                evidence = str(yt.get("evidence") or "")
                source = "yt-dlp"
            elif mb_row:
                selected = mb_row.get("selected") or {}
                url = str(selected.get("url") or "")
                evidence = f"MusicBrainz recording identity: {url}"
                source = "MusicBrainz"
            else:
                evidence = ""
                source = ""
            if evidence:
                overrides.append(
                    {
                        "video_id": video_id,
                        "index": index,
                        "event_number": event_number,
                        "song": row.get("song"),
                        "artist": row.get("artist"),
                        "status": "verified_source",
                        "source": source,
                        "evidence": evidence,
                        "yt_result": yt.get("result", {}),
                    }
                )
                union_verified += 1
            else:
                needs_review.append(
                    {
                        "video_id": video_id,
                        "index": index,
                        "event_number": event_number,
                        "song": row.get("song"),
                        "artist": row.get("artist"),
                        "yt_status": yt.get("status", "not_searched"),
                        "yt_reason": yt.get("reason", ""),
                        "yt_url": yt.get("url", ""),
                        "yt_title": yt.get("result", {}).get("title", ""),
                        "yt_channel": yt.get("result", {}).get("channel", ""),
                        "musicbrainz_status": "unresolved",
                    }
                )

    result = {
        "schema": "comment-identity-union-v1",
        "source_precheck": str(args.precheck_json),
        "yt_audits": yt_sources,
        "musicbrainz_json": str(args.musicbrainz_json),
        "comment_row_count": comment_rows,
        "union_verified_count": union_verified,
        "union_needs_review_count": len(needs_review),
        "row_overrides": overrides,
        "needs_review": needs_review,
    }
    _write(args.output_json, result)
    print(json.dumps({
        "output": str(args.output_json),
        "comment_rows": comment_rows,
        "union_verified": union_verified,
        "needs_review": len(needs_review),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
