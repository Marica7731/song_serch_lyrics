"""Merge catalog-backed song identities into comment_event_overrides.json.

Catalog reports are produced by query_itunes_title_matches.py.  Only rows in a
report's ``verified`` list are accepted, and every accepted row must still pass
the same final naming gate as production songlists.  A small manual override
file may be supplied for ASR-confirmed or catalog-normalized identities; manual
entries win, but they must contain an independent HTTP(S) evidence URL.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.songfind.comment_precheck import (  # noqa: E402
    final_song_identity_error,
    has_independent_verification_evidence,
)


def _load_object(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return data


def _validated_identity(
    video_id: str,
    event_number: int,
    payload: dict[str, Any],
    *,
    source: str,
) -> dict[str, str]:
    title = str(payload.get("title") or payload.get("song") or "").strip()
    artist = str(payload.get("artist") or "").strip()
    evidence = str(payload.get("evidence") or "").strip()
    error = final_song_identity_error(title, artist)
    if error:
        raise ValueError(
            f"{source}: {video_id} event #{event_number}: {title} / {artist}: {error}"
        )
    if not has_independent_verification_evidence(evidence):
        raise ValueError(
            f"{source}: {video_id} event #{event_number} has no independent evidence URL"
        )
    return {"title": title, "artist": artist, "evidence": evidence}


def merge_reports(
    report_paths: list[Path],
    *,
    manual_path: Path | None = None,
    manual_paths: list[Path] | None = None,
) -> tuple[dict[str, dict[str, dict[str, str]]], dict[str, Any]]:
    merged: dict[tuple[str, int], dict[str, str]] = {}
    provenance: dict[tuple[str, int], list[str]] = {}
    rejected: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    catalog_keys: set[tuple[str, int]] = set()

    for report_path in report_paths:
        report = _load_object(report_path)
        provider = str(report.get("source") or report_path.name)
        for raw in report.get("verified", []):
            if not isinstance(raw, dict):
                continue
            video_id = str(raw.get("video_id") or "").strip()
            event_number = int(raw.get("event_number") or 0)
            selected = raw.get("selected") if isinstance(raw.get("selected"), dict) else {}
            candidate = {
                "title": str(raw.get("title") or "").strip(),
                "artist": str(raw.get("artist") or "").strip(),
                "evidence": str(selected.get("url") or "").strip(),
            }
            try:
                identity = _validated_identity(
                    video_id,
                    event_number,
                    candidate,
                    source=provider,
                )
            except ValueError as exc:
                rejected.append(
                    {
                        "video_id": video_id,
                        "event_number": event_number,
                        "provider": provider,
                        "error": str(exc),
                    }
                )
                continue
            key = (video_id, event_number)
            existing = merged.get(key)
            if existing and (
                existing["title"],
                existing["artist"],
            ) != (identity["title"], identity["artist"]):
                conflicts.append(
                    {
                        "video_id": video_id,
                        "event_number": event_number,
                        "existing": existing,
                        "incoming": identity,
                        "provider": provider,
                    }
                )
                continue
            if existing is None:
                merged[key] = identity
            catalog_keys.add(key)
            provenance.setdefault(key, []).append(provider)

    resolved_manual_paths = list(manual_paths or [])
    if manual_path is not None:
        resolved_manual_paths.insert(0, manual_path)

    manual_count = 0
    for current_manual_path in resolved_manual_paths:
        manual = _load_object(current_manual_path)
        for video_id, raw_events in manual.items():
            if not isinstance(raw_events, dict):
                raise ValueError(
                    f"{current_manual_path}: {video_id} must map to an object"
                )
            for raw_event_number, raw_identity in raw_events.items():
                if not isinstance(raw_identity, dict):
                    raise ValueError(
                        f"{current_manual_path}: {video_id} event "
                        f"{raw_event_number} must be an object"
                    )
                event_number = int(raw_event_number)
                identity = _validated_identity(
                    video_id,
                    event_number,
                    raw_identity,
                    source=str(current_manual_path),
                )
                key = (video_id, event_number)
                merged[key] = identity
                provenance[key] = [f"manual:{current_manual_path.name}"]
                manual_count += 1

    overrides: dict[str, dict[str, dict[str, str]]] = {}
    for (video_id, event_number), identity in sorted(merged.items()):
        overrides.setdefault(video_id, {})[str(event_number)] = identity
    audit = {
        "schema_version": 1,
        "catalog_reports": [str(path) for path in report_paths],
        "manual_overrides": [str(path) for path in resolved_manual_paths],
        "catalog_verified_event_count": len(catalog_keys),
        "manual_event_count": manual_count,
        "merged_event_count": len(merged),
        "rejected_count": len(rejected),
        "conflict_count": len(conflicts),
        "rejected": rejected,
        "conflicts": conflicts,
        "provenance": {
            f"{video_id}#{event_number}": sources
            for (video_id, event_number), sources in sorted(provenance.items())
        },
    }
    return overrides, audit


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--catalog-report", type=Path, action="append", required=True)
    parser.add_argument("--manual-overrides", type=Path, action="append")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--audit-output", type=Path)
    args = parser.parse_args()

    report_paths = [path.resolve() for path in args.catalog_report]
    manual_paths = [path.resolve() for path in (args.manual_overrides or [])]
    overrides, audit = merge_reports(report_paths, manual_paths=manual_paths)
    output = args.output.resolve()
    output.write_text(
        json.dumps(overrides, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    if args.audit_output:
        args.audit_output.resolve().write_text(
            json.dumps(audit, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    print(
        "MERGE_OK "
        f"catalog={audit['catalog_verified_event_count']} "
        f"manual={audit['manual_event_count']} "
        f"merged={audit['merged_event_count']} "
        f"rejected={audit['rejected_count']} "
        f"conflicts={audit['conflict_count']} "
        f"output={output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
