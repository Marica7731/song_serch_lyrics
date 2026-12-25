from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import asr_only_gpt_timestamp as single
from scripts import asr_only_gpt_timestamp_batch as batch


def _write_complete_run(root: Path, bvid: str) -> Path:
    return _populate_complete_run(root / f"{bvid}_fixture", bvid)


def _populate_complete_run(run_root: Path, bvid: str) -> Path:
    run_root.mkdir(parents=True, exist_ok=True)
    answer = run_root / "gpt_asr_only_timestamp_result.md"
    answer.write_text("00:10 歌名 - 歌手\n", encoding="utf-8")
    songlist = run_root / "songlist.md"
    songlist.write_text("# Verified songlist\n", encoding="utf-8")
    (run_root / "run_manifest.json").write_text(
        json.dumps({"bvid": bvid, "status": "complete"}), encoding="utf-8"
    )
    receipts = {
        "chatgpt_send_receipt.json": {"status": "submitted", "job_id": "job-1"},
        "gpt_answer_receipt.json": {
            "status": "captured",
            "job_id": "job-1",
            "sha256": single.sha256_file(answer),
            "bytes": answer.stat().st_size,
        },
        "songlist_receipt.json": {
            "status": "filtered",
            "sha256": single.sha256_file(songlist),
        },
        "github_result_receipt.json": {
            "status": "pushed",
            "sha256": single.sha256_file(songlist),
            "readback_status": "verified",
            "readback_sha256": single.sha256_file(songlist),
            "readback_bytes": songlist.stat().st_size,
        },
        "bilibili_comment_receipt.json": {
            "status": "applied",
            "bvid": bvid,
            "songlist_sha256": single.sha256_file(songlist),
            "verification": {"ok": True},
            "feishu_notification": {"status": "sent", "message_id": "om-test"},
        },
    }
    for name, payload in receipts.items():
        (run_root / name).write_text(json.dumps(payload), encoding="utf-8")
    return run_root


def _write_retryable_asr_run(root: Path, bvid: str) -> Path:
    run_root = root / f"{bvid}_retry"
    wav = run_root / "asr_input" / "asr_source.wav"
    wav.parent.mkdir(parents=True)
    wav.write_bytes(b"fixture wav input")
    (run_root / "audio_receipt.json").write_text(
        json.dumps({"wav_sha256": single.sha256_file(wav)}), encoding="utf-8"
    )
    (run_root / "run_manifest.json").write_text(
        json.dumps({
            "bvid": bvid,
            "status": "incomplete",
            "last_error": "Whisper-JA 760M CUDA 识别失败：RuntimeError: transcription failed",
            "stages": {"asr": {"status": "failed"}},
        }),
        encoding="utf-8",
    )
    return run_root


def test_parse_bvids_accepts_separators_and_deduplicates_in_order():
    assert batch.parse_bvids(["BV1ZehV6LEMc，BV15Vn26kEGu", "BV1ZehV6LEMc"]) == [
        "BV1ZehV6LEMc",
        "BV15Vn26kEGu",
    ]


@pytest.mark.parametrize("raw", [[], ["BV1ZehV6LEMc,bad"], ["https://b23.tv/BV1ZehV6LEMc"]])
def test_parse_bvids_rejects_empty_or_non_bvid_tokens(raw: list[str]):
    with pytest.raises(ValueError):
        batch.parse_bvids(raw)


def test_existing_incomplete_run_takes_precedence_for_resume(tmp_path: Path):
    complete = _write_complete_run(tmp_path, "BV1ZehV6LEMc")
    incomplete = tmp_path / "BV1ZehV6LEMc_newer"
    incomplete.mkdir()
    (incomplete / "run_manifest.json").write_text(
        json.dumps({"bvid": "BV1ZehV6LEMc", "status": "incomplete"}),
        encoding="utf-8",
    )
    (incomplete / "run_manifest.json").touch()

    state, selected = batch.most_recent_resumable_or_complete(
        "BV1ZehV6LEMc", tmp_path
    )

    assert state == "resume"
    assert selected == incomplete
    assert complete.exists()


def test_safe_asr_retry_recovers_old_running_stage_but_blocks_post_asr_receipts(tmp_path: Path, monkeypatch):
    bvid = "BV1ZehV6LEMc"
    run_root = _write_retryable_asr_run(tmp_path, bvid)
    manifest = json.loads((run_root / "run_manifest.json").read_text(encoding="utf-8"))
    manifest["stages"]["asr"].update({"status": "running", "pid": 12345})
    (run_root / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(batch, "is_process_running", lambda _pid: False)

    assert batch.safe_to_retry_asr_failure(run_root, bvid) is True
    (run_root / "chatgpt_send_receipt.json").write_text(
        json.dumps({"status": "submitted", "job_id": "job-1"}), encoding="utf-8"
    )
    assert batch.safe_to_retry_asr_failure(run_root, bvid) is False


def test_legacy_prompt_without_submission_receipt_requires_review(tmp_path: Path):
    runs_root = tmp_path / "runs"
    run_root = runs_root / "BV15Vn26kEGu_legacy"
    run_root.mkdir(parents=True)
    (run_root / "asr_only_timestamp_test_prompt.md").write_text(
        "previous prompt", encoding="utf-8"
    )

    state, selected = batch.most_recent_resumable_or_complete(
        "BV15Vn26kEGu", runs_root
    )

    assert state == "review_required"
    assert selected == run_root
    assert "legacy_post_asr_artifacts_without_gpt_receipt" in batch.legacy_unreceipted_gpt_activity(run_root)


def test_legacy_run_with_durable_submission_receipt_can_resume(tmp_path: Path):
    runs_root = tmp_path / "runs"
    run_root = runs_root / "BV15Vn26kEGu_legacy"
    run_root.mkdir(parents=True)
    (run_root / "asr_only_timestamp_test_prompt.md").write_text(
        "previous prompt", encoding="utf-8"
    )
    (run_root / "chatgpt_send_receipt.json").write_text(
        json.dumps({"status": "submitted", "job_id": "job-1"}),
        encoding="utf-8",
    )

    state, selected = batch.most_recent_resumable_or_complete(
        "BV15Vn26kEGu", runs_root
    )

    assert state == "resume"
    assert selected == run_root


def test_complete_run_requires_matching_receipts_and_songlist_hash(tmp_path: Path):
    run_root = _write_complete_run(tmp_path, "BV1ZehV6LEMc")
    assert batch.validate_complete_receipts(run_root, "BV1ZehV6LEMc") == (
        True,
        "complete_receipts_valid",
    )
    assert batch.validate_complete_receipts(run_root, "BV1ZehV6LEMc", require_comment=True) == (
        True,
        "complete_receipts_valid",
    )
    (run_root / "songlist.md").write_text("modified\n", encoding="utf-8")
    assert batch.validate_complete_receipts(run_root, "BV1ZehV6LEMc") == (
        False,
        "songlist_sha_mismatch",
    )


def test_complete_run_rejects_answer_from_different_gpt_job(tmp_path: Path):
    run_root = _write_complete_run(tmp_path, "BV1ZehV6LEMc")
    answer_receipt = json.loads((run_root / "gpt_answer_receipt.json").read_text(encoding="utf-8"))
    answer_receipt["job_id"] = "job-stale"
    (run_root / "gpt_answer_receipt.json").write_text(json.dumps(answer_receipt), encoding="utf-8")

    assert batch.validate_complete_receipts(run_root, "BV1ZehV6LEMc") == (
        False,
        "gpt_job_id_mismatch",
    )


def test_complete_run_requires_answer_job_id_for_manual_readback(tmp_path: Path):
    run_root = _write_complete_run(tmp_path, "BV1ZehV6LEMc")
    answer_receipt = json.loads((run_root / "gpt_answer_receipt.json").read_text(encoding="utf-8"))
    answer_receipt.pop("job_id")
    answer_receipt["status"] = "manual_readback"
    (run_root / "gpt_answer_receipt.json").write_text(json.dumps(answer_receipt), encoding="utf-8")

    assert batch.validate_complete_receipts(run_root, "BV1ZehV6LEMc") == (
        False,
        "gpt_job_id_missing",
    )


def test_complete_run_rejects_modified_answer(tmp_path: Path):
    run_root = _write_complete_run(tmp_path, "BV1ZehV6LEMc")
    (run_root / "gpt_asr_only_timestamp_result.md").write_text(
        "edited after answer receipt\n", encoding="utf-8"
    )

    assert batch.validate_complete_receipts(run_root, "BV1ZehV6LEMc") == (
        False,
        "answer_sha_mismatch",
    )


def test_batch_continues_after_one_bvid_fails_and_records_partial(tmp_path: Path):
    runs_root = tmp_path / "runs"
    runs_root.mkdir()
    batch_root = tmp_path / "batch"
    calls: list[str] = []

    def fake_child(bvid: str, _log: Path, _send: bool, _timeout: float, _publish_comment: bool) -> int:
        calls.append(bvid)
        if bvid == "BV1ZehV6LEMc":
            return 2
        _write_complete_run(runs_root, bvid)
        return 0

    result = batch.execute_batch(
        ["BV1ZehV6LEMc", "BV15Vn26kEGu"],
        batch_root=batch_root,
        runs_root=runs_root,
        send_feishu=False,
        child_runner=fake_child,
    )

    assert calls == ["BV1ZehV6LEMc", "BV15Vn26kEGu"]
    assert result["status"] == "partial"
    assert [target["status"] for target in result["targets"]] == ["failed", "complete"]
    assert (batch_root / "batch_manifest.json").is_file()
    assert (batch_root / "batch_events.jsonl").is_file()


def test_batch_with_no_successful_targets_is_failed(tmp_path: Path):
    runs_root = tmp_path / "runs"
    runs_root.mkdir()

    result = batch.execute_batch(
        ["BV1ZehV6LEMc"],
        batch_root=tmp_path / "batch",
        runs_root=runs_root,
        send_feishu=False,
        child_runner=lambda *_args: 2,
    )

    assert result["status"] == "failed"
    assert result["targets"][0]["status"] == "failed"


def test_batch_retries_an_orphaned_running_asr_stage(tmp_path: Path, monkeypatch):
    run_root = _write_retryable_asr_run(tmp_path, "BV1ZehV6LEMc")
    manifest_path = run_root / "run_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["stages"]["asr"] = {"status": "running", "pid": 12345}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    monkeypatch.setattr(batch, "is_process_running", lambda _pid: True)
    assert not batch.safe_to_retry_asr_failure(run_root, "BV1ZehV6LEMc")

    monkeypatch.setattr(batch, "is_process_running", lambda _pid: False)
    assert batch.safe_to_retry_asr_failure(run_root, "BV1ZehV6LEMc")


def test_batch_retries_whisper_cuda_failure_before_external_side_effects(tmp_path: Path):
    run_root = _write_retryable_asr_run(tmp_path, "BV1ZehV6LEMc")
    manifest_path = run_root / "run_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["stages"]["asr"]["error"] = "RuntimeError: Whisper-JA CUDA transcription failed"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    assert batch.safe_to_retry_asr_failure(run_root, "BV1ZehV6LEMc")


def test_batch_retries_only_safe_asr_failure_and_finishes_same_run(tmp_path: Path, monkeypatch):
    runs_root = tmp_path / "runs"
    runs_root.mkdir()
    batch_root = tmp_path / "batch"
    bvid = "BV1ZehV6LEMc"
    calls: list[str] = []
    run_roots: list[Path] = []
    monkeypatch.setattr(batch.time, "sleep", lambda _seconds: None)

    def fake_child(target_bvid: str, _log: Path, _send: bool, _timeout: float, _publish_comment: bool) -> int:
        calls.append(target_bvid)
        if len(calls) == 1:
            run_root = _write_retryable_asr_run(runs_root, target_bvid)
            run_roots.append(run_root)
            return 2
        _populate_complete_run(run_roots[0], target_bvid)
        return 0

    result = batch.execute_batch(
        [bvid],
        batch_root=batch_root,
        runs_root=runs_root,
        send_feishu=False,
        child_runner=fake_child,
    )

    target = result["targets"][0]
    assert result["status"] == "complete"
    assert target["status"] == "complete"
    assert target["attempts"] == 2
    assert target["retry_count"] == 1
    assert target["run_root"] == str(run_roots[0])
    assert calls == [bvid, bvid]
    events = (batch_root / "batch_events.jsonl").read_text(encoding="utf-8")
    assert '"stage":"target_retry"' in events
    assert "asr_failed_before_external_side_effects" in events


def test_review_required_legacy_target_does_not_block_later_bvid(tmp_path: Path):
    runs_root = tmp_path / "runs"
    legacy = runs_root / "BV15Vn26kEGu_legacy"
    legacy.mkdir(parents=True)
    (legacy / "asr_only_timestamp_test_prompt.md").write_text(
        "previous prompt", encoding="utf-8"
    )
    calls: list[str] = []

    def fake_child(bvid: str, _log: Path, _send: bool, _timeout: float, _publish_comment: bool) -> int:
        calls.append(bvid)
        _write_complete_run(runs_root, bvid)
        return 0

    result = batch.execute_batch(
        ["BV15Vn26kEGu", "BV18ehN6VENi"],
        batch_root=tmp_path / "batch",
        runs_root=runs_root,
        send_feishu=False,
        child_runner=fake_child,
    )

    assert result["status"] == "partial"
    assert [target["status"] for target in result["targets"]] == [
        "review_required",
        "complete",
    ]
    assert calls == ["BV18ehN6VENi"]


def test_valid_completed_run_is_not_submitted_or_sent_again(tmp_path: Path):
    runs_root = tmp_path / "runs"
    runs_root.mkdir()
    run_root = _write_complete_run(runs_root, "BV1ZehV6LEMc")
    calls: list[str] = []

    def unexpected_child(*args):
        calls.append("child")
        raise AssertionError("completed run must not be replayed")

    result = batch.execute_batch(
        ["BV1ZehV6LEMc"],
        batch_root=tmp_path / "batch",
        runs_root=runs_root,
        send_feishu=False,
        child_runner=unexpected_child,
    )

    assert result["targets"][0]["status"] == "skipped_complete"
    assert result["targets"][0]["run_root"] == str(run_root)
    assert calls == []


def test_publish_comment_only_for_valid_existing_run_without_reprocessing(tmp_path: Path, monkeypatch):
    runs_root = tmp_path / "runs"
    runs_root.mkdir()
    bvid = "BV1ZehV6LEMc"
    run_root = _write_complete_run(runs_root, bvid)
    (run_root / "bilibili_comment_receipt.json").unlink()
    calls: list[str] = []

    def fake_publish_comment(target_root, target_bvid, songlist, manifest):
        calls.append(target_bvid)
        single.write_json(
            target_root / "bilibili_comment_receipt.json",
            {
                "status": "applied",
                "bvid": target_bvid,
                "songlist_sha256": single.sha256_file(songlist),
                "verification": {"ok": True},
                "feishu_notification": {"status": "sent", "message_id": "om-test"},
            },
        )
        return {"status": "applied"}

    def unexpected_child(*args):
        raise AssertionError("existing complete run must not rerun ASR/GPT")

    monkeypatch.setattr(single, "publish_timestamp_comment_to_wdc", fake_publish_comment)
    result = batch.execute_batch(
        [bvid],
        batch_root=tmp_path / "batch",
        runs_root=runs_root,
        send_feishu=False,
        publish_comment=True,
        child_runner=unexpected_child,
    )

    assert result["status"] == "complete"
    assert result["targets"][0]["action"] == "publish_comment_existing"
    assert result["targets"][0]["status"] == "complete"
    assert calls == [bvid]


def test_run_child_passes_comment_option_to_single_runner(tmp_path: Path, monkeypatch):
    commands: list[list[str]] = []

    class Process:
        stdout = iter(())

        @staticmethod
        def wait() -> int:
            return 0

    def fake_popen(command, **kwargs):
        commands.append(command)
        return Process()

    monkeypatch.setattr(batch.subprocess, "Popen", fake_popen)
    exit_code = batch.run_child(
        "BV1ZehV6LEMc",
        tmp_path / "logs" / "run.log",
        send_feishu=False,
        submit_timeout=180,
        publish_comment=True,
    )

    assert exit_code == 0
    assert "--publish-comment" in commands[0]


def test_batch_script_direct_file_dry_run_uses_this_repository(tmp_path: Path):
    script = batch.REPO_ROOT / "scripts" / "asr_only_gpt_timestamp_batch.py"
    result = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            str(script),
            "BV1TESTABCDE,BV1TESTABCDF",
            "--publish-comment",
            "--no-feishu",
            "--dry-run",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "BV1TESTABCDE\tnew\tnew_run" in result.stdout
    assert "BV1TESTABCDF\tnew\tnew_run" in result.stdout
    assert "已选择评论发布" in result.stdout
    assert not list(tmp_path.iterdir())

    no_comment = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            str(script),
            "BV1TESTABCDE",
            "--no-feishu",
            "--dry-run",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )
    assert no_comment.returncode == 0, no_comment.stdout + no_comment.stderr
    assert "未启用评论发布" in no_comment.stdout
    assert not list(tmp_path.iterdir())
