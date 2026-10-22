from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import asr_only_gpt_timestamp as workflow
from scripts.chatgpt_default_browser_bridge import BridgeError, JobBroker


def _prepare_tab(broker: JobBroker, client_request_id: str, timeline_number: int = 997) -> str:
    tab = broker.request_tab(timeline_number=timeline_number, client_request_id=client_request_id)
    broker._tab_requests[tab["request_id"]]["status"] = "ready"
    return tab["request_id"]


def test_validate_bvid_and_build_anonymous_prompt():
    assert workflow.validate_bvid(" BV1ZehV6LEMc ") == "BV1ZehV6LEMc"
    with pytest.raises(workflow.RunError):
        workflow.validate_bvid("not-a-bvid")

    prompt = workflow.build_anonymous_prompt("1\n00:00:01,000 --> 00:00:02,000\n歌詞")
    assert "BV1ZehV6LEMc" not in prompt
    assert "http" not in prompt
    assert "歌詞" in prompt


def test_filter_confident_song_lines_drops_only_uncertain_rows():
    answer = """0:05:45-0:09:46 ライオン - May'n／中島愛
0:22:30 God knows... - 平野綾
0:27:00 My Dearest - supercell
0:37:07-0:40:42 忘れてください - ヨルシカ
0:41:45-0:44:57 すずめ - RADWIMPS feat. 十明
0:52:35-0:56:58 Stellar Stellar - 星街すいせい
0:59:00 不确定 - unknown
可能是某首歌
"""
    songs, uncertain_count = workflow.filter_confident_song_lines(answer)
    assert len(songs) == 6
    assert uncertain_count == 1
    assert songs[0] == "0:05:45-0:09:46 01. ライオン - May'n／中島愛"
    assert songs[-1] == "0:52:35-0:56:58 06. Stellar Stellar - 星街すいせい"


def test_filter_accepts_compact_minute_second_timestamps_and_unicode_dash():
    songs, uncertain_count = workflow.filter_confident_song_lines("05:45–09:46 曲名 — 歌手")
    assert songs == ["05:45-09:46 01. 曲名 - 歌手"]
    assert uncertain_count == 0


def test_build_songlist_writes_lf_bytes_on_windows(tmp_path: Path):
    answer = tmp_path / "answer.md"
    answer.write_text("00:05:00-00:06:00 曲名 - 歌手\n", encoding="utf-8")
    srt = tmp_path / "asr.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\n词\n", encoding="utf-8")

    output = workflow.build_songlist(tmp_path, "BV1ZehV6LEMc", answer, srt, {"stages": {}})

    assert b"\r" not in output.read_bytes()


def test_ensure_download_adopts_first_manual_receipt_schema(tmp_path: Path):
    audio = tmp_path / "source.m4a"
    audio.write_bytes(b"validated audio")
    digest = workflow.sha256_file(audio).upper()
    receipt = {
        "bvid": "BV1ZehV6LEMc",
        "input_file": audio.name,
        "input_bytes": audio.stat().st_size,
        "input_sha256": digest,
    }
    (tmp_path / "audio_receipt.json").write_text(json.dumps(receipt), encoding="utf-8")

    assert workflow.ensure_download(tmp_path, "BV1ZehV6LEMc", {}, "unused") == audio


def test_download_mismatch_stops_without_repeating_download(tmp_path: Path):
    audio = tmp_path / "source.m4a"
    audio.write_bytes(b"validated audio")
    (tmp_path / "audio_receipt.json").write_text(
        json.dumps({"input_file": audio.name, "input_bytes": 999, "input_sha256": "bad"}),
        encoding="utf-8",
    )
    with pytest.raises(workflow.RunError, match="不重复下载"):
        workflow.ensure_download(tmp_path, "BV1ZehV6LEMc", {}, "unused")


def test_single_video_entrypoint_starts_from_external_working_directory(tmp_path: Path):
    script = workflow.REPO_ROOT / "scripts" / "asr_only_gpt_timestamp.py"
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(script), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "ASR-only GPT timestamp songlist" in result.stdout


def test_feishu_file_sender_decodes_remote_utf8_receipt_without_retrying(tmp_path: Path, monkeypatch):
    run_root = tmp_path / "run"
    run_root.mkdir()
    songlist = run_root / "songlist.md"
    songlist.write_text("# ASR result\n", encoding="utf-8")
    calls: list[tuple[list[str], dict]] = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        stdout = "飞书文件已发送 message_id=om_test123 file_key=file_test456 bytes=14\n" if command[0] == "ssh" and "send_feishu_file.py" in command[-1] else ""
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(workflow.subprocess, "run", fake_run)

    receipt = workflow.send_file_to_feishu(run_root, songlist)

    assert receipt["status"] == "sent"
    assert receipt["message_id"] == "om_test123"
    assert receipt["file_key"] == "file_test456"
    assert len(calls) == 3
    assert all(calls[index][1].get("encoding") == "utf-8" for index in (0, 1))


def test_feishu_unknown_receipt_blocks_a_second_send(tmp_path: Path, monkeypatch):
    run_root = tmp_path / "run"
    run_root.mkdir()
    songlist = run_root / "songlist.md"
    songlist.write_text("# ASR result\n", encoding="utf-8")
    (run_root / "feishu_send_receipt.json").write_text(
        json.dumps({"status": "unknown"}), encoding="utf-8"
    )
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        raise AssertionError("unknown send status must not be retried")

    monkeypatch.setattr(workflow.subprocess, "run", fake_run)

    with pytest.raises(workflow.RunError, match="不自动重发"):
        workflow.send_file_to_feishu(run_root, songlist)
    assert calls == []


def test_answer_capture_is_opt_in_and_job_scoped(tmp_path: Path):
    broker = JobBroker(allowed_answer_root=tmp_path)
    answer_path = tmp_path / "answer.md"
    tab_id = _prepare_tab(broker, "tab-client-1")
    job = broker.submit(
        timeline_number=997,
        message="ASR only",
        prepared_tab_request_id=tab_id,
        client_request_id="job-client-1",
        capture_answer=True,
        answer_output_path=str(answer_path),
    )

    replay = broker.submit(
        timeline_number=997,
        message="ASR only",
        prepared_tab_request_id=tab_id,
        client_request_id="job-client-1",
        capture_answer=True,
        answer_output_path=str(answer_path),
    )
    assert replay["job_id"] == job["job_id"]
    assert replay["idempotent_replay"] == "true"
    pending = broker.pending_for_extension(extension_version="1.5.0")
    assert pending["jobs"][0]["capture_answer"] is True

    broker._jobs[job["job_id"]]["status"] = "submitted"
    captured = broker.capture_answer({"job_id": job["job_id"], "answer": "曲目"})
    assert captured["status"] == "captured"
    assert answer_path.read_text(encoding="utf-8") == "曲目"
    repeated = broker.capture_answer({"job_id": job["job_id"], "answer": "曲目"})
    assert repeated["idempotent_replay"] is True
    with pytest.raises(BridgeError, match="different answer"):
        broker.capture_answer({"job_id": job["job_id"], "answer": "另一个答案"})


def test_timeline_style_job_does_not_enable_answer_capture_by_default(tmp_path: Path):
    broker = JobBroker(allowed_answer_root=tmp_path)
    tab_id = _prepare_tab(broker, "tab-client-2", timeline_number=41)
    job = broker.submit(
        timeline_number=41,
        message="Timeline prompt",
        prepared_tab_request_id=tab_id,
    )
    pending = broker.pending_for_extension(extension_version="1.5.0")
    assert job["status"] == "queued"
    assert "capture_answer" not in pending["jobs"][0]
    broker._jobs[job["job_id"]]["status"] = "submitted"
    with pytest.raises(BridgeError, match="did not request answer capture"):
        broker.capture_answer({"job_id": job["job_id"], "answer": "not allowed"})


def test_send_and_capture_records_submission_status_without_keyword_collision(tmp_path: Path, monkeypatch):
    from scripts import chatgpt_web_bridge

    run_root = tmp_path / "run"
    run_root.mkdir()
    answer_path = run_root / "gpt_asr_only_timestamp_result.md"
    answer_text = "00:10 歌名 - 歌手\n"
    manifest = {"client_request_id": "asr-test-request", "diagnostic_number": 997, "stages": {}}

    monkeypatch.setattr(chatgpt_web_bridge, "load_bridge_settings", lambda _root: {"base_url": "http://127.0.0.1:18765", "project_id": ""})
    monkeypatch.setattr(
        chatgpt_web_bridge,
        "ensure_default_browser_bridge",
        lambda **_kwargs: {"health": {"extension_version": "1.5.0"}},
    )
    monkeypatch.setattr(
        chatgpt_web_bridge,
        "prepare_background_chatgpt_tab",
        lambda **_kwargs: {"request_id": "tab-request-1", "status": "ready"},
    )

    def fake_send(**kwargs):
        Path(kwargs["answer_output_path"]).write_text(answer_text, encoding="utf-8")
        return {"job_id": "job-1", "status": "submitted", "http_status": 200, "submitted_at": "2026-10-22T00:00:00Z"}

    monkeypatch.setattr(chatgpt_web_bridge, "send_to_default_browser_chatgpt", fake_send)
    monkeypatch.setattr(
        chatgpt_web_bridge,
        "read_default_browser_job_status",
        lambda *_args, **_kwargs: {
            "status": "submitted",
            "answer_capture_status": "captured",
            "answer_captured_at": "2026-10-22T00:00:01Z",
            "answer_sha256": workflow.sha256_file(answer_path),
            "answer_bytes": answer_path.stat().st_size,
        },
    )

    result = workflow.send_and_capture_answer(run_root, manifest, "https://example.invalid/asr.srt", 1)

    assert result == answer_path
    stage = manifest["stages"]["gpt_submit"]
    assert stage["status"] == "complete"
    assert stage["submission_status"] == "submitted"
    assert workflow.read_json(run_root / "chatgpt_send_receipt.json")["status"] == "submitted"


def test_send_and_capture_reconciles_existing_submitted_manual_readback(tmp_path: Path):
    run_root = tmp_path / "run"
    run_root.mkdir()
    answer_path = run_root / "gpt_asr_only_timestamp_result.md"
    answer_text = "00:10 歌名 - 歌手\n"
    answer_path.write_text(answer_text, encoding="utf-8")
    digest = workflow.sha256_file(answer_path)
    workflow.write_json(
        run_root / "chatgpt_send_receipt.json",
        {"status": "submitted", "job_id": "job-existing", "capture_answer": True, "http_status": 200},
    )
    workflow.write_json(
        run_root / "gpt_answer_receipt.json",
        {"status": "manual_readback", "job_id": "job-existing", "bytes": answer_path.stat().st_size, "sha256": digest},
    )
    manifest = {
        "client_request_id": "asr-test-request",
        "diagnostic_number": 997,
        "stages": {"gpt_submit": {"status": "request_started"}},
    }

    result = workflow.send_and_capture_answer(run_root, manifest, "unused-after-submission", 1)

    assert result == answer_path
    assert manifest["stages"]["gpt_submit"]["status"] == "complete"
    assert manifest["stages"]["gpt_submit"]["submission_status"] == "submitted"
    assert manifest["stages"]["gpt_answer"]["status"] == "complete"
    assert manifest["stages"]["gpt_answer"]["readback_status"] == "manual_readback"


def test_capture_path_cannot_be_shared_by_two_jobs(tmp_path: Path):
    broker = JobBroker(allowed_answer_root=tmp_path)
    answer_path = tmp_path / "answer.md"
    first_tab = _prepare_tab(broker, "tab-client-3")
    broker.submit(
        timeline_number=997,
        message="first",
        prepared_tab_request_id=first_tab,
        client_request_id="job-client-3",
        capture_answer=True,
        answer_output_path=str(answer_path),
    )
    second_tab = _prepare_tab(broker, "tab-client-4")
    with pytest.raises(BridgeError, match="already assigned"):
        broker.submit(
            timeline_number=997,
            message="second",
            prepared_tab_request_id=second_tab,
            client_request_id="job-client-4",
            capture_answer=True,
            answer_output_path=str(answer_path),
        )
