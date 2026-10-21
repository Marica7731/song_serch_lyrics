from __future__ import annotations

import json
from pathlib import Path

from app.songfind.short_slice_policy import importable_event_numbers, short_slice_details
from scripts.timeline_number_sop import _cleanup_short_rendered_clips


VIDEO_ID = "XqIXV1eAk78"
SOURCE_NAME = f"[2026-10-12][{VIDEO_ID}] sample.mp4"


def _source_plan() -> dict:
    return {
        "video_id": VIDEO_ID,
        "source_name": SOURCE_NAME,
        "expected_count": 3,
        "render_expected_count": 3,
        "import_expected_count": 2,
        "short_slice_events": [{"event_number": 32, "edl_duration_seconds": 0.066667}],
    }


def test_short_slice_threshold_excludes_15_and_under_and_keeps_over_15():
    durations = {VIDEO_ID: {31: 14.999, 32: 15.0, 33: 15.001}}

    assert [item["event_number"] for item in short_slice_details(durations)[VIDEO_ID]] == [31, 32]
    assert importable_event_numbers(durations, VIDEO_ID) == {33}


def test_rendered_short_clip_is_removed_before_import_and_other_parts_remain(tmp_path: Path):
    output_root = tmp_path / "render"
    run_root = tmp_path / "run"
    folder = output_root / Path(SOURCE_NAME).stem
    folder.mkdir(parents=True)
    names = [
        f"V1-{number:04d}_{Path(SOURCE_NAME).stem}.mp4"
        for number in (31, 32, 33)
    ]
    for name in names:
        (folder / name).write_bytes(b"rendered")

    receipt = _cleanup_short_rendered_clips(output_root, run_root, _source_plan())

    assert receipt["status"] == "completed"
    assert receipt["deleted_count"] == 1
    assert sorted(path.name for path in folder.glob("V1-*.mp4")) == [names[0], names[2]]
    saved = json.loads((run_root / "short_clip_cleanup" / f"{VIDEO_ID}.json").read_text(encoding="utf-8"))
    assert saved["clips"][0]["state"] == "deleted"
    assert len(saved["remaining_files"]) == 2
    log = (run_root / "logs" / "short_clip_cleanup.jsonl").read_text(encoding="utf-8")
    assert "delete_rendered_short_clip" in log
    assert "rendered_short_clip_deleted" in log


def test_short_clip_cleanup_recovers_delete_intent_after_restart(tmp_path: Path):
    output_root = tmp_path / "render"
    run_root = tmp_path / "run"
    folder = output_root / Path(SOURCE_NAME).stem
    folder.mkdir(parents=True)
    names = [
        f"V1-{number:04d}_{Path(SOURCE_NAME).stem}.mp4"
        for number in (31, 33)
    ]
    for name in names:
        (folder / name).write_bytes(b"rendered")
    receipt_path = run_root / "short_clip_cleanup" / f"{VIDEO_ID}.json"
    receipt_path.parent.mkdir(parents=True)
    receipt_path.write_text(
        json.dumps(
            {
                "video_id": VIDEO_ID,
                "status": "cleaning",
                "clips": [
                    {"event_number": 32, "state": "delete_pending", "file_name": f"V1-0032_{Path(SOURCE_NAME).stem}.mp4"}
                ],
            }
        ),
        encoding="utf-8",
    )

    receipt = _cleanup_short_rendered_clips(output_root, run_root, _source_plan())

    assert receipt["status"] == "completed"
    assert receipt["clips"][0]["state"] == "deleted"
    assert receipt["clips"][0]["recovered_after_restart"] is True
    assert sorted(path.name for path in folder.glob("V1-*.mp4")) == names
