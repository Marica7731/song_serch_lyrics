import json
from pathlib import Path

import pytest

from scripts import resolve_timeline_sop_batch_worker
from scripts import resolve_timeline_sop_worker
from scripts.resolve_timeline_sop_worker import (
    _load_verified_existing_exports,
    _verify_preexisting_render_outputs,
)


def test_timeline_status_tracks_active_recovery_range_until_all_complete():
    done = {"JobStatus": "Complete", "CompletionPercentage": 100}
    active = {"JobStatus": "Rendering", "CompletionPercentage": 39}
    ready = {"JobStatus": "Ready", "CompletionPercentage": 0}
    failed = {"JobStatus": "Failed", "CompletionPercentage": 29}
    pick = resolve_timeline_sop_batch_worker._timeline_job_status
    jobs = [{"status": s} for s in (done, active, ready, ready)]
    assert pick(jobs) == active
    jobs[1]["status"] = done
    assert pick(jobs) == ready
    jobs[2]["status"] = failed
    jobs[3]["status"] = active
    assert pick(jobs) == failed
    jobs[2]["status"] = done
    assert pick(jobs) == active
    jobs[3]["status"] = done
    assert pick(jobs) == done
    assert pick([{"status": active}]) == active


def test_fresh_resolve_status_clears_stale_observer_errors():
    receipt = {
        "render_state": "timed_out",
        "render_error": "stale PermissionError while another timeline receipt was written",
        "error": "stale observer failure",
        "render_job_id": "job-1",
    }

    resolve_timeline_sop_batch_worker._clear_stale_observer_errors(receipt)

    assert receipt["render_state"] == "timed_out"
    assert receipt["render_job_id"] == "job-1"
    assert "render_error" not in receipt
    assert "error" not in receipt
    assert receipt["reconciled_observer_errors"] == [
        {
            "timestamp": receipt["reconciled_observer_errors"][0]["timestamp"],
            "superseded_by": "fresh Resolve job status",
            "render_error": "stale PermissionError while another timeline receipt was written",
            "error": "stale observer failure",
        }
    ]


def test_first_observed_rendering_status_sets_start_time_but_queued_does_not():
    receipt = {"render_state": "queued"}

    assert not resolve_timeline_sop_batch_worker._mark_render_started_from_observed_status(
        receipt, "Ready", timestamp="2026-10-18T05:18:39.416+08:00", epoch=1792271919.416
    )
    assert "render_started_at" not in receipt

    assert resolve_timeline_sop_batch_worker._mark_render_started_from_observed_status(
        receipt, "Rendering", timestamp="2026-10-18T05:18:39.416+08:00", epoch=1792271919.416
    )
    assert receipt["render_started_at"] == "2026-10-18T05:18:39.416+08:00"
    assert receipt["render_started_epoch"] == 1792271919.416
    assert not resolve_timeline_sop_batch_worker._mark_render_started_from_observed_status(
        receipt, "Rendering", timestamp="2026-10-18T05:18:49.416+08:00", epoch=1792271929.416
    )


def _source(source_name: str) -> dict:
    return {
        "video_id": "AAAAAAAAAAA",
        "source_name": source_name + ".mp4",
        "folder_name": source_name,
        "expected_count": 2,
        "event_numbers": [1, 2],
    }


def test_reuses_complete_preexisting_output_only_after_ffprobe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    source_name = "[2026-10-15][AAAAAAAAAAA] example"
    folder = tmp_path / source_name
    folder.mkdir()
    for event in (1, 2):
        (folder / f"V1-{event:04d}_{source_name}.mp4").write_bytes(b"media")
    monkeypatch.setattr(resolve_timeline_sop_batch_worker, "_ffprobe_rendered_mp4", lambda _path: True)

    result = _verify_preexisting_render_outputs(tmp_path, [_source(source_name)])

    assert result is not None
    assert len(result["files"]) == 2
    assert result["audit"]["status"] == "passed"
    assert result["audit"]["ffprobe"] == {"checked": 2, "valid": 2, "status": "passed"}


def test_rejects_partial_preexisting_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    source_name = "[2026-10-15][AAAAAAAAAAA] example"
    folder = tmp_path / source_name
    folder.mkdir()
    (folder / f"V1-0001_{source_name}.mp4").write_bytes(b"media")
    monkeypatch.setattr(resolve_timeline_sop_batch_worker, "_ffprobe_rendered_mp4", lambda _path: True)

    with pytest.raises(RuntimeError, match="do not match|incomplete"):
        _verify_preexisting_render_outputs(tmp_path, [_source(source_name)])


def test_renders_when_no_preexisting_output_exists(tmp_path: Path):
    source_name = "[2026-10-15][AAAAAAAAAAA] example"

    assert _verify_preexisting_render_outputs(tmp_path, [_source(source_name)]) is None


def test_reuses_existing_exports_only_when_live_timeline_and_manifest_match(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    source = _source("[2026-10-15][AAAAAAAAAAA] example")
    timeline_number = 36
    timeline_name = "Timeline 36"
    project_name = "Test Project"
    timeline_unique_id = "timeline-unique-id"
    ale_path = tmp_path / "Timeline 36.ale"
    edl_path = tmp_path / "Timeline 36.edl"
    ale_path.write_text("ALE", encoding="utf-8")
    edl_path.write_text("EDL", encoding="utf-8")
    ready = {
        "timestamp": "2026-10-15T20:51:38+08:00",
        "timeline_number": timeline_number,
        "timeline_name": timeline_name,
        "project_name": project_name,
        "timeline_unique_id": timeline_unique_id,
        "ale_path": str(ale_path),
        "edl_path": str(edl_path),
        "source_count": 1,
        "event_count": 2,
        "unknown_event_count": 0,
    }
    (tmp_path / "resolve_export_ready.json").write_text(json.dumps(ready), encoding="utf-8")
    (tmp_path / "timeline_sources.json").write_text(
        json.dumps(
            {
                "timeline_number": timeline_number,
                "project_name": project_name,
                "timeline_unique_id": timeline_unique_id,
                "exports": [
                    {"path": str(ale_path), "bytes": ale_path.stat().st_size},
                    {"path": str(edl_path), "bytes": edl_path.stat().st_size},
                ],
                "sources": [source],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(resolve_timeline_sop_worker, "_resolve_sources", lambda _root: [source])
    monkeypatch.setattr(resolve_timeline_sop_worker, "_group_all_events_for_unknown", lambda _root: [])

    result = _load_verified_existing_exports(
        tmp_path,
        timeline_number=timeline_number,
        timeline_name=timeline_name,
        project_name=project_name,
        timeline_unique_id=timeline_unique_id,
    )

    assert result == (ready, [source])


def test_refuses_to_reuse_exports_from_a_different_live_timeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    source = _source("[2026-10-15][AAAAAAAAAAA] example")
    ale_path = tmp_path / "Timeline 36.ale"
    edl_path = tmp_path / "Timeline 36.edl"
    ale_path.write_text("ALE", encoding="utf-8")
    edl_path.write_text("EDL", encoding="utf-8")
    ready = {
        "timeline_number": 36,
        "timeline_name": "Timeline 36",
        "project_name": "Test Project",
        "timeline_unique_id": "old-timeline-id",
        "ale_path": str(ale_path),
        "edl_path": str(edl_path),
        "source_count": 1,
        "event_count": 2,
        "unknown_event_count": 0,
    }
    (tmp_path / "resolve_export_ready.json").write_text(json.dumps(ready), encoding="utf-8")
    (tmp_path / "timeline_sources.json").write_text(
        json.dumps(
            {
                "timeline_number": 36,
                "project_name": "Test Project",
                "timeline_unique_id": "old-timeline-id",
                "exports": [
                    {"path": str(ale_path), "bytes": ale_path.stat().st_size},
                    {"path": str(edl_path), "bytes": edl_path.stat().st_size},
                ],
                "sources": [source],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(resolve_timeline_sop_worker, "_resolve_sources", lambda _root: [source])
    monkeypatch.setattr(resolve_timeline_sop_worker, "_group_all_events_for_unknown", lambda _root: [])

    with pytest.raises(RuntimeError, match="does not match the live Resolve timeline"):
        _load_verified_existing_exports(
            tmp_path,
            timeline_number=36,
            timeline_name="Timeline 36",
            project_name="Test Project",
            timeline_unique_id="new-timeline-id",
        )
