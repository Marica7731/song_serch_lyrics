#!/usr/bin/env python3
"""Run an ASR-only GPT timestamp songlist from download through private delivery."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

RUNS_ROOT = REPO_ROOT / "run_artifacts" / "single_video_timestamps"
RESULTS_DIR = REPO_ROOT / "asr_timestamp_results"
RESULTS_BRANCH = "song_serch_lyrics"
SONGLIST_FILTER_VERSION = 3
ASR_MODEL = "whisper_transformers:ja_760m"
ASR_MODEL_SIZE = "ja_760m"
ASR_MODEL_SHA256 = "e477931ae79334d5aea1acf5fe0aea4f820047409eab1cb55ad409708b941d47"
ASR_ENGINE_REVISION = "00daeaf3b79a85c5c52474147cc80b4370deae7f"
ASR_MODEL_FILENAME = "model.safetensors"
ASR_MODEL_ROOT_DEFAULT = (
    REPO_ROOT.parent
    / "asr_candidate_bench"
    / "hf_home"
    / "hub"
    / "models--efwkjn--whisper-ja-760M"
    / "snapshots"
    / ASR_ENGINE_REVISION
)
ASR_LONG_WINDOW_CORE_SECONDS = 300
ASR_LONG_WINDOW_CONTEXT_SECONDS = 5
ASR_LEGACY_CHUNK_CORE_SECONDS = 180
ASR_WINDOW_CHECKPOINT_NAME = "whisper_ja_760m_long_window_checkpoint.json"
ASR_LEGACY_CHECKPOINT_NAME = "whisper_ja_760m_chunk_checkpoint.json"
GPT_TAB_PREPARE_MAX_RECOVERIES = 1
GPT_TAB_PREPARE_RECOVERY_WAIT_SECONDS = 120
PUBLISH_SCRIPT = REPO_ROOT / "scripts" / "publish_prompts_github.py"
PROMPT_PREAMBLE = (
    "请仅根据下面 ASR 转写和时间码，按演唱顺序列出能可靠识别的歌曲。"
    "尽量给起止时间；结束点不可靠时只给开始时间。歌名、歌手或时间无法确认的条目标记“不确定”，不要猜。"
    "只输出逐行列表，不要加入视频信息或其他来源。"
)
UNCERTAIN_RE = re.compile(
    r"不确定|未确定|无法确认|不可靠|疑似|可能是|可能为|可能识别为|不清楚|待确认|uncertain|unknown",
    re.I,
)
ACTIVE_RUN_ROOT: Path | None = None
SONG_LINE_RE = re.compile(
    r"^\s*(?:[-*•]\s*)?(?:\d{1,3}[.)、．]\s*)?(?P<start>(?:\d{1,3}:)?\d{1,2}:\d{2})"
    r"(?:\s*[-–~～〜]\s*(?P<end>(?:\d{1,3}:)?\d{1,2}:\d{2}))?\s+"
    r"(?:(?P<number>\d{1,3})[.)、．]\s*)?(?P<description>.+?)\s*$"
)


class RunError(RuntimeError):
    pass


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_matches(path: Path, expected: Any) -> bool:
    return bool(expected) and sha256_file(path).casefold() == str(expected).casefold()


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


def append_event(run_root: Path, stage: str, status: str, **fields: Any) -> None:
    event = {"at": now_iso(), "stage": stage, "status": status, **fields}
    with (run_root / "stage_events.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")


def update_stage(run_root: Path, manifest: dict[str, Any], name: str, status: str, **fields: Any) -> None:
    stage = dict(manifest.setdefault("stages", {}).get(name) or {})
    stage.update({"status": status, "updated_at": now_iso(), **fields})
    manifest["stages"][name] = stage
    manifest["updated_at"] = now_iso()
    write_json(run_root / "run_manifest.json", manifest)
    append_event(run_root, name, status, **fields)


def validate_bvid(value: str) -> str:
    normalized = str(value or "").strip()
    if not re.fullmatch(r"BV[0-9A-Za-z]{10}", normalized):
        raise RunError("请输入完整 BV 号，例如 BV1ZehV6LEMc")
    return normalized


def build_anonymous_prompt(srt_text: str) -> str:
    body = str(srt_text or "").strip()
    if not body or "-->" not in body:
        raise RunError("ASR SRT 为空或缺少时间戳行")
    return f"{PROMPT_PREAMBLE}\n\n--- ASR 转写开始 ---\n{body}\n--- ASR 转写结束 ---\n"


def normalize_song_timestamp(value: str) -> str:
    """Normalize MM:SS or H:MM:SS to the comment format H:MM:SS."""
    parts = [int(part) for part in str(value).split(":")]
    if len(parts) == 2:
        total_minutes, seconds = parts
        if seconds >= 60:
            raise ValueError(f"invalid seconds in timestamp: {value}")
        hours, minutes = divmod(total_minutes, 60)
    elif len(parts) == 3:
        hours, minutes, seconds = parts
        if minutes >= 60 or seconds >= 60:
            raise ValueError(f"invalid timestamp component: {value}")
    else:
        raise ValueError(f"invalid timestamp: {value}")
    return f"{hours}:{minutes:02d}:{seconds:02d}"


def filter_confident_song_lines(answer: str) -> tuple[list[str], int]:
    """Keep timestamped song rows and drop rows explicitly marked uncertain."""
    text = re.sub(r"^\s*```[^\n]*\n|\n```\s*$", "", str(answer or ""), flags=re.M).strip()
    songs: list[tuple[str, str, str]] = []
    uncertain_count = 0
    for line in text.splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        match = SONG_LINE_RE.match(candidate)
        if not match:
            continue
        if UNCERTAIN_RE.search(candidate):
            uncertain_count += 1
            continue
        description = str(match.group("description") or "").strip()
        separators = list(re.finditer(r"\s+[-–—－]\s+", description))
        if not separators:
            continue
        separator = separators[-1]
        title = description[:separator.start()]
        artist = description[separator.end():]
        title = title.strip(" \t")
        artist = artist.strip(" \t")
        if not title or not artist:
            continue
        try:
            timestamp = normalize_song_timestamp(match.group("start"))
        except ValueError:
            continue
        end = match.group("end")
        if end:
            try:
                timestamp += f"-{normalize_song_timestamp(end)}"
            except ValueError:
                continue
        songs.append((timestamp, title, artist))
    formatted = [f"{stamp} {index:02d}. {title} - {artist}" for index, (stamp, title, artist) in enumerate(songs, 1)]
    return formatted, uncertain_count


def choose_run_root(bvid: str, resume: str, new_run: bool) -> Path:
    RUNS_ROOT.mkdir(parents=True, exist_ok=True)
    if resume:
        selected = Path(resume).expanduser().resolve()
        try:
            selected.relative_to(RUNS_ROOT.resolve())
        except ValueError as exc:
            raise RunError("续跑目录必须位于 run_artifacts/single_video_timestamps 下") from exc
        if not selected.is_dir() or bvid not in selected.name:
            raise RunError("续跑目录不存在或目录名与 BV 号不符")
        return selected

    existing = sorted(
        (path for path in RUNS_ROOT.glob(f"{bvid}_*") if path.is_dir()),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not new_run and existing:
        for candidate in existing:
            manifest = read_json(candidate / "run_manifest.json") or {}
            github = read_json(candidate / "github_result_receipt.json") or {}
            if manifest.get("status") != "complete":
                print(f"续跑现有运行目录：{candidate}", flush=True)
                return candidate
        raise RunError(f"该 BV 已有完整运行。若要开始新的独立尝试，请显式传入 --new-run：{existing[0]}")

    run_id = datetime.now().strftime("%Y%m%dT%H%M%S") + "_" + uuid.uuid4().hex[:8]
    return RUNS_ROOT / f"{bvid}_{run_id}"


def initialize_manifest(run_root: Path, bvid: str) -> dict[str, Any]:
    manifest = read_json(run_root / "run_manifest.json")
    if manifest:
        if manifest.get("bvid") != bvid:
            raise RunError("运行清单中的 BV 号与本次参数不一致")
        return manifest

    manifest = {
        "schema_version": 1,
        "run_id": run_root.name,
        "bvid": bvid,
        "status": "running",
        "created_at": now_iso(),
        "stages": {},
        "client_request_id": "asr-" + sha256_bytes(str(run_root.resolve()).encode("utf-8"))[:24],
    }
    # Adopt validated artifacts from the initial manual trial without replaying completed work.
    if read_json(run_root / "audio_receipt.json"):
        manifest["stages"]["download"] = {"status": "complete", "adopted": True}
    result = read_json(run_root / "asr_output" / "result.json")
    if result and result.get("items") and all(item.get("status") == "complete" for item in result["items"]):
        manifest["stages"]["asr"] = {"status": "complete", "adopted": True}
    prompt = read_json(run_root / "prompt_build_receipt.json")
    if prompt:
        manifest["stages"]["prompt_build"] = {"status": "complete", "adopted": True}
    published = read_json(run_root / "github_publish_receipt.json")
    if published and published.get("pushed") is True:
        manifest["stages"]["prompt_publish"] = {"status": "complete", "adopted": True}
    sent = read_json(run_root / "chatgpt_send_receipt.json")
    if sent and sent.get("status") == "submitted":
        manifest["stages"]["gpt_submit"] = {"status": "complete", "adopted": True}
        manifest["client_request_id"] = str(sent.get("client_request_id") or manifest["client_request_id"])
    answer = read_json(run_root / "gpt_answer_receipt.json")
    if answer and answer.get("status") in {"captured", "manual_readback"}:
        manifest["stages"]["gpt_answer"] = {
            "status": "complete",
            "adopted": True,
            "sha256": answer.get("sha256") or answer.get("answer_sha256"),
        }
    write_json(run_root / "run_manifest.json", manifest)
    return manifest


def run_logged(
    command: list[str],
    *,
    cwd: Path,
    log_path: Path,
    stage_callback: Any = None,
    timeout_seconds: float = 3 * 60 * 60,
) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8", errors="replace") as log:
        log.write(f"\n[{now_iso()}] $ {shlex.join(command)}\n")
        log.flush()
        try:
            process = subprocess.Popen(
                command,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            raise RunError(f"无法启动阶段命令：{type(exc).__name__}") from exc
        if stage_callback:
            stage_callback(process.pid)
        started = time.monotonic()
        next_notice = started + 60
        while True:
            result = process.poll()
            if result is not None:
                log.write(f"[{now_iso()}] exit_code={result}\n")
                log.flush()
                if result != 0:
                    raise RunError(f"阶段命令失败，exit code {result}；日志：{log_path}")
                return
            elapsed = time.monotonic() - started
            if elapsed >= timeout_seconds:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                raise RunError(f"阶段命令超时（{timeout_seconds:g} 秒）；日志：{log_path}")
            if time.monotonic() >= next_notice:
                print(f"{log_path.name} 仍在运行，已用时 {int(elapsed)} 秒", flush=True)
                next_notice = time.monotonic() + 60
            time.sleep(2)


def run_checked(command: list[str], *, cwd: Path, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(command, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-1000:]
        raise RunError(f"命令失败（exit {result.returncode}）：{detail}")
    return result


def discover_executable(name: str, override: str = "") -> str:
    if override:
        path = Path(override).expanduser()
        if not path.is_file():
            raise RunError(f"指定程序不存在：{path}")
        return str(path.resolve())
    found = shutil.which(name)
    if found:
        return found
    raise RunError(f"PATH 中找不到 {name}；请用对应 --{name} 参数指定路径")


def probe_media(path: Path, ffprobe: str) -> dict[str, Any]:
    result = run_checked(
        [ffprobe, "-v", "error", "-show_entries", "format=duration", "-show_entries", "stream=codec_type,sample_rate,channels", "-of", "json", str(path)],
        cwd=REPO_ROOT,
        timeout=30,
    )
    payload = json.loads(result.stdout)
    streams = payload.get("streams") or []
    audio = [stream for stream in streams if stream.get("codec_type") == "audio"]
    duration = float((payload.get("format") or {}).get("duration") or 0)
    if not audio or duration <= 0:
        raise RunError(f"媒体缺少有效音频流或时长：{path}")
    return {"duration_seconds": duration, "audio_streams": audio}


def asr_model_root(model_root_override: str = "") -> Path:
    root = Path(
        model_root_override
        or os.environ.get("SONG_ASR_WHISPER_JA_760M_MODEL")
        or ASR_MODEL_ROOT_DEFAULT
    ).expanduser().resolve()
    model = root / ASR_MODEL_FILENAME
    if not model.is_file():
        raise RunError(f"Whisper-JA 760M 固定权重不存在：{model}")
    if not sha256_matches(model, ASR_MODEL_SHA256):
        raise RunError("Whisper-JA 760M 权重 SHA-256 不匹配；拒绝使用未校验模型")
    return root


def find_downloaded_audio(run_root: Path) -> Path:
    valid_suffixes = {".m4a", ".mp3", ".aac", ".flac", ".wav", ".opus", ".ogg"}
    files = [path for path in run_root.iterdir() if path.is_file() and path.suffix.lower() in valid_suffixes]
    files = [path for path in files if path.name.lower() != "asr_source.wav"]
    if len(files) != 1:
        raise RunError(f"下载目录中应有唯一源音频，实际找到 {len(files)} 个；不猜测音频来源")
    if files[0].stat().st_size <= 0:
        raise RunError("BBDown 输出为空文件")
    return files[0]


def ensure_download(run_root: Path, bvid: str, manifest: dict[str, Any], bbdown: str) -> Path:
    receipt_path = run_root / "audio_receipt.json"
    receipt = read_json(receipt_path)
    if receipt:
        # Adopt both the current orchestrator receipt and the first manual-trial
        # receipt schema. A valid existing download must never be repeated just
        # because the field names changed between the trial and the CLI.
        audio = Path(str(receipt.get("audio_path") or receipt.get("input_file") or ""))
        if not audio.is_absolute():
            audio = run_root / audio
        expected_bytes = receipt.get("bytes", receipt.get("input_bytes"))
        expected_sha256 = receipt.get("sha256", receipt.get("input_sha256"))
        if (
            audio.is_file()
            and expected_bytes is not None
            and audio.stat().st_size == int(expected_bytes)
            and expected_sha256
            and sha256_file(audio).casefold() == str(expected_sha256).casefold()
        ):
            return audio
        raise RunError("既有下载回执与音频文件不符；保留文件并停止，不重复下载")

    existing = [path for path in run_root.iterdir() if path.is_file() and path.suffix.lower() in {".m4a", ".mp3", ".aac", ".flac", ".opus", ".ogg"}]
    if len(existing) > 1:
        raise RunError("运行目录有多个未登记音频文件，需先核对，不重复下载")
    if existing:
        audio = find_downloaded_audio(run_root)
        media = probe_media(audio, discover_executable("ffprobe"))
        receipt = {
            "bvid": bvid,
            "audio_path": audio.name,
            "bytes": audio.stat().st_size,
            "sha256": sha256_file(audio),
            **media,
            "adopted_existing_file": True,
        }
        write_json(receipt_path, receipt)
        return audio

    update_stage(run_root, manifest, "download", "started", bvid=bvid)
    def launched(pid: int) -> None:
        update_stage(run_root, manifest, "download", "running", pid=pid, started_at=now_iso())
    run_logged([bbdown, bvid, "--audio-only", "--work-dir", str(run_root)], cwd=run_root, log_path=run_root / "bbdown.log", stage_callback=launched, timeout_seconds=45 * 60)
    audio = find_downloaded_audio(run_root)
    media = probe_media(audio, discover_executable("ffprobe"))
    receipt = {
        "bvid": bvid,
        "audio_path": audio.name,
        "bytes": audio.stat().st_size,
        "sha256": sha256_file(audio),
        **media,
    }
    write_json(receipt_path, receipt)
    update_stage(run_root, manifest, "download", "complete", bytes=receipt["bytes"], duration_seconds=receipt["duration_seconds"])
    return audio


def ensure_wav(run_root: Path, audio: Path, ffmpeg: str, ffprobe: str) -> Path:
    wav = run_root / "asr_input" / "asr_source.wav"
    wav.parent.mkdir(parents=True, exist_ok=True)
    if wav.exists():
        meta = probe_media(wav, ffprobe)
        stream = meta["audio_streams"][0]
        if str(stream.get("sample_rate")) != "16000" or int(stream.get("channels") or 0) != 1:
            raise RunError("已有 WAV 参数不符；不覆盖或删除")
        return wav
    run_logged(
        [ffmpeg, "-nostdin", "-n", "-i", str(audio), "-vn", "-ac", "1", "-ar", "16000", str(wav)],
        cwd=run_root,
        log_path=run_root / "ffmpeg_normalize.log",
        timeout_seconds=60 * 60,
    )
    meta = probe_media(wav, ffprobe)
    stream = meta["audio_streams"][0]
    if str(stream.get("sample_rate")) != "16000" or int(stream.get("channels") or 0) != 1:
        raise RunError("FFmpeg 输出 WAV 参数校验失败")
    return wav


def ensure_manifest_file(run_root: Path, wav: Path) -> Path:
    path = run_root / "asr_input" / "manifest.json"
    expected = {
        "items": [{"input": wav.name, "task_id": "asr_source", "source_name": "asr_source"}],
        "language": "ja",
    }
    existing = read_json(path)
    if existing and existing != expected:
        raise RunError("既有 ASR manifest 与当前单曲任务不一致；保留并停止")
    if not existing:
        write_json(path, expected)
    return path


def format_srt_timestamp(seconds: float) -> str:
    milliseconds = max(0, int(round(float(seconds) * 1000)))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    whole_seconds, milliseconds = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{whole_seconds:02d},{milliseconds:03d}"


def render_asr_srt(segments: list[dict[str, Any]], audio_seconds: float) -> str:
    lines: list[str] = []
    for segment in segments:
        text = re.sub(r"\s+", " ", str(segment.get("text") or "")).strip()
        if not text:
            continue
        try:
            start = float(segment["start"])
            end = float(segment["end"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RunError("Whisper-JA 时间戳片段缺少有效起止字段") from exc
        if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start or end > audio_seconds + 1.0:
            raise RunError(f"Whisper-JA 返回越界或无效时间戳：{start!r} -> {end!r}")
        lines.extend(
            [
                str(len(lines) // 4 + 1),
                f"{format_srt_timestamp(start)} --> {format_srt_timestamp(end)}",
                text,
                "",
            ]
        )
    if not lines:
        raise RunError("Whisper-JA 未返回可写入 SRT 的带时间戳正文")
    return "\n".join(lines).rstrip() + "\n"


def _asr_window_identity(params: Any, total_frames: int, core_seconds: int) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "model": ASR_MODEL,
        "revision": ASR_ENGINE_REVISION,
        "model_sha256": ASR_MODEL_SHA256,
        "input_sha256": None,
        "frame_rate": int(params.framerate),
        "channels": int(params.nchannels),
        "sample_width": int(params.sampwidth),
        "frame_count": int(total_frames),
        "core_seconds": int(core_seconds),
        "context_seconds": ASR_LONG_WINDOW_CONTEXT_SECONDS,
    }


def _asr_window_record_sha256(record: dict[str, Any]) -> str:
    payload = {key: value for key, value in record.items() if key != "record_sha256"}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _valid_asr_window_record(
    record: Any,
    *,
    index: int,
    core_start_frame: int,
    core_end_frame: int,
    window_start_frame: int,
    window_end_frame: int,
) -> bool:
    if not isinstance(record, dict) or record.get("status") != "complete":
        return False
    if record.get("record_sha256") != _asr_window_record_sha256(record):
        return False
    expected = {
        "index": index,
        "core_start_frame": core_start_frame,
        "core_end_frame": core_end_frame,
        "window_start_frame": window_start_frame,
        "window_end_frame": window_end_frame,
    }
    return all(record.get(key) == value for key, value in expected.items()) and isinstance(record.get("segments"), list)


def transcribe_long_wav_in_windows(
    run_root: Path,
    manifest: dict[str, Any],
    wav: Path,
    *,
    input_sha256: str,
    audio_seconds: float,
    model_root: str | Path,
) -> dict[str, Any]:
    """Transcribe long audio in few long CUDA windows, reusing compatible checkpoints."""
    import wave

    from app.lyrics.asr_runner import transcribe_ja

    with wave.open(str(wav), "rb") as source:
        params = source.getparams()
        if params.comptype != "NONE":
            raise RunError(f"ASR 长音频窗口只支持未压缩 WAV，当前格式为 {params.comptype!r}")
        frame_rate = int(params.framerate)
        total_frames = int(source.getnframes())
        if frame_rate <= 0 or total_frames <= 0:
            raise RunError("ASR 长音频窗口输入 WAV 的采样率或帧数无效")

        def make_identity(core_seconds: int) -> dict[str, Any]:
            identity = _asr_window_identity(params, total_frames, core_seconds)
            identity["input_sha256"] = input_sha256
            return identity

        legacy_path = wav.parent / ASR_LEGACY_CHECKPOINT_NAME
        legacy_saved = read_json(legacy_path) or {}
        legacy_identity = make_identity(ASR_LEGACY_CHUNK_CORE_SECONDS)
        use_legacy = (
            isinstance(legacy_saved, dict)
            and all(legacy_saved.get(key) == value for key, value in legacy_identity.items())
            and isinstance(legacy_saved.get("chunks"), dict)
            and bool(legacy_saved["chunks"])
        )
        if use_legacy:
            core_seconds = ASR_LEGACY_CHUNK_CORE_SECONDS
            checkpoint_path = legacy_path
            identity = legacy_identity
            saved = legacy_saved
            strategy = "resume_legacy_checkpoint"
        else:
            core_seconds = ASR_LONG_WINDOW_CORE_SECONDS
            checkpoint_path = wav.parent / ASR_WINDOW_CHECKPOINT_NAME
            identity = make_identity(core_seconds)
            saved = read_json(checkpoint_path) or {}
            if not isinstance(saved, dict) or any(saved.get(key) != value for key, value in identity.items()):
                saved = {}
            strategy = "long_form_windows"

        core_frames = max(1, int(round(core_seconds * frame_rate)))
        context_frames = max(0, int(round(ASR_LONG_WINDOW_CONTEXT_SECONDS * frame_rate)))
        window_count = (total_frames + core_frames - 1) // core_frames
        saved_chunks = saved.get("chunks")
        chunks = dict(saved_chunks) if isinstance(saved_chunks, dict) else {}
        completed = sum(
            1
            for index in range(window_count)
            if _valid_asr_window_record(
                chunks.get(str(index)),
                index=index,
                core_start_frame=index * core_frames,
                core_end_frame=min(total_frames, (index + 1) * core_frames),
                window_start_frame=max(0, index * core_frames - context_frames),
                window_end_frame=min(total_frames, (index + 1) * core_frames + context_frames),
            )
        )
        print(
            f"ASR_WINDOW_PLAN model={ASR_MODEL} device=cuda strategy={strategy} "
            f"audio_seconds={audio_seconds:.3f} core_seconds={core_seconds} "
            f"windows={window_count} reused={completed} remaining={window_count - completed}",
            flush=True,
        )
        update_stage(
            run_root,
            manifest,
            "asr",
            "running",
            window_total=window_count,
            window_completed=completed,
            window_core_seconds=core_seconds,
            window_checkpoint=checkpoint_path.name,
            window_strategy=strategy,
        )

        for index in range(window_count):
            core_start = index * core_frames
            core_end = min(total_frames, core_start + core_frames)
            window_start = max(0, core_start - context_frames)
            window_end = min(total_frames, core_end + context_frames)
            key = str(index)
            if _valid_asr_window_record(
                chunks.get(key),
                index=index,
                core_start_frame=core_start,
                core_end_frame=core_end,
                window_start_frame=window_start,
                window_end_frame=window_end,
            ):
                continue

            chunk_path = wav.parent / f".{wav.stem}.whisper-window-{index + 1:04d}-{uuid.uuid4().hex}.wav"
            frame_count = window_end - window_start
            chunk_audio_seconds = frame_count / frame_rate
            try:
                source.setpos(window_start)
                frames = source.readframes(frame_count)
                expected_bytes = frame_count * params.nchannels * params.sampwidth
                if len(frames) != expected_bytes:
                    raise RunError(
                        f"ASR 窗口读取不完整：index={index + 1}/{window_count} "
                        f"expected_bytes={expected_bytes} actual_bytes={len(frames)}"
                    )
                with wave.open(str(chunk_path), "wb") as target:
                    target.setparams(
                        (int(params.nchannels), int(params.sampwidth), frame_rate, frame_count, params.comptype, params.compname)
                    )
                    target.writeframes(frames)
                transcription = transcribe_ja(
                    str(chunk_path),
                    engine="whisper_transformers",
                    model_size=ASR_MODEL_SIZE,
                    language="ja",
                    device="cuda",
                    whisper_model_path=str(model_root),
                )
            finally:
                chunk_path.unlink(missing_ok=True)

            device_name = str(transcription.get("device") or "")
            if not device_name.startswith("cuda"):
                raise RunError(f"Whisper-JA 窗口没有使用 CUDA：{device_name!r}")
            if transcription.get("revision") != ASR_ENGINE_REVISION:
                raise RunError(f"Whisper-JA 窗口 revision 不匹配：{transcription.get('revision')!r}")
            raw_segments = transcription.get("segments")
            if not isinstance(raw_segments, list):
                raise RunError(f"Whisper-JA 窗口缺少时间戳分段：index={index + 1}/{window_count}")
            selected_segments: list[dict[str, Any]] = []
            offset_seconds = window_start / frame_rate
            core_start_seconds = (core_start - window_start) / frame_rate
            core_end_seconds = (core_end - window_start) / frame_rate
            for segment in raw_segments:
                if not isinstance(segment, dict):
                    raise RunError(f"Whisper-JA 窗口返回无效分段：index={index + 1}/{window_count}")
                text = re.sub(r"\s+", " ", str(segment.get("text") or "")).strip()
                if not text or segment.get("kind") in {"acoustic_event", "empty_transcription"}:
                    continue
                try:
                    local_start = float(segment["start"])
                    local_end = float(segment["end"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise RunError(f"Whisper-JA 窗口时间戳无效：index={index + 1}/{window_count}") from exc
                if not math.isfinite(local_start) or not math.isfinite(local_end) or local_start < 0 or local_end <= local_start:
                    raise RunError(f"Whisper-JA 窗口时间戳范围无效：index={index + 1}/{window_count}")
                midpoint = (local_start + local_end) / 2
                is_last = index == window_count - 1
                if midpoint < core_start_seconds or (
                    midpoint >= core_end_seconds and not (is_last and midpoint <= chunk_audio_seconds)
                ):
                    continue
                selected_segments.append(
                    {
                        "start": max(0.0, offset_seconds + local_start),
                        "end": min(audio_seconds, offset_seconds + local_end),
                        "text": text,
                    }
                )

            record = {
                "status": "complete",
                "index": index,
                "core_start_frame": core_start,
                "core_end_frame": core_end,
                "window_start_frame": window_start,
                "window_end_frame": window_end,
                "segments": selected_segments,
                "inference_seconds": float(transcription.get("inference_seconds") or 0.0),
                "adaptive_timeout": transcription.get("adaptive_timeout"),
                "device": device_name,
            }
            record["record_sha256"] = _asr_window_record_sha256(record)
            chunks[key] = record
            write_json(
                checkpoint_path,
                {
                    **identity,
                    "chunks": chunks,
                },
            )
            completed = sum(
                1
                for saved_index in range(window_count)
                if _valid_asr_window_record(
                    chunks.get(str(saved_index)),
                    index=saved_index,
                    core_start_frame=saved_index * core_frames,
                    core_end_frame=min(total_frames, (saved_index + 1) * core_frames),
                    window_start_frame=max(0, saved_index * core_frames - context_frames),
                    window_end_frame=min(total_frames, (saved_index + 1) * core_frames + context_frames),
                )
            )
            update_stage(
                run_root,
                manifest,
                "asr",
                "running",
                window_total=window_count,
                window_completed=completed,
                current_window=index + 1,
                window_checkpoint_sha256=sha256_file(checkpoint_path),
            )
            print(
                f"ASR_WINDOW_COMPLETE index={index + 1}/{window_count} segments={len(selected_segments)} "
                f"inference_seconds={record['inference_seconds']:.3f}",
                flush=True,
            )

    segments = [segment for index in range(window_count) for segment in chunks[str(index)]["segments"]]
    segments.sort(key=lambda segment: (float(segment["start"]), float(segment["end"])))
    if not segments:
        raise RunError(f"Whisper-JA long-audio windows returned no timestamped text; checkpoint={checkpoint_path}")
    devices = {str(chunks[str(index)].get("device") or "") for index in range(window_count)}
    if len(devices) != 1 or not next(iter(devices)).startswith("cuda"):
        raise RunError(f"Whisper-JA checkpoint contains inconsistent CUDA devices: {sorted(devices)!r}")
    return {
        "text": "".join(str(segment["text"]) for segment in segments),
        "segments": segments,
        "engine": "whisper_transformers",
        "model_size": ASR_MODEL_SIZE,
        "revision": ASR_ENGINE_REVISION,
        "device": next(iter(devices)),
        "inference_seconds": round(sum(float(chunks[str(index)].get("inference_seconds") or 0.0) for index in range(window_count)), 4),
        "adaptive_timeout": {
            "strategy": strategy,
            "window_core_seconds": core_seconds,
            "window_context_seconds": ASR_LONG_WINDOW_CONTEXT_SECONDS,
            "window_count": window_count,
            "checkpoint": checkpoint_path.name,
            "checkpoint_sha256": sha256_file(checkpoint_path),
        },
    }


def ensure_asr(run_root: Path, manifest: dict[str, Any], model_root: str | Path) -> Path:
    result_path = run_root / "asr_output" / "result.json"
    result = read_json(result_path)
    srt = run_root / "asr_output" / "srt" / "asr_source.srt"
    wav = run_root / "asr_input" / "asr_source.wav"
    if not wav.is_file():
        raise RunError(f"ASR 输入 WAV 不存在：{wav}")
    input_sha256 = sha256_file(wav)
    if result and result.get("model") == ASR_MODEL and result.get("revision") == ASR_ENGINE_REVISION and result.get("items"):
        item = result["items"][0]
        if (
            result.get("model_sha256") == ASR_MODEL_SHA256
            and str(result.get("device") or "").startswith("cuda")
            and item.get("status") == "complete"
            and item.get("native_timestamps") is True
            and str(item.get("device") or "").startswith("cuda")
            and item.get("input_sha256") == input_sha256
            and srt.is_file()
            and srt.stat().st_size > 0
            and sha256_matches(srt, item.get("srt_sha256"))
        ):
            return srt
    if srt.exists() or (result and result.get("items")):
        raise RunError("ASR 已有其他模型、非 CUDA 设备或部分/不完整结果；保留现场，不覆盖或重复识别")
    if result_path.exists():
        raise RunError("ASR result.json 已存在但无法确认模型与完整性；保留现场，不覆盖")

    try:
        import wave

        with wave.open(str(wav), "rb") as source:
            audio_seconds = source.getnframes() / float(source.getframerate())
    except (OSError, wave.Error, ZeroDivisionError) as exc:
        raise RunError(f"ASR WAV 无法读取时长：{exc}") from exc
    manifest.setdefault("stages", {})["asr"] = {}
    update_stage(
        run_root,
        manifest,
        "asr",
        "started",
        model=ASR_MODEL,
        model_sha256=ASR_MODEL_SHA256,
        device="cuda",
    )
    update_stage(run_root, manifest, "asr", "running", pid=os.getpid(), started_at=now_iso())
    started = time.monotonic()
    log_path = run_root / "asr_worker.log"
    with log_path.open("a", encoding="utf-8") as log:
        log.write(f"[{now_iso()}] model={ASR_MODEL} device=cuda input={wav.name} input_sha256={input_sha256}\n")
        log.flush()
        try:
            from app.lyrics.asr_runner import transcribe_ja

            if audio_seconds > ASR_LONG_WINDOW_CORE_SECONDS:
                transcription = transcribe_long_wav_in_windows(
                    run_root,
                    manifest,
                    wav,
                    input_sha256=input_sha256,
                    audio_seconds=audio_seconds,
                    model_root=model_root,
                )
            else:
                transcription = transcribe_ja(
                    str(wav),
                    engine="whisper_transformers",
                    model_size=ASR_MODEL_SIZE,
                    language="ja",
                    device="cuda",
                    whisper_model_path=str(model_root),
                )
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            log.write(f"[{now_iso()}] status=failed error={detail}\n")
            log.write(traceback.format_exc())
            log.flush()
            update_stage(
                run_root,
                manifest,
                "asr",
                "failed",
                model=ASR_MODEL,
                model_sha256=ASR_MODEL_SHA256,
                device="cuda",
                pid=os.getpid(),
                error_type=type(exc).__name__,
                error=detail,
            )
            raise RunError(f"Whisper-JA 760M CUDA 识别失败：{exc}") from exc
        finally:
            log.flush()
    wall_seconds = round(time.monotonic() - started, 4)
    device_name = str(transcription.get("device") or "")
    if not device_name.startswith("cuda"):
        raise RunError(f"Whisper-JA 返回设备不是 CUDA：{device_name!r}")
    if transcription.get("revision") != ASR_ENGINE_REVISION:
        raise RunError(f"Whisper-JA revision 不匹配：{transcription.get('revision')!r}")
    segments = transcription.get("segments")
    if not isinstance(segments, list):
        raise RunError("Whisper-JA 回执缺少分段时间戳")
    srt_text = render_asr_srt(segments, audio_seconds)
    if result_path.exists() or srt.exists():
        raise RunError("ASR 输出在推理期间出现新文件；为保护回执，拒绝覆盖")
    result_path.parent.mkdir(parents=True, exist_ok=True)
    srt.parent.mkdir(parents=True, exist_ok=True)
    temporary_srt = srt.with_name(f".{srt.name}.{uuid.uuid4().hex}.tmp")
    temporary_srt.write_text(srt_text, encoding="utf-8")
    temporary_srt.replace(srt)
    inference_seconds = float(transcription.get("inference_seconds") or wall_seconds)
    item = {
        "task_id": "asr_source",
        "source_name": wav.name,
        "status": "complete",
        "model": ASR_MODEL,
        "model_sha256": ASR_MODEL_SHA256,
        "input_sha256": input_sha256,
        "native_timestamps": True,
        "segment_count": sum(1 for segment in segments if str(segment.get("text") or "").strip()),
        "audio_seconds": round(audio_seconds, 4),
        "inference_seconds": round(inference_seconds, 4),
        "wall_seconds": wall_seconds,
        "device": device_name,
        "adaptive_timeout": transcription.get("adaptive_timeout"),
        "srt_sha256": sha256_file(srt),
    }
    write_json(result_path, {
        "schema_version": 1,
        "model": ASR_MODEL,
        "revision": ASR_ENGINE_REVISION,
        "model_sha256": ASR_MODEL_SHA256,
        "device": device_name,
        "items": [item],
    })
    with log_path.open("a", encoding="utf-8") as log:
        log.write(
            f"[{now_iso()}] status=complete model={ASR_MODEL} device={device_name} "
            f"audio_seconds={audio_seconds:.3f} inference_seconds={inference_seconds:.3f} "
            f"wall_seconds={wall_seconds:.3f} segments={item['segment_count']} srt_sha256={item['srt_sha256']}\n"
        )
    update_stage(
        run_root,
        manifest,
        "asr",
        "complete",
        model=ASR_MODEL,
        model_sha256=ASR_MODEL_SHA256,
        device=device_name,
        audio_seconds=item["audio_seconds"],
        inference_seconds=item["inference_seconds"],
        wall_seconds=wall_seconds,
        segment_count=item["segment_count"],
        srt_sha256=item["srt_sha256"],
    )
    return srt


def ensure_prompt(run_root: Path, manifest: dict[str, Any], srt: Path) -> tuple[Path, Path]:
    receipt_path = run_root / "prompt_build_receipt.json"
    receipt = read_json(receipt_path)
    if receipt:
        prompt = Path(str(receipt.get("prompt_path") or ""))
        if prompt.is_file() and sha256_matches(prompt, receipt.get("prompt_sha256")):
            prompt_root = prompt.parent
            return prompt_root, prompt
        raise RunError("已有提示词回执与文件不符；不重新发布")

    srt_text = srt.read_text(encoding="utf-8-sig")
    prompt_text = build_anonymous_prompt(srt_text)
    if "BV" in PROMPT_PREAMBLE or "http" in PROMPT_PREAMBLE:
        raise RunError("匿名提示词模板意外包含来源标识")
    token = sha256_bytes((run_root.name + srt_text[:256]).encode("utf-8"))[:14]
    prompt_root = RUNS_ROOT / "_prompt_batches" / ("asr_only_" + token)
    prompt_root.mkdir(parents=True, exist_ok=True)
    prompt_path = prompt_root / "asr_only_timestamp_prompt.md"
    if prompt_path.exists():
        if prompt_path.read_text(encoding="utf-8") != prompt_text:
            raise RunError("匿名提示词目标已存在且内容不同；不覆盖")
    else:
        prompt_path.write_text(prompt_text, encoding="utf-8")
    preamble = prompt_text.split("--- ASR 转写开始 ---", 1)[0]
    if "BV" in preamble or "http" in preamble or run_root.name in preamble:
        raise RunError("提示词说明区包含来源身份；拒绝发布")
    write_json(
        receipt_path,
        {
            "srt_sha256": sha256_file(srt),
            "prompt_sha256": sha256_file(prompt_path),
            "prompt_path": str(prompt_path),
            "prompt_characters": len(prompt_text),
            "identity_in_prompt_preamble": False,
        },
    )
    update_stage(run_root, manifest, "prompt_build", "complete", prompt_sha256=sha256_file(prompt_path), prompt_characters=len(prompt_text))
    return prompt_root, prompt_path


def publish_prompt(run_root: Path, manifest: dict[str, Any], prompt_root: Path, prompt: Path, python: str) -> str:
    receipt_path = run_root / "github_publish_receipt.json"
    receipt = read_json(receipt_path)
    if receipt and receipt.get("pushed") is True and len(receipt.get("raw_links") or []) == 1:
        return str(receipt["raw_links"][0])
    update_stage(run_root, manifest, "prompt_publish", "started", prompt_sha256=sha256_file(prompt))
    log_path = run_root / "github_publish.log"
    previous_size = log_path.stat().st_size if log_path.exists() else 0
    run_logged(
        [python, str(PUBLISH_SCRIPT), "--root", str(prompt_root), "--merged", str(prompt)],
        cwd=REPO_ROOT,
        log_path=log_path,
        timeout_seconds=10 * 60,
    )
    with log_path.open("rb") as stream:
        stream.seek(previous_size)
        stdout = stream.read().decode("utf-8", errors="replace")
    links = re.findall(r"GPT raw link:\s*(https://raw\.githubusercontent\.com/\S+)", stdout)
    if len(links) != 1:
        raise RunError("提示词发布后没有唯一 raw 链接回执")
    result = {
        "pushed": True,
        "raw_links": links,
        "prompt_sha256": sha256_file(prompt),
        "prompt_path": str(prompt),
        "completed_at": now_iso(),
    }
    write_json(receipt_path, result)
    update_stage(run_root, manifest, "prompt_publish", "complete", raw_link_count=1, prompt_sha256=result["prompt_sha256"])
    return links[0]


def bridge_health(base_url: str) -> dict[str, Any]:
    from urllib.request import Request, urlopen
    request = Request(base_url.rstrip("/") + "/health", headers={"Accept": "application/json"})
    with urlopen(request, timeout=5) as response:
        result = json.loads(response.read(64_001).decode("utf-8"))
    if not isinstance(result, dict) or result.get("status") != "healthy":
        raise RunError("默认浏览器桥未返回 healthy 状态")
    return result


def wait_for_safe_gpt_tab_recovery(base_url: str, timeout_seconds: float) -> dict[str, Any]:
    """Wait for the extension to reconnect before retrying a confirmed pre-send failure."""
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    last_health: dict[str, Any] = {}
    next_report = 30.0
    while True:
        try:
            last_health = bridge_health(base_url)
        except Exception:  # noqa: BLE001 - transient bridge health is polled within a fixed deadline.
            last_health = {}
        if last_health.get("extension_connected") is True:
            return last_health
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        elapsed = max(0.0, float(timeout_seconds) - remaining)
        if elapsed >= next_report:
            print(
                "GPT_TAB_RECOVERY waiting_for_extension_reconnect "
                f"elapsed_seconds={elapsed:.0f} extension_connected={int(last_health.get('extension_connected') is True)} "
                "composer_state_ignored=1",
                flush=True,
            )
            next_report += 30.0
        time.sleep(min(2.0, remaining))
    raise RunError(
        "GPT 标签准备失败后，桥未在限定时间内确认浏览器扩展重新连接；提示词尚未提交"
    )


def send_and_capture_answer(run_root: Path, manifest: dict[str, Any], raw_link: str, timeout_seconds: float) -> Path:
    answer_path = run_root / "gpt_asr_only_timestamp_result.md"
    answer_receipt_path = run_root / "gpt_answer_receipt.json"
    job_receipt_path = run_root / "chatgpt_send_receipt.json"
    answer_receipt = read_json(answer_receipt_path) or {}
    job_receipt = read_json(job_receipt_path) or {}
    submitted_job_id = str(job_receipt.get("job_id") or "")
    submit_stage = (manifest.get("stages") or {}).get("gpt_submit") or {}
    if job_receipt.get("status") == "submitted" and submitted_job_id and submit_stage.get("status") != "complete":
        update_stage(
            run_root,
            manifest,
            "gpt_submit",
            "complete",
            job_id=submitted_job_id,
            submission_status="submitted",
            http_status=job_receipt.get("http_status"),
        )
    if answer_path.is_file():
        expected_sha256 = str(answer_receipt.get("sha256") or answer_receipt.get("answer_sha256") or "")
        expected_bytes = answer_receipt.get("bytes", answer_receipt.get("answer_bytes"))
        expected_job_id = str(answer_receipt.get("job_id") or "")
        actual_job_id = str(job_receipt.get("job_id") or "")
        if (
            answer_receipt.get("status") not in {"captured", "manual_readback"}
            or not expected_sha256
            or expected_bytes is None
            or not sha256_matches(answer_path, expected_sha256)
            or answer_path.stat().st_size != int(expected_bytes)
            or not expected_job_id
            or not actual_job_id
            or expected_job_id != actual_job_id
        ):
            raise RunError("已有 GPT 回答文件缺少匹配的回执或校验不符；保留文件，不重新提交")
        update_stage(
            run_root,
            manifest,
            "gpt_answer",
            "complete",
            job_id=actual_job_id,
            answer_sha256=expected_sha256,
            answer_bytes=int(expected_bytes),
            readback_status=answer_receipt.get("status"),
        )
        return answer_path
    if job_receipt.get("status") == "submitted" and job_receipt.get("capture_answer") is not True:
        raise RunError("本轮 GPT 已 submitted，但原请求没有答案回读能力；不重复提交。请从本轮现有 GPT 标签回收答案")

    from scripts.chatgpt_web_bridge import (
        ChatGPTWebBridgeError,
        ensure_default_browser_bridge,
        load_bridge_settings,
        prepare_background_chatgpt_tab,
        read_default_browser_job_status,
        send_to_default_browser_chatgpt,
    )

    tab_receipt_path = run_root / "chatgpt_tab_prepare_receipt.json"
    settings = load_bridge_settings(REPO_ROOT)
    bridge_info = ensure_default_browser_bridge(
        base_url=settings["base_url"],
        log_path=run_root / "chatgpt_bridge.log",
        timeout_seconds=20,
    )
    base_url = settings["base_url"]
    health = bridge_info.get("health") or bridge_health(base_url)
    extension_version = str(health.get("extension_version") or "")
    version_parts = tuple(int(part) for part in re.findall(r"\d+", extension_version)[:3])
    if (version_parts + (0,) * (3 - len(version_parts))) < (1, 5, 2):
        raise RunError(f"ASR-only 答案回读需要扩展更新至 1.5.2；目前回报 {extension_version or 'unknown'}。尚未建立新标签或提交 GPT。")

    client_id = str(manifest.get("client_request_id") or "")
    if not client_id:
        raise RunError("运行清单缺少稳定的 GPT 幂等请求编号")
    tab_client_id = client_id + "_tab"
    tab_receipt = read_json(tab_receipt_path) or {}
    request_id = str(tab_receipt.get("request_id") or "")
    tab_status = str(tab_receipt.get("status") or "")
    try:
        recovery_attempt = int(tab_receipt.get("recovery_attempt") or 0)
    except (TypeError, ValueError):
        recovery_attempt = 0
    if tab_status == "request_started" and not request_id:
        raise RunError("GPT 标签准备请求已经开始但 request_id 未落盘；状态不明，不再创建新标签")
    if tab_status == "failed_before_send":
        if recovery_attempt >= GPT_TAB_PREPARE_MAX_RECOVERIES:
            update_stage(
                run_root,
                manifest,
                "gpt_tab",
                "failed_before_send",
                request_id=request_id or None,
                error_code=tab_receipt.get("error_code"),
                recovery_attempt=recovery_attempt,
                last_error="GPT 标签准备恢复次数已用完；提示词尚未提交",
            )
            raise RunError("GPT 标签准备恢复次数已用完；提示词尚未提交，保留现场")
        if tab_receipt.get("error_code") not in {"composer_has_draft", "new_conversation_failed"}:
            try:
                wait_for_safe_gpt_tab_recovery(base_url, GPT_TAB_PREPARE_RECOVERY_WAIT_SECONDS)
            except RunError as exc:
                update_stage(
                    run_root,
                    manifest,
                    "gpt_tab",
                    "failed_before_send",
                    request_id=request_id or None,
                    error_code=tab_receipt.get("error_code"),
                    recovery_attempt=recovery_attempt,
                    last_error=str(exc),
                )
                raise
        recovery_attempt += 1
    if tab_status != "ready" or not request_id:
        prepare_client_id = (
            f"{tab_client_id}_retry{recovery_attempt}"
            if recovery_attempt
            else tab_client_id
        )
        while True:
            update_stage(
                run_root,
                manifest,
                "gpt_tab",
                "request_started",
                client_request_id=prepare_client_id,
                recovery_attempt=recovery_attempt,
            )
            try:
                prepared = prepare_background_chatgpt_tab(
                    base_url=base_url,
                    timeline_number=int(manifest["diagnostic_number"]),
                    client_request_id=prepare_client_id,
                    allow_composer_draft_replace=True,
                    timeout_seconds=60,
                )
            except ChatGPTWebBridgeError as exc:
                failure_status = exc.status or "unknown_or_failed"
                failure_receipt = {
                    "status": failure_status,
                    "client_request_id": prepare_client_id,
                    "base_client_request_id": tab_client_id,
                    "request_id": str(getattr(exc, "tab_request_id", "") or ""),
                    "error_code": str(getattr(exc, "error_code", "") or ""),
                    "recovery_attempt": recovery_attempt,
                    "extension_version": extension_version or None,
                    "observed_at": now_iso(),
                }
                write_json(tab_receipt_path, failure_receipt)
                update_stage(
                    run_root,
                    manifest,
                    "gpt_tab",
                    failure_status,
                    client_request_id=prepare_client_id,
                    request_id=failure_receipt["request_id"] or None,
                    error_code=failure_receipt["error_code"] or None,
                    recovery_attempt=recovery_attempt,
                    last_error=str(exc),
                )
                if failure_status != "failed_before_send" or recovery_attempt >= GPT_TAB_PREPARE_MAX_RECOVERIES:
                    raise RunError(
                        "后台 GPT 标签准备未确认；保留同一任务编号，未提交提示词"
                    ) from exc
                if failure_receipt["error_code"] not in {"composer_has_draft", "new_conversation_failed"}:
                    try:
                        wait_for_safe_gpt_tab_recovery(base_url, GPT_TAB_PREPARE_RECOVERY_WAIT_SECONDS)
                    except RunError as wait_exc:
                        update_stage(
                            run_root,
                            manifest,
                            "gpt_tab",
                            "failed_before_send",
                            client_request_id=prepare_client_id,
                            request_id=failure_receipt["request_id"] or None,
                            error_code=failure_receipt["error_code"] or None,
                            recovery_attempt=recovery_attempt,
                            last_error=str(wait_exc),
                        )
                        raise
                recovery_attempt += 1
                prepare_client_id = f"{tab_client_id}_retry{recovery_attempt}"
                continue
            request_id = str(prepared.get("request_id") or "")
            if prepared.get("status") != "ready" or not request_id:
                raise RunError("桥未确认 GPT 标签和空输入框 ready；提示词未提交")
            tab_receipt = {
                **prepared,
                "status": "ready",
                "request_id": request_id,
                "client_request_id": prepare_client_id,
                "base_client_request_id": tab_client_id,
                "recovery_attempt": recovery_attempt,
            }
            write_json(tab_receipt_path, tab_receipt)
            update_stage(
                run_root,
                manifest,
                "gpt_tab",
                "ready",
                request_id=request_id,
                extension_version=extension_version,
                recovery_attempt=recovery_attempt,
            )
            break

    job_id = str(job_receipt.get("job_id") or "")

    if job_receipt.get("status") == "submission_request_started" and not job_id:
        raise RunError("GPT 提交请求已开始但 job_id 未落盘；状态不明，不重复提交")
    if job_receipt.get("status") == "unknown_or_failed" and not job_id:
        raise RunError("GPT 提交状态不明且没有 job_id；不重复提交，请先核对本轮标签与桥诊断")
    if not job_id and not job_receipt:
        message = (
            "请读取这个私有 raw 文件。仅根据文件里的 ASR 转写和时间码，按演唱顺序列出能可靠识别的歌曲；"
            "尽量给起止时间，结束点不可靠时只给开始时间。歌名、歌手或时间无法确认的条目标记“不确定”，不要猜。"
            "只输出逐行列表，不要加入视频信息或其他来源。\n\n" + raw_link
        )
        write_json(
            job_receipt_path,
            {
                "status": "submission_request_started",
                "client_request_id": client_id,
                "tab_request_id": request_id,
                "capture_answer": True,
                "prompt_sha256": sha256_bytes(message.encode("utf-8")),
                "raw_link_count": 1,
                "started_at": now_iso(),
            },
        )
        update_stage(run_root, manifest, "gpt_submit", "request_started", client_request_id=client_id, tab_request_id=request_id)
        try:
            submitted = send_to_default_browser_chatgpt(
                base_url=base_url,
                timeline_number=int(manifest["diagnostic_number"]),
                raw_links=[raw_link],
                message_override=message,
                project_id=settings.get("project_id", ""),
                prepared_tab_request_id=request_id,
                client_request_id=client_id,
                capture_answer=True,
                allow_composer_draft_replace=True,
                answer_output_path=str(answer_path),
                timeout_seconds=timeout_seconds,
            )
        except ChatGPTWebBridgeError as exc:
            job_receipt.update({"status": exc.status or "unknown_or_failed", "job_id": exc.job_id, "error_type": type(exc).__name__, "updated_at": now_iso()})
            write_json(job_receipt_path, job_receipt)
            if exc.job_id:
                raise RunError(f"GPT 提交状态需用同一 job_id 核对：{exc.job_id}；不会另建提交") from exc
            raise RunError("GPT 提交状态不明；保留同一 client_request_id，恢复时查询原请求，不建立第二条") from exc
        submitted_status = str(submitted.get("status") or "")
        job_id = str(submitted.get("job_id") or "")
        job_receipt.update(
            {
                **submitted,
                "status": submitted_status or "unknown_or_failed",
                "job_id": job_id or None,
                "capture_answer": True,
                "tab_request_id": request_id,
                "client_request_id": client_id,
                "raw_link_count": 1,
                "submitted_at": submitted.get("submitted_at") or now_iso(),
            }
        )
        write_json(job_receipt_path, job_receipt)
        if submitted_status != "submitted" or not job_id:
            if job_id:
                raise RunError(f"GPT 返回状态为 {submitted_status or 'unknown'}；保留同一 job_id={job_id}，尚未记为发送成功")
            raise RunError("GPT 没有返回 submitted 状态和 job_id；保留原请求，不重发")
        update_stage(run_root, manifest, "gpt_submit", "complete", job_id=job_id, submission_status=submitted_status, http_status=submitted.get("http_status"))

    if not job_id:
        raise RunError("GPT 提交回执缺少 job_id；不能继续或重发")
    deadline = time.monotonic() + 30 * 60
    last_notice = time.monotonic()
    while time.monotonic() < deadline:
        if answer_path.is_file() and answer_path.stat().st_size > 0:
            status = read_default_browser_job_status(base_url, job_id, timeout_seconds=5)
            if status.get("status") != "submitted" or status.get("answer_capture_status") != "captured":
                raise RunError("答案文件存在但桥未给出匹配的 captured 回执；保留文件并停止")
            digest = sha256_file(answer_path)
            if status.get("answer_sha256") != digest or status.get("answer_bytes") != answer_path.stat().st_size:
                raise RunError("答案文件与桥回执的 SHA/字节数不一致")
            write_json(
                answer_receipt_path,
                {"status": "captured", "job_id": job_id, "captured_at": status.get("answer_captured_at"), "bytes": answer_path.stat().st_size, "sha256": digest},
            )
            update_stage(run_root, manifest, "gpt_answer", "complete", job_id=job_id, answer_sha256=digest, answer_bytes=answer_path.stat().st_size)
            return answer_path
        try:
            status = read_default_browser_job_status(base_url, job_id, timeout_seconds=5)
        except ChatGPTWebBridgeError:
            if answer_path.exists():
                continue
            raise RunError("GPT job 回执暂不可读；只保留同一 job_id，不重发")
        if status.get("status") != "submitted":
            raise RunError(f"GPT job 终态不是 submitted：{status.get('status') or 'unknown'}；不重发")
        if time.monotonic() - last_notice >= 60:
            print("GPT 已 submitted，正在等本次新标签的最终回答回执", flush=True)
            last_notice = time.monotonic()
        time.sleep(5)
    raise RunError("GPT 回答在 30 分钟内未完成回读；保留原标签、job_id 和回执，不重复提交")


def build_songlist(run_root: Path, bvid: str, answer_path: Path, srt: Path, manifest: dict[str, Any]) -> Path:
    output = run_root / "songlist.md"
    receipt_path = run_root / "songlist_receipt.json"
    existing = read_json(receipt_path)
    answer_sha = sha256_file(answer_path)
    srt_sha = sha256_file(srt)
    if (
        existing
        and existing.get("filter_version") == SONGLIST_FILTER_VERSION
        and existing.get("answer_sha256") == answer_sha
        and existing.get("srt_sha256") == srt_sha
        and output.is_file()
        and sha256_matches(output, existing.get("sha256"))
    ):
        return output
    answer = answer_path.read_text(encoding="utf-8-sig")
    songs, uncertain_count = filter_confident_song_lines(answer)
    if not songs:
        raise RunError("GPT 回答中没有可按时间码和‘歌名 - 歌手’结构确认的歌曲；保留原回答，不生成空歌单")
    boundary = {"status": "no_audio"}
    wav = run_root / "asr_input" / "asr_source.wav"
    if wav.is_file():
        try:
            from app.songfind.music_boundary import SHA, refine_songs

            songs, changes = refine_songs(wav, songs, srt.read_text(encoding="utf-8-sig"))
            count = sum(row["original"] != row["applied"] for row in changes)
            boundary = {"status": "complete", "model_sha256": SHA, "device": "cuda",
                        "changed_songs": count, "songs": changes}
            print(f"歌曲首尾校准完成，更新 {count}/{len(songs)} 首", flush=True)
        except Exception as exc:
            boundary = {"status": "skipped", "reason": str(exc)}
            print(f"歌曲首尾校准不可用，保留原时间：{exc}", flush=True)
    result = (
        f"# {bvid} 歌曲时间戳\n\n"
        "以下仅保留 GPT 未标记为不确定的 ASR 识别结果；没有补入评论区或其他来源。\n\n"
        + "\n".join(songs)
        + "\n"
    )
    with output.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(result)
    write_json(
        receipt_path,
        {
            "status": "filtered",
            "bvid": bvid,
            "answer_sha256": answer_sha,
            "srt_sha256": srt_sha,
            "filter_version": SONGLIST_FILTER_VERSION,
            "music_boundary": boundary,
            "song_count": len(songs),
            "excluded_uncertain_count": uncertain_count,
            "sha256": sha256_file(output),
        },
    )
    update_stage(run_root, manifest, "filter", "complete", song_count=len(songs), excluded_uncertain_count=uncertain_count, songlist_sha256=sha256_file(output))
    return output


def git_output(args: list[str], *, cwd: Path, timeout: float = 60) -> str:
    result = run_checked(["git", *args], cwd=cwd, timeout=timeout)
    return result.stdout.strip()


def read_remote_git_blob(relative: Path) -> bytes:
    remote_ref = f"refs/remotes/origin/{RESULTS_BRANCH}"
    run_checked(
        ["git", "fetch", "--no-tags", "origin", f"refs/heads/{RESULTS_BRANCH}:{remote_ref}"],
        cwd=REPO_ROOT,
        timeout=180,
    )
    result = subprocess.run(
        ["git", "show", f"{remote_ref}:{relative.as_posix()}"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        check=False,
        timeout=30,
    )
    if result.returncode != 0:
        raise RunError("GitHub 结果文件远端回读失败")
    return result.stdout


def publish_result_to_github(run_root: Path, bvid: str, songlist: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    receipt_path = run_root / "github_result_receipt.json"
    previous = read_json(receipt_path) or {}
    branch = git_output(["branch", "--show-current"], cwd=REPO_ROOT)
    if branch != RESULTS_BRANCH:
        raise RunError(f"GitHub 结果归档要求当前分支为 {RESULTS_BRANCH}，实际是 {branch}")
    remote = git_output(["remote", "get-url", "origin"], cwd=REPO_ROOT)
    if not re.search(r"github\.com[:/]Marica7731/song_serch_lyrics(?:\.git)?$", remote, re.I):
        raise RunError("origin 不是预期的 song_serch_lyrics 私有仓库")

    relative = Path("asr_timestamp_results") / bvid / f"{run_root.name.removeprefix(bvid + '_')}.md"
    destination = REPO_ROOT / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    source_bytes = songlist.read_bytes()
    source_sha = sha256_bytes(source_bytes)
    correcting_previous_archive = False
    if previous.get("status") == "pushed":
        if previous.get("path") != relative.as_posix():
            raise RunError(f"已推送回执路径与当前运行不匹配；保留远端文件：{relative.as_posix()}")
        remote_bytes = read_remote_git_blob(relative)
        previous_sha = str(previous.get("sha256") or "")
        if not previous_sha or sha256_bytes(remote_bytes) != previous_sha:
            raise RunError(f"GitHub 远端内容不再匹配本运行上次回执；保留远端文件：{relative.as_posix()}")
        if remote_bytes == source_bytes:
            previous.update(
                {
                    "readback_status": "verified",
                    "readback_sha256": sha256_bytes(remote_bytes),
                    "readback_bytes": len(remote_bytes),
                    "readback_verified_at": now_iso(),
                }
            )
            write_json(receipt_path, previous)
            update_stage(run_root, manifest, "github_result", "complete", path=relative.as_posix(), commit=previous.get("commit"), sha256=source_sha, readback_status="verified")
            return previous
        if destination.exists() and destination.read_bytes() not in {remote_bytes, source_bytes}:
            raise RunError(f"本地归档文件与上次远端回执不匹配；保留文件：{relative.as_posix()}")
        correcting_previous_archive = True
    if not correcting_previous_archive and destination.exists():
        destination_bytes = destination.read_bytes()
        normalized_source = source_bytes.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        normalized_destination = destination_bytes.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        if normalized_destination != normalized_source:
            raise RunError(f"GitHub 归档目标已有不同内容，不覆盖：{relative.as_posix()}")
        if destination_bytes != source_bytes:
            destination.write_bytes(source_bytes)
    if correcting_previous_archive or not destination.exists():
        destination.write_bytes(source_bytes)

    git_output(["add", "--", relative.as_posix()], cwd=REPO_ROOT)
    staged = subprocess.run(
        ["git", "diff", "--cached", "--quiet", "--", relative.as_posix()],
        cwd=str(REPO_ROOT),
        check=False,
        timeout=30,
    )
    if staged.returncode == 1:
        message = f"Archive ASR timestamp songlist for {bvid}"
        run_checked(["git", "commit", "--only", "-m", message, "--", relative.as_posix()], cwd=REPO_ROOT, timeout=120)
    elif staged.returncode != 0:
        raise RunError("无法确认结果文件的暂存状态")

    commit = git_output(["log", "-1", "--format=%H", "--", relative.as_posix()], cwd=REPO_ROOT)
    write_json(receipt_path, {
        "status": "push_request_started",
        "path": relative.as_posix(),
        "sha256": source_sha,
        "commit": commit,
        "previous_sha256": previous.get("sha256") if correcting_previous_archive else None,
        "started_at": now_iso(),
    })
    run_checked(["git", "push", "origin", RESULTS_BRANCH], cwd=REPO_ROOT, timeout=300)
    remote_bytes = read_remote_git_blob(relative)
    if remote_bytes != source_bytes:
        write_json(
            receipt_path,
            {
                "status": "readback_mismatch",
                "path": relative.as_posix(),
                "sha256": source_sha,
                "readback_sha256": sha256_bytes(remote_bytes),
                "readback_bytes": len(remote_bytes),
                "commit": commit,
                "updated_at": now_iso(),
            },
        )
        raise RunError(f"GitHub 结果文件已推送，但远端字节回读不一致：{relative.as_posix()}")
    result = {
        "status": "pushed",
        "path": relative.as_posix(),
        "sha256": source_sha,
        "commit": commit,
        "branch": RESULTS_BRANCH,
        "url": f"https://github.com/Marica7731/song_serch_lyrics/blob/{RESULTS_BRANCH}/{relative.as_posix()}",
        "pushed_at": now_iso(),
        "readback_status": "verified",
        "readback_sha256": sha256_bytes(remote_bytes),
        "readback_bytes": len(remote_bytes),
        "readback_verified_at": now_iso(),
    }
    write_json(receipt_path, result)
    update_stage(run_root, manifest, "github_result", "complete", path=relative.as_posix(), commit=commit, sha256=source_sha, readback_status="verified")
    return result


def send_file_to_feishu(run_root: Path, songlist: Path) -> dict[str, Any]:
    receipt_path = run_root / "feishu_send_receipt.json"
    existing = read_json(receipt_path) or {}
    if existing.get("status") == "sent":
        return existing
    if existing.get("status") == "request_started":
        raise RunError("飞书发送状态不明；按项目规则先核对消息状态，不重复发送")
    if existing.get("status") == "unknown":
        raise RunError("飞书上次发送结果不明；核对后再决定，不自动重发")
    remote_path = "/tmp/asr_timestamp_" + uuid.uuid4().hex + ".md"
    write_json(receipt_path, {"status": "request_started", "path": str(songlist), "sha256": sha256_file(songlist), "started_at": now_iso()})
    scp = subprocess.run(
        ["scp", str(songlist), f"wdc:{remote_path}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    if scp.returncode != 0:
        write_json(receipt_path, {"status": "upload_failed", "error_type": "scp_failed", "updated_at": now_iso()})
        raise RunError("无法把结果文件传到 WDC；尚未调用飞书发送器")
    command = f"python3 /opt/yt-comment-automation/send_feishu_file.py {shlex.quote(remote_path)}"
    sent = subprocess.run(
        ["ssh", "wdc", command],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    output = (sent.stdout or "").strip()
    if sent.returncode == 0 and "飞书文件已发送 message_id=" in output:
        message_id = re.search(r"\bmessage_id=([A-Za-z0-9_-]+)", output)
        file_key = re.search(r"\bfile_key=([A-Za-z0-9_-]+)", output)
        receipt = {
            "status": "sent",
            "sha256": sha256_file(songlist),
            "bytes": songlist.stat().st_size,
            "sender": "yt_comment_automation on wdc",
            "message_id": message_id.group(1) if message_id else "",
            "file_key": file_key.group(1) if file_key else "",
            "receipt": output,
            "sent_at": now_iso(),
        }
        write_json(receipt_path, receipt)
    else:
        receipt = {"status": "unknown", "error_type": "sender_result_unconfirmed", "exit_code": sent.returncode, "updated_at": now_iso()}
        write_json(receipt_path, receipt)
    subprocess.run(["ssh", "wdc", f"rm -f -- {shlex.quote(remote_path)}"], capture_output=True, text=True, timeout=30, check=False)
    if receipt["status"] != "sent":
        raise RunError("飞书发送结果未确认；已禁止自动重发，请核对当前消息")
    return receipt


def build_bilibili_comment_message(songlist: Path) -> tuple[str, int]:
    """Build one clickable timestamp comment from the filtered ASR songlist."""
    songs: list[str] = []
    for line in songlist.read_text(encoding="utf-8-sig").splitlines():
        match = SONG_LINE_RE.match(line)
        if not match:
            continue
        if UNCERTAIN_RE.search(line):
            raise RunError("过滤后的 songlist 仍包含不确定曲目，拒绝发布评论")
        start = normalize_song_timestamp(match.group("start"))
        description = str(match.group("description") or "").strip()
        songs.append(f"{start} {len(songs) + 1:02d}. {description}")
    if not songs:
        raise RunError("songlist 没有可发布的时间戳曲目")
    message = "\n".join(songs)
    if len(message) > 1000:
        raise RunError("时间戳评论超过 Bilibili 单条评论长度限制")
    return message, len(songs)


def _run_wdc_review_cli(bvid: str, action: str, *args: str, timeout: float = 120) -> dict[str, Any]:
    command = ["python3", "-m", "yt_comment_automation.review_cli", action, "--bvid", bvid, *args]
    remote_command = "cd /opt/yt-comment-automation && " + " ".join(shlex.quote(part) for part in command)
    try:
        result = subprocess.run(
            ["ssh", "wdc", remote_command],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RunError(f"WDC review_cli {action} 超时；先核对服务器审核记录，不要重发评论") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-1000:]
        raise RunError(f"WDC review_cli {action} 失败（exit {result.returncode}）：{detail}")
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RunError(f"WDC review_cli {action} 未返回有效 JSON；先核对服务器状态") from exc
    if not isinstance(value, dict):
        raise RunError(f"WDC review_cli {action} 返回格式无效")
    return value


def _find_wdc_own_comments(bvid: str) -> list[dict[str, Any]]:
    code = (
        "import json,sys; from yt_comment_automation import bili_comment; "
        "cookies=bili_comment.load_cookie_map(); "
        "rows=bili_comment.find_own_comments(sys.argv[1],cookies); "
        "print(json.dumps([{'rpid':str(x.rpid),'ctime':x.ctime,'message':x.message} for x in rows],ensure_ascii=False))"
    )
    remote_command = (
        "cd /opt/yt-comment-automation && python3 -c "
        f"{shlex.quote(code)} {shlex.quote(bvid)}"
    )
    try:
        result = subprocess.run(
            ["ssh", "wdc", remote_command],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=45,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RunError("读取 WDC 当前评论超时；为防重复发布，停止评论流程") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-1000:]
        raise RunError(f"读取 WDC 当前评论失败（exit {result.returncode}）：{detail}")
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RunError("WDC 当前评论回读格式无效；为防重复发布，停止评论流程") from exc
    if not isinstance(value, list):
        raise RunError("WDC 当前评论回读不是列表；为防重复发布，停止评论流程")
    return [item for item in value if isinstance(item, dict)]


def publish_timestamp_comment_to_wdc(
    run_root: Path,
    bvid: str,
    songlist: Path,
    manifest: dict[str, Any],
) -> dict[str, Any]:
    """Approve and publish the current run's filtered songlist through WDC."""
    message, song_count = build_bilibili_comment_message(songlist)
    message_bytes = (message + "\n").encode("utf-8")
    message_sha = sha256_bytes(message.encode("utf-8"))
    songlist_sha = sha256_file(songlist)
    message_path = run_root / "bilibili_comment_message.txt"
    receipt_path = run_root / "bilibili_comment_receipt.json"
    existing = read_json(receipt_path) or {}
    if existing.get("message_sha256") and existing.get("message_sha256") != message_sha:
        raise RunError("本轮已有不同内容的评论回执；不覆盖、不重复发布")
    message_path.write_bytes(message_bytes)

    record = _run_wdc_review_cli(bvid, "show", timeout=30)
    approved_messages = [str(item) for item in record.get("approved_messages") or []]
    record_status = str(record.get("status") or "")
    verify_result: dict[str, Any] | None = None

    if record_status in {"applied", "applied_unverified"}:
        if approved_messages != [message]:
            raise RunError("WDC 已有评论内容与本轮 songlist 不一致；不覆盖、不重复发布")
        verify_result = _run_wdc_review_cli(bvid, "verify", timeout=90)
        record = _run_wdc_review_cli(bvid, "show", timeout=30)
        record_status = str(record.get("status") or "")
    elif record_status == "applying":
        raise RunError("WDC 评论处于 applying 状态；先核对评论与通知回执，不重复发布")
    elif record_status not in {"pending", "approved"}:
        raise RunError(f"WDC 审核记录状态为 {record_status or 'missing'}；不自动创建或重放评论")
    else:
        if existing.get("status") in {"request_started", "unknown", "applied_notification_unconfirmed"}:
            raise RunError("本地评论动作曾开始但回执未完成；不重发，先核对 WDC 状态")
        current_comments = _find_wdc_own_comments(bvid)
        if current_comments:
            raise RunError("B 站已存在我方评论但 WDC 审核记录未标记 applied；不重复发布")
        if record_status == "approved" and approved_messages != [message]:
            raise RunError("WDC 已批准的评论与本轮 songlist 不一致；不覆盖、不重复发布")

        remote_path = "/tmp/asr_timestamp_comment_" + uuid.uuid4().hex + ".txt"
        uploaded = False
        try:
            if record_status == "pending":
                upload = subprocess.run(
                    ["scp", str(message_path), f"wdc:{remote_path}"],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=120,
                    check=False,
                )
                if upload.returncode != 0:
                    detail = (upload.stderr or upload.stdout or "").strip()[-1000:]
                    raise RunError(f"上传本轮评论审核文件到 WDC 失败：{detail}")
                uploaded = True
                approval = _run_wdc_review_cli(
                    bvid,
                    "approve",
                    "--messages-file",
                    remote_path,
                    "--reviewer",
                    "codex",
                    "--note",
                    "ASR-only+GPT 本轮结果；排除明确不确定曲目；用户要求评论区与飞书交付",
                    timeout=45,
                )
                if approval.get("status") != "approved" or int(approval.get("messages") or 0) != 1:
                    raise RunError("WDC 未确认本轮评论审核通过；未执行发布")
            write_json(
                receipt_path,
                {
                    "schema_version": 1,
                    "status": "approved",
                    "bvid": bvid,
                    "run_id": run_root.name,
                    "message_path": message_path.name,
                    "message_sha256": message_sha,
                    "message_bytes": len(message.encode("utf-8")),
                    "songlist_sha256": songlist_sha,
                    "song_count": song_count,
                    "approved_at": now_iso(),
                },
            )
            write_json(
                receipt_path,
                {
                    **(read_json(receipt_path) or {}),
                    "status": "request_started",
                    "publish_started_at": now_iso(),
                },
            )
            apply_result = _run_wdc_review_cli(bvid, "apply", timeout=180)
            record_status = str(apply_result.get("status") or "")
            if record_status not in {"applied", "applied_unverified"}:
                raise RunError("WDC 未确认评论 applied；已保留本轮回执，不重复发布")
            verify_result = _run_wdc_review_cli(bvid, "verify", timeout=90)
            record = _run_wdc_review_cli(bvid, "show", timeout=30)
        except Exception as exc:
            current = read_json(receipt_path) or {}
            if current.get("status") == "request_started":
                current.update({"status": "unknown", "last_error": str(exc)[:500], "updated_at": now_iso()})
                write_json(receipt_path, current)
            raise
        finally:
            if uploaded:
                try:
                    subprocess.run(
                        ["ssh", "wdc", f"rm -f -- {shlex.quote(remote_path)}"],
                        cwd=str(REPO_ROOT),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=30,
                        check=False,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    pass

    verification = (verify_result or {}).get("verification") or record.get("verification") or {}
    notification = record.get("feishu_notification") or {}
    detail = str(notification.get("detail") or "")
    message_id = re.search(r"\bmessage_id=([A-Za-z0-9_-]+)", detail)
    receipt = {
        "schema_version": 1,
        "status": "applied" if record_status == "applied" and verification.get("ok") is True else "applied_unverified",
        "bvid": bvid,
        "run_id": run_root.name,
        "message_path": message_path.name,
        "message_sha256": message_sha,
        "message_bytes": len(message.encode("utf-8")),
        "songlist_sha256": songlist_sha,
        "song_count": song_count,
        "rpid": (record.get("rpids") or [""])[0],
        "segments": record.get("segments"),
        "verification": verification,
        "applied_at": record.get("applied_at") or now_iso(),
        "feishu_notification": {
            **notification,
            "message_id": message_id.group(1) if message_id else "",
        },
        "verified_at": now_iso(),
    }
    write_json(receipt_path, receipt)
    update_stage(
        run_root,
        manifest,
        "bilibili_comment",
        receipt["status"],
        rpid=receipt["rpid"],
        song_count=song_count,
        segments=receipt["segments"],
        message_sha256=message_sha,
        verification=verification,
    )
    notification_complete = notification.get("status") == "sent" and bool(receipt["feishu_notification"]["message_id"])
    update_stage(
        run_root,
        manifest,
        "feishu_comment_notification",
        "complete" if notification_complete else str(notification.get("status") or "unknown"),
        message_id=receipt["feishu_notification"]["message_id"],
        detail=detail,
    )
    if receipt["status"] != "applied":
        raise RunError("评论已提交，但 B 站实时回读未通过；不重复发布")
    if not notification_complete:
        receipt["status"] = "applied_notification_unconfirmed"
        write_json(receipt_path, receipt)
        raise RunError("评论回读通过，但飞书成功通知未确认；不重复发布评论")
    return receipt


def run_asr_only(args: argparse.Namespace) -> int:
    """Resume the ASR stage in an existing run without entering delivery stages."""
    global ACTIVE_RUN_ROOT
    bvid = validate_bvid(args.bvid)
    if not args.resume or args.new_run:
        raise RunError("--asr-only 必须配合 --resume，且不能使用 --new-run")
    if getattr(args, "publish_comment", False) or getattr(args, "send_feishu", False):
        raise RunError("--asr-only 不接受评论发布或飞书发送选项")

    run_root = choose_run_root(bvid, args.resume, False)
    manifest = read_json(run_root / "run_manifest.json")
    if not manifest or manifest.get("bvid") != bvid:
        raise RunError("指定运行目录缺少有效 manifest，或 BV 号不匹配")
    if manifest.get("run_id") and manifest.get("run_id") != run_root.name:
        raise RunError("运行目录名与 manifest run_id 不匹配")

    wav = run_root / "asr_input" / "asr_source.wav"
    audio_receipt = read_json(run_root / "audio_receipt.json") or {}
    try:
        receipt_wav_bytes = int(audio_receipt.get("wav_bytes", -1))
    except (TypeError, ValueError):
        receipt_wav_bytes = -1
    if (
        not wav.is_file()
        or audio_receipt.get("bvid") != bvid
        or audio_receipt.get("wav_sha256") != sha256_file(wav)
        or receipt_wav_bytes != wav.stat().st_size
    ):
        raise RunError("原运行目录的 ASR WAV 与 audio_receipt 不匹配；保留现场，不重新下载或覆盖")

    ACTIVE_RUN_ROOT = run_root
    print(f"ASR-only 续跑同一运行目录：{run_root}", flush=True)
    srt = ensure_asr(run_root, manifest, asr_model_root(args.model_root))
    asr_stage = (manifest.get("stages") or {}).get("asr") or {}
    if asr_stage.get("status") != "complete":
        update_stage(
            run_root,
            manifest,
            "asr",
            "complete",
            model=ASR_MODEL,
            model_sha256=ASR_MODEL_SHA256,
            device="cuda",
            srt_sha256=sha256_file(srt),
            adopted=True,
        )
    manifest.pop("last_error", None)
    manifest["updated_at"] = now_iso()
    write_json(run_root / "run_manifest.json", manifest)
    print(f"ASR-only complete: run_id={run_root.name} srt={srt}", flush=True)
    return 0


def run(args: argparse.Namespace) -> int:
    global ACTIVE_RUN_ROOT
    if getattr(args, "asr_only", False):
        return run_asr_only(args)
    bvid = validate_bvid(args.bvid)
    run_root = choose_run_root(bvid, args.resume, args.new_run)
    run_root.mkdir(parents=True, exist_ok=True)
    ACTIVE_RUN_ROOT = run_root
    manifest = initialize_manifest(run_root, bvid)
    manifest["status"] = "running"
    manifest["last_started_at"] = now_iso()
    manifest["attempt_count"] = int(manifest.get("attempt_count") or 0) + 1
    manifest.pop("last_error", None)
    manifest["diagnostic_number"] = int(manifest.get("diagnostic_number") or (int(sha256_bytes(run_root.name.encode())[:6], 16) % 999) + 1)
    write_json(run_root / "run_manifest.json", manifest)
    print(f"运行目录：{run_root}", flush=True)

    bbdown = discover_executable("BBDown", args.bbdown)
    try:
        ffmpeg = discover_executable("ffmpeg", args.ffmpeg)
    except RunError:
        adjacent_ffmpeg = Path(bbdown).with_name("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        ffmpeg = discover_executable("ffmpeg", str(adjacent_ffmpeg) if adjacent_ffmpeg.is_file() else "")
    ffprobe_path = args.ffprobe or str(Path(ffmpeg).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe"))
    ffprobe = discover_executable("ffprobe", ffprobe_path)
    model_root = asr_model_root(args.model_root)

    audio = ensure_download(run_root, bvid, manifest, bbdown)
    update_stage(run_root, manifest, "download", "complete", audio=audio.name, bytes=audio.stat().st_size, sha256=sha256_file(audio))
    wav = ensure_wav(run_root, audio, ffmpeg, ffprobe)
    write_json(run_root / "audio_receipt.json", {
        "bvid": bvid,
        "audio_path": audio.name,
        "bytes": audio.stat().st_size,
        "sha256": sha256_file(audio),
        **probe_media(audio, ffprobe),
        "wav_path": str(wav.relative_to(run_root)),
        "wav_bytes": wav.stat().st_size,
        "wav_sha256": sha256_file(wav),
    })
    asr_manifest = ensure_manifest_file(run_root, wav)
    srt = ensure_asr(run_root, manifest, model_root)
    prompt_root, prompt = ensure_prompt(run_root, manifest, srt)
    raw_link = publish_prompt(run_root, manifest, prompt_root, prompt, sys.executable)

    sent_receipt = read_json(run_root / "chatgpt_send_receipt.json") or {}
    answer_path = run_root / "gpt_asr_only_timestamp_result.md"
    answer_receipt = read_json(run_root / "gpt_answer_receipt.json") or {}
    answer_is_receipted = (
        answer_path.is_file()
        and answer_receipt.get("status") in {"captured", "manual_readback"}
        and sha256_matches(answer_path, answer_receipt.get("sha256") or answer_receipt.get("answer_sha256"))
        and int(answer_receipt.get("bytes", answer_receipt.get("answer_bytes", -1))) == answer_path.stat().st_size
    )
    if sent_receipt.get("status") == "submitted" and sent_receipt.get("capture_answer") is not True and not answer_is_receipted:
        raise RunError("本轮 GPT 已 submitted，但原请求没有答案回读能力；不重复提交。请从本轮现有 GPT 标签回收答案")
    answer = send_and_capture_answer(run_root, manifest, raw_link, args.submit_timeout)
    songlist = build_songlist(run_root, bvid, answer, srt, manifest)
    github = publish_result_to_github(run_root, bvid, songlist, manifest)
    if getattr(args, "publish_comment", False):
        publish_timestamp_comment_to_wdc(run_root, bvid, songlist, manifest)
    if args.send_feishu:
        send_file_to_feishu(run_root, songlist)
    manifest["status"] = "complete"
    manifest["completed_at"] = now_iso()
    write_json(run_root / "run_manifest.json", manifest)
    append_event(run_root, "run", "complete", github_path=github["path"], github_commit=github["commit"])
    print(f"完成：{github['url']}", flush=True)
    print(f"本地歌单：{songlist}", flush=True)
    print(f"GitHub commit：{github['commit']}", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bvid", help="Bilibili 视频 BV 号")
    parser.add_argument("--resume", default="", help="续跑指定的 G 盘运行目录")
    parser.add_argument(
        "--asr-only",
        action="store_true",
        help="仅续跑 --resume 指定目录中的 ASR 阶段；成功后立即退出，不进入提示词、GPT 或发布步骤",
    )
    parser.add_argument("--new-run", action="store_true", help="即使已有运行目录也启动新的独立尝试")
    parser.add_argument("--bbdown", default="", help="BBDown.exe 的完整路径")
    parser.add_argument("--ffmpeg", default="", help="ffmpeg 的完整路径")
    parser.add_argument("--ffprobe", default="", help="ffprobe 的完整路径")
    parser.add_argument(
        "--model-root",
        "--model-dir",
        dest="model_root",
        default="",
        help="Whisper-JA 760M 固定 revision 的模型快照目录",
    )
    parser.add_argument("--submit-timeout", type=float, default=180.0, help="GPT submitted 回执等待秒数")
    parser.add_argument("--publish-comment", action="store_true", help="发布本轮确定曲目的 Bilibili 时间戳评论，并发送飞书成功通知")
    parser.set_defaults(publish_comment=False)
    parser.add_argument("--send-feishu", action="store_true", help="额外通过 WDC 文件机器人发送结果文件")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except RunError as exc:
        run_root = ACTIVE_RUN_ROOT
        if run_root and (run_root / "run_manifest.json").is_file():
            try:
                manifest = read_json(run_root / "run_manifest.json") or {}
                manifest.update({"status": "incomplete", "last_error": str(exc), "updated_at": now_iso()})
                write_json(run_root / "run_manifest.json", manifest)
                append_event(run_root, "run", "incomplete", error_type=type(exc).__name__)
            except OSError:
                pass
        print(f"未完成：{exc}", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
