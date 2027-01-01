import hashlib
from types import SimpleNamespace

import pytest

from scripts import timeline_number_sop as sop
from scripts.chatgpt_web_bridge import build_gpt_handoff_message
from scripts.resolve_timeline_sop_worker import _timeline_source_items


VIDEO = "0123456789a"


def supply(root):
    data = f"## [{VIDEO}]\n01. Example".encode()
    (root / "review").mkdir()
    (root / "review/songlist.md").write_bytes(data)
    sop._atomic_json(root / "timeline_request.json", {
        "run_id": root.name, "biliup_uid": 2, "songlist_sha256": hashlib.sha256(data).hexdigest(),
        "prepared_imports": {VIDEO: 1},
    })


def test_chosen_uploader_is_verified_and_never_replaced():
    def call(name, args):
        if name == "list_accounts":
            return [{"uid": 1}, {"uid": "2"}, {"uid": 3, "expired": True}]
        assert name == "verify_account_session" and args == {"uid": 2}
        return {"uid": 2, "state": "authenticated"}

    client = SimpleNamespace(call_tool=call)
    assert sop._select_account(client, 2) == 2
    for uid in (None, 3, 4):
        with pytest.raises(RuntimeError):
            sop._select_account(client, uid)


def test_reviewed_media_is_exact_and_detects_changed_files(tmp_path):
    supply(tmp_path)
    assert sop._reviewed_import_files(tmp_path, VIDEO) == []
    assert sop._reviewed_import_files(tmp_path, "other") is None
    folder = tmp_path / f"[{VIDEO}]"
    folder.mkdir()
    path = folder / "V1-0001 Song.mp4"
    path.write_bytes(b"fixture")
    sop._atomic_json(tmp_path / "review" / f"{VIDEO}.json", {
        "video_id": VIDEO,
        "files": [{"path": str(path), "size": 7, "mtime_ns": path.stat().st_mtime_ns}],
    })
    assert sop._reviewed_import_files(tmp_path, VIDEO) == [path]
    path.write_bytes(b"modified")
    with pytest.raises(ValueError, match="changed"):
        sop._reviewed_import_files(tmp_path, VIDEO)


@pytest.mark.parametrize("late", [False, True])
def test_supplied_songlist_prevents_send_including_after_context_failure(tmp_path, monkeypatch, late):
    root = tmp_path / "run"
    root.mkdir()
    monkeypatch.setattr(sop, "RUNS_ROOT", tmp_path)
    monkeypatch.setattr(sop, "MAIN_POLL_SECONDS", 0.01)
    monkeypatch.setattr(sop, "_notify_timeline_terminal", lambda *args: True)
    monkeypatch.setattr(sop, "_prepare_short_slice_import_plan", lambda rr, sources: sources)
    monkeypatch.setattr(sop, "_gpt_v3_context_retry_delay", lambda *args: 0)
    monkeypatch.setattr(sop, "_write_timing_report", lambda *args: root / "timing.md")
    monkeypatch.setattr(sop, "_start_asr", lambda *args: pytest.fail("unexpected ASR"))
    sop._atomic_json(root / "timeline_sources.json", {"sources": [{"video_id": VIDEO}]})
    sop._atomic_json(root / "resolve_render_state.json", {
        "terminal": True, "export_state": "completed", "render_state": "completed",
    })
    sop._atomic_json(root / "resolve_export_ready.json", {"source_count": 1})
    sop._atomic_json(root / "biliup_imports" / f"{VIDEO}.json", {
        "video_id": VIDEO, "session_id": "saved", "status": "completed", "template_name": "template",
        "part_count": 1, "queue_readback_count": 1, "uid": 2,
    })
    calls = []

    def preflight(**kwargs):
        calls.append(True)
        assert late and len(calls) == 1
        supply(root)
        raise RuntimeError("V3 命名上下文批量 MCP 请求失败")

    monkeypatch.setattr(sop, "_prepare_publish_and_send", preflight)
    if late:
        sop._atomic_json(root / "asr_log_receipt.json", {"path": str(root / "timeline_sources.json")})
        monkeypatch.setattr(sop, "_parse_asr_terminal_json", lambda *args: {"folders": 1})
    else:
        supply(root)
    assert sop.run_timeline_sop(1, _prepared_run_root=root, _external_resolve_worker=True) == 0
    state = sop._read_json(root / "timeline_sop_state.json")
    assert len(calls) == int(late)
    assert sop._timeline_run_has_valid_completion(root, state)
    assert sop._batch_child_state_is_completed(state, root)
    assert not sop._has_submitted_gpt_receipt(root)
    assert state["required_lane_states"]["private_publish_and_web_gpt"] == "skipped"
    inspection = sop.inspect_timeline_run(root)
    assert not inspection["gpt_resume_allowed"]
    assert "supplied songlist" in inspection["next_action"]["gpt"]
    with pytest.raises(ValueError, match="supplied songlist"):
        sop.resume_timeline_gpt(root)
    (root / "review/songlist.md").write_text("unrelated")
    assert not sop._timeline_run_has_valid_completion(root, state)


def test_named_compound_needs_exact_export_and_media_pool_name():
    stem = f"[{VIDEO}]source"
    media = SimpleNamespace(GetName=lambda: stem, GetClipProperty=lambda: {"File Name": stem})
    clip = SimpleNamespace(GetMediaPoolItem=lambda: media, GetStart=lambda: 10, GetEnd=lambda: 50)
    timeline = SimpleNamespace(GetTrackCount=lambda *a: 1, GetItemListInTrack=lambda *a: [clip])
    sources = [{"video_id": VIDEO, "expected_count": 1, "source_name": stem + ".mp4"}]
    assert _timeline_source_items(timeline, sources)[0]["video_id"] == VIDEO
    media.GetClipProperty = lambda: {"File Name": "Compound Clip 1"}
    with pytest.raises(RuntimeError, match="clip count"):
        _timeline_source_items(timeline, sources)


def test_handoff_does_not_assume_visibility():
    url = "https://raw.githubusercontent.com/example/repo/main/file"
    text = build_gpt_handoff_message(1, [url])
    assert url in text and "私有" not in text and "无法访问" in text
