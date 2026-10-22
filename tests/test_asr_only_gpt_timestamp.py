from __future__ import annotations

import json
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
