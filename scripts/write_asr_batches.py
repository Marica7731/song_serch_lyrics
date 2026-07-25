"""Write bounded, per-video ASR target batches from comment precheck JSON."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def write_asr_batches(
    precheck_path: Path,
    *,
    output_dir: Path,
    video_ids: list[str] | None = None,
    batch_size: int = 10,
) -> dict[str, Any]:
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    payload = json.loads(precheck_path.read_text(encoding="utf-8-sig"))
    selected_ids = set(video_ids or [])
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "precheck_json": str(precheck_path),
        "batch_size": batch_size,
        "videos": [],
    }

    for item in payload["items"]:
        video_id = item["video_id"]
        if selected_ids and video_id not in selected_ids:
            continue
        needs_asr = [
            row for row in item["slice_decisions"] if row["decision"] == "needs_asr"
        ]
        local_rows = [row for row in needs_asr if row.get("local_file_path")]
        missing_rows = [row for row in needs_asr if not row.get("local_file_path")]
        if not needs_asr:
            continue
        batches: list[dict[str, Any]] = []
        for offset in range(0, len(local_rows), batch_size):
            rows = local_rows[offset : offset + batch_size]
            batch_number = len(batches) + 1
            targets_path = output_dir / f"{video_id}_batch{batch_number:02d}.txt"
            targets_path.write_text(
                "\n".join(row["local_file_path"] for row in rows) + "\n",
                encoding="utf-8",
            )
            first_path = Path(rows[0]["local_file_path"])
            transcript_dir = first_path.parent / "_lyrics_compare"
            batches.append(
                {
                    "batch": batch_number,
                    "targets_file": str(targets_path),
                    "output_dir": str(transcript_dir),
                    "event_numbers": [row["event_number"] for row in rows],
                    "target_count": len(rows),
                }
            )
        manifest["videos"].append(
            {
                "video_id": video_id,
                "needs_asr_count": len(needs_asr),
                "local_target_count": len(local_rows),
                "missing_local_count": len(missing_rows),
                "missing_event_numbers": [row["event_number"] for row in missing_rows],
                "batches": batches,
            }
        )

    if selected_ids:
        found_ids = {video["video_id"] for video in manifest["videos"]}
        missing_ids = sorted(selected_ids - found_ids)
        if missing_ids:
            raise ValueError(f"video IDs have no needs_asr rows: {', '.join(missing_ids)}")

    manifest_path = output_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    manifest["manifest"] = str(manifest_path)
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("precheck_json", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--video-id", action="append")
    parser.add_argument("--batch-size", type=int, default=10)
    args = parser.parse_args()

    manifest = write_asr_batches(
        args.precheck_json.resolve(),
        output_dir=args.output_dir.resolve(),
        video_ids=args.video_id,
        batch_size=args.batch_size,
    )
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
