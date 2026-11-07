#!/usr/bin/env python3
"""Run one or more ASR-only GPT timestamp jobs sequentially and resumably."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

# When run as a file (as the DOpus BAT does), Python puts `scripts/` rather
# than the repository root at sys.path[0]. Prefer this checkout over any
# unrelated site-packages module named `scripts`.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import asr_only_gpt_timestamp as single


RUNS_ROOT = single.RUNS_ROOT
BATCHES_ROOT = REPO_ROOT / "run_artifacts" / "single_video_timestamp_batches"
VALID_BVID = re.compile(r"BV[0-9A-Za-z]{10}\Z")
SEPARATORS = re.compile(r"[\s,;，；、]+")
MAX_ASR_CHILD_ATTEMPTS = 3
ASR_BATCH_RETRY_DELAY_SECONDS = 2.0
POST_ASR_RECEIPT_NAMES = (
    "asr_only_timestamp_test_prompt.md",
    "asr_only_timestamp_prompt.md",
    "prompt_build_receipt.json",
    "github_publish_receipt.json",
    "chatgpt_tab_prepare_receipt.json",
    "chatgpt_send_receipt.json",
    "gpt_answer_receipt.json",
    "gpt_asr_only_timestamp_result.md",
    "songlist.md",
    "songlist_receipt.json",
    "github_result_receipt.json",
    "bilibili_comment_message.txt",
    "bilibili_comment_receipt.json",
    "feishu_message.txt",
    "feishu_send_receipt.json",
)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def parse_bvids(raw_values: list[str]) -> list[str]:
    tokens = [token for value in raw_values for token in SEPARATORS.split(value.strip()) if token]
    if not tokens:
        raise ValueError("至少输入一个完整 BV 号")
    invalid = [token for token in tokens if not VALID_BVID.fullmatch(token)]
    if invalid:
        raise ValueError("BV 号格式错误：" + ", ".join(invalid))
    result: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        if token not in seen:
            result.append(token)
            seen.add(token)
    return result


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def append_event(path: Path, event: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"at": now_iso(), **event}, ensure_ascii=False, separators=(",", ":")) + "\n")


def candidate_runs(bvid: str, runs_root: Path = RUNS_ROOT) -> list[Path]:
    return sorted(
        (path for path in runs_root.glob(f"{bvid}_*") if path.is_dir()),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )


def legacy_unreceipted_gpt_activity(run_root: Path) -> str:
    """Identify old prompt/result artifacts that have no durable send proof."""
    if (run_root / "run_manifest.json").is_file():
        return ""
    send_receipt = read_json(run_root / "chatgpt_send_receipt.json") or {}
    if send_receipt.get("status") in {"submitted", "submission_request_started", "unknown_or_failed"}:
        return ""
    answer_receipt = read_json(run_root / "gpt_answer_receipt.json") or {}
    answer_path = run_root / "gpt_asr_only_timestamp_result.md"
    answer_is_receipted = (
        answer_path.is_file()
        and answer_receipt.get("status") in {"captured", "manual_readback"}
        and single.sha256_matches(
            answer_path,
            answer_receipt.get("sha256") or answer_receipt.get("answer_sha256"),
        )
    )
    if answer_is_receipted:
        return ""
    legacy_markers = (
        "asr_only_timestamp_test_prompt.md",
        "asr_only_timestamp_prompt.md",
        "gpt_asr_only_timestamp_result.md",
        "songlist.md",
        "feishu_message.txt",
    )
    found = [name for name in legacy_markers if (run_root / name).is_file()]
    if found:
        return "legacy_post_asr_artifacts_without_gpt_receipt:" + ",".join(found)
    return ""


def most_recent_resumable_or_complete(bvid: str, runs_root: Path = RUNS_ROOT) -> tuple[str, Path | None]:
    """Mirror the single-video launcher: resume the newest non-complete run."""
    paths = candidate_runs(bvid, runs_root)
    for path in paths:
        manifest = read_json(path / "run_manifest.json") or {}
        if not (path / "run_manifest.json").is_file():
            if legacy_unreceipted_gpt_activity(path):
                return "review_required", path
        if manifest.get("status") != "complete":
            return "resume", path
    if paths:
        return "complete", paths[0]
    return "new", None


def is_process_running(pid: Any) -> bool | None:
    """Return whether a recorded ASR process is alive; None means unverified."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    if sys.platform == "win32":
        try:
            result = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0:
            return None
        return re.search(rf'"[^"\r\n]+","{pid}",', result.stdout) is not None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def safe_to_retry_asr_failure(run_root: Path, bvid: str) -> bool:
    """Allow an automatic same-run retry only before any post-ASR side effect."""
    manifest = read_json(run_root / "run_manifest.json") or {}
    if manifest.get("bvid") != bvid or manifest.get("status") not in {"incomplete", "running"}:
        return False
    asr_stage = (manifest.get("stages") or {}).get("asr") or {}
    stage_status = asr_stage.get("status")
    retryable_asr_state = stage_status == "failed"
    if stage_status in {"started", "running"}:
        retryable_asr_state = is_process_running(asr_stage.get("pid")) is False
    if not retryable_asr_state:
        return False

    audio_receipt = read_json(run_root / "audio_receipt.json") or {}
    wav = run_root / "asr_input" / "asr_source.wav"
    expected_wav_sha = str(audio_receipt.get("wav_sha256") or "")
    if not wav.is_file() or not expected_wav_sha or not single.sha256_matches(wav, expected_wav_sha):
        return False
    if (run_root / "asr_output" / "result.json").exists():
        return False
    srt_root = run_root / "asr_output" / "srt"
    if srt_root.is_dir() and any(srt_root.glob("*.srt")):
        return False
    if any((run_root / name).exists() for name in POST_ASR_RECEIPT_NAMES):
        return False
    return True


def validate_complete_receipts(
    run_root: Path,
    bvid: str,
    *,
    require_comment: bool = False,
) -> tuple[bool, str]:
    manifest = read_json(run_root / "run_manifest.json") or {}
    send_receipt = read_json(run_root / "chatgpt_send_receipt.json") or {}
    tab_receipt = read_json(run_root / "chatgpt_tab_prepare_receipt.json") or {}
    answer_receipt = read_json(run_root / "gpt_answer_receipt.json") or {}
    songlist_receipt = read_json(run_root / "songlist_receipt.json") or {}
    github_receipt = read_json(run_root / "github_result_receipt.json") or {}
    expected = (
        (manifest.get("status") == "complete", "manifest_not_complete"),
        (send_receipt.get("status") == "submitted", "gpt_not_submitted"),
        (answer_receipt.get("status") in {"captured", "manual_readback"}, "answer_not_receipted"),
        (songlist_receipt.get("status") == "filtered", "songlist_not_filtered"),
        (github_receipt.get("status") == "pushed", "github_not_pushed"),
        (github_receipt.get("readback_status") == "verified", "github_readback_unverified"),
    )
    for passed, reason in expected:
        if not passed:
            return False, reason
    if manifest.get("bvid") != bvid:
        return False, "manifest_bvid_mismatch"
    submitted_job_id = str(send_receipt.get("job_id") or "")
    answer_job_id = str(answer_receipt.get("job_id") or "")
    if not submitted_job_id or not answer_job_id:
        return False, "gpt_job_id_missing"
    if submitted_job_id != answer_job_id:
        return False, "gpt_job_id_mismatch"
    if answer_receipt.get("status") == "captured" and (
        manifest.get("client_request_id") or send_receipt.get("capture_answer") is True
    ):
        if send_receipt.get("capture_answer") is not True:
            return False, "gpt_answer_capture_not_requested"
        if send_receipt.get("client_request_id") != manifest.get("client_request_id"):
            return False, "gpt_client_request_id_mismatch"
        prepared_request_id = str(tab_receipt.get("request_id") or "")
        submitted_request_id = str(send_receipt.get("tab_request_id") or "")
        if tab_receipt.get("status") != "ready" or not prepared_request_id:
            return False, "gpt_prepared_tab_not_receipted"
        if submitted_request_id != prepared_request_id:
            return False, "gpt_tab_request_id_mismatch"
    elif send_receipt.get("client_request_id") and manifest.get("client_request_id"):
        if send_receipt.get("client_request_id") != manifest.get("client_request_id"):
            return False, "gpt_client_request_id_mismatch"
    answer_path = run_root / "gpt_asr_only_timestamp_result.md"
    answer_sha = str(answer_receipt.get("sha256") or answer_receipt.get("answer_sha256") or "")
    answer_bytes = answer_receipt.get("bytes", answer_receipt.get("answer_bytes"))
    if (
        not answer_path.is_file()
        or not answer_sha
        or not single.sha256_matches(answer_path, answer_sha)
        or answer_bytes is None
        or answer_path.stat().st_size != int(answer_bytes)
    ):
        return False, "answer_sha_mismatch"
    songlist = run_root / "songlist.md"
    songlist_sha = str(songlist_receipt.get("sha256") or "")
    if not songlist.is_file() or not single.sha256_matches(songlist, songlist_sha):
        return False, "songlist_sha_mismatch"
    github_sha = str(github_receipt.get("sha256") or "")
    if not github_sha:
        return False, "github_sha_missing"
    if github_sha != songlist_sha:
        return False, "github_songlist_sha_mismatch"
    if github_receipt.get("readback_sha256") != songlist_sha:
        return False, "github_readback_sha_mismatch"
    if int(github_receipt.get("readback_bytes", -1)) != songlist.stat().st_size:
        return False, "github_readback_bytes_mismatch"
    if require_comment:
        comment_receipt = read_json(run_root / "bilibili_comment_receipt.json") or {}
        notification = comment_receipt.get("feishu_notification") or {}
        if comment_receipt.get("status") != "applied":
            return False, "comment_not_applied"
        if comment_receipt.get("bvid") != bvid:
            return False, "comment_bvid_mismatch"
        if comment_receipt.get("songlist_sha256") != songlist_sha:
            return False, "comment_songlist_sha_mismatch"
        if (comment_receipt.get("verification") or {}).get("ok") is not True:
            return False, "comment_readback_unverified"
        if notification.get("status") != "sent" or not notification.get("message_id"):
            return False, "comment_feishu_notification_unconfirmed"
    return True, "complete_receipts_valid"


def run_child(
    bvid: str,
    log_path: Path,
    send_feishu: bool,
    submit_timeout: float,
    publish_comment: bool = False,
) -> int:
    command = [sys.executable, "-X", "utf8", "-u", str(REPO_ROOT / "scripts" / "asr_only_gpt_timestamp.py"), bvid]
    if publish_comment:
        command.append("--publish-comment")
    if send_feishu:
        command.append("--send-feishu")
    command.extend(["--submit-timeout", str(submit_timeout)])
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8", errors="replace") as log:
        log.write(f"\n[{now_iso()}] START {json.dumps(command, ensure_ascii=False)}\n")
        log.flush()
        process = subprocess.Popen(
            command,
            cwd=REPO_ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        assert process.stdout is not None
        for line in process.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            log.write(line)
            log.flush()
        exit_code = process.wait()
        log.write(f"[{now_iso()}] TERMINAL exit_code={exit_code}\n")
        log.flush()
    return exit_code


def send_existing_result(run_root: Path, bvid: str) -> dict[str, Any]:
    songlist = run_root / "songlist.md"
    if not songlist.is_file():
        raise RuntimeError("已完成运行缺少 songlist.md")
    return single.send_file_to_feishu(run_root, songlist)


def execute_batch(
    bvids: list[str],
    *,
    batch_root: Path,
    runs_root: Path = RUNS_ROOT,
    send_feishu: bool = False,
    publish_comment: bool = False,
    submit_timeout: float = 180.0,
    dry_run: bool = False,
    child_runner: Callable[[str, Path, bool, float, bool], int] = run_child,
    existing_sender: Callable[[Path, str], dict[str, Any]] = send_existing_result,
) -> dict[str, Any]:
    plan: list[dict[str, Any]] = []
    for bvid in bvids:
        state, run_root = most_recent_resumable_or_complete(bvid, runs_root)
        if state == "complete" and run_root:
            valid, reason = validate_complete_receipts(run_root, bvid)
            if not valid:
                state = "review_required"
                reason_text = reason
            elif publish_comment:
                comment_valid, comment_reason = validate_complete_receipts(
                    run_root, bvid, require_comment=True
                )
                if not comment_valid:
                    state = "publish_comment_existing"
                    reason_text = f"comment_delivery_requested:{comment_reason}"
                else:
                    reason_text = "valid_complete_run"
            else:
                reason_text = "valid_complete_run"
        elif state == "review_required" and run_root:
            reason_text = legacy_unreceipted_gpt_activity(run_root) or "legacy_run_receipts_need_review"
        else:
            reason_text = "resume_existing_run" if state == "resume" else "new_run"
        plan.append({"bvid": bvid, "action": state, "run_root": str(run_root) if run_root else "", "reason": reason_text})
    if dry_run:
        return {"status": "dry_run", "plan": plan}

    batch_root.mkdir(parents=True, exist_ok=False)
    manifest_path = batch_root / "batch_manifest.json"
    events_path = batch_root / "batch_events.jsonl"
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "batch_id": batch_root.name,
        "status": "running",
        "created_at": now_iso(),
        "send_feishu": send_feishu,
        "publish_comment": publish_comment,
        "submit_timeout_seconds": submit_timeout,
        "asr_retry_max_child_attempts": MAX_ASR_CHILD_ATTEMPTS,
        "targets": [
            {**item, "status": "pending", "attempts": 0, "started_at": None, "completed_at": None}
            for item in plan
        ],
    }
    write_json(manifest_path, manifest)
    append_event(events_path, {"stage": "batch", "status": "started", "target_count": len(bvids)})

    failed = False
    needs_review = False
    try:
        for index, target in enumerate(manifest["targets"], start=1):
            bvid = target["bvid"]
            target["started_at"] = now_iso()
            target["attempts"] = int(target.get("attempts", 0)) + 1
            target["status"] = "running"
            write_json(manifest_path, manifest)
            append_event(events_path, {"stage": "target", "status": "running", "bvid": bvid, "index": index, "count": len(bvids), "planned_action": target["action"]})
            print(f"[{index}/{len(bvids)}] {bvid} → {target['action']}", flush=True)

            try:
                if target["action"] == "review_required":
                    raise RuntimeError(f"已有运行标为 complete 但回执不完整：{target['reason']}；为避免重复提交已停止该 BV")
                if target["action"] == "publish_comment_existing":
                    run_root = Path(target["run_root"])
                    run_manifest = read_json(run_root / "run_manifest.json") or {}
                    songlist = run_root / "songlist.md"
                    single.publish_timestamp_comment_to_wdc(run_root, bvid, songlist, run_manifest)
                    valid, reason = validate_complete_receipts(run_root, bvid, require_comment=True)
                    if not valid:
                        raise RuntimeError(f"旧运行评论发布后回执不完整：{reason}")
                    target["status"] = "complete"
                    target["comment_status"] = "applied"
                    target["feishu_comment_notification_status"] = "sent"
                    if send_feishu:
                        file_receipt = read_json(run_root / "feishu_send_receipt.json") or {}
                        if file_receipt.get("status") != "sent":
                            result = existing_sender(run_root, bvid)
                            if result.get("status") != "sent":
                                raise RuntimeError("既有结果的飞书文件发送没有 sent 回执")
                            target["feishu_file_status"] = "sent"
                elif target["action"] == "complete":
                    run_root = Path(target["run_root"])
                    feishu_receipt = read_json(run_root / "feishu_send_receipt.json") or {}
                    if send_feishu and feishu_receipt.get("status") != "sent":
                        result = existing_sender(run_root, bvid)
                        if result.get("status") != "sent":
                            raise RuntimeError("既有结果的飞书文件发送没有 sent 回执")
                        target["status"] = "complete"
                        target["feishu_status"] = "sent_existing_result"
                    else:
                        target["status"] = "skipped_complete"
                else:
                    while True:
                        exit_code = child_runner(
                            bvid,
                            batch_root / "logs" / f"{bvid}.log",
                            send_feishu,
                            submit_timeout,
                            publish_comment,
                        )
                        state_after, run_after = most_recent_resumable_or_complete(bvid, runs_root)
                        if exit_code != 0:
                            if (
                                run_after is not None
                                and target["attempts"] < MAX_ASR_CHILD_ATTEMPTS
                                and safe_to_retry_asr_failure(run_after, bvid)
                            ):
                                target["retry_count"] = int(target.get("retry_count") or 0) + 1
                                target["last_retry_reason"] = "asr_failed_before_external_side_effects"
                                target["attempts"] += 1
                                target["last_run_root"] = str(run_after)
                                write_json(manifest_path, manifest)
                                append_event(events_path, {
                                    "stage": "target_retry",
                                    "status": "scheduled",
                                    "bvid": bvid,
                                    "attempt": target["attempts"],
                                    "max_attempts": MAX_ASR_CHILD_ATTEMPTS,
                                    "run_root": str(run_after),
                                    "reason": target["last_retry_reason"],
                                })
                                print(
                                    f"[{index}/{len(bvids)}] {bvid} ASR 失败；复用同一运行目录自动重试 "
                                    f"({target['attempts']}/{MAX_ASR_CHILD_ATTEMPTS})",
                                    file=sys.stderr,
                                    flush=True,
                                )
                                time.sleep(ASR_BATCH_RETRY_DELAY_SECONDS * target["retry_count"])
                                continue
                            raise RuntimeError(f"单 BV 流程退出码 {exit_code}")
                        if state_after != "complete" or run_after is None:
                            raise RuntimeError("子流程退出 0，但未找到 complete 运行清单")
                        valid, reason = validate_complete_receipts(
                            run_after, bvid, require_comment=publish_comment
                        )
                        if not valid:
                            raise RuntimeError(f"子流程退出 0，但终态回执不完整：{reason}")
                        if send_feishu:
                            feishu_receipt = read_json(run_after / "feishu_send_receipt.json") or {}
                            if feishu_receipt.get("status") != "sent":
                                raise RuntimeError("结果已归档但缺少飞书文件 sent 回执")
                        target["status"] = "complete"
                        target["run_root"] = str(run_after)
                        break
                target["completed_at"] = now_iso()
                target.pop("error", None)
                append_event(events_path, {"stage": "target", "status": target["status"], "bvid": bvid, "run_root": target.get("run_root", "")})
            except KeyboardInterrupt:
                target["status"] = "interrupted"
                target["error"] = "keyboard_interrupt"
                target["completed_at"] = now_iso()
                write_json(manifest_path, manifest)
                append_event(events_path, {"stage": "target", "status": "interrupted", "bvid": bvid})
                raise
            except Exception as exc:
                if target["action"] == "review_required":
                    needs_review = True
                    target["status"] = "review_required"
                else:
                    failed = True
                    target["status"] = "failed"
                target["error"] = f"{type(exc).__name__}: {exc}"
                target["completed_at"] = now_iso()
                append_event(events_path, {"stage": "target", "status": target["status"], "bvid": bvid, "error_type": type(exc).__name__, "error": str(exc)})
                if target["status"] == "review_required":
                    print(f"[{index}/{len(bvids)}] {bvid} 需要核对旧 GPT/发送记录：{exc}；继续后续 BV", file=sys.stderr, flush=True)
                else:
                    print(f"[{index}/{len(bvids)}] {bvid} 未完成：{exc}；继续后续 BV", file=sys.stderr, flush=True)
            finally:
                write_json(manifest_path, manifest)

        complete_count = sum(item["status"] in {"complete", "skipped_complete"} for item in manifest["targets"])
        failed_count = sum(item["status"] == "failed" for item in manifest["targets"])
        review_count = sum(item["status"] == "review_required" for item in manifest["targets"])
        if not failed and not needs_review:
            manifest["status"] = "complete"
        elif complete_count == 0 and failed_count > 0:
            manifest["status"] = "failed"
        else:
            manifest["status"] = "partial"
        manifest["completed_at"] = now_iso()
        write_json(manifest_path, manifest)
        append_event(events_path, {
            "stage": "batch",
            "status": manifest["status"],
            "complete_count": complete_count,
            "failed_count": failed_count,
            "review_required_count": review_count,
        })
        return manifest
    except KeyboardInterrupt:
        manifest["status"] = "interrupted"
        manifest["updated_at"] = now_iso()
        write_json(manifest_path, manifest)
        append_event(events_path, {"stage": "batch", "status": "interrupted"})
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("targets", nargs="+", help="单个或多个 BV 号，可用空格、逗号、分号分隔")
    parser.add_argument("--send-feishu", dest="send_feishu", action="store_true", help="显式通过 WDC 文件机器人发送结果文件")
    parser.add_argument("--no-feishu", dest="send_feishu", action="store_false", help="不单独发送结果文件")
    parser.add_argument("--publish-comment", action="store_true", help="逐项发布确定曲目的 Bilibili 时间戳评论并由 WDC 发送成功通知")
    parser.set_defaults(send_feishu=False, publish_comment=False)
    parser.add_argument("--submit-timeout", type=float, default=180.0, help="每项 GPT submitted 回执等待秒数")
    parser.add_argument("--dry-run", action="store_true", help="只显示逐项计划，不创建批次或启动任何外部动作")
    args = parser.parse_args(argv)
    if args.submit_timeout <= 0:
        parser.error("--submit-timeout 必须大于 0")
    try:
        bvids = parse_bvids(args.targets)
    except ValueError as exc:
        parser.error(str(exc))
    if args.dry_run:
        result = execute_batch(
            bvids,
            batch_root=Path("dry-run"),
            send_feishu=args.send_feishu,
            publish_comment=args.publish_comment,
            submit_timeout=args.submit_timeout,
            dry_run=True,
        )
        for item in result["plan"]:
            print(f"{item['bvid']}\t{item['action']}\t{item['reason']}\t{item['run_root']}")
        comment_mode = "已选择评论发布" if args.publish_comment else "未启用评论发布"
        print(f"dry-run 完成；{len(bvids)} 个 BV，{comment_mode}；不启动下载、ASR、GPT、GitHub、Bilibili 评论或飞书动作。")
        return 0
    batch_id = datetime.now().strftime("%Y%m%dT%H%M%S") + "_" + uuid.uuid4().hex[:8]
    batch_root = BATCHES_ROOT / batch_id
    try:
        result = execute_batch(
            bvids,
            batch_root=batch_root,
            send_feishu=args.send_feishu,
            publish_comment=args.publish_comment,
            submit_timeout=args.submit_timeout,
        )
    except KeyboardInterrupt:
        print(f"批次已中断；运行清单保留在 {batch_root}", file=sys.stderr, flush=True)
        return 130
    print(f"批次终态：{result['status']}；清单：{batch_root / 'batch_manifest.json'}", flush=True)
    return 0 if result["status"] == "complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
