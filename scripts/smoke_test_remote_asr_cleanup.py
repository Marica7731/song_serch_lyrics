"""Run one copied WAV on Mac and verify result return plus zero remote residue."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.transcribe.distributed import (  # noqa: E402
    build_required_tasks,
    run_remote_mac_tasks,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_wav", type=Path)
    parser.add_argument("--work-root", type=Path, required=True)
    parser.add_argument("--host", default="daily-song-list-mac")
    parser.add_argument("--model", default="mlx-community/whisper-tiny-mlx")
    parser.add_argument("--timeout-seconds", type=int, default=1800)
    args = parser.parse_args()

    source = args.input_wav.resolve()
    if not source.is_file() or source.suffix.lower() != ".wav":
        raise ValueError(f"input must be an existing WAV: {source}")
    work_root = args.work_root.resolve()
    input_root = work_root / "input"
    input_root.mkdir(parents=True, exist_ok=True)
    copied = input_root / "V1-0001_smokeTEST01.wav"
    shutil.copy2(source, copied)
    primary_label = "mlx_whisper.tiny"
    tasks = build_required_tasks({"smokeTEST01": [str(copied)]}, primary_label)
    job_id = hashlib.sha256(f"remote-smoke:{time.time_ns()}".encode()).hexdigest()[:16]
    progress_events: list[dict] = []

    def progress(payload: dict) -> None:
        event = dict(payload)
        progress_events.append(event)
        print("REMOTE_ASR_PROGRESS " + json.dumps(event, ensure_ascii=False, sort_keys=True), flush=True)

    report = run_remote_mac_tasks(
        tasks,
        host=args.host,
        work_root=work_root,
        repo_root=Path(__file__).resolve().parents[1],
        job_id=job_id,
        primary_label=primary_label,
        model=args.model,
        language="auto",
        timeout_seconds=args.timeout_seconds,
        progress_callback=progress,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    observed_events = {str(event.get("event") or "") for event in progress_events}
    required_events = {
        "worker_started",
        "task_started",
        "task_finished",
        "worker_finished",
        "cleanup_finished",
    }
    success = (
        report.get("planned") == 1
        and report.get("completed") == 1
        and report.get("failed") == 0
        and report.get("cleanup_verified") is True
        and report.get("return_code") == 0
        and required_events <= observed_events
    )
    print(
        "REMOTE_ASR_CLEANUP_SMOKE_OK"
        if success
        else "REMOTE_ASR_CLEANUP_SMOKE_FAILED"
    )
    return 0 if success else 2


if __name__ == "__main__":
    raise SystemExit(main())
