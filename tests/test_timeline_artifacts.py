import json
import os
import time
import wave
from pathlib import Path

import pytest

from app.transcribe import distributed
from scripts import timeline_songlist_download as collector


def test_cache_restores_only_matching_audio_source_model_and_profile(tmp_path, monkeypatch):
    dispatched = []

    def transcribe(tasks, **kwargs):
        for task in tasks:
            dispatched.append(task["source_name"])
            path = Path(task["srt_path"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("1\n00:00:00,500 --> 00:00:01,000\nHello world\n", encoding="utf-8")
        return {"completed_task_ids": [task["task_id"] for task in tasks],
                "planned": len(tasks), "completed": len(tasks), "failed": 0, "failures": []}

    monkeypatch.setattr(distributed, "run_windows_tasks", transcribe)
    monkeypatch.setattr(distributed, "PROJECT_THROUGHPUT_PROFILE_PATH", tmp_path / "profile.json")

    def run(index, audio=b"\0\0", video="aaa11111111", language="auto"):
        work = tmp_path / "run_artifacts" / "timeline_sop_runs" / str(index) / "asr_work"
        folder = work / video
        folder.mkdir(parents=True)
        wav = folder / f"V1-{index:04d}_{video}.wav"
        with wave.open(str(wav), "wb") as stream:
            stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            stream.writeframes(audio * 16000)
        return distributed.run_distributed_audio_asr(
            {video: [str(wav)]}, work_root=work, repo_root=tmp_path, model_specs=[],
            device="cpu", config_path=None, config_overrides=None, language=language,
            primary_label="whisper_transformers.ja_760m", windows_workers=1, remote_mode="off",
        )

    assert run(1)["newly_completed"] == 1
    restored = run(2)
    assert restored["resumed"] == 1 and restored["newly_completed"] == 0
    assert len(dispatched) == 1
    manifest = json.loads(Path(restored["manifest"]).read_bytes())
    assert manifest["timeline_srt_cache"]["restored"] == 1
    assert "00:00:00,500" in Path(manifest["required_tasks"][0]["srt_path"]).read_text()
    cache, = (tmp_path / "run_artifacts/timeline_srt_cache").glob("*/*.json")
    cache.write_text("{}", encoding="utf-8")
    assert run(3)["newly_completed"] == 1
    assert run(4, audio=b"\1\0")["newly_completed"] == 1
    assert run(5, video="bbb22222222")["newly_completed"] == 1
    assert run(6, language="ja")["newly_completed"] == 1
    monkeypatch.setattr(distributed, "WHISPER_JA_760M_REVISION", "another-revision")
    assert run(7)["newly_completed"] == 1


def draft(video):
    payload = {"schema": "biliup-title-naming/v3", "items": [{"video_id": video}]}
    return (f"# [2026-12-27][{video}] VTuber\n" + "```text\nExample\n```\n" * 3
            + "```json\n" + json.dumps(payload) + "\n```\n").encode()


@pytest.fixture
def run(tmp_path):
    (tmp_path / "biliup_v3_context.json").write_text(json.dumps(
        {"complete": True, "source_video_ids": ["aaa11111111"]}))
    (tmp_path / "chatgpt_send_receipt.json").write_text(json.dumps(
        {"status": "submitted", "job_id": "example", "browser_submitted_at": time.time() - 10}))
    return tmp_path


def test_download_ignores_stale_partial_and_unrelated_files(run):
    path = run / "songlist_vtuber_group01_merged.md"
    path.write_bytes(draft("aaa11111111"))
    os.utime(path, (1, 1))
    (run / (path.name + ".crdownload")).write_bytes(path.read_bytes())
    (run / (path.stem + " (1).md")).write_bytes(draft("bbb22222222"))
    (run / (path.stem + " (2).md")).write_bytes(b"broken")
    assert not collector.collect(run, run, once=True)
    assert not (run / collector.OUTPUT).exists()
    (run / (path.stem + " - 2026-12-27T104414.648.md")).write_bytes(path.read_bytes())
    assert collector.collect(run, run, once=True)
    assert collector.collect(run, run, once=True)
    assert (run / collector.OUTPUT).read_bytes() == path.read_bytes()
    receipt = json.loads((run / collector.RECEIPT).read_bytes())
    assert receipt["status"] == "downloaded" and receipt["review_required"]
    assert receipt["job_id"] == "example"


def test_download_rejects_ambiguous_or_unsubmitted_results(run):
    for i in (1, 2):
        (run / f"songlist_vtuber_group01_merged ({i}).md").write_bytes(draft("aaa11111111") + b" " * i)
    assert not collector.collect(run, run, once=True)
    assert json.loads((run / collector.RECEIPT).read_bytes())["status"] == "ambiguous"
    (run / "chatgpt_send_receipt.json").write_text('{"status":"unknown"}')
    with pytest.raises(ValueError):
        collector.collect(run, run, once=True)
    assert not (run / collector.OUTPUT).exists()


def test_extension_claim_is_single_use_and_expires(tmp_path, monkeypatch):
    monkeypatch.setattr(collector, "REQUESTS", tmp_path)
    entry = {"job_id": "abc", "run_id": "test", "timeline_number": 84,
             "attempt": "attempt1", "deadline": time.time() + 60}
    collector.write_request(entry)
    assert len(collector.pending_downloads()) == 1
    assert not collector.browser_progress(dict(entry, status="ready", attempt="stale"))["click"]
    assert not collector.browser_progress(dict(entry, status="tab_missing"))["click"]
    assert collector.browser_progress(dict(entry, status="ready"))["click"]
    assert not collector.browser_progress(dict(entry, status="ready"))["click"]
    assert not collector.browser_progress(dict(entry, status="clicked"))["click"]
    assert collector.pending_downloads() == []
    collector.write_request(dict(entry, deadline=1))
    assert collector.pending_downloads() == []
    assert not collector.browser_progress(dict(entry, status="ready"))["click"]


def test_missing_download_retries_once_without_resending(run, monkeypatch):
    monkeypatch.setattr(collector, "REQUESTS", run / "requests")
    monkeypatch.setattr(collector, "CLICK_WAIT", 0)
    receipt = run / "chatgpt_send_receipt.json"
    job = json.loads(receipt.read_bytes())
    job["timeline_number"] = 83
    receipt.write_text(json.dumps(job))
    attempts = set()

    def advance(_seconds):
        assert len(attempts) < 2
        item, = collector.pending_downloads()
        assert collector.browser_progress(dict(item, status="ready"))["click"]
        collector.browser_progress(dict(item, status="clicked"))
        attempts.add(item["attempt"])

    monkeypatch.setattr(collector.time, "sleep", advance)
    assert not collector.collect(run, run, recover=True)
    assert len(attempts) == 2 and not collector.pending_downloads()
    assert json.loads((run / collector.RECEIPT).read_bytes())["status"] == "download_missing"
    assert json.loads(receipt.read_bytes()) == job


def test_unavailable_attachment_is_reported_without_click_or_resend(run, monkeypatch):
    monkeypatch.setattr(collector, "REQUESTS", run / "requests")
    receipt = run / "chatgpt_send_receipt.json"
    job = dict(json.loads(receipt.read_bytes()), timeline_number=84)
    receipt.write_text(json.dumps(job))

    def unavailable(_seconds):
        item, = collector.pending_downloads()
        assert not collector.browser_progress(dict(item, status="unavailable"))["click"]

    monkeypatch.setattr(collector.time, "sleep", unavailable)
    assert not collector.collect(run, run)
    result = json.loads((run / collector.RECEIPT).read_bytes())
    assert result["status"] == "attachment_unavailable" and result["next_action"]
    assert not collector.pending_downloads()
    assert json.loads(receipt.read_bytes()) == job


def test_launch_only_after_submitted_and_once_per_live_collector(run, monkeypatch):
    monkeypatch.setattr(collector, "RUNS", run.parent)
    starts = []
    monkeypatch.setattr(collector.subprocess, "Popen", lambda *args, **kw: starts.append(args))
    collector.launch(run)
    collector.launch(run)
    assert len(starts) == 1
    assert starts[0][0][-1] == str(run.resolve())
    assert json.loads((run / collector.RECEIPT).read_bytes())["status"] == "starting"
