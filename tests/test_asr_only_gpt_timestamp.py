from __future__ import annotations

import json
import hashlib
import subprocess
import sys
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import asr_only_gpt_timestamp as workflow
from scripts.chatgpt_default_browser_bridge import BridgeError, JobBroker


def _write_asr_wav(path: Path, seconds: float = 4.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\0\0" * int(16000 * seconds))


def test_ensure_asr_uses_whisper_ja_cuda_and_persists_model_receipt(tmp_path: Path, monkeypatch):
    from app.lyrics import asr_runner

    run_root = tmp_path / "BVtest_run"
    wav = run_root / "asr_input" / "asr_source.wav"
    _write_asr_wav(wav)
    calls: list[dict] = []

    def fake_transcribe(path: str, **kwargs):
        calls.append({"path": path, **kwargs})
        return {
            "text": "ゆーえふおー",
            "segments": [{"start": 0.2, "end": 1.35, "text": "ゆーえふおー"}],
            "inference_seconds": 0.75,
            "device": "cuda:0",
            "revision": workflow.ASR_ENGINE_REVISION,
            "adaptive_timeout": {"timeout_retry_count": 0},
        }

    monkeypatch.setattr(asr_runner, "transcribe_ja", fake_transcribe)
    model_root = tmp_path / "models"
    manifest = {"stages": {}}

    srt = workflow.ensure_asr(run_root, manifest, model_root)

    assert calls == [{
        "path": str(wav),
        "engine": "whisper_transformers",
        "model_size": "ja_760m",
        "language": "ja",
        "device": "cuda",
        "whisper_model_path": str(model_root),
    }]
    assert "00:00:00,200 --> 00:00:01,350" in srt.read_text(encoding="utf-8")
    receipt = json.loads((run_root / "asr_output" / "result.json").read_text(encoding="utf-8"))
    item = receipt["items"][0]
    assert receipt["model"] == workflow.ASR_MODEL
    assert receipt["model_sha256"] == workflow.ASR_MODEL_SHA256
    assert receipt["device"] == "cuda:0"
    assert item["device"] == "cuda:0"
    assert item["input_sha256"] == workflow.sha256_file(wav)
    assert item["srt_sha256"] == workflow.sha256_file(srt)
    assert manifest["stages"]["asr"]["status"] == "complete"
    assert manifest["stages"]["asr"]["device"] == "cuda:0"


def test_ensure_asr_marks_native_failure_failed_for_same_run_retry(tmp_path: Path, monkeypatch):
    from app.lyrics import asr_runner

    run_root = tmp_path / "BVtest_run"
    wav = run_root / "asr_input" / "asr_source.wav"
    _write_asr_wav(wav)
    manifest = {"stages": {}}

    def fail_transcription(*_args, **_kwargs):
        raise RuntimeError("transcription failed")

    monkeypatch.setattr(asr_runner, "transcribe_ja", fail_transcription)
    with pytest.raises(workflow.RunError, match="transcription failed"):
        workflow.ensure_asr(run_root, manifest, tmp_path / "models")

    assert manifest["stages"]["asr"]["status"] == "failed"
    assert manifest["stages"]["asr"]["error"] == "RuntimeError: transcription failed"
    assert "Traceback" in (run_root / "asr_worker.log").read_text(encoding="utf-8")


def test_asr_only_resume_runs_asr_in_existing_run_and_stops_before_delivery(tmp_path: Path, monkeypatch):
    bvid = "BV1tVyezBE69"
    runs_root = tmp_path / "single_video_timestamps"
    run_root = runs_root / f"{bvid}_20261225T211624_b18faf8e"
    wav = run_root / "asr_input" / "asr_source.wav"
    _write_asr_wav(wav)
    workflow.write_json(run_root / "run_manifest.json", {
        "run_id": run_root.name,
        "bvid": bvid,
        "status": "incomplete",
        "last_error": "old ASR failure",
        "stages": {"asr": {"status": "failed"}},
    })
    workflow.write_json(run_root / "audio_receipt.json", {
        "bvid": bvid,
        "wav_bytes": wav.stat().st_size,
        "wav_sha256": workflow.sha256_file(wav),
    })
    monkeypatch.setattr(workflow, "RUNS_ROOT", runs_root)
    calls: list[tuple[Path, Path]] = []

    def fake_ensure_asr(selected_root, manifest, model_root):
        srt = selected_root / "asr_output" / "srt" / "asr_source.srt"
        srt.parent.mkdir(parents=True, exist_ok=True)
        srt.write_text("1\n00:00:00,100 --> 00:00:00,400\nfixture\n", encoding="utf-8")
        calls.append((selected_root, Path(model_root)))
        return srt

    monkeypatch.setattr(workflow, "ensure_asr", fake_ensure_asr)
    monkeypatch.setattr(workflow, "publish_prompt", lambda *_args: pytest.fail("ASR-only must not publish"))
    monkeypatch.setattr(workflow, "send_and_capture_answer", lambda *_args: pytest.fail("ASR-only must not call GPT"))
    monkeypatch.setattr(workflow, "publish_result_to_github", lambda *_args: pytest.fail("ASR-only must not publish"))
    monkeypatch.setattr(workflow, "publish_timestamp_comment_to_wdc", lambda *_args: pytest.fail("ASR-only must not publish a comment"))

    exit_code = workflow.run(SimpleNamespace(
        bvid=bvid,
        resume=str(run_root),
        new_run=False,
        asr_only=True,
        publish_comment=False,
        send_feishu=False,
        model_root="",
    ))

    saved = workflow.read_json(run_root / "run_manifest.json")
    assert exit_code == 0
    assert calls == [(run_root, workflow.asr_model_root(""))]
    assert saved["run_id"] == run_root.name
    assert saved["status"] == "incomplete"
    assert "last_error" not in saved
    assert saved["stages"]["asr"]["status"] == "complete"


def test_ensure_asr_long_audio_uses_one_full_file_cuda_call(tmp_path: Path, monkeypatch):
    from app.lyrics import asr_runner

    run_root = tmp_path / "BVtest_long_run"
    wav = run_root / "asr_input" / "asr_source.wav"
    _write_asr_wav(wav, seconds=181)
    calls: list[dict] = []

    def fake_transcribe(path: str, **kwargs):
        with wave.open(path, "rb") as audio:
            duration = audio.getnframes() / audio.getframerate()
        calls.append({"path": Path(path), "duration": duration, **kwargs})
        return {
            "text": "long audio",
            "segments": [{"start": 180.2, "end": 180.8, "text": "long audio"}],
            "inference_seconds": 1.0,
            "device": "cuda:0",
            "revision": workflow.ASR_ENGINE_REVISION,
        }

    monkeypatch.setattr(asr_runner, "transcribe_ja", fake_transcribe)
    manifest = {"stages": {"asr": {"status": "running", "chunk_total": 70, "chunk_completed": 64, "error": "stale"}}}
    srt = workflow.ensure_asr(run_root, manifest, tmp_path / "models")

    assert len(calls) == 1
    assert calls[0]["path"] == wav
    assert calls[0]["duration"] == 181
    assert calls[0]["engine"] == "whisper_transformers"
    assert calls[0]["device"] == "cuda"
    assert "chunk_total" not in manifest["stages"]["asr"]
    assert "error" not in manifest["stages"]["asr"]
    assert "00:03:00,200 --> 00:03:00,800\nlong audio" in srt.read_text(encoding="utf-8")
    item = workflow.read_json(run_root / "asr_output" / "result.json")["items"][0]
    assert item["device"] == "cuda:0"


def test_ensure_asr_long_windows_checkpoint_and_restore_global_timestamps(tmp_path: Path, monkeypatch):
    from app.lyrics import asr_runner

    run_root = tmp_path / "BVtest_window_run"
    wav = run_root / "asr_input" / "asr_source.wav"
    _write_asr_wav(wav, seconds=25)
    monkeypatch.setattr(workflow, "ASR_LONG_WINDOW_CORE_SECONDS", 10)
    monkeypatch.setattr(workflow, "ASR_LEGACY_CHUNK_CORE_SECONDS", 4)
    monkeypatch.setattr(workflow, "ASR_LONG_WINDOW_CONTEXT_SECONDS", 2)
    calls: list[Path] = []

    def fake_transcribe(path: str, **_kwargs):
        calls.append(Path(path))
        with wave.open(path, "rb") as audio:
            duration = audio.getnframes() / audio.getframerate()
        local_start = 1.0 if len(calls) == 1 else 3.0
        return {
            "text": "speech",
            "segments": [{"start": local_start, "end": local_start + 1.0, "text": "speech"}],
            "inference_seconds": duration / 10,
            "device": "cuda:0",
            "revision": workflow.ASR_ENGINE_REVISION,
        }

    monkeypatch.setattr(asr_runner, "transcribe_ja", fake_transcribe)
    manifest = {"stages": {}}
    srt = workflow.ensure_asr(run_root, manifest, tmp_path / "models")

    assert len(calls) == 3
    assert all(path.parent == wav.parent for path in calls)
    assert not list(wav.parent.glob(".asr_source.whisper-window-*.wav"))
    rendered = srt.read_text(encoding="utf-8")
    assert "00:00:01,000 --> 00:00:02,000\nspeech" in rendered
    assert "00:00:11,000 --> 00:00:12,000\nspeech" in rendered
    assert "00:00:21,000 --> 00:00:22,000\nspeech" in rendered
    receipt = workflow.read_json(run_root / "asr_output" / "result.json")
    assert receipt["items"][0]["adaptive_timeout"]["window_count"] == 3


def test_ensure_asr_reuses_only_matching_whisper_cuda_receipt(tmp_path: Path, monkeypatch):
    from app.lyrics import asr_runner

    run_root = tmp_path / "BVtest_run"
    wav = run_root / "asr_input" / "asr_source.wav"
    _write_asr_wav(wav)
    output = run_root / "asr_output"
    srt = output / "srt" / "asr_source.srt"
    srt.parent.mkdir(parents=True)
    srt.write_text("1\n00:00:00,200 --> 00:00:01,350\nゆーえふおー\n", encoding="utf-8")
    workflow.write_json(
        output / "result.json",
        {
            "model": workflow.ASR_MODEL,
            "revision": workflow.ASR_ENGINE_REVISION,
            "model_sha256": workflow.ASR_MODEL_SHA256,
            "device": "cuda:0",
            "items": [{
                "status": "complete",
                "native_timestamps": True,
                "device": "cuda:0",
                "input_sha256": workflow.sha256_file(wav),
                "srt_sha256": workflow.sha256_file(srt),
            }],
        },
    )

    def should_not_run(*args, **kwargs):
        raise AssertionError("a matching completed ASR receipt must be reused")

    monkeypatch.setattr(asr_runner, "transcribe_ja", should_not_run)
    assert workflow.ensure_asr(run_root, {"stages": {}}, tmp_path / "models") == srt


def test_ensure_asr_preserves_foreign_model_artifact(tmp_path: Path, monkeypatch):
    from app.lyrics import asr_runner

    run_root = tmp_path / "BVtest_run"
    wav = run_root / "asr_input" / "asr_source.wav"
    _write_asr_wav(wav)
    output = run_root / "asr_output"
    srt = output / "srt" / "asr_source.srt"
    srt.parent.mkdir(parents=True)
    srt.write_text("Whisper output", encoding="utf-8")
    old_result = {
        "revision": "legacy-whisper-revision",
        "items": [{"status": "complete", "native_timestamps": True}],
    }
    workflow.write_json(output / "result.json", old_result)
    monkeypatch.setattr(
        asr_runner,
        "transcribe_ja",
        lambda *args, **kwargs: pytest.fail("must not rerun or overwrite a foreign result"),
    )

    with pytest.raises(workflow.RunError, match="已有其他模型"):
        workflow.ensure_asr(run_root, {"stages": {}}, tmp_path / "models")

    assert srt.read_text(encoding="utf-8") == "Whisper output"
    assert json.loads((output / "result.json").read_text(encoding="utf-8")) == old_result


def test_ensure_asr_does_not_reuse_cpu_result(tmp_path: Path, monkeypatch):
    from app.lyrics import asr_runner

    run_root = tmp_path / "BVtest_run"
    wav = run_root / "asr_input" / "asr_source.wav"
    _write_asr_wav(wav)
    output = run_root / "asr_output"
    srt = output / "srt" / "asr_source.srt"
    srt.parent.mkdir(parents=True)
    srt.write_text("CPU result", encoding="utf-8")
    cpu_result = {
        "model": workflow.ASR_MODEL,
        "revision": workflow.ASR_ENGINE_REVISION,
        "model_sha256": workflow.ASR_MODEL_SHA256,
        "device": "cpu",
        "items": [{
            "status": "complete",
            "native_timestamps": True,
            "device": "cpu",
            "input_sha256": workflow.sha256_file(wav),
            "srt_sha256": workflow.sha256_file(srt),
        }],
    }
    workflow.write_json(output / "result.json", cpu_result)
    monkeypatch.setattr(
        asr_runner,
        "transcribe_ja",
        lambda *args, **kwargs: pytest.fail("an unverified CPU receipt must not be treated as CUDA completion"),
    )

    with pytest.raises(workflow.RunError, match="非 CUDA 设备"):
        workflow.ensure_asr(run_root, {"stages": {}}, tmp_path / "models")

    assert srt.read_text(encoding="utf-8") == "CPU result"
    assert json.loads((output / "result.json").read_text(encoding="utf-8")) == cpu_result


def _prepare_tab(
    broker: JobBroker,
    client_request_id: str,
    timeline_number: int = 997,
    allow_composer_draft_replace: bool = False,
) -> str:
    tab = broker.request_tab(
        timeline_number=timeline_number,
        client_request_id=client_request_id,
        allow_composer_draft_replace=allow_composer_draft_replace,
    )
    broker._tab_requests[tab["request_id"]]["status"] = "ready"
    return tab["request_id"]


def test_asr_handoff_allows_and_replaces_nonempty_composer(tmp_path: Path):
    broker = JobBroker(allowed_answer_root=tmp_path)
    tab = broker.request_tab(timeline_number=997, allow_composer_draft_replace=True)
    pending_tab = broker.pending_tab_requests(extension_version="1.5.3")[0]
    assert pending_tab["allow_composer_draft_replace"] is True

    created = broker.tab_progress({
        "request_id": tab["request_id"],
        "event": "tab_created",
        "extension_version": "1.5.3",
    })
    assert created["accepted"] is True
    ready = broker.tab_progress({
        "request_id": tab["request_id"],
        "event": "page_ready",
        "has_composer": True,
        "composer_empty": False,
        "extension_version": "1.5.3",
    })
    assert ready["accepted"] is True

    job = broker.submit(
        timeline_number=997,
        message="ASR result request",
        prepared_tab_request_id=tab["request_id"],
        allow_composer_draft_replace=True,
    )
    offered = broker.pending_for_extension(extension_version="1.5.3")["jobs"][0]
    assert offered["allow_composer_draft_replace"] is True
    broker.progress({"job_id": job["job_id"], "event": "tab_created"})
    claimed = broker.poll({
        "job_id": job["job_id"],
        "origin": "https://chatgpt.com",
        "has_composer": True,
        "composer_empty": False,
    })
    assert claimed["job"]["allow_composer_draft_replace"] is True


def test_timeline_handoff_still_rejects_nonempty_composer(tmp_path: Path):
    broker = JobBroker(allowed_answer_root=tmp_path)
    tab = broker.request_tab(timeline_number=997)
    broker.pending_tab_requests(extension_version="1.5.3")
    broker.tab_progress({
        "request_id": tab["request_id"],
        "event": "tab_created",
        "extension_version": "1.5.3",
    })

    rejected = broker.tab_progress({
        "request_id": tab["request_id"],
        "event": "page_ready",
        "has_composer": True,
        "composer_empty": False,
        "extension_version": "1.5.3",
    })
    assert rejected == {"request_id": tab["request_id"], "accepted": False, "status": "tab_created"}

    ready_tab = _prepare_tab(broker, "timeline-poll-nonempty")
    job = broker.submit(timeline_number=997, message="timeline prompt", prepared_tab_request_id=ready_tab)
    broker.pending_for_extension(extension_version="1.5.3")
    broker.progress({"job_id": job["job_id"], "event": "tab_created"})
    assert broker.poll({
        "job_id": job["job_id"],
        "origin": "https://chatgpt.com",
        "has_composer": True,
        "composer_empty": False,
    }) == {"job": None}

def test_asr_tab_retry_wait_does_not_require_an_empty_composer(monkeypatch):
    health = {
        "extension_connected": True,
        "default_chatgpt_tab_ready": False,
        "composer_empty": False,
    }
    monkeypatch.setattr(workflow, "bridge_health", lambda _base_url: health)

    assert workflow.wait_for_safe_gpt_tab_recovery("http://127.0.0.1:18765", 0) == health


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
    assert songs == ["0:05:45-0:09:46 01. 曲名 - 歌手"]
    assert uncertain_count == 0


def test_filter_accepts_ordinal_before_hour_timestamp_and_drops_uncertain_rows():
    answer = """01. 01:07:30-01:07:44 はじまりの日 - スガシカオ feat. Mummy-D
22. 01:12:05-01:15:40 不确定 - unknown
03) 1:20:01-1:24:59 曲名 - 歌手
"""
    songs, uncertain_count = workflow.filter_confident_song_lines(answer)

    assert songs == [
        "1:07:30-1:07:44 01. はじまりの日 - スガシカオ feat. Mummy-D",
        "1:20:01-1:24:59 02. 曲名 - 歌手",
    ]
    assert uncertain_count == 1


def test_filter_preserves_legitimate_trailing_hyphen_in_song_title():
    songs, uncertain_count = workflow.filter_confident_song_lines(
        "05:45-09:46 Sha la la -アヤカシNIGHT- - 宇浦冴香"
    )

    assert songs == ["0:05:45-0:09:46 01. Sha la la -アヤカシNIGHT- - 宇浦冴香"]
    assert uncertain_count == 0


def test_filter_normalizes_mixed_minute_and_hour_timestamps():
    songs, uncertain_count = workflow.filter_confident_song_lines(
        "21:56-25:53 前半曲 - 歌手\n1:02:46-1:06:35 後半曲 - 歌手"
    )

    assert songs == [
        "0:21:56-0:25:53 01. 前半曲 - 歌手",
        "1:02:46-1:06:35 02. 後半曲 - 歌手",
    ]
    assert uncertain_count == 0


def test_build_songlist_writes_lf_bytes_on_windows(tmp_path: Path):
    answer = tmp_path / "answer.md"
    answer.write_text("00:05:00-00:06:00 曲名 - 歌手\n", encoding="utf-8")
    srt = tmp_path / "asr.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\n词\n", encoding="utf-8")

    output = workflow.build_songlist(tmp_path, "BV1ZehV6LEMc", answer, srt, {"stages": {}})

    assert b"\r" not in output.read_bytes()


def test_build_songlist_rebuilds_legacy_receipt_after_filter_change(tmp_path: Path):
    answer = tmp_path / "answer.md"
    answer.write_text("01. 05:45-09:46 Sha la la -アヤカシNIGHT- - 歌手\n", encoding="utf-8")
    srt = tmp_path / "asr.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\n词\n", encoding="utf-8")
    output = tmp_path / "songlist.md"
    output.write_text("legacy parser dropped the trailing hyphen\n", encoding="utf-8")
    (tmp_path / "songlist_receipt.json").write_text(
        json.dumps(
            {
                "status": "filtered",
                "answer_sha256": workflow.sha256_file(answer),
                "srt_sha256": workflow.sha256_file(srt),
                "sha256": workflow.sha256_file(output),
            }
        ),
        encoding="utf-8",
    )

    rebuilt = workflow.build_songlist(tmp_path, "BV1ZehV6LEMc", answer, srt, {"stages": {}})

    assert "Sha la la -アヤカシNIGHT- - 歌手" in rebuilt.read_text(encoding="utf-8")
    receipt = json.loads((tmp_path / "songlist_receipt.json").read_text(encoding="utf-8"))
    assert receipt["filter_version"] == workflow.SONGLIST_FILTER_VERSION


def test_publish_result_updates_only_receipt_verified_remote_archive(tmp_path: Path, monkeypatch):
    bvid = "BV1ZehV6LEMc"
    run_root = tmp_path / "run_artifacts" / "single_video_timestamps" / f"{bvid}_20261022T000000_test"
    run_root.mkdir(parents=True)
    relative = Path("asr_timestamp_results") / bvid / "20261022T000000_test.md"
    destination = tmp_path / relative
    destination.parent.mkdir(parents=True)
    old_bytes = b"old verified songlist\n"
    new_bytes = b"corrected songlist\n"
    destination.write_bytes(old_bytes)
    songlist = run_root / "songlist.md"
    songlist.write_bytes(new_bytes)
    (run_root / "github_result_receipt.json").write_text(
        json.dumps(
            {
                "status": "pushed",
                "path": relative.as_posix(),
                "sha256": hashlib.sha256(old_bytes).hexdigest(),
                "commit": "old-commit",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(workflow, "REPO_ROOT", tmp_path)
    remote_reads = iter((old_bytes, new_bytes))
    monkeypatch.setattr(workflow, "read_remote_git_blob", lambda path: next(remote_reads))

    def fake_git_output(args, *, cwd, timeout=60):
        if args == ["branch", "--show-current"]:
            return workflow.RESULTS_BRANCH
        if args == ["remote", "get-url", "origin"]:
            return "https://github.com/Marica7731/song_serch_lyrics.git"
        if args[:2] == ["log", "-1"]:
            return "new-commit"
        return ""

    monkeypatch.setattr(workflow, "git_output", fake_git_output)
    monkeypatch.setattr(
        workflow,
        "run_checked",
        lambda *args, **kwargs: SimpleNamespace(stdout=""),
    )
    monkeypatch.setattr(
        workflow.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 1, "", ""),
    )

    result = workflow.publish_result_to_github(run_root, bvid, songlist, {"stages": {}})

    assert result["status"] == "pushed"
    assert result["commit"] == "new-commit"
    assert result["sha256"] == hashlib.sha256(new_bytes).hexdigest()
    assert result["readback_status"] == "verified"
    assert destination.read_bytes() == new_bytes


def test_publish_result_refuses_to_replace_changed_remote_archive(tmp_path: Path, monkeypatch):
    bvid = "BV1ZehV6LEMc"
    run_root = tmp_path / f"{bvid}_20261022T000000_test"
    run_root.mkdir()
    relative = Path("asr_timestamp_results") / bvid / "20261022T000000_test.md"
    new_bytes = b"corrected songlist\n"
    songlist = run_root / "songlist.md"
    songlist.write_bytes(new_bytes)
    (run_root / "github_result_receipt.json").write_text(
        json.dumps(
            {
                "status": "pushed",
                "path": relative.as_posix(),
                "sha256": hashlib.sha256(b"our previous bytes\n").hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(workflow, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(workflow, "read_remote_git_blob", lambda path: b"someone else's bytes\n")
    monkeypatch.setattr(
        workflow,
        "git_output",
        lambda args, **kwargs: workflow.RESULTS_BRANCH
        if args == ["branch", "--show-current"]
        else "https://github.com/Marica7731/song_serch_lyrics.git",
    )

    with pytest.raises(workflow.RunError, match="远端内容不再匹配"):
        workflow.publish_result_to_github(run_root, bvid, songlist, {"stages": {}})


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


def test_send_and_capture_rejects_extension_before_1_5_2(tmp_path: Path, monkeypatch):
    from scripts import chatgpt_web_bridge

    run_root = tmp_path / "run"
    run_root.mkdir()
    manifest = {"client_request_id": "asr-old-extension", "diagnostic_number": 998, "stages": {}}
    monkeypatch.setattr(chatgpt_web_bridge, "load_bridge_settings", lambda _root: {"base_url": "http://127.0.0.1:18765", "project_id": ""})
    monkeypatch.setattr(
        chatgpt_web_bridge,
        "ensure_default_browser_bridge",
        lambda **_kwargs: {"health": {"extension_version": "1.5.1"}},
    )

    with pytest.raises(workflow.RunError, match="更新至 1.5.2"):
        workflow.send_and_capture_answer(run_root, manifest, "https://example.invalid/asr.srt", 1)

    assert not (run_root / "chatgpt_tab_prepare_receipt.json").exists()
    assert not (run_root / "chatgpt_send_receipt.json").exists()
    assert manifest["stages"] == {}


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
        lambda **_kwargs: {"health": {"extension_version": "1.5.2"}},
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


def test_build_bilibili_comment_message_keeps_only_start_timestamps(tmp_path: Path):
    songlist = tmp_path / "songlist.md"
    songlist.write_text(
        "# BV test\n\n"
        "0:22:00-0:25:13 01. Overdose - なとり\n"
        "1:16:00-1:20:48 02. ヒカリへ - miwa\n"
        "1:33:30 03. 落日 - 東京事変\n",
        encoding="utf-8",
    )

    message, song_count = workflow.build_bilibili_comment_message(songlist)

    assert message == "0:22:00 01. Overdose - なとり\n1:16:00 02. ヒカリへ - miwa\n1:33:30 03. 落日 - 東京事変"
    assert song_count == 3


def test_long_timestamp_list_keeps_all_lines_for_wdc_threading():
    from unittest.mock import Mock

    songlist = Mock()
    lines = [f"0:{i:02d}:00 {i:02d}. Long song title {i} - Artist" for i in range(1, 41)]
    songlist.read_text.return_value = "\n".join(lines)
    message, count = workflow.build_bilibili_comment_message(songlist)
    assert len(message) > 1000
    assert count == 40
    assert message.splitlines() == lines


def test_build_bilibili_comment_message_rejects_uncertain_timestamp_rows(tmp_path: Path):
    songlist = tmp_path / "songlist.md"
    songlist.write_text("0:22:00-0:25:13 01. Uncertain - unknown\n", encoding="utf-8")

    with pytest.raises(workflow.RunError, match="不确定曲目"):
        workflow.build_bilibili_comment_message(songlist)


def test_publish_comment_applies_pending_review_and_records_notification(tmp_path: Path, monkeypatch):
    bvid = "BV1ZehV6LEMc"
    run_root = tmp_path / f"{bvid}_run"
    run_root.mkdir()
    songlist = run_root / "songlist.md"
    songlist.write_text("0:05:45-0:09:46 01. Song - Artist\n", encoding="utf-8")
    message = "0:05:45 01. Song - Artist"
    pending = {"bvid": bvid, "status": "pending", "approved_messages": [], "rpids": []}
    applied = {
        "bvid": bvid,
        "status": "applied",
        "approved_messages": [message],
        "song_count": 1,
        "rpids": ["rpid-1"],
        "segments": 1,
        "verification": {"ok": True, "detail": "回读通过 1 条顶层评论"},
        "applied_at": "2026-10-24T02:00:00+0800",
        "feishu_notification": {"status": "sent", "detail": "飞书已发送 message_id=om-test"},
    }
    show_records = iter((pending, applied))
    calls: list[tuple[list[str], dict]] = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        if command[0] == "scp":
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        remote = command[-1]
        if "find_own_comments" in remote:
            return subprocess.CompletedProcess(command, 0, stdout="[]", stderr="")
        if "review_cli" in remote and " show " in remote:
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(next(show_records), ensure_ascii=False), stderr="")
        if "review_cli" in remote and " approve " in remote:
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps({"bvid": bvid, "status": "approved", "messages": 1}), stderr="")
        if "review_cli" in remote and " apply " in remote:
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(applied, ensure_ascii=False), stderr="")
        if "review_cli" in remote and " verify " in remote:
            result = {"bvid": bvid, "status": "applied", "verification": applied["verification"]}
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(result, ensure_ascii=False), stderr="")
        if "rm -f --" in remote:
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(workflow.subprocess, "run", fake_run)
    manifest = {"stages": {}}

    receipt = workflow.publish_timestamp_comment_to_wdc(run_root, bvid, songlist, manifest)

    assert receipt["status"] == "applied"
    assert receipt["song_count"] == 1
    assert receipt["rpid"] == "rpid-1"
    assert receipt["feishu_notification"]["message_id"] == "om-test"
    assert manifest["stages"]["bilibili_comment"]["status"] == "applied"
    assert manifest["stages"]["feishu_comment_notification"]["status"] == "complete"
    assert sum(" apply " in command[-1] for command, _ in calls if command[0] == "ssh") == 1


def test_publish_comment_recovers_applied_wdc_record_without_reposting(tmp_path: Path, monkeypatch):
    bvid = "BV1ZehV6LEMc"
    run_root = tmp_path / f"{bvid}_run"
    run_root.mkdir()
    songlist = run_root / "songlist.md"
    songlist.write_text("0:05:45-0:09:46 01. Song - Artist\n", encoding="utf-8")
    message = "0:05:45 01. Song - Artist"
    record = {
        "bvid": bvid,
        "status": "applied",
        "approved_messages": [message],
        "song_count": 1,
        "rpids": ["rpid-1"],
        "segments": 1,
        "verification": {"ok": True, "detail": "回读通过 1 条顶层评论"},
        "applied_at": "2026-10-24T02:00:00+0800",
        "feishu_notification": {"status": "sent", "detail": "飞书已发送 message_id=om-test"},
    }
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        remote = command[-1]
        if "review_cli" in remote and " show " in remote:
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(record, ensure_ascii=False), stderr="")
        if "review_cli" in remote and " verify " in remote:
            result = {"bvid": bvid, "status": "applied", "verification": record["verification"]}
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(result, ensure_ascii=False), stderr="")
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(workflow.subprocess, "run", fake_run)
    manifest = {"stages": {}}

    receipt = workflow.publish_timestamp_comment_to_wdc(run_root, bvid, songlist, manifest)

    assert receipt["status"] == "applied"
    assert receipt["feishu_notification"]["message_id"] == "om-test"
    assert len(calls) == 3
    assert all("apply" not in command[-1] and command[0] != "scp" for command in calls)


def test_publish_comment_applies_matching_wdc_approval_without_replacing_it(tmp_path: Path, monkeypatch):
    bvid = "BV1ZehV6LEMc"
    run_root = tmp_path / f"{bvid}_run"
    run_root.mkdir()
    songlist = run_root / "songlist.md"
    songlist.write_text("0:05:45-0:09:46 01. Song - Artist\n", encoding="utf-8")
    message = "0:05:45 01. Song - Artist"
    approved = {
        "bvid": bvid,
        "status": "approved",
        "approved_messages": [message],
    }
    applied = {
        "bvid": bvid,
        "status": "applied",
        "approved_messages": [message],
        "rpids": ["rpid-1"],
        "segments": 1,
        "verification": {"ok": True, "detail": "回读通过 1 条顶层评论"},
        "feishu_notification": {"status": "sent", "detail": "飞书已发送 message_id=om-test"},
    }
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        remote = command[-1]
        if "find_own_comments" in remote:
            return subprocess.CompletedProcess(command, 0, stdout="[]", stderr="")
        if "review_cli" in remote and " show " in remote:
            record = approved if sum(" show " in call[-1] for call in calls if call[0] == "ssh") == 1 else applied
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(record, ensure_ascii=False), stderr="")
        if "review_cli" in remote and " apply " in remote:
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(applied, ensure_ascii=False), stderr="")
        if "review_cli" in remote and " verify " in remote:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps({"bvid": bvid, "status": "applied", "verification": applied["verification"]}),
                stderr="",
            )
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(workflow.subprocess, "run", fake_run)
    receipt = workflow.publish_timestamp_comment_to_wdc(run_root, bvid, songlist, {"stages": {}})

    assert receipt["status"] == "applied"
    assert all("approve" not in command[-1] and command[0] != "scp" for command in calls)
    assert sum(" apply " in command[-1] for command in calls if command[0] == "ssh") == 1


def test_publish_comment_refuses_to_replace_different_wdc_approval(tmp_path: Path, monkeypatch):
    bvid = "BV1ZehV6LEMc"
    run_root = tmp_path / f"{bvid}_run"
    run_root.mkdir()
    songlist = run_root / "songlist.md"
    songlist.write_text("0:05:45-0:09:46 01. Song - Artist\n", encoding="utf-8")
    approved = {"bvid": bvid, "status": "approved", "approved_messages": ["0:00:01 01. Other Song"]}
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if "find_own_comments" in command[-1]:
            return subprocess.CompletedProcess(command, 0, stdout="[]", stderr="")
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(approved, ensure_ascii=False), stderr="")

    monkeypatch.setattr(workflow.subprocess, "run", fake_run)

    with pytest.raises(workflow.RunError, match="不一致；不覆盖"):
        workflow.publish_timestamp_comment_to_wdc(run_root, bvid, songlist, {"stages": {}})
    assert len(calls) == 2
    assert all("apply" not in command[-1] and "approve" not in command[-1] for command in calls)


def test_publish_comment_requires_existing_wdc_review_record(tmp_path: Path, monkeypatch):
    bvid = "BV1ZehV6LEMc"
    run_root = tmp_path / f"{bvid}_run"
    run_root.mkdir()
    songlist = run_root / "songlist.md"
    songlist.write_text("0:05:45-0:09:46 01. Song - Artist\n", encoding="utf-8")
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        missing = {"bvid": bvid, "status": "missing"}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(missing), stderr="")

    monkeypatch.setattr(workflow.subprocess, "run", fake_run)

    with pytest.raises(workflow.RunError, match="不自动创建或重放评论"):
        workflow.publish_timestamp_comment_to_wdc(run_root, bvid, songlist, {"stages": {}})
    assert len(calls) == 1
    assert not (run_root / "bilibili_comment_receipt.json").exists()


def test_publish_comment_does_not_retry_unconfirmed_request(tmp_path: Path, monkeypatch):
    bvid = "BV1ZehV6LEMc"
    run_root = tmp_path / f"{bvid}_run"
    run_root.mkdir()
    songlist = run_root / "songlist.md"
    songlist.write_text("0:05:45-0:09:46 01. Song - Artist\n", encoding="utf-8")
    message = "0:05:45 01. Song - Artist"
    workflow.write_json(
        run_root / "bilibili_comment_receipt.json",
        {"status": "request_started", "message_sha256": workflow.sha256_bytes(message.encode("utf-8"))},
    )
    pending = {"bvid": bvid, "status": "approved", "approved_messages": [message]}
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(pending), stderr="")

    monkeypatch.setattr(workflow.subprocess, "run", fake_run)

    with pytest.raises(workflow.RunError, match="不重发"):
        workflow.publish_timestamp_comment_to_wdc(run_root, bvid, songlist, {"stages": {}})
    assert len(calls) == 1
