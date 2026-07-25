"""Run one bounded ASR batch selected from a generated manifest."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any


def select_batch(manifest: dict[str, Any], video_id: str, batch_number: int) -> dict[str, Any]:
    for video in manifest.get("videos", []):
        if video.get("video_id") != video_id:
            continue
        for batch in video.get("batches", []):
            if batch.get("batch") == batch_number:
                return batch
        raise ValueError(f"{video_id}: batch {batch_number} not found")
    raise ValueError(f"{video_id}: not found in manifest")


def build_command(repo_root: Path, batch: dict[str, Any]) -> list[str]:
    runner = repo_root / "run_files_transcribe.bat"
    if not runner.is_file():
        raise FileNotFoundError(f"runner not found: {runner}")
    targets_file = Path(batch["targets_file"])
    if not targets_file.is_file():
        raise FileNotFoundError(f"targets file not found: {targets_file}")
    output_dir = Path(batch["output_dir"])
    return [
        "cmd.exe",
        "/d",
        "/c",
        str(runner),
        "--targets-file",
        str(targets_file),
        "--output-dir",
        str(output_dir),
        "--no-publish-prompts",
    ]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--video-id", required=True)
    parser.add_argument("--batch", type=int, required=True)
    parser.add_argument("--timeout-seconds", type=int, default=1800)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.timeout_seconds <= 0:
        raise ValueError("timeout-seconds must be positive")
    manifest_path = args.manifest.resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    batch = select_batch(manifest, args.video_id, args.batch)
    repo_root = Path(__file__).resolve().parents[1]
    command = build_command(repo_root, batch)
    print(json.dumps({"command": command, "batch": batch}, ensure_ascii=False, indent=2))
    if args.dry_run:
        return 0
    try:
        completed = subprocess.run(
            command,
            cwd=repo_root,
            timeout=args.timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        print(
            f"ASR batch timed out after {args.timeout_seconds}s: "
            f"{args.video_id} batch {args.batch}",
            file=sys.stderr,
        )
        return 124
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
