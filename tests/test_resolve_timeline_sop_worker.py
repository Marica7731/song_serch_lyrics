from pathlib import Path

import pytest

from scripts import resolve_timeline_sop_batch_worker
from scripts.resolve_timeline_sop_worker import _verify_preexisting_render_outputs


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
