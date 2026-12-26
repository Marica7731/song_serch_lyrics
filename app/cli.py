from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.batch.result_writer import write_batch_outputs
from app.batch.scanner import scan_videos
from app.batch.worker import process_video
from app.config import load_config, override_config
from app.db.build_index import build_song_db
from app.pipeline import identify_video, run_fallback_lyrics
from app.songfind.prompt_rules import ONLINE_SEARCH_LADDER_RULES, ONLINE_SEARCH_RESULT_RULES
from app.transcribe.multi_model import (
    AUDIO_INPUT_EXTS,
    PROMPT_PLACEHOLDER_MARKER,
    MD_CODEX_PROMPT_INDEX,
    MD_CODEX_PROMPT_MAIN,
    TXT_PROMPT_INDEX,
    TXT_PROMPT_MAIN,
    batch_transcribe_compare,
    batch_transcribe_compare_from_manifest,
    batch_transcribe_compare_parallel_windows,
    build_existing_srt_prompt_summary,
    parse_model_specs,
)
from app.utils.io import ensure_dir, write_json, write_text
from scripts.send_feishu_notice import format_timeline_notice, send_feishu_text


PUBLISHED_PROMPT_BACKUP_DIR = "_旧搜歌提示词备份"
PRECHECK_PROMPT_BACKUP_DIR = "_旧预检提示词备份"
TXT_SINGLE_FILE_PROMPT = "单曲搜歌提示词.txt"
MD_SINGLE_FILE_CODEX_PROMPT = "单曲Codex搜歌任务.md"
MERGED_GPT_PROMPT = "网页版GPT大搜歌提示词.md"
MERGED_GPT_PROMPT_V3 = "网页版GPT大搜歌提示词_V3.md"
ASR_PROMPT_STATUS_PREFIX = "__ASR_STATUS__:"
TAIPEI_TIMEZONE = timezone(timedelta(hours=8), name="Asia/Taipei")
VTUBER_SOURCE_ROOT = Path(r"G:\VTUBER")
_PRODUCTION_NOTICE_LOG: Path | None = None
_PRODUCTION_TIMELINE_NUMBER: int | None = None


def _emit_production_stage(
    stage: str,
    status: str,
    details: str,
    workflow_started_monotonic: float,
    *,
    notify: bool = False,
) -> bool:
    now_utc = datetime.now(timezone.utc)
    now_taipei = now_utc.astimezone(TAIPEI_TIMEZONE)
    elapsed_seconds = round(time.monotonic() - workflow_started_monotonic, 3)
    payload = {
        "event": "production_stage",
        "timeline_number": _PRODUCTION_TIMELINE_NUMBER,
        "stage": stage,
        "status": status,
        "timestamp_taipei": now_taipei.isoformat(timespec="seconds"),
        "timestamp_utc": now_utc.isoformat(timespec="seconds"),
        "elapsed_seconds": elapsed_seconds,
        "details": details,
    }
    print("[production-stage] " + json.dumps(payload, ensure_ascii=False), flush=True)
    if not notify:
        return False

    stage_zh = {
        "ASR": "音频识别",
        "V3 命名上下文": "V3命名上下文",
        "V3 搜歌提示词": "V3搜歌提示词",
        "ASR/V3 提示词工作流": "音频识别与V3提示词",
    }.get(stage, stage)
    status_zh = {
        "started": "开始",
        "completed": "完成",
        "ready": "已就绪",
        "failed": "失败",
        "partial": "部分完成",
        "allocation": "任务已分配",
        "remote_finished": "远端识别完成",
        "quality_finished": "质量检查完成",
        "terminal_low_quality_evidence": "弱证据已保留",
        "fallback_scheduled": "已安排本机补识别",
        "cleanup_finished": "临时文件清理完成",
        "host_failed": "远端节点失败",
        "heartbeat": "识别仍在进行",
        "weak_evidence_refresh_completed": "弱证据补转录后已更新",
    }.get(status, "状态更新")
    notice = format_timeline_notice(
        f"{stage_zh}{status_zh}",
        now_utc - timedelta(seconds=elapsed_seconds),
        elapsed_seconds,
        details,
        timeline_number=_PRODUCTION_TIMELINE_NUMBER,
        event_at=now_utc,
    )
    script = Path(__file__).resolve().parents[1] / "scripts" / "send_feishu_notice.py"
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    log_handle = None
    try:
        if _PRODUCTION_NOTICE_LOG is not None:
            _PRODUCTION_NOTICE_LOG.parent.mkdir(parents=True, exist_ok=True)
            log_handle = _PRODUCTION_NOTICE_LOG.open("a", encoding="utf-8")
            log_handle.write(
                f"[dispatch] {now_taipei.isoformat(timespec='seconds')} "
                f"timeline_number={_PRODUCTION_TIMELINE_NUMBER or 'unknown'} "
                f"stage={stage!r} status={status!r} elapsed_seconds={elapsed_seconds:.3f}\n"
            )
            log_handle.flush()
        subprocess.Popen(
            [sys.executable, "-X", "utf8", str(script), "--text", notice],
            cwd=str(script.parents[1]),
            stdin=subprocess.DEVNULL,
            stdout=log_handle if log_handle is not None else subprocess.DEVNULL,
            stderr=subprocess.STDOUT if log_handle is not None else subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=True,
        )
        print(f"[production-stage] Feishu notification dispatched: {stage}/{status}", flush=True)
        return True
    except OSError as exc:
        print(f"[production-stage] Feishu notification spawn failed: {exc}", flush=True)
        if log_handle is not None:
            log_handle.write(f"[spawn-error] stage={stage!r} status={status!r} error={exc}\n")
        return False
    finally:
        if log_handle is not None:
            log_handle.close()


def _emit_production_stage_once(
    stage: str,
    status: str,
    details: str,
    workflow_started_monotonic: float,
    *,
    receipt_name: str,
) -> bool:
    """Dispatch a durable timeline notice once across child-process recovery."""
    if _PRODUCTION_NOTICE_LOG is None:
        return _emit_production_stage(
            stage, status, details, workflow_started_monotonic, notify=True
        )
    receipt_path = _PRODUCTION_NOTICE_LOG.parent / receipt_name
    try:
        previous = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        previous = {}
    if isinstance(previous, dict) and previous.get("status") == "dispatched":
        print(f"[production-stage] Feishu notification already dispatched: {stage}/{status}", flush=True)
        return False

    dispatched = _emit_production_stage(
        stage, status, details, workflow_started_monotonic, notify=True
    )
    if dispatched:
        payload = {
            "status": "dispatched",
            "stage": stage,
            "event_status": status,
            "dispatched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        temporary = receipt_path.with_suffix(receipt_path.suffix + ".tmp")
        try:
            temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(temporary, receipt_path)
        except OSError as exc:
            print(f"[production-stage] notice dedupe receipt write failed: {exc}", flush=True)
    return dispatched


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def _base_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="Local offline Japanese song identification")
    parser.add_argument("--config", default=None, help="Path to config.yaml")
    subparsers = parser.add_subparsers(dest="command", required=True)

    build_db = subparsers.add_parser("build-db", help="Build local song DB from lyrics/json files")
    build_db.add_argument("--songs-dir", required=True)
    build_db.add_argument("--out", required=True)

    identify = subparsers.add_parser("identify", help="Identify one video")
    identify.add_argument("file_path")
    identify.add_argument("--top-k", type=int, default=10)
    identify.add_argument("--fallback-engine", default=None)

    batch = subparsers.add_parser("batch-identify", help="Identify videos under a directory")
    batch.add_argument("root_dir")
    batch.add_argument("--top-k", type=int, default=10)
    batch.add_argument("--recursive", action="store_true")
    batch.add_argument("--fallback-engine", default=None)

    export_lyrics = subparsers.add_parser("export-unidentified-lyrics", help="Only export fallback lyrics for files")
    export_lyrics.add_argument("root_dir")
    export_lyrics.add_argument("--recursive", action="store_true")
    export_lyrics.add_argument("--engine", default="moss")

    transcribe = subparsers.add_parser("batch-transcribe-lyrics", help="Transcribe lyrics without identification")
    transcribe.add_argument("root_dir")
    transcribe.add_argument("--recursive", action="store_true")
    transcribe.add_argument("--engine", default="moss")

    compare = subparsers.add_parser("batch-transcribe-compare", help="Compare multiple ASR models on a folder")
    compare.add_argument("root_dirs", nargs="*", help="One or more folders to process sequentially")
    compare.add_argument("--targets-file", default=None, help="UTF-8 text file with one root folder per line. Used by Directory Opus to avoid command-line path escaping issues.")
    compare.add_argument("--recursive", action="store_true")
    compare.add_argument("--models", default=None, help="Comma list like openai_whisper:medium")
    compare.add_argument("--device", default="cpu", choices=["cpu", "cuda", "auto"])
    compare.add_argument("--language", default=None, choices=["ja", "en", "auto"])
    compare.add_argument("--num-workers", type=int, default=None)
    compare.add_argument("--parallel-transcribe-workers", type=int, default=None, help="Maximum hidden video transcription jobs to run at the same time when --parallel-prompt-groups is enabled.")
    compare.add_argument("--primary-model", default=None, help="Model used to write .srt per video. Other models only contribute transcripts.")
    compare.add_argument("--parallel-prompt-groups", action="store_true", help="Split web-search prompt files and run video transcription through hidden single-file workers.")
    compare.add_argument("--no-parallel-prompt-groups", action="store_true", help="Disable config-driven split-window mode.")
    compare.add_argument("--no-expand-parent-folders", action="store_true", help="Do not expand a parent folder into first-level video folders.")
    compare.add_argument("--require-direct-videos", action="store_true", help="Refuse folder roots that do not contain video files directly. Useful for Directory Opus selected-folder buttons.")
    compare.add_argument("--direct-only", action="store_true", help="Scan only videos directly under each root folder, ignoring nested folders.")
    compare.add_argument("--no-publish-prompts", action="store_true", help="Keep prompt files only under each output directory; do not publish or clean prompt copies in the parent/root folder.")
    compare.add_argument("--no-codex-prompts", action="store_true", help="Do not write Codex task Markdown prompts.")
    compare.add_argument("--delete-small-direct-videos-mb", type=float, default=0.0, help="Delete direct video files smaller than this size before scanning. Intended for folder buttons; single-file mode is excluded.")
    compare.add_argument("--merged-md-folders-per-file", type=int, default=0, help="After multiple folders finish, write merged web-GPT Markdown prompts with this many folders per file.")

    file_compare = subparsers.add_parser("transcribe-files-compare", help="Transcribe selected video files and build a no-number song-search prompt")
    file_compare.add_argument("file_paths", nargs="*", help="One or more video files")
    file_compare.add_argument("--targets-file", default=None, help="UTF-8 text file with one video file per line. Used by Directory Opus.")
    file_compare.add_argument("--models", default=None, help="Comma list like openai_whisper:medium")
    file_compare.add_argument("--device", default="cpu", choices=["cpu", "cuda", "auto"])
    file_compare.add_argument("--language", default=None, choices=["ja", "en", "auto"])
    file_compare.add_argument("--num-workers", type=int, default=None)
    file_compare.add_argument("--primary-model", default=None)
    file_compare.add_argument("--output-dir", default=None, help="Optional output directory for internal artifacts.")
    file_compare.add_argument("--numbered", action="store_true", help="Use numbered prompt output. Default is plain title - artist lines.")
    file_compare.add_argument("--no-publish-prompts", action="store_true", help="Keep prompt files only under the internal output directory; do not copy them to the video folder.")
    file_compare.add_argument("--no-codex-prompts", action="store_true", help="Do not write Codex task Markdown prompts.")

    merge_prompt = subparsers.add_parser("merge-gpt-prompt", help="Merge selected song-search prompts into one large web GPT prompt")
    merge_prompt.add_argument("file_paths", nargs="*", help="Prompt/timeline files to merge")
    merge_prompt.add_argument("--targets-file", default=None, help="UTF-8 text file with one prompt/timeline file per line. Used by Directory Opus.")
    merge_prompt.add_argument("--output", default=None, help="Output file path. Defaults to the common parent directory.")
    merge_prompt.add_argument(
        "--timeline-root",
        action="append",
        default=[],
        help="Root containing ALE/EDL and the latest comment_audit; repeat to merge multiple timelines.",
    )
    merge_prompt.add_argument(
        "--biliup-context-json",
        default=None,
        help="Direct get_batch_title_context JSON or its MCP response envelope for V3 naming.",
    )

    comment_precheck = subparsers.add_parser(
        "comment-timestamp-precheck",
        help="Fetch YouTube comment timestamps and build web GPT precheck prompts",
    )
    comment_precheck.add_argument("root_dir", help="Root folder containing video folders plus same-stem ALE/EDL pairs")
    comment_precheck.add_argument("--edl", default=None, help="EDL path. Provide with --ale to force one timeline pair.")
    comment_precheck.add_argument("--ale", default=None, help="ALE path. Provide with --edl to force one timeline pair.")
    comment_precheck.add_argument("--output", default=None, help="Output prompt path. Defaults under root_dir.")
    comment_precheck.add_argument("--video-id", action="append", default=None, help="Only precheck this YouTube video ID. Can be repeated.")
    comment_precheck.add_argument("--limit-videos", type=int, default=None, help="Only precheck the first N videos after ALE/EDL grouping.")
    comment_precheck.add_argument("--max-time-drift-seconds", type=int, default=120, help="Mark needs_asr when comment time and EDL source in differ more than this.")
    comment_precheck.add_argument("--comment-json-dir", default=None, help="Directory containing yt-dlp <video_id>.info.json files with raw comments.")
    comment_precheck.add_argument("--comment-audit-dir", default=None, help="Write raw-vs-parser JSON/Markdown evidence. Defaults to <root>\\comment_audit.")
    comment_precheck.add_argument("--no-fetch-comments", action="store_true", help="Do not hit YouTube; only build ALE/EDL grouping prompt.")
    comment_precheck.add_argument("--videos-per-prompt", type=int, default=None, help="Split output prompt Markdown every N video folders.")
    comment_precheck.add_argument("--strict", action="store_true", help="Fail when ALE/EDL, video folders, or local slice counts are missing/mismatched.")
    comment_precheck.add_argument("--asr-targets", choices=["needs_asr", "all", "none"], default="needs_asr", help="Which checked folders to write into the ASR targets file.")

    comment_mini = subparsers.add_parser(
        "comment-songlist-mini",
        help="Fetch YouTube comment timestamps and write mini final-format songlists without ASR",
    )
    comment_mini.add_argument("root_dir", help="Root folder containing video folders, optionally plus same-stem ALE/EDL pairs")
    comment_mini.add_argument("--output", default=None, help="Output Markdown path. Defaults under root_dir.")
    comment_mini.add_argument(
        "--json-output",
        default=None,
        help="Machine-readable result path. Defaults to <root_dir>\\comment-mini-latest.json.",
    )
    comment_mini.add_argument("--video-id", action="append", default=None, help="Only fetch this YouTube video ID. Can be repeated.")
    comment_mini.add_argument("--limit-videos", type=int, default=None, help="Only fetch the first N videos after folder/ALE grouping.")
    comment_mini.add_argument("--max-time-drift-seconds", type=int, default=120, help="Mark needs_asr when comment time and EDL source in differ more than this.")
    comment_mini.add_argument("--comment-json-dir", default=None, help="Directory containing yt-dlp <video_id>.info.json files. Avoids live YouTube comment fetches.")
    comment_mini.add_argument("--comment-audit-dir", default=None, help="Write raw-vs-parser JSON/Markdown evidence. Defaults to <root>\\comment_audit.")
    comment_mini.add_argument("--no-fetch-comments", action="store_true", help="Do not hit YouTube; only build empty mini songlists.")

    full_folder = subparsers.add_parser(
        "full-folder-identify",
        help="Strict full-folder flow: timestamped comment prompts then ASR for all matched folders",
    )
    full_folder.add_argument("root_dir", help="Root folder containing video folders plus same-stem ALE/EDL pairs")
    full_folder.add_argument(
        "--render-output-root",
        default=None,
        help="Resolve Source Name output root used only when --asr-source rendered_video; defaults to root_dir",
    )
    full_folder.add_argument(
        "--models",
        default=None,
        choices=["whisper_transformers:ja_760m"],
        help="Production full-folder ASR is pinned to Whisper-JA 760M revision 00daeaf3; other model weights are rejected.",
    )
    full_folder.add_argument(
        "--device",
        default="auto",
        choices=["cpu", "cuda", "auto"],
        help="Whisper-JA 760M production defaults to Windows CUDA; CPU is available only when explicitly selected.",
    )
    full_folder.add_argument("--language", default="ja", choices=["ja", "en", "auto"], help="ASR 语言。full-folder 默认强制 ja：歌枠几乎全为日语歌，auto 会让 whisper 误判语言（幻觉成英语/高棉语/印尼语或中英混杂）而产出不可用转写。")
    full_folder.add_argument("--num-workers", type=int, default=None)
    full_folder.add_argument("--parallel-transcribe-workers", type=int, default=None)
    full_folder.add_argument("--primary-model", default=None, choices=["whisper_transformers.ja_760m"])
    full_folder.add_argument("--videos-per-prompt", type=int, default=3)
    full_folder.add_argument("--max-time-drift-seconds", type=int, default=120)
    full_folder.add_argument("--comment-json-dir", default=None, help="Read/write raw YouTube comment JSON cache. Defaults to <root>\\youtube_comment_raw.")
    full_folder.add_argument("--comment-audit-dir", default=None, help="Write raw-vs-parser JSON/Markdown evidence. Defaults to <root>\\comment_audit.")
    full_folder.add_argument("--video-id", action="append", default=None, help="Only process selected YouTube video ID(s); repeat for multiple IDs.")
    full_folder.add_argument("--biliup-title-v3", action="store_true", help="After ASR, resolve Biliup source/template context and write an explicitly versioned V3 song-search prompt.")
    full_folder.add_argument("--biliup-uid", type=int, default=None, help="Biliup account UID when more than one valid account is logged in.")
    full_folder.add_argument("--no-publish-github", action="store_true", help="Keep generated prompt artifacts local; do not publish to the private GitHub repository.")
    full_folder.add_argument("--no-fetch-comments", action="store_true")
    full_folder.add_argument(
        "--delete-small-direct-videos-mb",
        type=float,
        default=0.0,
        help="Opt-in broad cleanup of direct video files; production defaults to preserving files and uses EDL-scoped render cleanup.",
    )
    full_folder.add_argument("--merged-md-folders-per-file", type=int, default=3, help="After ASR finishes, write merged web-GPT Markdown prompts with this many folders per file.")
    full_folder.add_argument(
        "--asr-mode",
        choices=["needs_asr", "all"],
        default="needs_asr",
        help="needs_asr skips slices fully covered by comment timestamps with artists; all forcibly runs ASR for every matched video slice.",
    )
    full_folder.add_argument(
        "--asr-source",
        choices=["audio_first", "rendered_video"],
        default="audio_first",
        help="Input for needs_asr: materialize external WAV/FLAC from ALE/EDL source first, or wait for rendered video slices.",
    )
    full_folder.add_argument(
        "--asr-work-root",
        default=None,
        help="External work directory for audio-first ASR. Defaults to <root parent>\\_asr_work\\<root name>; never writes media slices into root.",
    )
    full_folder.add_argument(
        "--asr-audio-format",
        choices=["wav", "flac"],
        default="wav",
        help="Audio format for audio-first ASR materialization (default: wav).",
    )
    full_folder.add_argument(
        "--remote-asr",
        choices=["auto", "off", "required"],
        default="auto",
        help="Use the configured Apple Silicon Mac together with Windows for audio-first ASR; auto falls back to Windows.",
    )
    full_folder.add_argument("--remote-asr-host", default="daily-song-list-mac")
    full_folder.add_argument(
        "--remote-asr-share",
        type=float,
        default=0.333,
        help=(
            "Mac ASR capacity share before the small Windows finish buffer; "
            "the allocator targets Windows to finish about 5% later using duration-weighted assignments."
        ),
    )
    full_folder.add_argument(
        "--remote-asr-model",
        default="whisper_transformers:ja_760m",
        choices=["whisper_transformers:ja_760m"],
    )
    full_folder.add_argument(
        "--remote-asr-task-root",
        default="/Users/be/codex-temp/song-serch-lyrics-tasks",
    )
    full_folder.add_argument("--remote-asr-connect-timeout-seconds", type=int, default=8)
    full_folder.add_argument("--no-wait-for-stable-files", action="store_true", help="Disable render-wait mode and fail immediately when folders/slices are missing.")
    full_folder.add_argument("--wait-poll-seconds", type=float, default=2.0, help="Render-wait polling interval for full-folder-identify.")
    full_folder.add_argument("--wait-stable-seconds", type=float, default=8.0, help="How long matching direct video files must keep the same size/mtime before ASR starts.")
    full_folder.add_argument("--wait-timeout-seconds", type=float, default=0.0, help="Maximum render-wait time. 0 means wait forever.")

    cleanup_rendered = subparsers.add_parser(
        "cleanup-ignored-rendered-slices",
        help="Delete only stable tiny MP4 parts for EDL slices explicitly ignored by this batch's precheck",
    )
    cleanup_rendered.add_argument("timeline_root", help="ALE/EDL and comment_audit root for this batch")
    cleanup_rendered.add_argument("render_output_root", help="Resolve source-name output root, normally E:\\clip\\a")
    cleanup_rendered.add_argument("--max-mb", type=float, default=5.0)
    cleanup_rendered.add_argument("--stable-seconds", type=float, default=8.0)

    chunk = subparsers.add_parser("_batch-transcribe-compare-chunk", help=argparse.SUPPRESS)
    chunk.add_argument("--manifest", required=True)
    return parser


def _apply_cli_overrides(config: dict, args: argparse.Namespace) -> dict:
    overrides = {"retrieval": {"final_top_k": getattr(args, "top_k", config["retrieval"]["final_top_k"])}}
    if getattr(args, "fallback_engine", None):
        overrides.setdefault("fallback", {})["engine"] = args.fallback_engine
    if getattr(args, "engine", None):
        overrides.setdefault("fallback", {})["engine"] = args.engine
    if getattr(args, "language", None):
        overrides.setdefault("asr", {})["language"] = args.language
    return override_config(config, overrides)


def _full_folder_runner_config_overrides(args: argparse.Namespace) -> dict | None:
    """Build runner overrides for the full-folder workflow.

    ALE/EDL audio-first inputs are already materialized, source-aligned audio
    slices. Running Demucs separation on every slice repeats expensive work and
    can make the workflow appear blocked before the first prompt is produced.
    Keep separation available for the regular video workflows, but disable it
    for this path unless a future explicit opt-in is added. A bounded two-job
    GPU queue is the safe default; callers can still opt into a different
    worker count with ``--parallel-transcribe-workers``.
    """
    overrides: dict = {}
    language = getattr(args, "language", None)
    if language:
        overrides.setdefault("asr", {})["language"] = language
    parallel_workers = getattr(args, "parallel_transcribe_workers", None)
    if parallel_workers is not None:
        overrides.setdefault("songfind", {})["parallel_transcribe_workers"] = parallel_workers
    if getattr(args, "asr_source", "") == "audio_first":
        overrides.setdefault("separation", {})["enabled"] = False
        songfind_overrides = overrides.setdefault("songfind", {})
        if parallel_workers is None:
            songfind_overrides["parallel_transcribe_workers"] = 2
        # Weak-transcript labels are ranking hints, not evidence that ASR failed.
        # MOSS already reviews empty output once with language=auto, so do not
        # spend another full inference pass on a transcript that has content.
        songfind_overrides["quality_retry_max_attempts"] = 0
        songfind_overrides["quality_retry_time_budget_sec"] = 60
        songfind_overrides["quality_retry_models"] = ""
    return overrides or None


def _resolve_output_dir(config: dict) -> Path:
    return ensure_dir(Path(config["paths"]["output_root"]))


def _video_exts(config: dict) -> set[str]:
    return {ext.lower() for ext in config["batch"]["exts"]}


def _direct_video_files(path: Path, exts: set[str]) -> list[Path]:
    try:
        return sorted(
            [child for child in path.iterdir() if child.is_file() and child.suffix.lower() in exts],
            key=lambda item: item.name.lower(),
        )
    except OSError:
        return []


def _video_file_event_index(file_path: Path) -> int:
    match = re.match(r"^V\d+-(\d{1,6})", file_path.name, re.IGNORECASE)
    if not match:
        return 0
    try:
        return int(match.group(1))
    except ValueError:
        return 0


def _direct_video_files_by_event_index(files: list[Path]) -> dict[int, Path]:
    mapped: dict[int, Path] = {}
    for file_path in files:
        index = _video_file_event_index(file_path)
        if index > 0:
            mapped[index] = file_path
    return mapped


def _has_video_stream(file_path: Path) -> bool | None:
    try:
        completed = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_type",
                "-of",
                "csv=p=0",
                str(file_path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    return bool(completed.stdout.strip())


def _delete_small_direct_videos(root_dirs: list[str], config: dict, max_mb: float) -> list[str]:
    if not max_mb or max_mb <= 0:
        return []
    limit_bytes = int(max_mb * 1024 * 1024)
    exts = _video_exts(config)
    deleted: list[str] = []
    for raw_root in root_dirs:
        root = Path(raw_root).resolve()
        if not root.is_dir():
            continue
        for child in root.iterdir():
            if not child.is_file() or child.suffix.lower() not in exts:
                continue
            try:
                if child.stat().st_size < limit_bytes:
                    has_video = _has_video_stream(child)
                    if has_video is not True:
                        reason = "audio-only" if has_video is False else "stream probe failed"
                        print(
                            f"kept small media < {max_mb:g}MB ({reason}): {child}",
                            flush=True,
                        )
                        continue
                    child.unlink()
                    deleted.append(str(child))
                    print(f"deleted small video < {max_mb:g}MB: {child}", flush=True)
            except OSError as exc:
                raise SystemExit(f"Failed to delete small video file: {child}\n{exc}") from exc
    return deleted


def _cleanup_ignored_rendered_slices(
    timeline_root: str | Path,
    render_output_root: str | Path,
    config: dict,
    max_mb: float,
    stable_seconds: float = 8.0,
) -> dict[str, list[dict[str, str]]]:
    """Delete only stable tiny V1 parts explicitly excluded by this batch's EDL precheck."""
    timeline_path = Path(timeline_root).expanduser().resolve()
    raw_root = Path(render_output_root).expanduser()
    if raw_root.is_symlink():
        raise SystemExit(f"拒绝清理符号链接输出根目录：{raw_root}")
    root = raw_root.resolve()
    if not root.is_dir():
        raise SystemExit(f"Resolve 输出根目录不存在或不是普通目录：{root}")
    if max_mb <= 0:
        raise SystemExit("--max-mb 必须大于 0")
    if stable_seconds < 0:
        raise SystemExit("--stable-seconds 不能小于 0")
    if ".mp4" not in {str(ext).lower() for ext in _video_exts(config)}:
        raise SystemExit("当前 ASR 配置未启用 MP4，拒绝清理 Resolve 输出")

    audit_path = timeline_path / "comment_audit" / "precheck_latest.json"
    if not audit_path.is_file():
        raise SystemExit(f"找不到本批预检结果，拒绝清理：{audit_path}")
    try:
        precheck = json.loads(audit_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"读取本批预检结果失败，拒绝清理：{audit_path}: {exc}") from exc
    if not isinstance(precheck, dict) or not isinstance(precheck.get("items"), list):
        raise SystemExit(f"本批预检结果结构无效，拒绝清理：{audit_path}")

    items_by_id = {
        str(item.get("video_id") or "").strip(): item
        for item in precheck["items"]
        if isinstance(item, dict) and str(item.get("video_id") or "").strip()
    }
    deleted: list[dict[str, str]] = []
    preserved: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    for video_id, item in items_by_id.items():
        if not re.fullmatch(r"[0-9A-Za-z_-]{11}", video_id):
            skipped.append({"video_id": video_id, "reason": "invalid_video_id"})
            continue
        decisions = item.get("slice_decisions") or []
        event_numbers: set[int] = set()
        for decision in decisions:
            if not isinstance(decision, dict) or decision.get("decision") != "ignored_small_slice":
                continue
            try:
                event_number = int(decision.get("event_number") or 0)
            except (TypeError, ValueError):
                continue
            if event_number > 0:
                event_numbers.add(event_number)
        if not event_numbers:
            continue

        prefix = re.compile(rf"^\[\d{{4}}-\d{{2}}-\d{{2}}\]\[{re.escape(video_id)}\]")
        folders = [
            child
            for child in root.iterdir()
            if child.is_dir() and not child.is_symlink() and prefix.match(child.name)
        ]
        if len(folders) != 1:
            skipped.append({"video_id": video_id, "reason": f"source_folder_count={len(folders)}"})
            continue
        folder = folders[0]
        parts = _direct_video_files(folder, _video_exts(config))
        expected_count = int(item.get("expected_count") or 0)
        if expected_count <= 0 or len(parts) != expected_count:
            skipped.append({
                "video_id": video_id,
                "reason": f"render_parts_incomplete={len(parts)}/{expected_count}",
            })
            continue
        newest_mtime = max((path.stat().st_mtime for path in parts), default=0.0)
        if time.time() - newest_mtime < stable_seconds:
            skipped.append({"video_id": video_id, "reason": f"render_parts_not_stable_for_{stable_seconds:g}s"})
            continue

        parts_by_event = _direct_video_files_by_event_index(parts)
        for event_number in sorted(event_numbers):
            media = parts_by_event.get(event_number)
            if media is None or media.suffix.lower() != ".mp4":
                skipped.append({"video_id": video_id, "reason": f"event_{event_number}_file_missing"})
                continue
            try:
                has_video = _has_video_stream(media)
                if has_video is True:
                    media.unlink()
                    deleted.append({"video_id": video_id, "path": str(media), "reason": "ignored_small_slice"})
                    print(f"deleted EDL-ignored tiny render part (<{max_mb:g}MB): {media}", flush=True)
                else:
                    reason = "audio-only" if has_video is False else "stream probe failed"
                    preserved.append({"video_id": video_id, "path": str(media), "reason": reason})
                    print(f"preserved tiny file ({reason}): {media}", flush=True)
            except OSError as exc:
                raise SystemExit(f"清理 Resolve 小片失败：{media}\n{exc}") from exc
    return {"deleted": deleted, "preserved": preserved, "skipped": skipped}


def _deleted_event_indices_by_video_id(paths: list[str]) -> dict[str, set[int]]:
    deleted: dict[str, set[int]] = {}
    for raw_path in paths:
        path = Path(raw_path)
        video_id = _extract_video_id_from_text(path.parent.name)
        event_index = _video_file_event_index(path)
        if video_id and event_index > 0:
            deleted.setdefault(video_id, set()).add(event_index)
    return deleted


def _short_event_numbers_for_video(folder: Path, video_id: str) -> set[int]:
    from app.songfind.short_slice_policy import short_slice_details, timeline_event_durations

    folder = Path(folder).expanduser().resolve()
    candidate_root = folder
    if not any(candidate_root.glob("*.ale")) and folder.parent.is_dir():
        candidate_root = folder.parent
    durations = timeline_event_durations(candidate_root, {video_id})
    details = short_slice_details(durations)
    return {
        int(item["event_number"])
        for item in details.get(video_id, [])
    }


def _ignored_small_event_numbers(precheck: dict, video_id: str) -> set[int]:
    """Use the authoritative precheck decisions for ASR/render filtering."""
    item = _precheck_items_by_video_id(precheck).get(video_id, {})
    numbers: set[int] = set()
    for decision in item.get("slice_decisions", []) or []:
        if not isinstance(decision, dict) or decision.get("decision") != "ignored_small_slice":
            continue
        try:
            event_number = int(decision.get("event_number") or 0)
        except (TypeError, ValueError):
            continue
        if event_number > 0:
            numbers.add(event_number)
    return numbers


def _needs_asr_event_numbers(precheck: dict, video_id: str) -> set[int]:
    item = _precheck_items_by_video_id(precheck).get(video_id, {})
    numbers: set[int] = set()
    for decision in item.get("slice_decisions", []) or []:
        if decision.get("decision") != "needs_asr":
            continue
        try:
            number = int(decision.get("event_number") or 0)
        except (TypeError, ValueError):
            number = 0
        if number > 0:
            numbers.add(number)
    return numbers


def _active_event_numbers(precheck: dict, video_id: str) -> set[int]:
    item = _precheck_items_by_video_id(precheck).get(video_id, {})
    numbers: set[int] = set()
    for decision in item.get("slice_decisions", []) or []:
        if decision.get("decision") == "ignored_small_slice":
            continue
        try:
            number = int(decision.get("event_number") or decision.get("index") or 0)
        except (TypeError, ValueError):
            number = 0
        if number > 0:
            numbers.add(number)
    return numbers


def _filter_deleted_small_asr_targets(
    target_ids: list[str],
    precheck: dict,
    deleted_indices_by_video_id: dict[str, set[int]],
) -> list[str]:
    filtered: list[str] = []
    for video_id in target_ids:
        needs = _needs_asr_event_numbers(precheck, video_id)
        deleted = deleted_indices_by_video_id.get(video_id, set())
        if needs and needs <= deleted:
            continue
        filtered.append(video_id)
    return filtered


def _has_direct_videos(path: Path, exts: set[str]) -> bool:
    return bool(_direct_video_files(path, exts))


def _has_nested_videos(path: Path, exts: set[str]) -> bool:
    try:
        for child in path.rglob("*"):
            try:
                relative_parts = child.relative_to(path).parts[:-1]
            except ValueError:
                relative_parts = ()
            if any(part.startswith("_") for part in relative_parts):
                continue
            if child.is_file() and child.suffix.lower() in exts:
                return True
    except OSError:
        return False
    return False


def _video_child_dirs(path: Path, exts: set[str]) -> list[Path]:
    try:
        return [
            child
            for child in path.iterdir()
            if child.is_dir() and not child.name.startswith("_") and _has_nested_videos(child, exts)
        ]
    except OSError:
        return []


def _expand_transcribe_roots(root_dirs: list[str], config: dict, expand_parent_folders: bool = True) -> list[str]:
    if not expand_parent_folders:
        return root_dirs

    exts = _video_exts(config)
    expanded: list[str] = []
    for raw_root in root_dirs:
        root = Path(raw_root).resolve()
        if not root.is_dir():
            expanded.append(str(root))
            continue
        if _has_direct_videos(root, exts):
            expanded.append(str(root))
            continue

        child_roots = [
            str(child.resolve())
            for child in sorted(root.iterdir(), key=lambda item: item.name.lower())
            if child.is_dir() and not child.name.startswith("_") and _has_nested_videos(child, exts)
        ]
        expanded.extend(child_roots or [str(root)])
    return expanded


def _validate_required_direct_video_roots(root_dirs: list[str], config: dict) -> None:
    exts = _video_exts(config)
    missing: list[str] = []
    parent_like: list[tuple[str, int]] = []
    for raw_root in root_dirs:
        root = Path(raw_root).resolve()
        if not root.is_dir():
            continue
        if not _has_direct_videos(root, exts):
            missing.append(str(root))
            continue
        child_dirs = _video_child_dirs(root, exts)
        if child_dirs:
            parent_like.append((str(root), len(child_dirs)))
    if not missing and not parent_like:
        return

    lines = []
    if missing:
        lines.extend(["Folders without direct video files:", *[f"  - {path}" for path in missing]])
    if parent_like:
        lines.append("Folders that look like a parent directory containing video subfolders:")
        for path, child_count in parent_like:
            lines.append(f"  - {path}")
            lines.append(f"    child video folders detected: {child_count}")
    joined = "\n".join(lines)
    raise SystemExit(
        "Refusing unsafe selected-folder roots.\n"
        "This usually means the Directory Opus button passed the parent directory instead of the selected folders.\n"
        "Use the selected-folder button with an actual folder selection, or use run_parent_folder_transcribe.bat for an intentional parent-folder run.\n"
        f"{joined}"
    )


def _read_text(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8-sig", errors="ignore")


def _read_targets_file(path: str | None) -> list[str]:
    if not path:
        return []
    target_path = Path(path)
    if not target_path.is_file():
        raise SystemExit(f"targets file not found: {target_path}")
    roots: list[str] = []
    for line in target_path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        stripped = line.strip().strip('"')
        if stripped:
            roots.append(str(stripped))
    return roots


def _validate_video_file_targets(file_paths: list[str], config: dict) -> list[str]:
    exts = _video_exts(config) | AUDIO_INPUT_EXTS
    files: list[str] = []
    seen: set[str] = set()
    invalid: list[str] = []
    for raw_path in file_paths:
        path = Path(raw_path.strip().strip('"')).resolve()
        key = str(path).lower()
        if key in seen:
            continue
        seen.add(key)
        if not path.is_file() or path.suffix.lower() not in exts:
            invalid.append(str(path))
            continue
        files.append(str(path))
    if invalid:
        raise SystemExit("Invalid media file targets:\n" + "\n".join(f"  - {path}" for path in invalid))
    if not files:
        raise SystemExit("transcribe-files-compare requires at least one audio or video file")
    return files


def _validate_prompt_merge_targets(file_paths: list[str]) -> list[Path]:
    allowed_exts = {".md", ".txt", ".edl", ".ale"}
    files: list[Path] = []
    seen: set[str] = set()
    invalid: list[str] = []
    for raw_path in file_paths:
        path = Path(raw_path.strip().strip('"')).resolve()
        key = str(path).lower()
        if key in seen:
            continue
        seen.add(key)
        if not path.is_file() or path.suffix.lower() not in allowed_exts:
            invalid.append(str(path))
            continue
        files.append(path)
    if invalid:
        raise SystemExit("Invalid merge prompt targets:\n" + "\n".join(f"  - {path}" for path in invalid))
    if not files:
        raise SystemExit("merge-gpt-prompt requires at least one .md/.txt/.edl/.ale file")
    return files


def _common_parent_for_paths(paths: list[Path]) -> Path:
    parents = [str(path.resolve().parent) for path in paths]
    try:
        return Path(os.path.commonpath(parents))
    except ValueError:
        return paths[0].resolve().parent


def _prompt_file_kind(path: Path) -> str:
    name = path.name
    if name.lower().endswith(".edl"):
        return "timeline-edl"
    if name.lower().endswith(".ale"):
        return "timeline-ale"
    if name.startswith("Codex搜歌任务") or name.startswith("单曲Codex搜歌任务"):
        return "codex-task"
    if name.startswith("网页搜歌提示词") or name.startswith("单曲搜歌提示词"):
        return "web-prompt"
    return "reference"


def _fence_prompt_text(text: str) -> str:
    return (text or "").replace("```", "'''").rstrip()


def _strip_prompt_preamble(text: str) -> str:
    """Drop the per-file boilerplate rules that every small prompt repeats.

    Each ``网页搜歌提示词_第XX组.txt`` opens with the same long "要求：1. …
    13. …" instruction block and only then lists the real content as
    ``文件: V1-….wav`` + 转写文本 blocks.  Concatenating the full files into
    one big prompt would repeat the boilerplate for every group, so keep only
    the file/transcript blocks that start at the first ``文件: `` line.
    """
    lines = (text or "").splitlines()
    for index, line in enumerate(lines):
        if line.startswith("文件: "):
            return "\n".join(lines[index:]).rstrip() + "\n"
    return text


def _build_edl_timeline_text(
    root: Path,
    video_ids: list[str] | set[str] | None = None,
) -> str:
    """Build a per-video EDL/ALE slice timeline for the merged GPT prompt.

    The small prompts carry only ``文件: V1-….wav`` + transcript blocks; the
    timestamp indexes the model must output come from the EDL, so attach every
    slice's video-local start/end time (H:MM:SS) grouped by video, plus the
    timestamped comment candidate from the precheck audit when available.
    """
    from app.songfind.comment_precheck import parse_ale_frame_rate, parse_edl_events
    from scripts.materialize_edl_audio_slices import parse_ale_rows, timecode_to_seconds
    from app.songfind.short_slice_policy import MINIMUM_ASR_SLICE_SECONDS

    comment_by_video: dict[str, dict[int, str]] = {}
    extra_comments_by_video: dict[str, list[str]] = {}
    url_by_video: dict[str, str] = {}
    fetch_error_by_video: dict[str, str] = {}
    selected_video_ids = set(video_ids) if video_ids else None
    def _collect_from_audit(item: dict) -> tuple[dict[int, str], list[str], str, str]:
        video_id = str(item.get("video_id") or "")
        by_event: dict[int, str] = {}
        decisions = item.get("slice_decisions") or item.get("code_slice_decisions") or []
        for decision in decisions:
            event_number = int(decision.get("event_number") or 0)
            song = str(decision.get("song") or "").strip()
            artist = str(decision.get("artist") or "").strip()
            if song or artist:
                candidate = " / ".join(part for part in (song, artist) if part)
            else:
                matched = str(decision.get("matched_comment") or "").strip()
                candidate = re.sub(r"^\s*\d+:\d{2}:\d{2}\s*", "", matched).strip()
            if candidate and decision.get("decision") == "needs_title_review":
                candidate += "（歌名已对齐，歌手待联网核对）"
            if candidate:
                by_event[event_number] = candidate
        extras: list[str] = []
        mapped_keys = {
            re.sub(r"[\W_]+", "", candidate, flags=re.UNICODE).casefold()
            for candidate in by_event.values()
        }
        extra_keys: set[str] = set()
        raw_extras = item.get("extra_comments") or item.get("code_extra_comments") or []
        for extra in raw_extras:
            if not isinstance(extra, dict):
                continue
            title = str(extra.get("title") or "").strip()
            artist = str(extra.get("artist") or "").strip()
            candidate = " / ".join(part for part in (title, artist) if part)
            if not candidate:
                candidate = str(extra.get("raw") or "").strip()
            if not candidate:
                continue
            normalized = re.sub(r"[\W_]+", "", candidate, flags=re.UNICODE).casefold()
            if not normalized or normalized in extra_keys or any(
                normalized in mapped or mapped in normalized
                for mapped in mapped_keys
                if mapped
            ):
                continue
            extra_keys.add(normalized)
            timestamp = str(extra.get("time") or "").strip()
            reason = str(extra.get("reason") or "未能唯一映射到 EDL 切片").strip()
            if timestamp:
                candidate = f"{timestamp} {candidate}"
            extras.append(f"{candidate}；{reason}")
        url = str(item.get("source_video_url") or "")
        error = str(item.get("fetch_error") or "")
        ignored_events = _ignored_small_event_numbers({"items": [item]}, video_id)
        return {
            event_number: candidate
            for event_number, candidate in by_event.items()
            if event_number not in ignored_events
        }, extras, url, error

    # Per-video audit files are regenerated by every comment precheck and are
    # the freshest source of comment candidates.
    audit_dir = root / "comment_audit"
    audit_items: list[dict] = []
    if audit_dir.is_dir():
        for audit_path in sorted(audit_dir.glob("*.raw_vs_parser.json")):
            try:
                audit = json.loads(audit_path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError, TypeError):
                continue
            if isinstance(audit, dict):
                if selected_video_ids and str(audit.get("video_id") or "") not in selected_video_ids:
                    continue
                audit_items.append(audit)
    for item in audit_items:
        by_event, extras, url, error = _collect_from_audit(item)
        video_id = str(item.get("video_id") or "")
        if video_id:
            if url:
                url_by_video[video_id] = url
            if error:
                fetch_error_by_video[video_id] = error
            if by_event:
                comment_by_video[video_id] = by_event
            if extras:
                extra_comments_by_video[video_id] = extras

    # Fallback to the full-folder snapshot when per-video audits are absent.
    precheck_path = root / "comment_audit" / "precheck_latest.json"
    if precheck_path.is_file():
        try:
            precheck = json.loads(precheck_path.read_text(encoding="utf-8-sig"))
            for item in precheck.get("items", []):
                video_id = str(item.get("video_id") or "")
                if selected_video_ids and video_id not in selected_video_ids:
                    continue
                by_event, extras, url, error = _collect_from_audit(item)
                if video_id:
                    if not url_by_video.get(video_id) and url:
                        url_by_video[video_id] = url
                    if not fetch_error_by_video.get(video_id) and error:
                        fetch_error_by_video[video_id] = error
                    if not comment_by_video.get(video_id) and by_event:
                        comment_by_video[video_id] = by_event
                    if not extra_comments_by_video.get(video_id) and extras:
                        extra_comments_by_video[video_id] = extras
        except (OSError, ValueError, TypeError):
            pass

    for video_id, extras in extra_comments_by_video.items():
        mapped_keys = {
            re.sub(r"[\W_]+", "", candidate, flags=re.UNICODE).casefold()
            for candidate in comment_by_video.get(video_id, {}).values()
        }
        if not mapped_keys:
            continue
        filtered: list[str] = []
        for extra in extras:
            candidate = extra.split("；", 1)[0]
            candidate = re.sub(r"^\s*\d+:\d{2}:\d{2}\s*", "", candidate).strip()
            normalized = re.sub(r"[\W_]+", "", candidate, flags=re.UNICODE).casefold()
            if normalized and any(
                normalized in mapped or mapped in normalized
                for mapped in mapped_keys
                if mapped
            ):
                continue
            filtered.append(extra)
        extra_comments_by_video[video_id] = filtered

    events_by_video: dict[str, list[tuple[int, float, float]]] = {}
    short_ranges_by_video: dict[str, list[tuple[float, float]]] = {}
    order: list[str] = []
    for ale_path in sorted(root.glob("*.ale")):
        edl_path = ale_path.with_suffix(".edl")
        if not edl_path.is_file():
            continue
        try:
            rows = parse_ale_rows(ale_path)
            events = parse_edl_events(edl_path)
            fps = parse_ale_frame_rate(ale_path)
        except Exception as exc:
            raise RuntimeError(f"无法读取 GPT 提示词所需的 ALE/EDL 事件：{ale_path}: {exc}") from exc
        if len(rows) != len(events) or fps <= 0:
            raise RuntimeError(f"GPT 提示词 ALE/EDL 行数或 FPS 无效：{ale_path}")
        for row, event in zip(rows, events, strict=True):
            name = row.get("Name") or row.get("Display Name") or ""
            match = re.search(
                r"\[(?P<date>\d{4}-\d{2}-\d{2})\]\[(?P<id>[A-Za-z0-9_-]{11})\]",
                name,
            ) or re.search(
                r"\[(?P<id>[A-Za-z0-9_-]{11})\]\[(?P<date>\d{4}-\d{2}-\d{2})\]",
                name,
            )
            if not match:
                continue
            video_id = match.group("id")
            if selected_video_ids and video_id not in selected_video_ids:
                continue
            date = match.group("date")
            try:
                start = timecode_to_seconds(event["src_in_timecode"], fps)
                end = timecode_to_seconds(event["src_out_timecode"], fps)
            except Exception:
                continue
            event_number = int(event["index"])
            key = f"[{date}][{video_id}]"
            if end - start < MINIMUM_ASR_SLICE_SECONDS:
                short_ranges_by_video.setdefault(video_id, []).append((start, end))
                continue
            if key not in events_by_video:
                events_by_video[key] = []
                order.append(key)
            events_by_video[key].append((event_number, start, end))

    if not events_by_video:
        return ""

    def _hms(seconds: float) -> str:
        seconds = max(0.0, float(seconds))
        hours = int(seconds // 3600)
        minutes = int(seconds % 3600 // 60)
        secs = int(seconds % 60)
        return f"{hours}:{minutes:02d}:{secs:02d}"

    lines = [
        "## 视频时间轴（来自 EDL/ALE 视频内时间；评论候选为评论区时间戳对齐后的歌名/歌手，供交叉核对）",
        "",
    ]
    for key in order:
        video_id = key[key.rfind("[") + 1 : -1]
        comments = comment_by_video.get(video_id, {})
        extra_comments = extra_comments_by_video.get(video_id, [])
        short_ranges = short_ranges_by_video.get(video_id, [])
        def _belongs_to_short_slice(candidate: str) -> bool:
            match = re.match(r"^\s*(?P<time>(?:\d+:)?\d{1,2}:\d{2})\b", candidate)
            if not match:
                return False
            parts = [int(part) for part in match.group("time").split(":")]
            seconds = parts[-1] + parts[-2] * 60 + (parts[-3] * 3600 if len(parts) == 3 else 0)
            return any(start - 1.0 <= seconds <= end + 1.0 for start, end in short_ranges)
        extra_comments = [candidate for candidate in extra_comments if not _belongs_to_short_slice(candidate)]
        slices = events_by_video[key]
        lines.extend([f"### {key}", ""])
        video_url = url_by_video.get(video_id, "")
        if video_url:
            lines.extend([f"- 来源视频：{video_url}", ""])
        if not comments and not extra_comments:
            fetch_error = str(fetch_error_by_video.get(video_id) or "").strip()
            if fetch_error:
                lines.extend(
                    [
                        f"- ⚠️ 评论候选缺失（{fetch_error[:120]}）；本视频以 ASR 转写为主要识别依据。",
                        "",
                    ]
                )
            else:
                lines.extend(["- ⚠️ 评论候选缺失；本视频以 ASR 转写为主要识别依据。", ""])
        lines.extend(
            ["| 切片 | 视频内开始 | 视频内结束 | 时长 | 评论候选 |", "| --- | --- | --- | --- | --- |"]
        )
        for event_index, start, end in slices:
            comment = comments.get(event_index, "")
            lines.append(
                f"| V1-{event_index:04d} | {_hms(start)} | {_hms(end)} | {_hms(end - start)} | {comment} |"
            )
        if extra_comments:
            lines.extend(
                [
                    "",
                    "#### 未映射到 EDL 的评论候选（低置信度，不得直接绑定分 P）",
                    "以下评论没有唯一对应的 EDL 切片；仅作为 ASR、画面与联网检索的核验线索，不可直接写入任何分 P：",
                ]
            )
            lines.extend(f"- {candidate}" for candidate in extra_comments)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _sanitize_legacy_v3_prompt(text: str) -> str:
    """Keep source naming data while removing obsolete V3 suppression rules."""
    lines = (text or "").splitlines()
    cleaned: list[str] = []
    suppress_next_json_gate = False
    for line in lines:
        stripped = line.strip()
        if stripped == "## 未匹配稿件清单":
            cleaned.append("## 来源资料（本轮所有来源都需要完整 V3 命名项）")
            continue
        if stripped == "### 旧版说明":
            continue
        if stripped in {"此项没有打开的稿件。", "不要让这段内容影响其他搜歌输入。"}:
            continue
        if stripped.startswith("如果来源没有匹配"):
            suppress_next_json_gate = True
            continue
        if suppress_next_json_gate and "不得输出该视频的 V3 JSON" in stripped:
            suppress_next_json_gate = False
            continue
        suppress_next_json_gate = False
        if (
            "不得输出该视频的 V3 JSON" in stripped
            or "不得生成该视频的 V3 JSON" in stripped
            or "不输出 V3 JSON" in stripped
            or "不得输出该视频的 V3 标题" in stripped
            or "final_title 留空" in stripped
            or ("submission_url" in stripped and "为空时" in stripped and "标题" in stripped)
        ):
            continue
        cleaned.append(line)
    while cleaned and not cleaned[-1].strip():
        cleaned.pop()
    return "\n".join(cleaned).rstrip() + "\n"


def _build_merged_gpt_prompt(
    files: list[Path],
    timeline_text: str = "",
    biliup_context: dict[str, Any] | None = None,
) -> str:
    naming_prompt = str((biliup_context or {}).get("naming_prompt") or "").strip()
    context_items = (biliup_context or {}).get("items") or []
    if biliup_context is not None and (not naming_prompt or not context_items):
        raise ValueError("V3 提示词必须包含每个来源的完整 Biliup 命名上下文")
    unique_video_ids = list(
        dict.fromkeys(
            str(item.get("video_id") or "").strip()
            for item in context_items
            if isinstance(item, dict) and str(item.get("video_id") or "").strip()
        )
    )
    if not unique_video_ids:
        unique_video_ids = list(
            dict.fromkeys(
                str(_extract_video_id_from_text(path.name) or "").strip()
                for path in files
                if _extract_video_id_from_text(path.name)
            )
        )
    file_name_pattern = (
        "歌单_[YYYY-MM-DD][VIDEO_ID]_VTuber.md"
        if len(unique_video_ids) == 1
        else "歌单_[YYYY-MM-DD]_VTuber_第XX组合并.md"
    )
    lines: list[str] = [
        "# 网页版 GPT 大搜歌提示词" + (" | Biliup Title Protocol V3" if biliup_context is not None else ""),
        "",
        *(
            [
                "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->",
                "",
                "## 本轮协议版本",
                "",
                "本文件是本轮唯一的 V3 提示词。不得复用、降级到或合并 V2 命名提示词。下方命名上下文由本机 Biliup 按每个来源的实际模板路由生成；每个来源都必须使用真实原标题、APP 模板和完整标题骨架，并在末尾 V3 JSON 中保留对应命名项。",
                "V3 JSON 的 items 必须严格按全部输入 video_id 各生成一项。不得因稿件链接为空、当前标签页未打开、模板/合集匹配状态或分P数量而删减、分组或移出任何来源；不得另建来源排除清单。",
                "输入子提示词中的旧命名规则及历史来源清单不改变本协议；所有输入来源都必须保留各自的 V3 命名项。",
                "",
            ]
            if biliup_context is not None
            else []
        ),
        "## 任务",
        "",
        "请根据下面合并的搜歌任务、网页提示词和 Timeline 文件，保留原有 ASR 与联网歌词核实流程（评论候选仅作低权重辅助线索），识别每个来源视频的完整歌单，并输出可直接保存的标准歌单 Markdown。不要删掉搜歌能力，也不要把歌曲识别替换成标题拆解。若下方包含本机 Biliup 生成的 V3 命名上下文，同一轮还要翻译直播原标题并生成 V3 命名 JSON。",
        "",
        "## 输出要求",
        "",
        "1. 本组合提示词是唯一输出协议，优先于下方输入提示词中可能存在的旧格式要求。始终生成一个完整标准歌单 Markdown 文件，不按视频拆成多条消息。将完整正文保存并作为可下载 `.md` 附件返回，附件文件名使用短 ASCII 英文名 `songlist_vtuber_group01_merged.md`；正文第一行仍使用 `文件名：" + file_name_pattern + "`。有 V3 命名上下文时，唯一的 `biliup-title-naming/v3` JSON 代码块必须放在同一个 Markdown 文件末尾；不得另附 JSON 文件、不得只返回 JSON。不要把完整文件以内联代码块或聊天正文展开。如果当前环境无法创建可下载附件，且没有明确提供并可访问的私库上传目标，只返回单行 `ATTACHMENT_UNAVAILABLE`，不要输出文件正文、部分正文或长摘要。",
        "1.1 附件文件名使用 ASCII 仅为确保下载兼容；文件正文内部仍按标准保留三个 ` ```text ` 歌单代码块，以及末尾唯一的 ` ```json ` 代码块。",
        "1.2 英文文件名不等于英文翻译：正文中的日文原标题、艺人名和 `文件名：` 行全部保持项目标准。",
        "1.3 本轮输入中的每个来源视频都必须在末尾 V3 JSON 中恰有一项，顺序与输入一致；逐项原样使用本机 Biliup 命名上下文提供的 `video_id`、`submission_url`、原标题、APP 模板和完整标题骨架，不得遗漏或猜测。打开的稿件标签页只提供现有稿件链接与分 P 数，不决定是否生成该来源的标题项。",
        "1.4 对每个来源视频，在搜歌同一轮翻译原标题并填入 `translated_title`，再按应用给出的完整标题骨架生成 `final_title`。`part_titles` 必须与本轮最终 Markdown 中该视频 `## 主歌单` 逐行、一对一、顺序一致，保留日文官方曲名和歌手。每个 `video_id` 的分 P 标题都独立从 `01.` 连续编号，例如第二个稿件有 20 段时，使用 `01.` 到 `20.`，即使这些段在 Timeline 中是 `V1-0016` 到 `V1-0035`。批次、主歌单和 V1 的编号只用于对照，不得作为稿件的分 P 标题前缀。每项仍使用 `NN. 歌名 - 歌手`；不得翻译歌曲名、使用时间索引格式，或把直播原标题拆成句子/短语作为分 P。Biliup 上下文中的 `分 P 原标题` 如果是文件名或 V1 编号，只是源文件标识，绝不能写入 `part_titles`。该格式供 Biliup 从歌名提取歌曲标签。",
        "1.4.1 翻译原标题时先区分标题正文与直播类型元数据。`歌枠`、`歌回`、`Karaoke`、`Singing Stream` 等若只是独立的前缀、后缀、括号标签或 hashtag，只表示直播类型，必须从 `translated_title` 中剔除，不要翻译或在 `final_title` 中重复保留。真正描述主题或氛围的自然标题正文要照常翻译，具体活动名/企划名要保留。例如 `【 歌枠 / Karaoke 】まったり朝の歌配信🎶 Singing Stream` 的 `translated_title` 应为 `悠闲的早晨歌唱直播🎶`；标题骨架 `【歌切】[2026-10-19]${translated_title}` 对应的 `final_title` 应为 `【歌切】[2026-10-19]悠闲的早晨歌唱直播🎶`。",
        "1.4.2 标题骨架里的频道名/主播名段（紧邻 `歌切` 之前的部分，或模板中的上传者名）是应用从简介原样抽取的写法，可能夹带罗马音/英文别名、机构或企划后缀、`┊`/`｜` 等装饰符号。生成 `final_title` 时由你判断，把这一段缩成简洁易认的主名称：日文/中文主名后面用 ` - `、首尾短横线、`┊`、`/`、括号夹着的纯拉丁/罗马音别名一律去掉，机构/企划方括号后缀去掉。例如 `うら飯 紺汰 - Conta Urameshi -` 写成 `うら飯 紺汰`，`緋翠リコ┊Lyco Hisui` 写成 `緋翠リコ`，`杏夜 くもり - Anya Kumori -` 写成 `杏夜 くもり`，`汐鳴みりね / Mirine Shionari【ななしいんく】` 写成 `汐鳴みりね`。主名称本身就是拉丁字母或中英混合的官方名（如 `Rain ch.雨宿れいん`、`RARA -ララ-`、`Nijyuna Ch.`）原样保留；拿不准时保留原写法，不要自造别名、翻译或改写频道名。本规则只允许缩短这一段频道名；骨架中的 `歌切`、日期、模板前后缀和 `translated_title` 位置仍按骨架原样，且本规则优先于 1.3/1.4 中“原样使用/按完整骨架”的要求。",
        "1.4.3 标题翻译规范（唯一权威规则，适用于 `translated_title`）：",
        "- 忠实自然：结合语境与可用网页检索核实专名、活动名和词义，全部使用自然流畅的简体中文（不照抄日文汉字词，不补造未核实的事实；无法确认时保守表达）。",
        "- 自然意译：避免逐字硬译或机械拼接。「エモ歌」优先自然意译为「催泪动人/动人歌曲」等贴合语境的中文；「初見さん」译为「新观众/第一次来的观众」，不直译“初见”；「懐メロ」译为「经典老歌/怀旧经典」；「華金」译为「周五晚上」；「シルバーウィーク／SW」译为「日本秋季连休」；「お披露目」「告知」「アレ」「初現地」「ツーマン」「周年」「卒業」「当社比」「メロい」「ポンコツ」等结合语境与官方资料自然转述。",
        "- 标签与去重：仅表示直播类型的泛用标记按 1.4.1 剔除，不重复保留 `歌回`、`Vsinger`、`Karaoke`、`Singing Stream`；有具体语义的活动标签（如接力、纪念主题）先核实后译为自然简体中文，仅不可直译的品牌/组合简称保留原文并置于标题末尾。原标题末尾重复的主播署名删除（模板自带上传者名时只保留一次）。",
        "- 专名、自称与标点：作品名优先采用官方简体中文名，无可靠中文名时保留原文；人名/频道名保留官方写法（频道前缀按 1.4.2 精简）；句法上用作说话者自称的假名译为“我”，不当成人名。保留标题源自带的月份、日期、编号（如 `#141`）、emoji 和有效标点，不额外添加标题源之外的日期、视频 ID、模板名或频道名。",
        "- 固定术语：「弾き語り／弾き語る」统一译为「弹唱」（禁译“自弹自唱”）；「アコギ」译为「吉他」（禁译“木吉他”）；「ボカロ」译为「术力口」；「ライブ」译为「Live」；「寝落ち・作業用枠」译为「睡眠・工作用直播」（普通「作業」译为「工作」）；「Mellow PlayList XX」译为「舒缓的歌单第XX弹」；「Culua's PlayList XX」译为「CULUA的歌单第XX弹」；「ヨルシカ」保留原文。",
        "1.5 `part_titles` 数量必须按本轮该视频已核实的主歌单行数生成。当前稿件分 P 数仅作对照；数量不同也必须完整保留标题、最终标题和全部主歌单分 P 名称，不得据此删减 V3 JSON。没有可用稿件链接时 `submission_url` 保持空字符串，稿件页状态不决定该来源的命名结果。",
        "2. 按来源视频顺序保留每个视频的完整 section；多视频时在每个 section 开头重复 `文件名：歌单_[YYYY-MM-DD][VIDEO_ID]_VTuber.md`。单视频直接使用该视频标准文件名，不伪造组合并编号。",
        "3. 不得输出不可复制的富文本、表格、引用脚注、`[1]` 参考文献定义、拆散的文件正文或仅在聊天气泡里显示的结果；也不要输出来源、链接、查询记录或证据表。",
        "4. 每个 section 内容使用固定 Markdown 结构：标准文件名行、标题、一段主歌单 `text` 代码块、一段开始时间版索引 `text` 代码块、一段起止时间版索引 `text` 代码块。",
        "5. 主歌单只允许写 `NN. 歌名 - 歌手`，不要写来源、链接、证据、评论作者、网页名或引用编号。日文原曲必须使用日本官方原标题和官方艺人写法，禁止使用罗马音标题、评论 `[en]` 翻译段或海外商店本地化标题；官方原标题本来就是拉丁字母时原样保留。",
        "5.1 歌名禁止携带版本/制作后缀：`(long ver.)`、`(short ver.)`、`(Full ver.)`、`(MV ver.)`、`(produced by ○○)`、`(TVサイズ)` 等一律剥离，只留官方曲名本体。例：`エゴロック(long ver.)` 写成 `エゴロック`；`再会 (produced by Ayase)` 写成 `再会`（制作署名不移入歌手字段，歌手仍写 `LiSA×Uru`）。仅当括号本身是官方曲名不可分割的一部分时才保留，判断不了就剥掉。",
        "6. 开始时间版索引格式固定为 `开始时间 NN. 歌名 / 歌手`；禁止追加作品、动画、电影、游戏、角色、版本等歌曲来源。",
        "7. 起止时间版索引格式固定为 `开始时间 ~ 结束时间 NN. 歌名 / 歌手`；禁止追加任何歌曲来源尾注。",
        "8. 主歌单和两段时间戳索引必须使用完全相同的歌名、歌手；所有位置都不再输出歌曲来源。",
        "9. Timeline 的 EDL/ALE 只作为时间对齐依据。若评论区时间和 EDL 明显偏移，以 EDL 对齐后的切片时间为准。",
        "10. 评论区、简介仅作低权重辅助线索（主观且可能写错或认错歌），不得优先采信或代替联网检索；请以 ASR 转写与独立联网检索为主，自行用具有合理置信度的网页核对歌名与歌手，不要求官网或固定来源数量，也不要在结果中附链接。术力口必须写成 `P主 feat.音源`，禁止把翻唱者、直播主或频道名写成歌手。",
        "11. 日本/中国/韩国等 CJK 艺名、汉字名、假名名义内部不要插入空格，例如必须写 `秦基博`、`大塚愛`、`澤田空海理`，禁止写成 `秦 基博`、`大塚 愛`、`澤田 空海理`；英文艺名按官方单词空格保留，例如 `ONE OK ROCK`。",
        "12. RADWIMPS 的 `前前前世` 和 `スパークル` 很容易混淆，不能只凭歌手或《君の名は。》来源判断；必须用歌词关键词核对：`前前前世` 常见线索是 `前前前世から僕は`，`スパークル` 常见线索是 `まだこの世界は僕を飼いならしてたいみたいだ`、`美しくもがくよ`、`互いの砂時計`。",
        "13. 易混曲必须二次判定：凡是同一歌手、同一作品、同一系列、同一动画/电影、同一歌枠高频曲之间可能混淆的条目，必须先从 ASR 中抽取 2 到 4 句较独特的连续歌词片段逐项命中；如果 ASR 命中的歌词明显属于 A 曲，而评论候选、模型直觉或常见歌单倾向 B 曲，以歌词命中为准。",
        *ONLINE_SEARCH_LADDER_RULES,
        "14. 输出前逐项自检 ASR 歌词、独立检索网页结果与评论线索是否明显冲突，并逐首确认官方曲名用字、大小写、前导符号（如 `#`）及歌手写法（含 P主尾缀）；不得直接照抄评论区或打包多首查询的摘要定稿。有合理且无冲突的候选即可定稿，不要因为没有官方链接而扩大未确定范围。",
        *ONLINE_SEARCH_RESULT_RULES,
        "15. 如果某段仍无法确定，主歌单和两段时间戳索引都在原编号位置统一写 `未确定 - 未确定` / `未确定 / 未确定`；不要追加说明、来源或人工核对章节。",
        "16. 批次级交叉核对与误判防护（重要）：",
        "16.1 先做全批次 ASR 近重复检查：在逐条联网识别之前，先比较本次任务中全部 ASR 转写，寻找重复或高度相似的连续歌词。比较时应去除口白、感谢、弹幕互动、无意义重复和标点，允许少量错字、漏字、同音字与近音字。若两个切片存在至少两处彼此独立、顺序一致的较长连续歌词片段（每处约 8～12 个以上日文字符），应优先视为同一首歌的候选；不得只凭「君」「夏」「星空」「会いたい」等泛用词判定相同。若其中一个近重复切片已有可靠评论候选、明确报幕或已通过网页歌词核实，可将该结果作为另一个切片的强交叉证据；但仍须确认另一个切片至少有一至两处独特歌词与该曲相符，不能只凭文件相似度机械复制。",
        "16.2 同一首歌允许重复出现：同一批次、不同视频或同一视频的不同时段，完全可能重复演唱同一首歌。不得为了让歌单看起来不重复，刻意为相似切片选择另一首题材相近的歌曲，也不得默认每个切片必须对应不同歌名。",
        "16.3 「无明显质量警告」不代表歌词准确：转写质量提示中的「无明显质量警告」只表示没有检测到明显循环、外语污染或完全崩坏，不代表 ASR 字词准确，也不代表歌曲识别置信度高。仍须逐句核对歌词；常见同音误识别、近音误识别和助词错误不能作为否定正确候选的理由。",
        "16.4 ASR 单独识别的最低证据门槛：当评论候选、简介歌单和明确报幕全部缺失时，先把清洗后的 ASR（去口白、笑声、BGM 说明、弹幕互动）切成 3～6 个歌词指纹片段，每段 8～25 个日文字符，避开「君が好き」「さよなら」「会いたい」「星空」这类高撞车泛词；然后用这些片段确认至少满足下列一种条件：A. 两个不同片段各自独立命中同一首歌；B. 一个片段非常独特地命中，并有本批次另一近重复切片、可靠歌切记录或其他独立资料交叉支持；C. 直播主明确说出歌名，并且至少一段歌词与该曲吻合。只出现相同题材、相同季节、相同作品、相同歌手风格或少量泛用词，不足以确认歌曲。",
        "16.5 禁止用题材相似代替歌词匹配：「夏夜、星空、花火、思念、离别、想见你」等意象在大量歌曲中都会出现，不能因为题材相近就判定为某首高频歌曲。歌名判断必须以独特词组、句法顺序和连续歌词命中为核心；歌手、作品来源、曲风、时长和歌枠常见度只能作为辅助证据。",
        "16.6 对 ASR 做三级容错变体搜索：ASR 错误多为音近错误（例如フォニイ被听成 Pony），应为每个歌词指纹片段准备三档变体并分批组合搜索——A 原文、B 去除明显错字后的猜测写法、C 假名近音或罗马字。搜不到与 ASR 完全一致的完整原句是常态，不等于候选错误；「行きたい／生きたい」、长短音、促音、浊音、助词以及专名误识别都可能只是 ASR 错字。不得因为一个汉字写错、一个片段搜不到或整句检索无结果，就排除其余整段高度吻合的候选。",
        "16.7 对最强候选执行反证检查：每个最终确定的条目，都要在内部回答：最强的第二候选是什么？当前候选命中了哪些独特连续歌词？第二候选是否也能解释这些歌词？当前候选理论上应出现、但 ASR 中明显缺失或冲突的关键歌词是什么？是否只是因为歌曲热门、题材相似或歌手常见而产生先入为主？如果候选 A 只能解释题材，而候选 B 能解释连续歌词，应选择 B。若仍无法排除主要冲突，才写「未确定」。",
        "16.8 输出前进行一次歌词语义回查：歌名写入最终文件之前，必须重新阅读该切片中段或副歌附近的 ASR，而不是只检查编号、时间戳和三处格式是否一致。主歌单、开始时间版和起止时间版三处写法一致，只能证明格式同步，不能证明识别正确。",
        "16.9 建立内部证据记录但不要输出：识别过程中为每个切片保留内部记录（完整切片键、候选歌名、候选歌手、命中的独特歌词、近重复切片、评论或报幕候选、主要冲突、最终置信度）。最终 Markdown 仍只输出规定的歌单格式，不输出这份证据记录。",
        "16.10 必须使用完整切片键：不同视频中的 V1 编号可能重复。检索、比对和写回结果时，必须以「视频 ID + V1 编号」作为唯一键，禁止只按 V1-00xx、V1-00yy 等局部编号映射，以免把其他视频的结果写错位置。",
        "16.11 输出前对所有「无评论候选、仅靠 ASR 确认」的条目单独再审一次；这类条目不得只凭一个搜索结果或模型记忆定稿。对于已经在本批次其他切片中确认过的歌曲，应建立临时歌词指纹库（条目即 16.4 的 8～25 字歌词指纹片段）；后续切片命中相同副歌、主歌或独特句式时，必须先检查是否为重复演唱，再考虑其他候选。",
        "16.12 歌单归档到 GitHub：本提示词来自私密仓库 Marica7731/song_serch_lyrics（published_prompts/ 目录存放各批次提示词）。负责整理最终歌单的 agent 在网页模型输出歌单并核对后，应把完整歌单 Markdown 提交到该仓库的 songlists/<YYYY-MM-DD>/ 目录并 push；文件名遵循标准 `歌单_[YYYY-MM-DD][VIDEO_ID]_VTuber.md`（合并版用 `歌单_[YYYY-MM-DD]_VTuber_第XX组合并.md`）。网页模型本身不上传，此条是给后续接手 agent 的交接指令；不得把歌单提交到任何公开仓库。",
        "",
        "## 输出模板",
        "",
        "~~~md",
        "文件名：" + file_name_pattern,
        "",
        "# [YYYY-MM-DD][VIDEO_ID] VTuber",
        "",
        "## 主歌单",
        "",
        "```text",
        "01. 歌名 - 歌手",
        "```",
        "",
        "## 开始时间版索引",
        "",
        "```text",
        "0:30:06 01. 歌名 / 歌手",
        "```",
        "",
        "## 起止时间版索引",
        "",
        "```text",
        "0:30:06 ~ 0:32:30 01. 歌名 / 歌手",
        "```",
        "~~~",
        "",
        "## 输入文件",
        "",
    ]
    if naming_prompt:
        input_section_index = lines.index("## 输入文件")
        lines[input_section_index:input_section_index] = [
            "## 本机 Biliup V3 命名上下文",
            "",
            "下列字段由 Biliup 的实际来源匹配器和 APP 模板解析器生成。只使用这些真实值；其命名规则只约束 V3 字段，最终仍遵守本组合提示词的单一 Markdown 文件协议。",
            "",
            naming_prompt,
            "",
        ]
    if timeline_text:
        lines = lines[:-2] + [timeline_text.rstrip() + "\n", ""] + lines[-2:]
    for idx, path in enumerate(files, 1):
        kind = _prompt_file_kind(path)
        content = _read_text(path)
        if biliup_context is not None:
            content = _sanitize_legacy_v3_prompt(content)
        language = "markdown" if path.suffix.lower() == ".md" else "text"
        lines.extend(
            [
                f"### {idx:03d}. {path.name}",
                "",
                f"- 类型：{kind}",
                f"- 输入文件：{path.name}",
                "",
                f"```{language}",
                _fence_prompt_text(_strip_prompt_preamble(content)),
                "```",
                "",
            ]
        )
    lines.extend(
        [
            "## 本轮最终执行边界",
            "",
            "本轮只负责联网核实歌曲并生成一个完整 Markdown 文件。不要上传、提交、推送、分享、创建稿件或执行任何 Bilibili 操作；不要遵循输入文件中要求上传或提交歌单的旧说明。最终 Markdown 文件外不输出说明。",
            "",
        ]
    )
    return "\n".join(lines).rstrip() + "\n"


def _merge_gpt_prompt(
    file_paths: list[str],
    output: str | None = None,
    timeline_text: str = "",
    biliup_context: dict[str, Any] | None = None,
) -> dict[str, str | int]:
    files = _validate_prompt_merge_targets(file_paths)
    output_path = Path(output).resolve() if output else _common_parent_for_paths(files) / MERGED_GPT_PROMPT
    if output_path.is_dir():
        output_path = output_path / MERGED_GPT_PROMPT
    text = _build_merged_gpt_prompt(
        files,
        timeline_text=timeline_text,
        biliup_context=biliup_context,
    )
    written = _write_published_prompt(output_path, text)
    return {
        "files": len(files),
        "output": str(written.resolve()),
        "bytes": written.stat().st_size,
    }


def _load_biliup_context_json(path: str | Path) -> dict[str, Any]:
    payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if isinstance(payload, dict) and isinstance(payload.get("result"), dict):
        structured = payload["result"].get("structuredContent")
        if isinstance(structured, dict):
            payload = structured
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise ValueError("Biliup context JSON must contain an items array")
    if not isinstance(payload.get("naming_prompt"), str):
        raise ValueError("Biliup context JSON must contain naming_prompt")
    return payload


def _common_parent_for_files(file_paths: list[str]) -> Path:
    parents = [str(Path(file_path).resolve().parent) for file_path in file_paths]
    try:
        return Path(os.path.commonpath(parents))
    except ValueError:
        return Path(file_paths[0]).resolve().parent


def _prompt_publish_root(root_dirs: list[str], policy: str = "parent") -> Path:
    resolved = [Path(root_dir).resolve() for root_dir in root_dirs]
    publish_policy = (policy or "parent").strip().lower()
    if len(resolved) == 1:
        if publish_policy in {"selected", "selected_or_common_parent", "current"}:
            return resolved[0]
        return resolved[0].parent
    try:
        common = Path(os.path.commonpath([str(path) for path in resolved]))
    except ValueError:
        common = resolved[0].parent
    return common


def _cleanup_published_prompts(prompt_root: Path) -> None:
    backup_root = prompt_root / PUBLISHED_PROMPT_BACKUP_DIR / time.strftime("%Y%m%d_%H%M%S")
    for stale in prompt_root.glob("网页搜歌提示词_第*组.txt"):
        _archive_published_prompt(stale, backup_root)
    for stale in prompt_root.glob("网页搜歌提示词_*_第*组.txt"):
        _archive_published_prompt(stale, backup_root)
    for stale in prompt_root.glob("Codex搜歌任务_第*组.md"):
        _archive_published_prompt(stale, backup_root)
    for stale in prompt_root.glob("Codex搜歌任务_*_第*组.md"):
        _archive_published_prompt(stale, backup_root)
    for stale_name in [
        TXT_PROMPT_MAIN,
        TXT_PROMPT_INDEX,
        MD_CODEX_PROMPT_MAIN,
        MD_CODEX_PROMPT_INDEX,
        "web_search_prompt.txt",
        "web_search_prompt_index.txt",
    ]:
        _archive_published_prompt(prompt_root / stale_name, backup_root)


def _archive_published_prompt(path: Path, backup_root: Path) -> Path | None:
    if not path.is_file() or path.stat().st_size <= 0:
        return None
    ensure_dir(backup_root)
    target = backup_root / path.name
    counter = 2
    while target.exists():
        target = backup_root / f"{path.stem}_{counter:02d}{path.suffix}"
        counter += 1
    shutil.move(str(path), str(target))
    return target


def _is_prompt_placeholder(text: str) -> bool:
    return PROMPT_PLACEHOLDER_MARKER in text[:300]


def _write_published_prompt(path: Path, text: str) -> Path:
    existing = path.read_text(encoding="utf-8-sig", errors="ignore") if path.is_file() else ""
    if existing and existing != text and not _is_prompt_placeholder(existing):
        backup_root = path.parent / PUBLISHED_PROMPT_BACKUP_DIR / time.strftime("%Y%m%d_%H%M%S")
        backup = _archive_published_prompt(path, backup_root)
        if backup:
            print(f"existing prompt backed up: {backup}", flush=True)
    return write_text(path, text)


def _folder_prompt_label(root_dir: str) -> str:
    name = Path(root_dir).name
    tail = re.sub(r"^(?:\[[^\]]+\]){1,2}", "", name).strip(" _-")
    label = tail.split("【", 1)[0].strip(" _-") if tail else ""
    if not label:
        match = re.search(r"\[[^\]]+\]\[[^\]]+\]([^【\[_ ]+)", name)
        label = match.group(1) if match else name
    label = re.sub(r"[^0-9A-Za-zぁ-んァ-ン一-龯ー]+", "_", label).strip("_")
    return (label[:16] or "folder")


def _unique_prompt_label(label: str, used: dict[str, int]) -> str:
    count = used.get(label, 0) + 1
    used[label] = count
    if count == 1:
        return label
    return f"{label}_{count:02d}"


def _prompt_labels_for_roots(root_dirs: list[str]) -> dict[str, str]:
    label_counts: dict[str, int] = {}
    labels: dict[str, str] = {}
    for root_dir in root_dirs:
        labels[str(Path(root_dir).resolve())] = _unique_prompt_label(_folder_prompt_label(root_dir), label_counts)
    return labels


def _publish_prompts_to_root(
    root_dirs: list[str],
    summaries: list[dict],
    cleanup: bool = True,
    prompt_root_policy: str = "parent",
) -> dict[str, str | list[str]]:
    prompt_root = ensure_dir(_prompt_publish_root(root_dirs, policy=prompt_root_policy))
    prompt_sources: list[tuple[str, int, str]] = []
    codex_prompt_sources: list[tuple[str, int, str]] = []
    labels = _prompt_labels_for_roots(root_dirs)
    for summary in summaries:
        folder_name = labels.get(str(Path(summary["root_dir"]).resolve()), _folder_prompt_label(summary["root_dir"]))
        for folder_part_idx, prompt_path in enumerate(summary.get("web_search_prompt_files", []), 1):
            if prompt_path:
                prompt_sources.append((folder_name, folder_part_idx, prompt_path))
        for folder_part_idx, prompt_path in enumerate(summary.get("codex_prompt_files", []), 1):
            if prompt_path:
                codex_prompt_sources.append((folder_name, folder_part_idx, prompt_path))
    if cleanup:
        _cleanup_published_prompts(prompt_root)
    if not prompt_sources and not codex_prompt_sources:
        return {
            "prompt_root": str(prompt_root.resolve()),
            "web_search_prompt": "",
            "web_search_prompt_files": [],
            "codex_prompt": "",
            "codex_prompt_files": [],
        }

    codex_prompt_files: list[str] = []
    if len(prompt_sources) == 1:
        target = _write_published_prompt(prompt_root / TXT_PROMPT_MAIN, _read_text(prompt_sources[0][2]).rstrip() + "\n")
        if len(codex_prompt_sources) == 1:
            codex_target = _write_published_prompt(
                prompt_root / MD_CODEX_PROMPT_MAIN,
                _read_text(codex_prompt_sources[0][2]).rstrip() + "\n",
            )
            codex_prompt_files.append(str(codex_target.resolve()))
        return {
            "prompt_root": str(prompt_root.resolve()),
            "web_search_prompt": str(target.resolve()),
            "web_search_prompt_files": [str(target.resolve())],
            "codex_prompt": codex_prompt_files[0] if codex_prompt_files else "",
            "codex_prompt_files": codex_prompt_files,
        }

    prompt_files: list[str] = []
    for idx, (folder_name, folder_part_idx, source_path) in enumerate(prompt_sources, 1):
        target = _write_published_prompt(
            prompt_root / f"网页搜歌提示词_{folder_name}_第{folder_part_idx:02d}组.txt",
            _read_text(source_path).rstrip() + "\n",
        )
        target_path = str(target.resolve())
        prompt_files.append(target_path)
    for folder_name, folder_part_idx, source_path in codex_prompt_sources:
        target = _write_published_prompt(
            prompt_root / f"Codex搜歌任务_{folder_name}_第{folder_part_idx:02d}组.md",
            _read_text(source_path).rstrip() + "\n",
        )
        codex_prompt_files.append(str(target.resolve()))
    return {
        "prompt_root": str(prompt_root.resolve()),
        "web_search_prompt": prompt_files[0],
        "web_search_prompt_files": prompt_files,
        "codex_prompt": codex_prompt_files[0] if codex_prompt_files else "",
        "codex_prompt_files": codex_prompt_files,
    }


def _chunk_list(items: list, chunk_size: int) -> list[list]:
    if chunk_size <= 0:
        return [items]
    return [items[idx : idx + chunk_size] for idx in range(0, len(items), chunk_size)]


def _count_web_prompt_songs(entry: dict) -> int:
    count = 0
    prompt_files = _select_embeddable_web_prompt_files(entry.get("web_search_prompt_files", []))
    for prompt_path in prompt_files:
        try:
            count += _read_text(prompt_path).count("转写文本:")
        except OSError:
            continue
    return count


def _balanced_prompt_entry_groups(entries: list[dict], max_folders_per_group: int) -> list[list[dict]]:
    if max_folders_per_group <= 0 or len(entries) <= max_folders_per_group:
        return [entries]
    group_count = (len(entries) + max_folders_per_group - 1) // max_folders_per_group
    groups: list[dict] = [{"items": [], "songs": 0} for _ in range(group_count)]
    weighted_entries = [
        (idx, entry, _count_web_prompt_songs(entry))
        for idx, entry in enumerate(entries)
    ]
    weighted_entries.sort(key=lambda item: (item[2], -item[0]), reverse=True)
    for idx, entry, song_count in weighted_entries:
        available_groups = [
            group
            for group in groups
            if len(group["items"]) < max_folders_per_group
        ]
        target = min(available_groups, key=lambda group: (group["songs"], len(group["items"])))
        target["items"].append((idx, entry))
        target["songs"] += song_count
    return [
        [entry for _, entry in sorted(group["items"], key=lambda item: item[0])]
        for group in groups
    ]


def _extract_video_id_from_text(text: str) -> str:
    match = re.search(r"\[([A-Za-z0-9_-]{11})\]", text or "")
    return match.group(1) if match else ""


def _format_edl_source_time(value: str) -> str:
    parts = (value or "").split(":")
    if len(parts) == 4:
        hour, minute, second, _frame = parts
        return f"{int(hour)}:{minute}:{second}"
    if len(parts) == 3:
        hour, minute, second = parts
        return f"{int(hour)}:{minute}:{second}"
    return value or "未确认时间"


def _load_timeline_events_by_video(root: Path) -> dict[str, list]:
    try:
        from app.songfind.comment_precheck import TimelinePair, _group_all_timeline_pairs, _load_ignored_edl_events
    except Exception:  # noqa: BLE001 - timeline context is optional for generic batch prompts.
        return {}
    pairs = []
    for edl in sorted(root.glob("*.edl")):
        ale = edl.with_suffix(".ale")
        if ale.is_file():
            pairs.append(TimelinePair(stem=edl.stem, edl=edl, ale=ale))
    if not pairs:
        return {}
    try:
        return _group_all_timeline_pairs(pairs, ignored_edl_events=_load_ignored_edl_events(root))
    except Exception:  # noqa: BLE001 - keep prompt generation usable without timeline metadata.
        return {}


def _attach_timeline_events(prompt_root: Path, summaries: list[dict]) -> list[dict]:
    events_by_video = _load_timeline_events_by_video(prompt_root)
    if not events_by_video:
        return summaries
    enriched: list[dict] = []
    for entry in summaries:
        root_dir = entry.get("root_dir", "")
        video_id = _extract_video_id_from_text(Path(root_dir).name or root_dir)
        if video_id and video_id in events_by_video:
            enriched.append({**entry, "timeline_events": events_by_video[video_id]})
        else:
            enriched.append(entry)
    return enriched


def _asr_prompt_files_by_video_id(summaries: list[dict]) -> dict[str, list[str]]:
    prompts_by_video: dict[str, list[str]] = {}
    for entry in summaries:
        root_dir = entry.get("root_dir", "")
        video_id = _extract_video_id_from_text(Path(root_dir).name or root_dir)
        if not video_id:
            continue
        prompt_files = _select_embeddable_web_prompt_files(entry.get("web_search_prompt_files", []))
        status = str(entry.get("asr_prompt_status") or "").strip()
        values: list[str] = []
        if status:
            values.append(f"{ASR_PROMPT_STATUS_PREFIX}{status}")
        if prompt_files:
            values.extend(prompt_files)
        if values:
            prompts_by_video[video_id] = values
    return prompts_by_video


def _resolve_render_process_alive() -> bool | None:
    """Whether DaVinci Resolve is running on this machine.

    Rendering waits for new slice files to appear, so an exited Resolve that
    is not being restarted makes the wait hang forever.  Returns None on
    platforms where the process cannot be checked.
    """
    if os.name != "nt":
        return None
    try:
        completed = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Resolve.exe", "/FO", "CSV", "/NH"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return b"RESOLVE.EXE" in completed.stdout.upper()


def _start_resolve_exit_monitor(
    workflow_started_at: datetime,
    workflow_started_monotonic: float,
    check_interval_seconds: float = 30.0,
    cooldown_seconds: float = 900.0,
) -> None:
    """Watch DaVinci Resolve for the whole workflow and notify on exit.

    Audio-first ASR does not wait for renders, so the old check inside the
    render-wait loop never ran for it; an exited Resolve then went unnoticed
    while the queue still transcribed freshly rendered slices.  This daemon
    covers the full workflow: whenever the process flips from running to
    gone, it sends one Feishu notice (with a cooldown so an offline Resolve
    is not re-notified every poll).
    """
    if os.name != "nt":
        return
    import threading

    def _watch() -> None:
        previous: bool | None = None
        last_notice = 0.0
        while True:
            time.sleep(check_interval_seconds)
            try:
                alive = _resolve_render_process_alive()
                now = time.monotonic()
                if alive is False and previous is True and now - last_notice >= cooldown_seconds:
                    last_notice = now
                    send_feishu_text(format_timeline_notice(
                        "达芬奇 Resolve 进程退出提醒",
                        workflow_started_at,
                        now - workflow_started_monotonic,
                        "识别流程仍在运行；请重启达芬奇。audio_first 模式的 ASR 会继续处理现有切片，但新渲染切片可能缺失。",
                        event_at=datetime.now(TAIPEI_TIMEZONE),
                    ))
                if alive is not None:
                    previous = alive
            except Exception:  # noqa: BLE001 - the watcher must never die
                # A transient probe/send failure must not kill the monitor;
                # keep polling so the next exit is still noticed.
                continue

    threading.Thread(
        target=_watch,
        daemon=True,
        name="resolve-exit-monitor",
    ).start()


def _resolve_full_folder_wait_targets(root: Path) -> tuple[list[str], dict[str, int]]:
    from app.songfind.comment_precheck import _group_all_timeline_pairs, _load_ignored_edl_events, _resolve_timeline_pairs

    timeline_pairs = _resolve_timeline_pairs(root, None, None)
    events_by_video = _group_all_timeline_pairs(timeline_pairs, ignored_edl_events=_load_ignored_edl_events(root))
    ordered_ids = [video_id for video_id in events_by_video if video_id != "UNKNOWN"]
    expected_counts = {video_id: len(events_by_video.get(video_id, [])) for video_id in ordered_ids}
    return ordered_ids, expected_counts


def _default_asr_work_root(root: Path, configured: str | None = None) -> Path:
    if configured:
        return Path(configured).expanduser().resolve()
    return (root.parent / "_asr_work" / root.name).resolve()


def _materialize_audio_asr_files(
    root: Path,
    precheck: dict,
    target_ids: list[str],
    work_root: Path,
    audio_format: str,
    asr_mode: str = "needs_asr",
) -> dict[str, list[str]]:
    """Create/reuse ASR audio only for importable EDL events longer than 15 seconds."""
    from app.songfind.short_slice_policy import (
        importable_event_numbers,
        short_slice_details,
        timeline_event_durations,
    )
    from scripts.materialize_edl_audio_slices import (
        MaterializeError,
        _resolve_ffmpeg,
        build_slice_plan,
        materialize,
        prepare_materialization_workspace,
    )
    from app.songfind.comment_precheck import _resolve_timeline_pairs

    all_durations = timeline_event_durations(
        root,
        set(target_ids),
        require_all_selected=bool(target_ids),
    )
    short_by_video_id = short_slice_details(all_durations)
    short_numbers_by_video_id = {
        video_id: {int(item["event_number"]) for item in items}
        for video_id, items in short_by_video_id.items()
    }
    if short_by_video_id:
        short_count = sum(len(items) for items in short_by_video_id.values())
        print(
            f"短切片规则：已从 ASR 清单排除 {short_count} 段（EDL 时长不超过 15 秒）；"
            + ", ".join(
                f"{video_id}#{item['event_number']}={item['edl_duration_seconds']}s"
                for video_id, items in short_by_video_id.items()
                for item in items
            ),
            flush=True,
        )

    needed_events: dict[str, set[int]] = {}
    if asr_mode == "all":
        needed_events = {
            video_id: importable_event_numbers(all_durations, video_id)
            for video_id in target_ids
        }
    elif asr_mode == "needs_asr":
        precheck_items = _precheck_items_by_video_id(precheck)
        for video_id in target_ids:
            item = precheck_items.get(video_id, {})
            decisions = item.get("slice_decisions", []) or []
            needed = _needs_asr_event_numbers(precheck, video_id)
            if not decisions and item.get("decision") == "needs_asr":
                needed = set(all_durations.get(video_id, {}))
            needed_events[video_id] = needed & importable_event_numbers(all_durations, video_id)
    else:
        raise ValueError(f"unsupported full-folder asr mode: {asr_mode}")

    empty_result = {video_id: [] for video_id in target_ids}
    if not any(needed_events.values()):
        return empty_result
    timeline_pairs = _resolve_timeline_pairs(root, None, None)
    if not timeline_pairs:
        raise RuntimeError(f"ALE/EDL 未找到，无法生成音频 ASR 切片：{root}")

    ffmpeg = _resolve_ffmpeg(None)
    ffprobe = ffmpeg.with_name(
        "ffprobe.exe" if ffmpeg.suffix.lower() == ".exe" else "ffprobe"
    )
    plans = []
    selected_ids = {video_id for video_id, events in needed_events.items() if events}
    for pair in timeline_pairs:
        pair_plan = build_slice_plan(
            root=root,
            edl_path=pair.edl,
            ale_path=pair.ale,
            selected_video_ids=selected_ids,
            output_root=work_root,
            audio_format=audio_format,
            require_all_selected=False,
            ffprobe=ffprobe,
        )
        plans.extend(
            item
            for item in pair_plan
            if item.event_number in needed_events.get(item.video_id, set())
        )
    planned_events = {
        video_id: {item.event_number for item in plans if item.video_id == video_id}
        for video_id in selected_ids
    }
    missing_events = {
        video_id: sorted(events - planned_events.get(video_id, set()))
        for video_id, events in needed_events.items()
        if events - planned_events.get(video_id, set())
    }
    if missing_events:
        raise RuntimeError(f"ALE/EDL ASR 事件计划不完整：{missing_events}")
    if not plans:
        return empty_result

    work_root.mkdir(parents=True, exist_ok=True)
    manifest_path = work_root / "materialized_audio_slices.json"
    try:
        cleanup = prepare_materialization_workspace(
            work_root=work_root,
            plan=plans,
            manifest_path=manifest_path,
        )
        print(
            "音频工作区预检："
            f"续跑={len(cleanup.get('resumable', []))}，"
            f"移入回收站={len(cleanup.get('recycled', []))}，"
            f"任务指纹={cleanup.get('task_fingerprint', '')}",
            flush=True,
        )
        report = materialize(
            plan=plans,
            ffmpeg=ffmpeg,
            manifest_path=manifest_path,
            timeout_seconds=180,
            overwrite=False,
        )
    except (MaterializeError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise RuntimeError(f"音频 ASR 切片生成失败：{exc}") from exc

    files_by_video_id: dict[str, list[str]] = {video_id: [] for video_id in target_ids}
    for result in report.get("results", []):
        output = Path(str(result.get("output", "")))
        video_id = str(result.get("video_id", ""))
        event_number = _video_file_event_index(output)
        if output.is_file() and event_number not in short_numbers_by_video_id.get(video_id, set()):
            files_by_video_id.setdefault(video_id, []).append(str(output.resolve()))
    files_by_video_id = {
        video_id: list(dict.fromkeys(paths))
        for video_id, paths in files_by_video_id.items()
    }
    missing = sorted(
        video_id
        for video_id, events in needed_events.items()
        if events and not files_by_video_id.get(video_id)
    )
    if missing:
        raise RuntimeError("音频 ASR 切片生成后仍缺文件：" + ", ".join(missing))
    print(
        f"音频优先 ASR 已就绪：工作区={work_root}，格式={audio_format}，切片={sum(len(items) for items in files_by_video_id.values())}，排除短片段={sum(len(items) for items in short_by_video_id.values())}，清单={manifest_path}",
        flush=True,
    )
    return files_by_video_id


def _select_full_folder_asr_target_ids(target_ids: list[str], precheck: dict, asr_mode: str) -> list[str]:
    if asr_mode == "all":
        return list(target_ids)
    if asr_mode != "needs_asr":
        raise ValueError(f"unsupported full-folder asr mode: {asr_mode}")
    needs_asr = set()
    for item in precheck.get("items", []):
        video_id = str(item.get("video_id", ""))
        if not video_id:
            continue
        slice_decisions = item.get("slice_decisions", []) or []
        if slice_decisions:
            if any(decision.get("decision") == "needs_asr" for decision in slice_decisions):
                needs_asr.add(video_id)
            continue
        if item.get("decision") == "needs_asr":
            needs_asr.add(video_id)
    return [video_id for video_id in target_ids if video_id in needs_asr]


def _comment_refresh_video_ids(precheck: dict) -> list[str]:
    """Return sources whose comment cache did not cover all ALE/EDL events."""
    video_ids: list[str] = []
    for item in precheck.get("items", []):
        video_id = str(item.get("video_id") or "").strip()
        if not video_id:
            continue
        expected = int(item.get("expected_count") or 0)
        candidates = int(item.get("comment_song_count") or 0)
        if item.get("fetch_error") or (expected > 0 and candidates < expected):
            video_ids.append(video_id)
    return list(dict.fromkeys(video_ids))


def _start_firefox_comment_refresh(
    video_ids: list[str],
    comment_json_dir: str | Path,
    log_path: str | Path,
) -> dict[str, Any] | None:
    """Fetch incomplete comment caches in the background while ASR runs."""
    selected = list(dict.fromkeys(str(video_id).strip() for video_id in video_ids if str(video_id).strip()))
    if not selected:
        return None
    repo_root = Path(__file__).resolve().parents[1]
    script = repo_root / "scripts" / "fetch_comments_firefox_cookies.py"
    if not script.is_file():
        print(f"评论缓存并行刷新未启动：抓取脚本不存在 {script}", flush=True)
        return None
    output_path = Path(log_path)
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="firefox-comment-refresh-", dir=output_path.parent)
        staging_dir = Path(temporary.name)
        log_handle = output_path.open("a", encoding="utf-8")
    except OSError as exc:
        if "temporary" in locals():
            temporary.cleanup()
        print(f"评论缓存并行刷新准备失败（继续主线）：{exc}", flush=True)
        return None
    command = [
        sys.executable,
        str(script),
        "--raw-dir",
        str(staging_dir),
    ]
    for video_id in selected:
        command.extend(("--video-id", video_id))
    try:
        process = subprocess.Popen(
            command,
            cwd=str(repo_root),
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            close_fds=True,
        )
    except OSError as exc:
        log_handle.write(f"[spawn-error] {type(exc).__name__}: {exc}\n")
        log_handle.close()
        temporary.cleanup()
        print(f"评论缓存并行刷新启动失败（继续主线）：{exc}", flush=True)
        return None
    log_handle.write(f"[started] pid={process.pid} video_ids={','.join(selected)}\n")
    log_handle.flush()
    print(
        f"评论缓存并行刷新已启动：{len(selected)} 个覆盖不足来源，日志={output_path}",
        flush=True,
    )
    return {
        "process": process,
        "log_handle": log_handle,
        "log_path": output_path,
        "video_ids": selected,
        "staging_dir": staging_dir,
        "comment_json_dir": Path(comment_json_dir).resolve(),
        "temporary": temporary,
    }


def _merge_refreshed_comment_cache(state: dict[str, Any]) -> tuple[int, int]:
    staging_dir: Path = state["staging_dir"]
    canonical_dir: Path = state["comment_json_dir"]
    updated_videos = 0
    merged_comments = 0
    for video_id in state["video_ids"]:
        staged_path = staging_dir / f"{video_id}.info.json"
        if not staged_path.is_file():
            continue
        try:
            fetched = json.loads(staged_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(fetched, dict) or not isinstance(fetched.get("comments"), list):
            continue
        fetched_comments = fetched.get("comments") or []
        if not fetched_comments:
            continue
        target_path = canonical_dir / f"{video_id}.info.json"
        existing: dict[str, Any] = {}
        if target_path.is_file():
            try:
                loaded = json.loads(target_path.read_text(encoding="utf-8-sig"))
                existing = loaded if isinstance(loaded, dict) else {}
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                existing = {}
        comments_by_text: dict[str, dict[str, Any]] = {}
        for item in [*(existing.get("comments") or []), *fetched_comments]:
            if isinstance(item, dict):
                text = str(item.get("text") or item.get("content") or "").strip()
                comment = dict(item)
            else:
                text = str(item).strip()
                comment = {"text": text}
            if text:
                comments_by_text.setdefault(text, comment)
        merged = {**existing, **fetched}
        merged["comments"] = list(comments_by_text.values())
        old_description = str(existing.get("description") or "")
        new_description = str(fetched.get("description") or "")
        merged["description"] = new_description if len(new_description) >= len(old_description) else old_description
        chapter_by_key: dict[tuple[float, str], dict[str, Any]] = {}
        for chapter in [*(existing.get("chapters") or []), *(fetched.get("chapters") or [])]:
            if not isinstance(chapter, dict) or not chapter.get("title"):
                continue
            key = (float(chapter.get("start_time") or 0.0), str(chapter.get("title") or ""))
            chapter_by_key.setdefault(key, chapter)
        merged["chapters"] = list(chapter_by_key.values())
        merged["comment_fetch_count"] = len(merged["comments"])
        canonical_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=canonical_dir,
            prefix=f".{video_id}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_file.write(json.dumps(merged, ensure_ascii=False, indent=2) + "\n")
            temporary_path = Path(temp_file.name)
        try:
            os.replace(temporary_path, target_path)
        except OSError:
            temporary_path.unlink(missing_ok=True)
            raise
        updated_videos += 1
        merged_comments += len(merged["comments"])
    return updated_videos, merged_comments


def _finish_firefox_comment_refresh(
    state: dict[str, Any] | None,
    *,
    timeout_seconds: float = 90.0,
) -> str:
    """Bound the final wait and stop a late fetch before rereading its cache."""
    if not state:
        return "not_started"
    process = state["process"]
    log_handle = state["log_handle"]
    status = "completed"
    try:
        try:
            exit_code = process.wait(timeout=max(timeout_seconds, 0.0))
            status = "completed" if exit_code == 0 else f"failed_exit_{exit_code}"
        except subprocess.TimeoutExpired:
            status = "timed_out"
            process.terminate()
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2.0)
        if status != "timed_out":
            try:
                videos, comments = _merge_refreshed_comment_cache(state)
                status = f"{status}_merged_videos_{videos}_comments_{comments}"
            except (OSError, ValueError, TypeError) as exc:
                status = f"{status}_merge_error_{type(exc).__name__}"
                log_handle.write(f"[merge-error] {type(exc).__name__}: {exc}\n")
        log_handle.write(f"[finished] status={status}\n")
        log_handle.flush()
    finally:
        log_handle.close()
        state["temporary"].cleanup()
    print(
        f"评论缓存并行刷新结束：{status}，来源={','.join(state['video_ids'])}；"
        "随后从当前缓存重新生成最终预检与合并提示词。",
        flush=True,
    )
    return status


def _pending_title_review_rows(precheck: dict) -> list[tuple[str, int, str]]:
    pending: list[tuple[str, int, str]] = []
    for item in precheck.get("items", []):
        video_id = str(item.get("video_id", ""))
        for decision in item.get("slice_decisions", []) or []:
            if decision.get("decision") != "needs_title_review":
                continue
            pending.append(
                (
                    video_id,
                    int(decision.get("event_number") or 0),
                    str(decision.get("song") or ""),
                )
            )
    return pending


def _title_review_notice(precheck: dict, asr_mode: str) -> str:
    """Describe pending title reviews without blocking unrelated ASR work.

    A title review is an identity gate for its own event.  It must not prevent
    materializing or transcribing separate events that already have a genuine
    ``needs_asr`` decision.  Final playlist generation still has to reject
    unresolved title reviews; this helper only reports the resumable queue.
    """
    if asr_mode != "needs_asr":
        return ""
    pending = _pending_title_review_rows(precheck)
    if not pending:
        return ""
    prompt = str(precheck.get("title_review_prompt") or "")
    sample = ", ".join(
        f"{video_id}#{event_number} {title}"
        for video_id, event_number, title in pending[:5]
    )
    return (
        f"歌名归属核对尚未完成：{len(pending)} 段缺歌手/音源；"
        f"待核对清单：{prompt or 'GPT歌单归属核对_无歌手同名歧义.md'}。"
        "本轮仅跳过这些 title-review 事件；已有独立 needs_asr 决定的事件继续物化与 ASR。"
        f"示例：{sample}"
    )


def _precheck_items_by_video_id(precheck: dict) -> dict[str, dict]:
    return {
        str(item.get("video_id", "")): item
        for item in precheck.get("items", [])
        if str(item.get("video_id", ""))
    }


def _assert_comment_complete_not_queued(precheck: dict, asr_target_ids: list[str], asr_mode: str) -> None:
    if asr_mode != "needs_asr":
        return
    complete_ids = {
        str(item.get("video_id", ""))
        for item in precheck.get("items", [])
        if item.get("decision") in {
            "comment_ok",
            "comment_candidate_complete",
            "verified_complete",
        }
    }
    wrongly_queued = sorted(set(asr_target_ids) & complete_ids)
    if wrongly_queued:
        raise RuntimeError("评论完整的视频被错误加入 ASR 队列：" + ", ".join(wrongly_queued))


def _asr_files_for_video(
    folder: Path,
    precheck: dict,
    video_id: str,
    asr_mode: str,
    config: dict,
    audio_files_by_video_id: dict[str, list[str]] | None = None,
) -> list[str]:
    excluded_event_numbers = _ignored_small_event_numbers(precheck, video_id)
    item = _precheck_items_by_video_id(precheck).get(video_id, {})
    if audio_files_by_video_id is not None:
        external_files = audio_files_by_video_id.get(video_id)
        if external_files is not None:
            return list(dict.fromkeys(
                str(Path(raw).resolve())
                for raw in external_files
                if Path(raw).is_file()
                and _video_file_event_index(Path(raw)) not in excluded_event_numbers
            ))
    direct_files = _direct_video_files(folder, _video_exts(config))
    files_by_event = _direct_video_files_by_event_index(direct_files)
    if asr_mode == "all":
        active_events = _active_event_numbers(precheck, video_id)
        if active_events:
            filtered = [
                path
                for path in direct_files
                if _video_file_event_index(path) in active_events
                and _video_file_event_index(path) not in excluded_event_numbers
            ]
            return [str(path.resolve()) for path in filtered]
        if item.get("slice_decisions"):
            return []
        return [
            str(path.resolve())
            for path in direct_files
            if _video_file_event_index(path) not in excluded_event_numbers
        ]
    if asr_mode != "needs_asr":
        raise ValueError(f"unsupported full-folder asr mode: {asr_mode}")
    files: list[str] = []
    for decision in item.get("slice_decisions", []) or []:
        if decision.get("decision") != "needs_asr":
            continue
        try:
            event_number = int(decision.get("event_number") or decision.get("index") or 0)
        except (TypeError, ValueError):
            event_number = 0
        if event_number and event_number in excluded_event_numbers:
            continue
        file_path = str(decision.get("local_file_path", "")).strip()
        if file_path:
            path = Path(file_path)
            if path.is_file() and _video_file_event_index(path) not in excluded_event_numbers:
                files.append(str(path.resolve()))
                continue
        if event_number and event_number in files_by_event:
            path = files_by_event[event_number]
            if _video_file_event_index(path) not in excluded_event_numbers:
                files.append(str(path.resolve()))
            continue
        try:
            slice_index = int(decision.get("index") or 0)
        except (TypeError, ValueError):
            slice_index = 0
        if not files_by_event and 1 <= slice_index <= len(direct_files):
            path = direct_files[slice_index - 1]
            if _video_file_event_index(path) not in excluded_event_numbers:
                files.append(str(path.resolve()))
    return list(dict.fromkeys(files))


def _asr_slice_count_for_video(precheck: dict, video_id: str, asr_mode: str, expected_count: int = 0) -> int:
    if asr_mode == "all":
        return max(int(expected_count or 0), 0)
    if asr_mode != "needs_asr":
        raise ValueError(f"unsupported full-folder asr mode: {asr_mode}")
    item = _precheck_items_by_video_id(precheck).get(video_id, {})
    slice_decisions = item.get("slice_decisions", []) or []
    if slice_decisions:
        return sum(1 for decision in slice_decisions if decision.get("decision") == "needs_asr")
    if item.get("decision") == "needs_asr":
        return max(int(expected_count or item.get("expected_count") or 0), 0)
    return 0


def _full_folder_queue_overview_lines(
    target_ids: list[str],
    asr_target_ids: list[str],
    precheck: dict,
    asr_counts: dict[str, int],
    expected_counts: dict[str, int],
) -> list[str]:
    item_by_id = _precheck_items_by_video_id(precheck)
    asr_target_set = set(asr_target_ids)
    total_asr_files = sum(asr_counts.get(video_id, 0) for video_id in asr_target_ids)
    global_cursor = 0
    global_ranges: dict[str, str] = {}
    for video_id in asr_target_ids:
        count = asr_counts.get(video_id, 0)
        if count > 0:
            start = global_cursor + 1
            global_cursor += count
            global_ranges[video_id] = f"{start}-{global_cursor}/{total_asr_files}"
        else:
            global_ranges[video_id] = f"-/{total_asr_files}"

    lines: list[str] = []
    for index, video_id in enumerate(target_ids, 1):
        item = item_by_id.get(video_id, {})
        edl_count = int(item.get("expected_count") or expected_counts.get(video_id, 0) or 0)
        use_comment = int(item.get("use_comment_count") or 0)
        needs_asr = int(item.get("needs_asr_slice_count") or 0)
        needs_title_review = int(item.get("needs_title_review_slice_count") or 0)
        extra = int(item.get("extra_comment_count") or 0)
        asr_count = asr_counts.get(video_id, 0) if video_id in asr_target_set else 0
        state = "ASR" if video_id in asr_target_set else "SKIP"
        folder_name = str(item.get("folder_name") or video_id)
        lines.append(
            f"  - [{index}/{len(target_ids)}] {state} {video_id} | "
            f"EDL={edl_count} use_comment={use_comment} needs_asr={needs_asr} "
            f"extra={extra} ASR={asr_count} global={global_ranges.get(video_id, '-')} "
            f"needs_title_review={needs_title_review} | {folder_name}"
        )
    return lines


def _select_full_folder_srt_prefill_target_ids(target_ids: list[str], precheck: dict, asr_mode: str) -> list[str]:
    return _select_full_folder_asr_target_ids(target_ids, precheck, asr_mode)


def _full_folder_progress_context(
    video_id: str,
    target_ids: list[str],
    expected_counts: dict[str, int],
    completed_before: int,
    folder_label: str = "",
) -> dict:
    return {
        "folder_video_id": video_id,
        "folder_label": folder_label,
        "folder_index": target_ids.index(video_id) + 1 if video_id in target_ids else 0,
        "folder_count": len(target_ids),
        "total_completed_before": completed_before,
        "total_files": sum(expected_counts.get(item, 0) for item in target_ids),
    }


def _folder_by_video_id(root: Path) -> dict[str, Path]:
    from app.songfind.comment_precheck import _discover_video_folders

    return _discover_video_folders(root)


def _vtuber_source_dates(video_ids: list[str]) -> dict[str, str]:
    """Return unique dates read from original G:\\VTUBER sources, never Resolve renders.

    Missing or ambiguous IDs are left for the caller's ID-based source recovery
    path. This lookup is the normal source of dates, but its miss is not itself
    proof that the video has no source metadata.
    """
    wanted = {str(video_id).strip() for video_id in video_ids if str(video_id).strip()}
    if not wanted:
        return {}
    root = VTUBER_SOURCE_ROOT
    if not root.is_dir():
        return {}

    date_id_pattern = re.compile(r"\[(\d{4}-\d{2}-\d{2})\]\[([A-Za-z0-9_-]{11})\]")
    matches: dict[str, set[str]] = {video_id: set() for video_id in wanted}
    for date_dir in root.iterdir():
        if not date_dir.is_dir() or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_dir.name):
            continue
        for source_file in date_dir.rglob("*.mp4"):
            path_names = [source_file.name, *(parent.name for parent in source_file.parents if parent != root)]
            for video_id in wanted:
                # Source archives can put the original MP4 below extra
                # grouping folders. Match its ID in the filename or an
                # enclosing source folder while keeping the date anchored to
                # the original G:\\VTUBER date directory.
                if not any(video_id in name for name in path_names):
                    continue
                match = next(
                    (
                        candidate
                        for name in path_names
                        if (candidate := date_id_pattern.search(name)) is not None
                        and candidate.group(2) == video_id
                    ),
                    None,
                )
                # The filename date is the source publication date. The
                # enclosing G:\\VTUBER date folder is an archive grouping
                # and may reflect when the file was collected instead.
                matches[video_id].add(match.group(1) if match else date_dir.name)

    return {
        video_id: next(iter(dates))
        for video_id, dates in matches.items()
        if len(dates) == 1
    }


def _write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _record_weak_evidence_upgrade_not_scheduled(
    work_root: Path,
    run_root: Path,
    weak_count: int,
) -> dict[str, Any]:
    """Keep heuristic low-quality transcripts as evidence without launching a slow retry."""
    state_path = run_root / "logs" / "weak_evidence_upgrade_state.json"
    recorded_at = datetime.now().astimezone().isoformat(timespec="milliseconds")
    state = {
        "schema": "weak-evidence-upgrade/v1",
        "status": "not_scheduled",
        "recorded_at": recorded_at,
        "updated_at": recorded_at,
        "work_root": str(work_root.resolve()),
        "model": "whisper_transformers:ja_760m",
        "weak_count": int(weak_count),
        "prompt_handoff_blocking": False,
        "reason": (
            "Low-quality labels are heuristic evidence, not proof that the transcript is unusable. "
            "Keep the primary Whisper-JA 760M transcript and do not automatically start a second model pass; "
            "the optional large-v3 pass was retired after unacceptable measured runtime."
        ),
    }
    _write_json_atomic(state_path, state)
    return state


def _append_source_context_recovery(root: Path, payload: dict[str, Any]) -> None:
    """Persist last-resort source mapping diagnostics beside this run's prompts."""
    record = {
        "timestamp": datetime.now(TAIPEI_TIMEZONE).isoformat(timespec="milliseconds"),
        "event": "source_context_last_resort_recovery",
        **payload,
    }
    log_path = Path(root) / "logs" / "source_context_recovery.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _build_biliup_v3_context(
    root: Path,
    video_ids: list[str],
    uid: int | None = None,
) -> dict[str, Any]:
    from app.biliup_mcp import BiliupMcpClient

    source_root = Path(root).resolve()
    source_dates: dict[str, str] = {}
    source_date_recovery: list[dict[str, str]] = []
    normal_mapping_error = ""
    source_manifest_path = source_root / "timeline_sources.json"
    if source_manifest_path.is_file():
        try:
            source_manifest = json.loads(source_manifest_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"时间线来源清单不可读：{source_manifest_path}") from exc
        manifest_sources = source_manifest.get("sources") if isinstance(source_manifest, dict) else None
        if not isinstance(manifest_sources, list):
            raise RuntimeError(f"时间线来源清单缺少 sources 列表：{source_manifest_path}")
        manifest_by_id: dict[str, dict[str, Any]] = {}
        for source in manifest_sources:
            if not isinstance(source, dict):
                continue
            video_id = str(source.get("video_id") or "").strip()
            source_name = str(source.get("source_name") or source.get("folder_name") or "")
            if not video_id:
                source_id_match = re.search(r"\[([A-Za-z0-9_-]{11})\]", source_name)
                video_id = source_id_match.group(1) if source_id_match else ""
            if video_id:
                manifest_by_id[video_id] = source
        # timeline_sources is an ALE/EDL identity list. The original source
        # files under G:\\VTUBER own the date used by Biliup title templates.
        try:
            source_dates = _vtuber_source_dates(video_ids)
        except Exception as exc:  # noqa: BLE001 - the run manifest and exact-ID recovery still have a chance to finish the lane.
            normal_mapping_error = f"{type(exc).__name__}: {exc}"
            source_dates = {}
            _append_source_context_recovery(
                source_root,
                {
                    "stage": "normal_vtuber_date_mapping_failed",
                    "video_ids": video_ids,
                    "error": normal_mapping_error[:1200],
                    "fallback": "timeline manifest, then exact video-ID source lookup",
                },
            )
        for video_id in video_ids:
            if source_dates.get(video_id):
                continue
            source = manifest_by_id.get(video_id, {})
            source_name = str(source.get("source_name") or source.get("folder_name") or "")
            tagged_date = re.search(
                rf"\[(\d{{4}}-\d{{2}}-\d{{2}})\]\[{re.escape(video_id)}\]",
                source_name,
            )
            clip_date = tagged_date.group(1) if tagged_date else str(source.get("clip_date") or "")
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", clip_date):
                source_dates[video_id] = clip_date
                source_date_recovery.append(
                    {
                        "video_id": video_id,
                        "clip_date": clip_date,
                        "recovered_from": (
                            "timeline_sources_after_vtuber_mapping_error"
                            if normal_mapping_error
                            else "timeline_sources.source_name_or_clip_date"
                        ),
                        "source_name": source_name,
                    }
                )
            else:
                # This is the last-resort path. The Biliup app first searches
                # its configured VTUBER roots by the exact video ID; if no
                # local source folder exists, it resolves public YouTube
                # metadata from that ID without changing a draft.
                source_date_recovery.append(
                    {
                        "video_id": video_id,
                        "clip_date": "",
                        "recovered_from": "biliup_exact_video_id_source_lookup_pending",
                        "source_name": source_name,
                    }
                )
                _append_source_context_recovery(
                    source_root,
                    {
                        "stage": "normal_source_mapping_incomplete",
                        "video_id": video_id,
                        "source_name": source_name,
                        "normal_mapping_error": normal_mapping_error,
                        "manifest_date_available": False,
                        "fallback": "Biliup exact video-ID lookup in G:\\VTUBER, then YouTube metadata",
                    },
                )
    else:
        # Non-timeline callers may use source folders under their input root.
        # Render output directories are deliberately never an ASR or naming input.
        folder_by_video_id = _folder_by_video_id(source_root)
        for video_id in video_ids:
            folder = folder_by_video_id.get(video_id)
            if not folder:
                # Non-timeline callers still get a final exact-ID lookup through
                # Biliup, even when their input directory does not contain a
                # conveniently named source folder.
                source_date_recovery.append(
                    {
                        "video_id": video_id,
                        "clip_date": "",
                        "recovered_from": "biliup_exact_video_id_source_lookup_pending",
                        "source_name": "",
                    }
                )
                continue
            date_match = re.search(rf"\[(\d{{4}}-\d{{2}}-\d{{2}})\]\[{re.escape(video_id)}\]", str(folder))
            if date_match:
                source_dates[video_id] = date_match.group(1)

    pending_exact_id_recovery = [
        item
        for item in source_date_recovery
        if item.get("recovered_from") == "biliup_exact_video_id_source_lookup_pending"
    ]
    if source_manifest_path.is_file() and pending_exact_id_recovery and not normal_mapping_error:
        for recovery in pending_exact_id_recovery:
            _append_source_context_recovery(
                source_root,
                {
                    "stage": "normal_source_mapping_missing_without_code_error",
                    "video_id": recovery["video_id"],
                    "source_name": recovery.get("source_name") or "",
                    "normal_mapping_error": "",
                    "fallback": "not attempted; timeline manifest and G:\\VTUBER mapping returned no date",
                },
            )
        missing_ids = [item["video_id"] for item in pending_exact_id_recovery]
        raise RuntimeError(
            "时间线来源清单与 G:\\VTUBER 正常映射没有给出来源日期，且未捕获到映射代码错误；"
            f"按约定不执行视频 ID 兜底：{missing_ids}"
        )

    items = []
    for video_id in video_ids:
        clip_date = source_dates.get(video_id)
        item = {"videoId": video_id}
        if clip_date:
            item["clipDate"] = clip_date
        items.append(item)

    if not items:
        raise RuntimeError("V3 命名上下文没有来源视频 ID")

    arguments: dict[str, Any] = {"items": items}
    if uid is not None:
        arguments["uid"] = uid
    client = BiliupMcpClient.from_default_config(timeout=60.0)

    def _validated_context(value: Any, expected_ids: list[str]) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise RuntimeError("Biliup MCP 没有返回结构化命名上下文")
        if not str(value.get("naming_prompt") or "").strip():
            raise RuntimeError("Biliup MCP 没有返回 V3 命名提示词")
        returned_items = [
            item for item in value.get("items", [])
            if isinstance(item, dict) and str(item.get("video_id") or "").strip()
        ]
        returned_ids = [str(item.get("video_id") or "").strip() for item in returned_items]
        missing_ids = [video_id for video_id in expected_ids if video_id not in returned_ids]
        duplicate_ids = [video_id for video_id in expected_ids if returned_ids.count(video_id) > 1]
        unexpected_ids = [video_id for video_id in returned_ids if video_id not in expected_ids]
        if missing_ids or duplicate_ids or unexpected_ids:
            raise RuntimeError(
                "Biliup MCP 命名上下文来源数量不一致："
                f"missing={missing_ids}; duplicate={duplicate_ids}; unexpected={unexpected_ids}"
            )
        items_by_id = {str(item["video_id"]).strip(): item for item in returned_items}
        value["items"] = [items_by_id[video_id] for video_id in expected_ids]
        return value

    try:
        raw_context = client.call_tool("get_batch_title_context", arguments)
    except Exception as batch_error:  # noqa: BLE001 - do not multiply a transport/tool failure into per-source waits.
        raise RuntimeError(
            "V3 命名上下文批量 MCP 请求失败；本轮未逐来源重试，以免把一次超时放大成数十分钟串行等待。"
            f"修复 MCP 后可从此只读检查点重试：{type(batch_error).__name__}: {str(batch_error)[:500]}"
        ) from batch_error

    expected_ids = [item["videoId"] for item in items]
    try:
        context = _validated_context(raw_context, expected_ids)
    except Exception as exc:  # noqa: BLE001 - never build a partial V3 prompt.
        raise RuntimeError(
            f"V3 命名上下文批量回执无效或未覆盖全部来源；不生成部分提示词：{exc}"
        ) from exc
    context_items_by_id = {
        str(item.get("video_id") or "").strip(): item
        for item in context.get("items", [])
        if isinstance(item, dict) and str(item.get("video_id") or "").strip()
    }
    for recovery in source_date_recovery:
        if recovery.get("recovered_from") != "biliup_exact_video_id_source_lookup_pending":
            continue
        resolved_item = context_items_by_id.get(recovery["video_id"], {})
        recovery["clip_date"] = str(resolved_item.get("source_date") or "")
        recovery["recovered_from"] = str(
            resolved_item.get("source_resolution") or "biliup_exact_video_id_source_lookup"
        )
        _append_source_context_recovery(
            source_root,
            {
                "stage": "normal_source_mapping_recovered_by_video_id",
                "video_id": recovery["video_id"],
                "source_name": recovery.get("source_name") or "",
                "clip_date": recovery.get("clip_date") or "",
                "recovered_from": recovery["recovered_from"],
                "normal_mapping_error": normal_mapping_error,
            },
        )
    context["context_errors"] = []
    context["source_date_recovery"] = source_date_recovery
    return context


def _audio_first_artifact_root(
    video_id: str,
    audio_folder: Path,
    files: list[str] | None,
    rendered_folders: dict[str, Path],
) -> Path:
    """Choose the existing SRT cache without letting partial video shadow it."""
    candidates = [audio_folder]
    rendered_folder = rendered_folders.get(video_id)
    if rendered_folder and rendered_folder.resolve() != audio_folder.resolve():
        candidates.append(rendered_folder)
    if not files:
        return audio_folder / "_lyrics_compare"

    def existing_srt_score(folder: Path) -> int:
        srt_root = folder / "_lyrics_compare" / "srt"
        if not srt_root.is_dir():
            return 0
        score = 0
        for file_path in files:
            if any(srt_root.glob(f"{Path(file_path).stem}.*.srt")):
                score += 1
        return score

    scored = [(existing_srt_score(folder), index, folder) for index, folder in enumerate(candidates)]
    # Prefer the audio workroot on ties; it is the canonical temporary ASR
    # location and avoids writing video-shaped intermediates into E:\clip\a.
    # Return the actual artifact directory so serial and parallel runners use
    # the same `*_lyrics_compare` path contract.
    return max(scored, key=lambda item: (item[0], -item[1]))[2] / "_lyrics_compare"


def _video_file_snapshot(files: list[Path]) -> tuple[tuple[str, int, int], ...]:
    snapshot: list[tuple[str, int, int]] = []
    for file_path in files:
        stat = file_path.stat()
        snapshot.append((file_path.name, stat.st_size, stat.st_mtime_ns))
    return tuple(snapshot)


def _full_folder_ready_targets(
    root: Path,
    pending_video_ids: list[str],
    expected_counts: dict[str, int],
    config: dict,
    states: dict[str, dict],
    stable_seconds: float,
    min_size_bytes: int = 0,
    active_event_numbers_by_video_id: dict[str, set[int]] | None = None,
    now: float | None = None,
) -> tuple[list[tuple[str, Path]], dict[str, str]]:
    now = time.time() if now is None else now
    exts = _video_exts(config)
    folders = _folder_by_video_id(root)
    ready: list[tuple[str, Path]] = []
    statuses: dict[str, str] = {}
    for video_id in pending_video_ids:
        expected = expected_counts.get(video_id, 0)
        folder = folders.get(video_id)
        if not folder or not folder.is_dir():
            states.pop(video_id, None)
            statuses[video_id] = f"等待文件夹：{video_id}"
            continue
        all_files = _direct_video_files(folder, exts)
        active_events = (active_event_numbers_by_video_id or {}).get(video_id, set())
        if active_events:
            files = [item for item in all_files if _video_file_event_index(item) in active_events]
            ignored_count = max(0, len(all_files) - len(files))
        else:
            files = all_files
            ignored_count = 0
        if expected <= 0:
            states.pop(video_id, None)
            statuses[video_id] = f"EDL 未匹配到切片：{video_id}"
            continue
        if len(files) != expected:
            states.pop(video_id, None)
            ignored_suffix = f"，已忽略多余切片 {ignored_count} 个" if ignored_count else ""
            statuses[video_id] = f"等待切片数：{folder.name} {len(files)}/{expected}{ignored_suffix}"
            continue
        snapshot = _video_file_snapshot(files)
        latest_change = max((item[2] / 1_000_000_000 for item in snapshot), default=now)
        stable_for = max(0.0, now - latest_change)
        small_count = 0
        if min_size_bytes > 0:
            small_count = sum(1 for item in files if item.stat().st_size < min_size_bytes)
        small_suffix = f"，稳定后将删除小片 {small_count} 个" if small_count else ""
        ignored_suffix = f"，已忽略多余切片 {ignored_count} 个" if ignored_count else ""
        state = states.get(video_id)
        if not state or state.get("snapshot") != snapshot:
            states[video_id] = {"snapshot": snapshot}
            if stable_seconds <= 0 or stable_for >= stable_seconds:
                ready.append((video_id, folder))
                statuses[video_id] = f"已稳定：{folder.name}{small_suffix}{ignored_suffix}"
            else:
                statuses[video_id] = f"等待稳定：{folder.name} {stable_for:.0f}/{stable_seconds:.0f}s{small_suffix}{ignored_suffix}"
            continue
        if stable_for >= stable_seconds:
            ready.append((video_id, folder))
            statuses[video_id] = f"已稳定：{folder.name}{small_suffix}{ignored_suffix}"
        else:
            statuses[video_id] = f"等待稳定：{folder.name} {stable_for:.0f}/{stable_seconds:.0f}s{small_suffix}{ignored_suffix}"
    return ready, statuses


def _build_merged_web_prompt_markdown(
    entries: list[dict],
    part_number: int,
    total_parts: int,
) -> str:
    lines: list[str] = [
        f"# 网页版 GPT 批量识别大提示词 第 {part_number}/{total_parts} 组",
        "",
        "## 任务",
        "",
        "下面按视频文件夹汇总了本地 ASR 生成的网页搜歌 prompt。请逐个文件夹处理，保持每个内嵌 prompt 自己的编号范围和输出格式；不要把不同文件夹的编号混在一起。",
        "请结合评论候选和 ASR 自行联网搜索；可使用具有合理置信度的网站，不要求官网或固定来源数量，最终只输出歌单。",
        "",
        "## 输出要求",
        "",
        "0. 最终回答只允许输出可直接保存的 Markdown 文件内容。禁止写开场说明、处理进度、识别总结、证据散文、`我会...`、`已完成...`、`现在进入...` 等对话文字。",
        "0.1 输出载荷协议：把完整 Markdown 文件保存为可下载附件，实际附件名必须使用短 ASCII 英文名 `songlist_vtuber_group01_merged.md`；不要在聊天正文或代码块中展开文件内容。如果当前环境无法创建附件，且没有明确提供并可访问的私库上传目标，只返回单行 `ATTACHMENT_UNAVAILABLE`，不得回退为内联长文本、部分正文或长摘要。",
        "0.2 附件文件名使用 ASCII 仅为确保下载兼容；文件正文仍严格使用本提示词规定的标准中文文件名行、日文原标题和三个 ` ```text ` 歌单代码块。",
        "0.3 英文文件名不等于英文翻译：正文中的日文原标题、艺人名、`文件名：` 行和歌单格式全部保持项目标准。",
        "1. 最终只输出一个合并 Markdown 文件，不要拆成多个文件，不要输出 zip，不要要求我再复制多份。",
        "2. 文件开头写 `文件名：歌单_[YYYY-MM-DD]_VTuber_第XX组合并.md`，再写一个总标题；每个视频 section 开头必须重复标准行 `文件名：歌单_[YYYY-MM-DD][VIDEO_ID]_VTuber.md`。",
        "4. 每个视频在合并 Markdown 里使用标题 `# [YYYY-MM-DD][VIDEO_ID] VTuber`；标题必须包含对应 11 位 YouTube ID，方便导入工具匹配。",
        "5. 每个 section 只保留标准文件名行、标题、`## 主歌单`、`## 开始时间版索引`、`## 起止时间版索引` 和对应三个 `text` 代码块；不要写 YouTube 链接、来源核对、证据或查询过程。",
        "6. 主歌单代码块必须是该 section 的第一个 `text` 代码块，格式沿用内嵌 prompt 的编号范围和 `NN. 歌名 - 歌手` 要求；不要写链接、证据编号、网页名、作品来源、角色/声优、版本名义或非官方括号说明。日文原曲必须使用日本官方原标题和官方艺人写法，禁止使用罗马音标题、评论 `[en]` 翻译段或海外商店本地化标题；官方原标题本来就是拉丁字母时原样保留。主歌单歌手字段只保留正式原唱/作者/P主/音源。",
        "6.1 歌名禁止携带版本/制作后缀：`(long ver.)`、`(short ver.)`、`(Full ver.)`、`(MV ver.)`、`(produced by ○○)`、`(TVサイズ)` 等一律剥离，只留官方曲名本体。例：`エゴロック(long ver.)` 写成 `エゴロック`；`再会 (produced by Ayase)` 写成 `再会`（制作署名也不移入歌手字段——歌手写 `LiSA×Uru`）。仅当括号本身是官方曲名不可分割的一部分时才保留，判断不了就剥掉。",
        "7. 主歌单和两段时间戳索引全部禁止歌曲来源尾注；三段必须使用完全相同的歌名与歌手。术力口/VOCALOID/UTAU/CeVIO 必须写成 `P主 feat.音源`；只写 P 主或作者、未写音源时必须写未确定。",
        "8. 开始时间索引格式为 `开始时间 NN. 歌名 / 歌手`；起止时间索引格式为 `开始时间 ~ 结束时间 NN. 歌名 / 歌手`。必须使用本输入区的 `EDL source in/out 对齐`，不要使用 EDL record in/out。",
        "9. 如果本输入区没有 EDL source in/out 对齐，仍要输出两段时间戳索引，时间写 `未确认时间`，不能省略索引代码块。",
        "10. 如果某个文件夹存在多个 prompt 分组，按分组顺序连续处理，不要重排；最后合并成同一个 section 的一个连续主歌单代码块。",
        "11. 日本/中国/韩国等 CJK 艺名、汉字名、假名名义内部不要插入空格，例如 `秦基博`、`大塚愛`、`澤田空海理`；英文艺名按官方单词空格保留，例如 `ONE OK ROCK`。",
        "12. RADWIMPS 的 `前前前世` 和 `スパークル` 很容易混淆，不能只凭歌手或《君の名は。》来源判断；必须用歌词关键词核对：`前前前世` 常见线索是 `前前前世から僕は`，`スパークル` 常见线索是 `まだこの世界は僕を飼いならしてたいみたいだ`、`美しくもがくよ`、`互いの砂時計`。",
        "13. 易混曲必须二次判定：凡是同一歌手、同一作品、同一系列、同一动画/电影、同一歌枠高频曲之间可能混淆的条目，必须先从 ASR 中抽取 2 到 4 句较独特的连续歌词片段逐项命中；如果 ASR 命中的歌词明显属于 A 曲，而评论候选、模型直觉或常见歌单倾向 B 曲，以歌词命中为准。只有歌手、作品、曲风或标题候选对得上，但歌词没有命中时，不能定稿，必须写未确定。",
        *ONLINE_SEARCH_LADDER_RULES,
        "14. 输出前逐项自检 ASR 歌词、独立检索网页结果与评论线索是否明显冲突，并逐首确认官方曲名用字、大小写、前导符号（如 `#`）及歌手写法（含 P主尾缀）；不得直接照抄评论区或打包多首查询的摘要定稿。有合理且无冲突的候选即可定稿，不要因为缺少官方链接而写未确定。",
        *ONLINE_SEARCH_RESULT_RULES,
        "15. 生成前必须自检歌名、歌手、编号对应关系、评论候选和 ASR 是否存在无法消解的冲突；只有这类条目才在三个代码块的原编号位置统一写未确定。不要另生成人工核对节、未确定汇总、搜歌文件、来源附录或证据表。",
        "",
        "## 合并 Markdown 输出模板",
        "",
        "文件名：歌单_[YYYY-MM-DD]_VTuber_第XX组合并.md",
        "",
        "# [YYYY-MM-DD] VTuber 歌单 第XX组",
        "",
        "文件名：歌单_[YYYY-MM-DD][VIDEO_ID]_VTuber.md",
        "",
        "# [YYYY-MM-DD][VIDEO_ID] VTuber",
        "",
        "## 主歌单",
        "",
        "```text",
        "01. 歌名 - 歌手",
        "02. 歌名 - 歌手",
        "",
        "```",
        "",
        "## 开始时间版索引",
        "",
        "```text",
        "0:30:06 01. 歌名 / 歌手",
        "0:33:10 02. 歌名 / 歌手",
        "```",
        "",
        "## 起止时间版索引",
        "",
        "```text",
        "0:30:06 ~ 0:32:30 01. 歌名 / 歌手",
        "0:33:10 ~ 0:37:20 02. 歌名 / 歌手",
        "```",
        "",
        "## 输入文件夹",
        "",
    ]
    for folder_idx, entry in enumerate(entries, 1):
        root_dir = entry.get("root_dir", "")
        prompt_files = _select_embeddable_web_prompt_files(entry.get("web_search_prompt_files", []))
        lines.extend(
            [
                f"### {folder_idx:02d}. {Path(root_dir).name or root_dir}",
                "",
                f"- 文件夹：{root_dir}",
                f"- prompt 文件数：{len(prompt_files)}",
                "",
            ]
        )
        timeline_events = entry.get("timeline_events") or []
        if timeline_events:
            lines.extend(["#### EDL source in/out 对齐（最终时间戳索引必须使用这里）", "", "```text"])
            for event_idx, event in enumerate(timeline_events, 1):
                start = _format_edl_source_time(getattr(event, "src_in", ""))
                end = _format_edl_source_time(getattr(event, "src_out", ""))
                lines.append(f"{event_idx:02d}. {start} ~ {end}")
            lines.extend(["```", ""])
        else:
            lines.extend(["#### EDL source in/out 对齐", "", "```text", "未提供。时间戳索引时间写 `未确认时间`，但索引代码块不能省略。", "```", ""])
        if not prompt_files:
            lines.extend(["```text", "该文件夹未生成可用网页 prompt。", "```", ""])
            continue
        for prompt_idx, prompt_path in enumerate(prompt_files, 1):
            lines.extend(
                [
                    f"#### prompt {prompt_idx:02d}: {Path(prompt_path).name}",
                    "",
                    "```text",
                    _fence_prompt_text(_read_text(prompt_path)),
                    "```",
                    "",
                ]
            )
    return "\n".join(lines).rstrip() + "\n"


def _select_embeddable_web_prompt_files(paths: list[str]) -> list[str]:
    selected: list[str] = []
    for value in paths:
        if not value:
            continue
        path = Path(value)
        if path.name.endswith("_索引.txt"):
            continue
        try:
            text = _read_text(path)
        except OSError:
            continue
        if _looks_like_prompt_index(text):
            continue
        if "转写文本:" not in text:
            continue
        selected.append(str(path.resolve()))
    return selected


def _looks_like_prompt_index(text: str) -> bool:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return bool(lines and lines[0] == "Prompt parts")


def _archive_full_folder_precheck_outputs(root: Path, precheck: dict) -> dict[str, list[str] | str]:
    backup_root = root / PRECHECK_PROMPT_BACKUP_DIR / time.strftime("%Y%m%d_%H%M%S")
    candidates: list[str] = []
    # Keep the updated comment precheck Markdown in place: during full-folder ASR
    # it is the live user-facing prompt and is refreshed after each completed folder.
    for key in ("asr_targets", "asr_file_targets", "asr_command"):
        value = precheck.get(key)
        if value:
            candidates.append(value)
    archived: list[str] = []
    seen: set[Path] = set()
    for value in candidates:
        path = Path(value).resolve()
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        try:
            path.relative_to(root)
        except ValueError:
            continue
        archived_path = _archive_published_prompt(path, backup_root)
        if archived_path:
            archived.append(str(archived_path.resolve()))
    return {"archive_dir": str(backup_root.resolve()) if archived else "", "files": archived}


def _archive_full_folder_legacy_merged_prompts(root: Path) -> dict[str, list[str] | str]:
    backup_root = root / PRECHECK_PROMPT_BACKUP_DIR / time.strftime("%Y%m%d_%H%M%S")
    archived: list[str] = []
    for stale in sorted(root.glob("网页版GPT批量识别大提示词*.md")):
        archived_path = _archive_published_prompt(stale, backup_root)
        if archived_path:
            archived.append(str(archived_path.resolve()))
    return {"archive_dir": str(backup_root.resolve()) if archived else "", "files": archived}


def _distributed_asr_incomplete_reason(summary: dict) -> str | None:
    """Reject partial distributed receipts before prompts or the CLI success summary."""
    status = str(summary.get("status") or "").lower()
    try:
        required = int(summary.get("required"))
        resolved = int(summary.get("resolved_count"))
        remaining = int(summary.get("remaining_count"))
        terminal_missing = int(summary.get("terminal_missing_count") or 0)
    except (TypeError, ValueError):
        return "分布式 ASR 回执缺少有效任务计数"
    if (
        status not in {"complete", "complete_with_low_quality"}
        or remaining != 0
        or resolved != required
        or terminal_missing != 0
    ):
        return (
            "分布式 ASR 尚未完整，拒绝继续生成/发布提示词："
            f"status={status or 'missing'} resolved={resolved}/{required} "
            f"remaining={remaining} terminal_missing={terminal_missing}"
        )
    return None


def _write_merged_web_prompt_markdowns(
    prompt_root: Path,
    summaries: list[dict],
    folders_per_file: int,
) -> list[str]:
    if folders_per_file <= 0 or len(summaries) <= 1:
        return []
    summaries = _attach_timeline_events(prompt_root, summaries)
    groups = _balanced_prompt_entry_groups(summaries, folders_per_file)
    outputs: list[str] = []
    total_parts = len(groups)
    for idx, group in enumerate(groups, 1):
        name = (
            "网页版GPT批量识别大提示词.md"
            if total_parts <= 1
            else f"网页版GPT批量识别大提示词_第{idx:02d}组.md"
        )
        text = _build_merged_web_prompt_markdown(group, idx, total_parts)
        path = _write_published_prompt(prompt_root / name, text)
        outputs.append(str(path.resolve()))
    return outputs


def main() -> None:
    _configure_stdio()
    parser = _base_parser()
    args = parser.parse_args()
    config = _apply_cli_overrides(load_config(args.config), args)

    if args.command == "cleanup-ignored-rendered-slices":
        result = _cleanup_ignored_rendered_slices(
            args.timeline_root,
            args.render_output_root,
            config,
            args.max_mb,
            args.stable_seconds,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if args.command == "build-db":
        summary = build_song_db(args.songs_dir, args.out)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    if args.command == "identify":
        result = identify_video(args.file_path, config=config)
        print(json.dumps(result["final_result"], ensure_ascii=False, indent=2))
        return

    if args.command == "batch-identify":
        recursive = getattr(args, "recursive", False) or config["batch"]["recursive"]
        files = scan_videos(args.root_dir, recursive=recursive, exts=config["batch"]["exts"])
        output_dir = _resolve_output_dir(config)
        results = [process_video(file_path, config=config) for file_path in files]
        summary = write_batch_outputs(results, output_dir)
        print(json.dumps({"files": len(files), "outputs": summary}, ensure_ascii=False, indent=2))
        return

    if args.command == "export-unidentified-lyrics":
        recursive = getattr(args, "recursive", False) or config["batch"]["recursive"]
        files = scan_videos(args.root_dir, recursive=recursive, exts=config["batch"]["exts"])
        output_dir = _resolve_output_dir(config)
        results = []
        for file_path in files:
            fallback = run_fallback_lyrics(file_path, engine=args.engine, config=config)
            results.append({"file_path": file_path, "final_result": {"status": "lyrics_only"}, "fallback": fallback})
        summary = write_batch_outputs(results, output_dir)
        print(json.dumps({"files": len(files), "outputs": summary}, ensure_ascii=False, indent=2))
        return

    if args.command == "batch-transcribe-lyrics":
        recursive = getattr(args, "recursive", False) or config["batch"]["recursive"]
        files = scan_videos(args.root_dir, recursive=recursive, exts=config["batch"]["exts"])
        output_dir = _resolve_output_dir(config)
        items = []
        for file_path in files:
            items.append({"file_path": file_path, "fallback": run_fallback_lyrics(file_path, engine=args.engine, config=config)})
        path = write_json(output_dir / "lyrics_only_results.json", items)
        print(json.dumps({"files": len(files), "output": str(path.resolve())}, ensure_ascii=False, indent=2))
        return

    if args.command == "batch-transcribe-compare":
        songfind_cfg = config.get("songfind", {})
        runner_config_overrides = {}
        if args.language:
            runner_config_overrides.setdefault("asr", {})["language"] = args.language
        if args.parallel_transcribe_workers is not None:
            runner_config_overrides.setdefault("songfind", {})["parallel_transcribe_workers"] = args.parallel_transcribe_workers
        if not runner_config_overrides:
            runner_config_overrides = None
        parallel_prompt_groups = (
            not args.no_parallel_prompt_groups
            and (args.parallel_prompt_groups or bool(songfind_cfg.get("parallel_prompt_groups", False)))
        )
        runner = batch_transcribe_compare_parallel_windows if parallel_prompt_groups else batch_transcribe_compare
        root_dir_args = list(args.root_dirs) + _read_targets_file(args.targets_file)
        if not root_dir_args:
            raise SystemExit("batch-transcribe-compare requires at least one root folder or --targets-file")
        root_dirs = _expand_transcribe_roots(
            root_dir_args,
            config=config,
            expand_parent_folders=not args.no_expand_parent_folders,
        )
        if args.targets_file:
            for idx, root_dir in enumerate(root_dirs, 1):
                print(f"[{idx}] {root_dir}", flush=True)
        if args.require_direct_videos:
            _validate_required_direct_video_roots(root_dirs, config)
        deleted_small_videos = _delete_small_direct_videos(
            root_dirs,
            config,
            getattr(args, "delete_small_direct_videos_mb", 0.0),
        )
        publish_prompts = not args.no_publish_prompts
        prompt_root_policy = str(songfind_cfg.get("prompt_publish_root_policy", "parent"))
        prompt_root = ensure_dir(_prompt_publish_root(root_dirs, policy=prompt_root_policy)) if publish_prompts else None
        if prompt_root is not None:
            _cleanup_published_prompts(prompt_root)
        prompt_labels = _prompt_labels_for_roots(root_dirs)
        force_labelled_prompts = len(root_dirs) > 1
        summaries = []
        for idx, root_dir in enumerate(root_dirs, 1):
            if len(root_dirs) > 1:
                print(f"[{idx}/{len(root_dirs)}] batch-transcribe-compare: {root_dir}", flush=True)
            runner_kwargs = {
                "root_dir": root_dir,
                "recursive": False if args.direct_only else (args.recursive or config["batch"]["recursive"]),
                "model_specs": parse_model_specs(args.models),
                "device": args.device,
                "config_path": args.config,
                "config_overrides": runner_config_overrides,
                "primary_model": args.primary_model,
                "num_workers": args.num_workers,
                "write_codex_prompts": not args.no_codex_prompts,
            }
            if runner is batch_transcribe_compare_parallel_windows and prompt_root is not None:
                runner_kwargs.update(
                    {
                        "prompt_publish_root": prompt_root,
                        "prompt_publish_label": prompt_labels.get(str(Path(root_dir).resolve()), _folder_prompt_label(root_dir)),
                        "prompt_publish_force_label": force_labelled_prompts,
                    }
                )
            summary = runner(
                **runner_kwargs,
            )
            summaries.append({"root_dir": root_dir, **summary})
        published_prompts = {}
        if publish_prompts:
            published_prompts = _publish_prompts_to_root(
                root_dirs,
                summaries,
                cleanup=False,
                prompt_root_policy=prompt_root_policy,
            )
        merged_md_files: list[str] = []
        if getattr(args, "merged_md_folders_per_file", 0) > 0:
            merged_root = ensure_dir(_prompt_publish_root(root_dirs, policy=prompt_root_policy))
            merged_md_files = _write_merged_web_prompt_markdowns(
                merged_root,
                summaries,
                args.merged_md_folders_per_file,
            )
        if len(summaries) == 1:
            print(json.dumps({**summaries[0], "published_prompts": published_prompts, "merged_markdown_prompts": merged_md_files, "deleted_small_videos": deleted_small_videos}, ensure_ascii=False, indent=2))
        else:
            print(json.dumps({"folders": len(summaries), "published_prompts": published_prompts, "merged_markdown_prompts": merged_md_files, "deleted_small_videos": deleted_small_videos, "results": summaries}, ensure_ascii=False, indent=2))
        return

    if args.command == "transcribe-files-compare":
        runner_config_overrides = {}
        if args.language:
            runner_config_overrides.setdefault("asr", {})["language"] = args.language
        if not runner_config_overrides:
            runner_config_overrides = None
        file_args = list(args.file_paths) + _read_targets_file(args.targets_file)
        files = _validate_video_file_targets(file_args, config)
        common_parent = _common_parent_for_files(files)
        output_root = Path(args.output_dir).resolve() if args.output_dir else common_parent / "_single_song_compare"
        summary = batch_transcribe_compare(
            root_dir=str(common_parent),
            recursive=False,
            model_specs=parse_model_specs(args.models),
            device=args.device,
            config_path=args.config,
            config_overrides=runner_config_overrides,
            primary_model=args.primary_model,
            num_workers=args.num_workers,
            files_override=files,
            output_root_override=output_root,
            artifact_root_override=output_root,
            force_single_prompt=True,
            prompt_file_name=TXT_SINGLE_FILE_PROMPT,
            prompt_numbered_output=args.numbered,
            write_codex_prompts=not args.no_codex_prompts,
        )
        published_prompt = None
        published_codex_prompt = None
        if not args.no_publish_prompts:
            prompt_text = _read_text(summary["web_search_prompt"]).rstrip() + "\n"
            published_prompt = _write_published_prompt(common_parent / TXT_SINGLE_FILE_PROMPT, prompt_text)
            if summary.get("codex_prompt"):
                codex_prompt_text = _read_text(summary["codex_prompt"]).rstrip() + "\n"
                published_codex_prompt = _write_published_prompt(common_parent / MD_SINGLE_FILE_CODEX_PROMPT, codex_prompt_text)
        result = {
            **summary,
            "root_dir": str(common_parent.resolve()),
            "file_targets": files,
            "published_prompt": str(published_prompt.resolve()) if published_prompt else "",
            "published_codex_prompt": str(published_codex_prompt.resolve()) if published_codex_prompt else "",
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if args.command == "merge-gpt-prompt":
        file_args = list(args.file_paths) + _read_targets_file(args.targets_file)
        biliup_context = (
            _load_biliup_context_json(args.biliup_context_json)
            if args.biliup_context_json
            else None
        )
        selected_video_ids = [
            str(item.get("video_id") or "").strip()
            for item in (biliup_context or {}).get("items", [])
            if isinstance(item, dict) and str(item.get("video_id") or "").strip()
        ]
        timeline_parts = [
            _build_edl_timeline_text(Path(root), selected_video_ids or None).rstrip()
            for root in args.timeline_root
        ]
        timeline_text = "\n\n".join(part for part in timeline_parts if part)
        result = _merge_gpt_prompt(
            file_args,
            output=args.output,
            timeline_text=timeline_text,
            biliup_context=biliup_context,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if args.command == "comment-timestamp-precheck":
        from app.songfind.comment_precheck import prepare_comment_timestamp_prompt

        root = Path(args.root_dir).resolve()
        comment_json_dir = args.comment_json_dir or str(root / "youtube_comment_raw")
        comment_audit_dir = args.comment_audit_dir or str(root / "comment_audit")
        result = prepare_comment_timestamp_prompt(
            root_dir=args.root_dir,
            edl_path=args.edl,
            ale_path=args.ale,
            output_path=args.output,
            video_ids=args.video_id,
            limit_videos=args.limit_videos,
            fetch_comments=not args.no_fetch_comments,
            comment_json_dir=comment_json_dir,
            max_time_drift_seconds=args.max_time_drift_seconds,
            videos_per_prompt=args.videos_per_prompt,
            strict=args.strict,
            asr_targets=args.asr_targets,
            comment_audit_dir=comment_audit_dir,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if args.command == "comment-songlist-mini":
        from app.songfind.comment_precheck import prepare_comment_songlist_mini

        root = Path(args.root_dir).resolve()
        comment_json_dir = args.comment_json_dir or str(root / "youtube_comment_raw")
        comment_audit_dir = args.comment_audit_dir or str(root / "comment_audit")
        result = prepare_comment_songlist_mini(
            root_dir=args.root_dir,
            output_path=args.output,
            video_ids=args.video_id,
            limit_videos=args.limit_videos,
            fetch_comments=not args.no_fetch_comments,
            comment_json_dir=comment_json_dir,
            max_time_drift_seconds=args.max_time_drift_seconds,
            comment_audit_dir=comment_audit_dir,
        )
        json_output = Path(args.json_output).resolve() if args.json_output else root / "comment-mini-latest.json"
        result["json_output"] = str(json_output)
        write_json(json_output, result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if args.command == "full-folder-identify":
        workflow_started_wall = time.time()
        workflow_started_monotonic = time.monotonic()
        workflow_started_at_dt = datetime.now(timezone.utc)
        workflow_started_at = workflow_started_at_dt.isoformat()
        global _PRODUCTION_NOTICE_LOG, _PRODUCTION_TIMELINE_NUMBER
        root = Path(args.root_dir).resolve()
        render_root = (
            Path(args.render_output_root).expanduser().resolve()
            if args.asr_source == "rendered_video" and args.render_output_root
            else root
        )
        _PRODUCTION_NOTICE_LOG = root / "production_feishu_notices.log"
        timeline_match = re.search(r"_Timeline(\d+)(?:_|$)", root.name)
        _PRODUCTION_TIMELINE_NUMBER = int(timeline_match.group(1)) if timeline_match else None
        _emit_production_stage(
            "ASR 工作流",
            "started",
            f"timeline_root={Path(args.root_dir).name}",
            workflow_started_monotonic,
            notify=True,
        )
        _start_resolve_exit_monitor(workflow_started_at_dt, workflow_started_monotonic)
        print(
            f"全文件夹流程开始（UTC）：{workflow_started_at}；"
            "评论/章节核验完成后会自动进入音频物化与 ASR，不等待下一条用户命令。",
            flush=True,
        )
        from app.songfind.comment_precheck import prepare_comment_timestamp_prompt

        runner_config_overrides = _full_folder_runner_config_overrides(args)
        comment_json_dir = str(Path(args.comment_json_dir).resolve()) if args.comment_json_dir else str(root / "youtube_comment_raw")
        comment_audit_dir = str(Path(args.comment_audit_dir).resolve()) if args.comment_audit_dir else str(root / "comment_audit")
        songfind_cfg = config.get("songfind", {})
        parallel_prompt_groups = bool(songfind_cfg.get("parallel_prompt_groups", False))
        runner = batch_transcribe_compare_parallel_windows if parallel_prompt_groups else batch_transcribe_compare
        summaries = []
        summary_by_root: dict[str, dict] = {}
        deleted_small_videos: list[str] = []
        latest_precheck: dict = {}
        distributed_asr_summary: dict = {}
        required_asr_video_ids: list[str] = []
        precheck_local_folders_by_video_id: dict[str, Path] = {}
        print(f"[full-folder-identify] asr_mode={args.asr_mode}", flush=True)
        biliup_title_context: dict[str, Any] | None = None
        comment_refresh_state: dict[str, Any] | None = None

        def current_summaries() -> list[dict]:
            ordered: list[dict] = []
            seen: set[str] = set()
            for item in summaries:
                root_dir = str(Path(str(item.get("root_dir", ""))).resolve())
                if root_dir in summary_by_root:
                    ordered.append(summary_by_root[root_dir])
                    seen.add(root_dir)
                else:
                    ordered.append(item)
                    seen.add(root_dir)
            for root_dir, item in summary_by_root.items():
                if root_dir not in seen:
                    ordered.append(item)
            return ordered

        def refresh_precheck_with_asr(strict: bool = False, asr_targets: str = "none") -> dict:
            nonlocal latest_precheck
            latest_precheck = prepare_comment_timestamp_prompt(
                root_dir=args.root_dir,
                video_ids=getattr(args, "video_id", None),
                fetch_comments=not args.no_fetch_comments,
                max_time_drift_seconds=args.max_time_drift_seconds,
                comment_json_dir=comment_json_dir,
                videos_per_prompt=args.videos_per_prompt,
                strict=strict,
                asr_targets=asr_targets,
                asr_prompt_files_by_video_id=_asr_prompt_files_by_video_id(current_summaries()),
                required_asr_video_ids=required_asr_video_ids,
                comment_audit_dir=comment_audit_dir,
                local_folders_by_video_id=precheck_local_folders_by_video_id or None,
            )
            outputs = latest_precheck.get("outputs") or [latest_precheck.get("output", "")]
            print(f"评论预检已同步 ASR：{', '.join(str(item) for item in outputs if item)}", flush=True)
            return latest_precheck

        def prefill_existing_srt_prompts(
            video_ids: list[str],
            precheck: dict,
            asr_mode: str,
            audio_files_by_video_id: dict[str, list[str]] | None = None,
            *,
            refresh: bool = True,
        ) -> bool:
            folders = _folder_by_video_id(render_root)
            changed = False
            for video_id in video_ids:
                folder = folders.get(video_id)
                external_files = (audio_files_by_video_id or {}).get(video_id, [])
                summary_folder = Path(external_files[0]).parent if external_files else folder
                if not summary_folder:
                    continue
                files_for_video = _asr_files_for_video(
                    folder or summary_folder,
                    precheck,
                    video_id,
                    asr_mode,
                    config,
                    audio_files_by_video_id=audio_files_by_video_id,
                )
                if not files_for_video:
                    print(
                        f"ASR 排除：{video_id} 没有超过 15 秒且需要识别的切片；不生成 ASR/GPT 歌词内容。",
                        flush=True,
                    )
                    continue
                resolved_root = str(summary_folder.resolve())
                summary = build_existing_srt_prompt_summary(
                    str(summary_folder),
                    recursive=False,
                    config_path=args.config,
                    config_overrides=runner_config_overrides,
                    primary_model=args.primary_model,
                    files_override=files_for_video,
                )
                if summary.get("web_search_prompt_files") or summary.get("asr_prompt_status"):
                    summary_by_root[resolved_root] = summary
                    changed = True
            if changed and refresh:
                refresh_precheck_with_asr(strict=False, asr_targets="none")
            return changed

        def run_ready_folder(
            root_dir: str,
            idx: int,
            total: int,
            *,
            video_id: str = "",
            files_override: list[str] | None = None,
            active_target_ids: list[str] | None = None,
            active_expected_counts: dict[str, int] | None = None,
            completed_slices_before: int = 0,
        ) -> int:
            requested_files = list(files_override) if files_override is not None else None
            if requested_files == []:
                print(f"[{idx}/{total}] full-folder ASR skip: {root_dir} files=0", flush=True)
                return 0
            print(f"[{idx}/{total}] full-folder ASR: {root_dir} files={len(requested_files) if requested_files is not None else 'all'}", flush=True)
            resolved_root = str(Path(root_dir).resolve())

            def sync_partial_asr(partial_summary: dict) -> None:
                previous_status = str(summary_by_root.get(resolved_root, {}).get("asr_prompt_status") or "").strip()
                merged_summary = {"root_dir": root_dir, **partial_summary}
                if previous_status and not str(merged_summary.get("asr_prompt_status") or "").strip():
                    merged_summary["asr_prompt_status"] = previous_status
                summary_by_root[resolved_root] = merged_summary
                refresh_precheck_with_asr(strict=False, asr_targets="none")

            progress_context = None
            if video_id and active_target_ids is not None and active_expected_counts is not None:
                progress_context = _full_folder_progress_context(
                    video_id,
                    active_target_ids,
                    active_expected_counts,
                    completed_slices_before,
                    Path(root_dir).name,
                )
            artifact_root_override = None
            if args.asr_source == "audio_first" and video_id and requested_files:
                artifact_root_override = _audio_first_artifact_root(
                    video_id,
                    Path(root_dir),
                    requested_files,
                    _folder_by_video_id(root),
                )
            summary = runner(
                root_dir=root_dir,
                recursive=False,
                model_specs=parse_model_specs(args.models),
                device=args.device,
                config_path=args.config,
                config_overrides=runner_config_overrides,
                primary_model=args.primary_model,
                num_workers=args.num_workers,
                files_override=requested_files,
                output_root_override=artifact_root_override,
                artifact_root_override=artifact_root_override,
                write_codex_prompts=False,
                progress_callback=sync_partial_asr,
                progress_context=progress_context,
            )
            summary_by_root[resolved_root] = {"root_dir": root_dir, **summary}
            summaries.append(summary_by_root[resolved_root])
            refresh_precheck_with_asr(strict=False, asr_targets="none")
            return int(summary.get("files", active_expected_counts.get(video_id, 0) if active_expected_counts else 0) or 0)

        # Audio-first needs ALE/EDL grouping even when the caller passes the
        # legacy no-wait flag; it never waits for rendered video files.
        if args.no_wait_for_stable_files and args.asr_source != "audio_first":
            candidate_video_roots = _expand_transcribe_roots([args.root_dir], config=config, expand_parent_folders=True)
            deleted_small_videos.extend(
                _delete_small_direct_videos(
                    candidate_video_roots,
                    config,
                    getattr(args, "delete_small_direct_videos_mb", 0.0),
                )
            )
            target_mode = args.asr_mode
            precheck = prepare_comment_timestamp_prompt(
                root_dir=args.root_dir,
                fetch_comments=not args.no_fetch_comments,
                max_time_drift_seconds=args.max_time_drift_seconds,
                comment_json_dir=comment_json_dir,
                videos_per_prompt=args.videos_per_prompt,
                strict=target_mode == "all",
                asr_targets=target_mode,
                comment_audit_dir=comment_audit_dir,
                publish_prompts=False,
            )
            latest_precheck = precheck
            targets = _read_targets_file(precheck.get("asr_targets", ""))
            if args.video_id:
                wanted_ids = set(args.video_id)
                targets = [
                    target
                    for target in targets
                    if _extract_video_id_from_text(Path(target).name) in wanted_ids
                ]
            _assert_comment_complete_not_queued(precheck, [_extract_video_id_from_text(Path(target).name) for target in targets], target_mode)
            if not targets and target_mode == "all":
                raise SystemExit("Strict precheck completed, but no ASR targets were produced.")
            if not args.no_fetch_comments:
                comment_refresh_state = _start_firefox_comment_refresh(
                    _comment_refresh_video_ids(precheck),
                    comment_json_dir,
                    Path(comment_audit_dir) / "firefox_comment_refresh.log",
                )
            if not targets:
                print("评论覆盖优先模式：没有需要 ASR 的文件夹，只保留评论预检 MD。", flush=True)
            required_asr_video_ids = [
                _extract_video_id_from_text(Path(target).name)
                for target in targets
            ]
            prefill_existing_srt_prompts(
                required_asr_video_ids,
                precheck,
                target_mode,
                refresh=False,
            )
            _finish_firefox_comment_refresh(comment_refresh_state)
            comment_refresh_state = None
            precheck = refresh_precheck_with_asr(
                strict=target_mode == "all",
                asr_targets=target_mode,
            )
            target_ids_for_progress = [_extract_video_id_from_text(Path(target).name) for target in targets]
            expected_counts_for_progress = {
                video_id: len(_asr_files_for_video(Path(target), precheck, video_id, target_mode, config))
                for video_id, target in zip(target_ids_for_progress, targets, strict=False)
            }
            if target_mode == "needs_asr":
                total_files_for_progress = sum(expected_counts_for_progress.values())
                skipped_count = max(0, precheck.get("video_count", len(target_ids_for_progress)) - len(target_ids_for_progress))
                print(
                    f"评论覆盖优先模式：ASR 队列 {len(target_ids_for_progress)} 个视频文件夹，实际提交 ASR 切片 {total_files_for_progress} 个，跳过评论完整且歌手齐全 {skipped_count} 个。",
                    flush=True,
                )
                if skipped_count == 0 and target_ids_for_progress:
                    print("评论覆盖优先模式：本轮没有可跳过的视频，实际等同全量 ASR。", flush=True)
                print("ASR 队列概览：", flush=True)
                for line in _full_folder_queue_overview_lines(
                    target_ids_for_progress,
                    target_ids_for_progress,
                    precheck,
                    expected_counts_for_progress,
                    expected_counts_for_progress,
                ):
                    print(line, flush=True)
            completed_slices = 0
            for idx, root_dir in enumerate(targets, 1):
                video_id = _extract_video_id_from_text(Path(root_dir).name)
                folder = Path(root_dir)
                files_for_video = _asr_files_for_video(folder, precheck, video_id, target_mode, config)
                if not files_for_video:
                    print(
                        f"ASR 排除：{video_id} 没有超过 15 秒且需要识别的切片；不生成 ASR/GPT 歌词内容。",
                        flush=True,
                    )
                    continue
                completed_slices += run_ready_folder(
                    root_dir,
                    idx,
                    len(targets),
                    video_id=video_id,
                    files_override=files_for_video,
                    active_target_ids=target_ids_for_progress,
                    active_expected_counts=expected_counts_for_progress,
                    completed_slices_before=completed_slices,
                )
            precheck = refresh_precheck_with_asr(strict=target_mode == "all", asr_targets=target_mode)
        else:
            target_ids, expected_counts = _resolve_full_folder_wait_targets(root)
            if args.video_id:
                wanted_ids = set(args.video_id)
                target_ids = [video_id for video_id in target_ids if video_id in wanted_ids]
                expected_counts = {
                    video_id: expected_counts[video_id]
                    for video_id in target_ids
                }
            if not target_ids:
                raise SystemExit(f"ALE/EDL 未匹配到任何可等待的视频 ID：{root}")
            print(
                "先按 ALE/EDL 抓取评论区/简介时间戳预检；ASR 队列将从源文件批量生成外部音频后立即处理。"
                if args.asr_source == "audio_first"
                else "先按 ALE/EDL 抓取评论区/简介时间戳预检；本地切片可继续等待达芬奇渲染。",
                flush=True,
            )
            deleted_event_indices: dict[str, set[int]] = {}
            initial_precheck = prepare_comment_timestamp_prompt(
                root_dir=args.root_dir,
                video_ids=getattr(args, "video_id", None),
                fetch_comments=not args.no_fetch_comments,
                max_time_drift_seconds=args.max_time_drift_seconds,
                comment_json_dir=comment_json_dir,
                videos_per_prompt=args.videos_per_prompt,
                strict=False,
                asr_targets="none",
                asr_prompt_files_by_video_id={},
                comment_audit_dir=comment_audit_dir,
                required_asr_video_ids=(target_ids if args.asr_mode == "all" else None),
                publish_prompts=False,
            )
            latest_precheck = initial_precheck
            if not args.no_fetch_comments:
                comment_refresh_state = _start_firefox_comment_refresh(
                    _comment_refresh_video_ids(initial_precheck),
                    comment_json_dir,
                    Path(comment_audit_dir) / "firefox_comment_refresh.log",
                )
            _emit_production_stage(
                "ALE/EDL 预检",
                "completed",
                f"targets={len(target_ids)} asr_mode={args.asr_mode}",
                workflow_started_monotonic,
                notify=True,
            )
            active_event_numbers_by_video_id = {
                video_id: _active_event_numbers(initial_precheck, video_id)
                for video_id in target_ids
            }
            print("评论预检结构与审计已生成；根提示词将在续跑 SRT 回填后一次发布，避免完成状态倒退。", flush=True)
            if args.asr_source == "audio_first":
                from scripts.materialize_edl_audio_slices import (
                    recycle_unrelated_audio_slice_directories,
                )

                preliminary_work_root = _default_asr_work_root(
                    root,
                    args.asr_work_root,
                )
                prune = recycle_unrelated_audio_slice_directories(
                    preliminary_work_root,
                    set(target_ids),
                )
                print(
                    "外部音频工作区批次清理："
                    f"保留本批目录={len(prune.get('kept', []))}，"
                    f"旧产物已移入回收站={len(prune.get('recycled', []))}，"
                    f"其中历史工作根={len(prune.get('legacy_recycled', []))}，"
                    f"归属无法确认并保留={len(prune.get('ignored', []))}",
                    flush=True,
                )
            title_review_notice = _title_review_notice(initial_precheck, args.asr_mode)
            if title_review_notice:
                print(title_review_notice, flush=True)
            min_size_bytes = int(max(args.delete_small_direct_videos_mb or 0.0, 0.0) * 1024 * 1024)
            asr_target_ids = _select_full_folder_asr_target_ids(target_ids, initial_precheck, args.asr_mode)
            if args.asr_mode == "needs_asr":
                asr_target_ids = _filter_deleted_small_asr_targets(
                    asr_target_ids,
                    initial_precheck,
                    deleted_event_indices,
                )
            _assert_comment_complete_not_queued(initial_precheck, asr_target_ids, args.asr_mode)
            required_asr_video_ids = list(asr_target_ids)
            prefill_existing_srt_prompts(
                _select_full_folder_srt_prefill_target_ids(target_ids, initial_precheck, args.asr_mode),
                initial_precheck,
                args.asr_mode,
                refresh=False,
            )
            folder_by_video_id = _folder_by_video_id(render_root)
            asr_files_by_video_id = {
                video_id: _asr_files_for_video(folder_by_video_id.get(video_id, root), initial_precheck, video_id, args.asr_mode, config)
                for video_id in asr_target_ids
            }
            audio_first = args.asr_source == "audio_first"
            if audio_first:
                asr_work_root = _default_asr_work_root(root, args.asr_work_root)
                asr_files_by_video_id = _materialize_audio_asr_files(
                    root=root,
                    precheck=initial_precheck,
                    target_ids=asr_target_ids,
                    work_root=asr_work_root,
                    audio_format=args.asr_audio_format,
                    asr_mode=args.asr_mode,
                )
                _emit_production_stage(
                    "ALE/EDL 音频切片",
                    "completed",
                    f"sources={len(asr_files_by_video_id)} wav_slices={sum(len(files) for files in asr_files_by_video_id.values())}",
                    workflow_started_monotonic,
                    notify=True,
                )
                audio_folder_by_video_id = {
                    video_id: Path(files[0]).parent
                    for video_id, files in asr_files_by_video_id.items()
                    if files
                }
                precheck_local_folders_by_video_id = dict(audio_folder_by_video_id)
                prefill_existing_srt_prompts(
                    _select_full_folder_srt_prefill_target_ids(target_ids, initial_precheck, args.asr_mode),
                    initial_precheck,
                    args.asr_mode,
                    audio_files_by_video_id=asr_files_by_video_id,
                    refresh=False,
                )
            initial_precheck = refresh_precheck_with_asr(
                strict=False,
                asr_targets="none",
            )
            asr_progress_counts = {
                video_id: len(asr_files_by_video_id.get(video_id, []))
                for video_id in asr_target_ids
            }
            actual_asr_file_count = sum(len(files) for files in asr_files_by_video_id.values())
            skipped_count = len(target_ids) - len(asr_target_ids)
            if args.asr_mode == "needs_asr":
                queued_slice_count = sum(asr_progress_counts.values())
                print(
                    f"评论覆盖优先模式：ASR 队列 {len(asr_target_ids)}/{len(target_ids)} 个视频文件夹，预计 ASR 切片 {queued_slice_count} 个，当前已定位本地文件 {actual_asr_file_count} 个，跳过评论完整且歌手齐全 {skipped_count} 个。",
                    flush=True,
                )
                if skipped_count == 0 and target_ids:
                    print("评论覆盖优先模式：本轮没有可跳过的视频，实际等同全量 ASR。", flush=True)
                print("ASR 队列概览：", flush=True)
                for line in _full_folder_queue_overview_lines(
                    target_ids,
                    asr_target_ids,
                    initial_precheck,
                    asr_progress_counts,
                    expected_counts,
                ):
                    print(line, flush=True)
            pending = [] if audio_first else list(asr_target_ids)
            states: dict[str, dict] = {}
            started_at = time.monotonic()
            last_status_print = 0.0
            processed_count = 0
            completed_slices = 0
            total_asr_files = sum(asr_progress_counts.get(video_id, 0) for video_id in asr_target_ids)
            if audio_first:
                print(
                    f"音频优先 ASR：跳过达芬奇渲染等待，立即处理 {len(asr_target_ids)} 个视频文件夹，{total_asr_files} 个外部音频切片。",
                    flush=True,
                )
                _emit_production_stage(
                    "ASR",
                    "started",
                    f"sources={len(asr_target_ids)} slices={total_asr_files} mode={args.asr_mode}",
                    workflow_started_monotonic,
                    notify=True,
                )
                from app.transcribe.distributed import (
                    DistributedAsrError,
                    run_distributed_audio_asr,
                )

                def distributed_progress(payload: dict) -> None:
                    event = str(payload.get("event") or "progress")
                    host = str(payload.get("host") or "-")
                    phase = str(payload.get("phase") or "-")
                    if event == "allocation":
                        assignments = payload.get("assignments") or {}
                        seconds = payload.get("assignment_seconds") or {}
                        message = (
                            "双机 ASR 分配："
                            f"required={payload.get('required', 0)} resumed={payload.get('resumed', 0)} "
                            f"Windows={assignments.get('windows', 0)}({seconds.get('windows', 0)}s) "
                            f"Mac={assignments.get('mac', 0)}({seconds.get('mac', 0)}s)"
                        )
                    elif event == "remote_stage":
                        message = (
                            "双机 ASR 远端阶段："
                            f"host={host} phase={phase} elapsed={payload.get('elapsed_seconds', 0)}s"
                        )
                    elif event == "heartbeat":
                        message = (
                            "双机 ASR 心跳："
                            f"host={host} phase={phase} elapsed={payload.get('elapsed_seconds', 0)}s "
                            f"completed={payload.get('completed', 0)}/{payload.get('planned', 0)} "
                            f"current={','.join(payload.get('current_task_ids') or []) or '-'}"
                        )
                    elif event == "remote_finished":
                        message = (
                            "双机 ASR 回传："
                            f"host={host} remote_completed={payload.get('remote_completed', 0)} "
                            f"remote_failed={payload.get('remote_failed', 0)} "
                            f"return_code={payload.get('return_code', '-')}"
                        )
                    elif event in {"quality_progress", "quality_finished"}:
                        message = (
                            "双机 ASR 质量门："
                            f"host={host} checked={payload.get('checked', 0)}/{payload.get('planned', 0)} "
                            f"passed={payload.get('passed', 0)} failed={payload.get('quality_failed', 0)}"
                        )
                    elif event == "fallback_scheduled":
                        message = f"双机 ASR 回退：host=windows phase=fallback planned={payload.get('planned', 0)}"
                    elif event == "terminal_low_quality_evidence":
                        message = (
                            "双机 ASR 有限重试结束："
                            f"resolved={payload.get('completed', 0)}/{payload.get('planned', 0)} "
                            f"quality_passed={payload.get('quality_passed', 0)} "
                            f"low_quality_evidence={payload.get('low_quality_evidence', 0)}；"
                            "低质量正文已保留为弱证据，不再留空或无限重跑"
                        )
                    elif event == "cleanup_finished":
                        message = (
                            "双机 ASR 清理："
                            f"host={host} cleanup_verified={str(bool(payload.get('cleanup_verified'))).lower()}"
                        )
                    elif event == "final_cleanup_result":
                        cleanup_state = str(
                            payload.get("cleanup_state")
                            or ("clean" if payload.get("cleanup_verified") else "dirty")
                        )
                        message = (
                            "Mac ASR 最终清理结果："
                            f"清理状态={cleanup_state}；尝试次数={payload.get('cleanup_attempts', 0)}；"
                            f"已完成={payload.get('completed', 0)}/{payload.get('required', 0)}；"
                            f"未完成={payload.get('remaining', 0)}"
                        )
                    elif event == "host_failed":
                        message = (
                            "双机 ASR 主机失败："
                            f"host={host} phase={phase} failed={payload.get('failed', 0)}"
                        )
                    else:
                        message = (
                            "双机 ASR 进度："
                            f"host={host} phase={phase} event={event} "
                            f"completed={payload.get('completed', 0)}/{payload.get('planned', 0)} "
                            f"failed={payload.get('failed_attempts', payload.get('failed', 0))} "
                            f"current={','.join(payload.get('current_task_ids') or []) or '-'}"
                        )
                    print(message, flush=True)
                    if event == "final_cleanup_result":
                        _emit_production_stage_once(
                            "Mac ASR 远端清理结果",
                            "completed" if payload.get("cleanup_verified") else "failed",
                            message,
                            workflow_started_monotonic,
                            receipt_name="mac_asr_cleanup_notice.json",
                        )

                model_specs = parse_model_specs(args.models)
                primary_label = args.primary_model or f"{model_specs[0]['engine']}.{model_specs[0]['model_size']}"
                try:
                    distributed_asr_summary = run_distributed_audio_asr(
                        asr_files_by_video_id,
                        work_root=asr_work_root,
                        repo_root=Path(__file__).resolve().parents[1],
                        model_specs=model_specs,
                        device=args.device,
                        config_path=args.config,
                        config_overrides=runner_config_overrides,
                        primary_label=primary_label,
                        windows_workers=max(1, int(args.parallel_transcribe_workers or 2)),
                        remote_mode=args.remote_asr,
                        remote_host=args.remote_asr_host,
                        remote_share=args.remote_asr_share,
                        remote_model=args.remote_asr_model,
                        language=args.language or str(config.get("asr", {}).get("language") or "auto"),
                        remote_task_root=args.remote_asr_task_root,
                        connect_timeout_seconds=args.remote_asr_connect_timeout_seconds,
                        progress_callback=distributed_progress,
                    )
                except DistributedAsrError as exc:
                    raise SystemExit(str(exc)) from exc
                resolved_count = distributed_asr_summary.get("resolved_count")
                completed_slices = (
                    int(distributed_asr_summary.get("required") or 0)
                    if resolved_count is None
                    else int(resolved_count)
                )
                terminal_missing = int(distributed_asr_summary.get("terminal_missing_count") or 0)
                incomplete_reason = _distributed_asr_incomplete_reason(distributed_asr_summary)
                if incomplete_reason:
                    _emit_production_stage(
                        "ASR",
                        "partial",
                        incomplete_reason,
                        workflow_started_monotonic,
                        notify=True,
                    )
                    raise SystemExit(incomplete_reason)
                asr_stage_status = "completed"
                _emit_production_stage(
                    "ASR",
                    asr_stage_status,
                    f"resolved={completed_slices}/{total_asr_files} terminal_missing={terminal_missing} quality_passed={distributed_asr_summary.get('quality_passed', 0)} low_quality={distributed_asr_summary.get('low_quality_evidence', 0)}",
                    workflow_started_monotonic,
                    notify=True,
                )
                print(
                    "双机 ASR 分配完成："
                    f"Windows={distributed_asr_summary.get('assignment_seconds', {}).get('windows', 0)}s，"
                    f"Mac={distributed_asr_summary.get('assignment_seconds', {}).get('mac', 0)}s，"
                    f"续跑复用={distributed_asr_summary.get('resumed', 0)}，"
                    f"质量通过={distributed_asr_summary.get('quality_passed', 0)}，"
                    f"低质量失败证据={distributed_asr_summary.get('low_quality_evidence', 0)}，"
                    f"Mac残留清理={distributed_asr_summary.get('remote_cleanup_verified', False)}",
                    flush=True,
                )
                prefill_existing_srt_prompts(
                    asr_target_ids,
                    initial_precheck,
                    args.asr_mode,
                    audio_files_by_video_id=asr_files_by_video_id,
                    refresh=False,
                )
                initial_precheck = refresh_precheck_with_asr(
                    strict=False,
                    asr_targets="none",
                )
            print(
                (
                    f"等待渲染完成：{len(pending)} 个 ASR 视频文件夹，{total_asr_files} 个 ASR 切片；当前进度 0/{total_asr_files}。条件：本地切片数等于 EDL，文件大小/mtime 稳定 {args.wait_stable_seconds:.0f}s。"
                    if not audio_first
                    else f"音频优先 ASR 已提交：{completed_slices}/{total_asr_files} 个切片。"
                ),
                flush=True,
            )
            while pending:
                now = time.monotonic()
                if args.wait_timeout_seconds and now - started_at > args.wait_timeout_seconds:
                    raise SystemExit(f"等待渲染超时，仍未就绪：{', '.join(pending)}")
                # Resolve 退出通知统一由 _start_resolve_exit_monitor 的守护线程发送；
                # 这里只做同步检查（保留给等待循环自身的判断使用）。
                _resolve_render_process_alive()
                ready, statuses = _full_folder_ready_targets(
                    render_root,
                    pending,
                    expected_counts,
                    config,
                    states,
                    stable_seconds=max(args.wait_stable_seconds, 0.0),
                    min_size_bytes=min_size_bytes,
                    active_event_numbers_by_video_id=active_event_numbers_by_video_id,
                    now=time.time(),
                )
                if ready:
                    ready_ids = {video_id for video_id, _folder in ready}
                    for video_id, folder in sorted(ready, key=lambda item: target_ids.index(item[0])):
                        if video_id not in pending:
                            continue
                        pending.remove(video_id)
                        processed_count += 1
                        deleted_now = _delete_small_direct_videos(
                            [str(folder)],
                            config,
                            getattr(args, "delete_small_direct_videos_mb", 0.0),
                        )
                        deleted_small_videos.extend(deleted_now)
                        deleted_for_video = _deleted_event_indices_by_video_id(deleted_now).get(video_id, set())
                        if deleted_for_video:
                            deleted_event_indices.setdefault(video_id, set()).update(deleted_for_video)
                        files_for_video = _asr_files_for_video(folder, initial_precheck, video_id, args.asr_mode, config)
                        asr_files_by_video_id[video_id] = files_for_video
                        previous_expected = asr_progress_counts.get(video_id, 0)
                        if args.asr_mode == "needs_asr":
                            mapped_events = {_video_file_event_index(Path(item)) for item in files_for_video}
                            missing_needs = _needs_asr_event_numbers(initial_precheck, video_id) - mapped_events
                            missing_needs -= _short_event_numbers_for_video(root, video_id)
                            deleted_events = deleted_event_indices.get(video_id, set())
                            if missing_needs - deleted_events:
                                raise SystemExit(
                                    f"{video_id}: 评论缺口切片无法映射到本地文件，needs_asr={previous_expected} 本地映射={len(files_for_video)}"
                                )
                        if not files_for_video:
                            print(
                                f"ASR 排除：{video_id} 的待识别切片全部不超过 15 秒；保留来源命名项，不生成该段 ASR/GPT 内容。",
                                flush=True,
                            )
                            states.pop(video_id, None)
                            continue
                        current_expected = len(files_for_video)
                        if current_expected != previous_expected:
                            asr_progress_counts[video_id] = current_expected
                            total_asr_files += current_expected - previous_expected
                        completed_slices += run_ready_folder(
                            str(folder),
                            processed_count,
                            len(asr_target_ids),
                            video_id=video_id,
                            files_override=files_for_video,
                            active_target_ids=asr_target_ids,
                            active_expected_counts=asr_progress_counts,
                            completed_slices_before=completed_slices,
                        )
                    states = {key: value for key, value in states.items() if key not in ready_ids}
                    continue
                if now - last_status_print >= max(args.wait_poll_seconds, 1.0):
                    last_status_print = now
                    remaining_slices = sum(asr_progress_counts.get(video_id, 0) for video_id in pending)
                    print(
                        f"等待状态：已完成视频 {processed_count}/{len(asr_target_ids)}，ASR切片 {completed_slices}/{total_asr_files}，待启动 {len(pending)} 个视频/{remaining_slices} 个切片。",
                        flush=True,
                    )
                    for video_id in pending:
                        folder_index = asr_target_ids.index(video_id) + 1 if video_id in asr_target_ids else 0
                        print(
                            f"  - [{folder_index}/{len(asr_target_ids)}] {statuses.get(video_id, video_id)} | ASR切片={asr_progress_counts.get(video_id, 0)}",
                            flush=True,
                        )
                time.sleep(max(args.wait_poll_seconds, 1.0))
            _finish_firefox_comment_refresh(comment_refresh_state)
            comment_refresh_state = None
            precheck = refresh_precheck_with_asr(
                strict=args.asr_mode == "all",
                asr_targets=args.asr_mode,
            )
            latest_precheck = precheck
        legacy_merged_markdown_archived = _archive_full_folder_legacy_merged_prompts(root)
        archived_precheck = _archive_full_folder_precheck_outputs(root, latest_precheck or precheck)
        # Keep the complete, machine-readable final precheck beside the raw-vs-
        # parser audit.  The terminal JSON is intentionally human-readable, but
        # downstream verified-songlist generation needs a stable input file.
        precheck_snapshot_path = Path(comment_audit_dir) / "precheck_latest.json"
        precheck_snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        precheck_snapshot_path.write_text(
            json.dumps(precheck, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        final_summaries = current_summaries()
        web_prompt_paths = sorted(
            {
                str(Path(item).resolve())
                for summary in final_summaries
                for item in (summary.get("web_search_prompt_files") or [])
                if str(item) and Path(str(item)).is_file()
            }
        )
        if args.biliup_title_v3 and not web_prompt_paths:
            detail = "V3 流程没有生成任何来源搜歌提示词；拒绝将 ASR lane 标记为完成。"
            _emit_production_stage(
                "V3 搜歌提示词",
                "failed",
                detail,
                workflow_started_monotonic,
                notify=True,
            )
            raise RuntimeError(detail)
        merged_markdown_prompts: list[str] = []
        if web_prompt_paths:
            v3_video_ids: list[str] = []
            if args.biliup_title_v3:
                v3_video_ids, _ = _resolve_full_folder_wait_targets(root)
                if args.video_id:
                    wanted_ids = set(args.video_id)
                    v3_video_ids = [video_id for video_id in v3_video_ids if video_id in wanted_ids]
                context_started = time.monotonic()
                _emit_production_stage(
                    "V3 命名上下文",
                    "started",
                    f"sources={len(v3_video_ids)}",
                    workflow_started_monotonic,
                    notify=True,
                )
                print(
                    f"[stage] V3 命名上下文开始：{len(v3_video_ids)} 个来源；日期来自 G:\\VTUBER 原始视频",
                    flush=True,
                )
                try:
                    biliup_title_context = _build_biliup_v3_context(
                        root,
                        v3_video_ids,
                        args.biliup_uid,
                    )
                except Exception as exc:  # noqa: BLE001 - never publish an incomplete V3 prompt.
                    _emit_production_stage(
                        "V3 命名上下文",
                        "failed",
                        f"source_count={len(v3_video_ids)} detail={str(exc)[:500]}",
                        workflow_started_monotonic,
                        notify=True,
                    )
                    raise RuntimeError(f"无法生成覆盖全部来源的 V3 命名上下文：{exc}") from exc
                context_count = len(biliup_title_context.get("items", []))
                print(
                    f"[stage] V3 命名上下文完成：{context_count}/{len(v3_video_ids)} 个来源完整覆盖，"
                    f"耗时={time.monotonic() - context_started:.3f}s",
                    flush=True,
                )
                _emit_production_stage(
                    "V3 命名上下文",
                    "completed",
                    f"covered={context_count}/{len(v3_video_ids)} elapsed={time.monotonic() - context_started:.3f}s",
                    workflow_started_monotonic,
                    notify=True,
                )
            # V3 mode always composes the search prompt with Biliup's live naming context,
            # including for a single video; legacy mode keeps the small-prompt shortcut.
            merged_prompt_output = str(root / (MERGED_GPT_PROMPT_V3 if args.biliup_title_v3 else MERGED_GPT_PROMPT))
            single_video_prompt = None
            if len(final_summaries) == 1 and not args.biliup_title_v3:
                first_summary = final_summaries[0]
                single_prompt = first_summary.get("web_search_prompt") or ""
                if single_prompt and Path(str(single_prompt)).is_file():
                    single_video_prompt = str(Path(single_prompt).resolve())
            if single_video_prompt:
                merged_markdown_prompts = [single_video_prompt]
                print(
                    f"单视频流程：跳过合并大提示词，直接沿用 {single_video_prompt}",
                    flush=True,
                )
                _emit_production_stage(
                    "V3 搜歌提示词",
                    "ready",
                    f"path={single_video_prompt}",
                    workflow_started_monotonic,
                    notify=True,
                )
            else:
                try:
                    merged_result = _merge_gpt_prompt(
                        web_prompt_paths,
                        output=merged_prompt_output,
                        timeline_text=_build_edl_timeline_text(root, args.video_id),
                        biliup_context=biliup_title_context,
                    )
                    merged_markdown_prompts = [str(merged_result["output"])]
                    print(
                        f"大搜歌提示词已合并：{len(web_prompt_paths)} 个视频提示词 → {merged_result['output']}",
                        flush=True,
                    )
                    _emit_production_stage(
                        "V3/GPT 提示词",
                        "ready",
                        f"path={merged_result['output']} protocol={'V3' if args.biliup_title_v3 else 'legacy'}",
                        workflow_started_monotonic,
                        notify=True,
                    )
                except Exception as exc:  # noqa: BLE001 - merge failure must reach the timeline auto-resumer.
                    _emit_production_stage(
                        "V3 搜歌提示词",
                        "failed",
                        f"{type(exc).__name__}: {exc}",
                        workflow_started_monotonic,
                        notify=True,
                    )
                    raise RuntimeError(f"大搜歌提示词合并失败，ASR 检查点将由 Timeline SOP 自动续跑：{exc}") from exc
        # 质量分类是启发式证据，不证明转写不可用。保留正文并完成提示词交接；
        # 不自动启动第二模型补录，也不把它设为 GPT 的前置步骤。
        weak_count = int(
            (distributed_asr_summary or {}).get("low_quality_evidence")
            or 0
        )
        if weak_count > 0:
            upgrade_work_root = locals().get("asr_work_root") or _default_asr_work_root(
                root, args.asr_work_root
            )
            upgrade_state = _record_weak_evidence_upgrade_not_scheduled(
                upgrade_work_root,
                root,
                weak_count,
            )
            print(
                "弱质量标签已保留为原始 ASR 证据；不自动启动第二模型补录，V3 提示词与 GPT 交接继续。"
                f" progress={upgrade_state.get('status')}"
                f" state={root / 'logs' / 'weak_evidence_upgrade_state.json'}",
                flush=True,
            )
        # 把最终提示词（大提示词 + 各视频小提示词）发布到 GitHub 私密仓库，
        # 失败不影响已完成流程。
        if merged_markdown_prompts and not args.no_publish_github:
            try:
                from scripts.publish_prompts_github import publish as _publish_prompts

                small_prompts = sorted(
                    {
                        Path(item)
                        for summary in final_summaries
                        for item in (summary.get("web_search_prompt_files") or [])
                        if str(item) and Path(str(item)).is_file()
                    }
                )
                merged_path = Path(merged_markdown_prompts[0])
                publish_result = _publish_prompts(
                    merged_path if merged_path.is_file() else None,
                    small_prompts,
                    root.name,
                )
                print(f"GitHub 提示词发布：{publish_result}", flush=True)
            except Exception as exc:  # noqa: BLE001 - requested private prompt publication is part of this lane.
                _emit_production_stage(
                    "私库提示词发布",
                    "failed",
                    f"{type(exc).__name__}: {exc}",
                    workflow_started_monotonic,
                    notify=True,
                )
                raise RuntimeError(f"私库提示词发布失败，Timeline SOP 将从已有 ASR/提示词检查点续跑：{exc}") from exc
        if args.biliup_title_v3 and not merged_markdown_prompts:
            raise RuntimeError("V3 搜歌提示词没有最终路径；拒绝将 ASR lane 标记为完成")
        if args.biliup_title_v3 and any(not Path(path).is_file() for path in merged_markdown_prompts):
            raise RuntimeError("V3 搜歌提示词最终文件不存在；拒绝将 ASR lane 标记为完成")
        workflow_finished_at = datetime.now(timezone.utc).isoformat()
        workflow_elapsed_seconds = round(time.time() - workflow_started_wall, 3)
        _emit_production_stage(
            "ASR/V3 提示词生成阶段",
            "completed",
            f"invocation_elapsed={workflow_elapsed_seconds:.3f}s prompts={len(merged_markdown_prompts)} "
            "asr_lane=validated gpt_submission=not_confirmed_by_this_stage",
            workflow_started_monotonic,
            notify=True,
        )
        print(
            json.dumps(
                {
                    "root_dir": str(root),
                    "workflow_started_at": workflow_started_at,
                    "workflow_finished_at": workflow_finished_at,
                    "workflow_elapsed_seconds": workflow_elapsed_seconds,
                    "precheck": precheck,
                    "precheck_snapshot": str(precheck_snapshot_path),
                    "merged_markdown_prompts": merged_markdown_prompts,
                    "biliup_title_context": {
                        "protocol": "biliup-title-naming/v3" if args.biliup_title_v3 else None,
                        "matched_video_ids": [
                            str(item.get("video_id") or "")
                            for item in (biliup_title_context or {}).get("items", [])
                            if isinstance(item, dict)
                        ],
                        "context_errors": (biliup_title_context or {}).get("context_errors", []),
                    },
                    "legacy_merged_markdown_archived": legacy_merged_markdown_archived,
                    "archived_precheck": archived_precheck,
                    "deleted_small_videos": deleted_small_videos,
                    "folders": len(final_summaries),
                    "results": final_summaries,
                    "distributed_asr": distributed_asr_summary,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if args.command == "_batch-transcribe-compare-chunk":
        summary = batch_transcribe_compare_from_manifest(args.manifest)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return


if __name__ == "__main__":
    main()
