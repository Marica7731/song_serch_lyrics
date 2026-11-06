from __future__ import annotations

import csv
import ctypes
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from pathlib import Path
from typing import Any

from app.batch.scanner import scan_videos
from app.config import load_config, override_config
from app.lyrics.asr_runner import transcribe_ja
from app.lyrics.ja_normalize import normalize_ja_lyrics
from app.lyrics.openai_whisper_runner import transcribe_ja_openai_whisper
from app.media.extract_audio import extract_audio
from app.media.video_screenshots import extract_video_screenshots
from app.separation.demucs_runner import separate_vocals
from app.songfind.prompt_builder import build_codex_prompt, build_search_segments_from_models, build_web_prompt
from app.utils.io import ensure_dir, write_json, write_text
from app.utils.logger import setup_logger


_GPU_TRANSCRIBE_LOCK = threading.Lock()
TXT_MERGED_LYRICS = "合并歌词.txt"
TXT_SCREENSHOT_MANIFEST = "截图清单.txt"
TXT_PROMPT_MAIN = "网页搜歌提示词.txt"
TXT_PROMPT_INDEX = "网页搜歌提示词_索引.txt"
MD_CODEX_PROMPT_MAIN = "Codex搜歌任务.md"
MD_CODEX_PROMPT_INDEX = "Codex搜歌任务_索引.md"
PARALLEL_CHUNK_ROOT = "_parallel_chunks"
PROMPT_PLACEHOLDER_MARKER = "本组搜歌提示词正在生成中"
BACKUP_DIR_NAME = "_旧输出备份"
KNOWN_GARBAGE_PATTERNS = (
    "サウンドゥホドリ",
    "サウンドホドリ",
    "soundhodori",
    "사운드호돌이",
    "hodori",
)
KNOWN_REPEATED_HALLUCINATION_PATTERNS = (
    "お疲れ様でした",
    "ご視聴ありがとうございました",
    "ありがとうございました",
)
JP_CHAR_RE = re.compile(r"[ぁ-んァ-ン一-龯ー]")
HANGUL_RE = re.compile(r"[\u1100-\u11FF\u3130-\u318F\uAC00-\uD7AF]")
EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF]")
HANGUL_ARABIC_CYRILLIC_RE = re.compile(r"[\u0400-\u04FF\u0600-\u06FF\u1100-\u11FF\u3130-\u318F\uAC00-\uD7AF]")
FOREIGN_WORD_RE = re.compile(r"[a-zA-ZÀ-ÿ]{4,}|[\u0400-\u04FF]{2,}")
TIGER_EMOJI = "🐯"
RESUME_BLOCKING_QUALITY_REASONS = {
    "known_garbage",
    "known_repeated_hallucination",
    "tiger_emoji_noise",
    "emoji_noise",
    "low_japanese_ratio",
    "mixed_foreign_noise",
    "repeated_character",
    "repeated_phrase",
}
TERMINAL_LOW_QUALITY_STATUS = "ASR \u5b8c\u6210\uff08\u542b\u4f4e\u8d28\u91cf\u5931\u8d25\u8bc1\u636e\uff09"
AUDIO_INPUT_EXTS = {".aac", ".flac", ".m4a", ".mp3", ".ogg", ".opus", ".wav"}


def _create_kill_on_close_job(logger):
    if os.name != "nt":
        return None

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    kernel32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    job_handle = kernel32.CreateJobObjectW(None, None)
    if not job_handle:
        logger.warning("failed to create Windows job object: %s", ctypes.get_last_error())
        return None

    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    ok = kernel32.SetInformationJobObject(
        job_handle,
        9,  # JobObjectExtendedLimitInformation
        ctypes.byref(info),
        ctypes.sizeof(info),
    )
    if not ok:
        logger.warning("failed to configure Windows job object: %s", ctypes.get_last_error())
        kernel32.CloseHandle(job_handle)
        return None
    return job_handle


def _assign_process_to_job(job_handle, process: subprocess.Popen, logger) -> None:
    if os.name != "nt" or not job_handle:
        return
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ok = kernel32.AssignProcessToJobObject(job_handle, ctypes.c_void_p(int(process._handle)))  # noqa: SLF001
    if not ok:
        logger.warning("failed to assign child process %s to Windows job object: %s", process.pid, ctypes.get_last_error())


def _close_job_handle(job_handle) -> None:
    if os.name != "nt" or not job_handle:
        return
    ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(job_handle)


def _slug(value: str) -> str:
    value = re.sub(r"[^0-9A-Za-z._-]+", "_", value.strip())
    return value.strip("_").lower() or "model"


def _format_ts(seconds: float) -> str:
    total_ms = int(round(seconds * 1000))
    hours = total_ms // 3600000
    minutes = (total_ms % 3600000) // 60000
    secs = (total_ms % 60000) // 1000
    millis = total_ms % 1000
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _backup_existing_file(path: str | Path, backup_root: str | Path | None = None, reason: str = "overwrite") -> Path | None:
    source = Path(path)
    if not source.is_file() or source.stat().st_size <= 0:
        return None

    stamp = time.strftime("%Y%m%d_%H%M%S")
    root = Path(backup_root) if backup_root else source.parent / BACKUP_DIR_NAME / stamp
    ensure_dir(root)
    suffix = source.suffix
    stem = source.stem
    target = root / f"{stem}.{reason}{suffix}"
    counter = 2
    while target.exists():
        target = root / f"{stem}.{reason}_{counter:02d}{suffix}"
        counter += 1
    shutil.copy2(source, target)
    return target


def _is_prompt_placeholder_text(text: str) -> bool:
    return PROMPT_PLACEHOLDER_MARKER in text[:300]


def _read_text_if_exists(path: str | Path) -> str:
    target = Path(path)
    if not target.is_file():
        return ""
    return target.read_text(encoding="utf-8-sig", errors="ignore")


def _write_text_safely(
    path: str | Path,
    text: str,
    *,
    backup_existing: bool = False,
    skip_placeholder_over_final: bool = False,
    backup_root: str | Path | None = None,
) -> Path:
    target = Path(path)
    existing = _read_text_if_exists(target)
    if skip_placeholder_over_final and existing and not _is_prompt_placeholder_text(existing):
        return target
    if backup_existing and existing and existing != text and not _is_prompt_placeholder_text(existing):
        _backup_existing_file(target, backup_root=backup_root, reason="before_overwrite")
    return write_text(target, text)


def write_srt(path: str | Path, segments: list[dict]) -> Path:
    lines = []
    for idx, seg in enumerate(segments, 1):
        lines.extend(
            [
                str(idx),
                f"{_format_ts(float(seg.get('start', 0.0)))} --> {_format_ts(float(seg.get('end', 0.0)))}",
                (seg.get("text") or "").strip(),
                "",
            ]
        )
    return _write_text_safely(path, "\n".join(lines).strip() + "\n", backup_existing=True)


def _primary_srt_path(srt_root: Path, video: str | Path, primary_label: str) -> Path:
    return srt_root / f"{Path(video).stem}.{_slug(primary_label)}.srt"


def _is_srt_evidence_available(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size <= 0:
        return False
    text = _read_text_if_exists(path)
    if not text.strip():
        return False
    blocks = re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n"))
    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if len(lines) < 3:
            continue
        time_line_index = next((idx for idx, line in enumerate(lines) if "-->" in line), -1)
        if time_line_index < 0:
            continue
        time_line = lines[time_line_index]
        if not re.search(r"\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,.]\d{3}", time_line):
            continue
        if any(line for line in lines[time_line_index + 1 :] if not line.isdigit()):
            return True
    return False


def _is_resume_srt_usable(path: Path) -> bool:
    if not _is_srt_evidence_available(path):
        return False
    plain_text = _srt_to_plain_text(path)
    reason = _low_quality_transcription_reason({"text": plain_text})
    return reason not in RESUME_BLOCKING_QUALITY_REASONS


def _resume_start_index_from_existing_srts(files: list[str], srt_root: Path, primary_label: str) -> int:
    for idx, file_path in enumerate(files):
        if not _is_srt_evidence_available(_primary_srt_path(srt_root, file_path, primary_label)):
            return idx
    return len(files)


def _usable_srt_indices(files: list[str], srt_root: Path, primary_label: str) -> set[int]:
    usable: set[int] = set()
    for idx, file_path in enumerate(files):
        if _is_resume_srt_usable(_primary_srt_path(srt_root, file_path, primary_label)):
            usable.add(idx)
    return usable


def _existing_srt_indices(files: list[str], srt_root: Path, primary_label: str) -> set[int]:
    existing: set[int] = set()
    for idx, file_path in enumerate(files):
        path = _primary_srt_path(srt_root, file_path, primary_label)
        if path.is_file() and path.stat().st_size > 0 and _read_text_if_exists(path).strip():
            existing.add(idx)
    return existing


def _evidence_srt_indices(files: list[str], srt_root: Path, primary_label: str) -> set[int]:
    evidence: set[int] = set()
    for idx, file_path in enumerate(files):
        if _is_srt_evidence_available(_primary_srt_path(srt_root, file_path, primary_label)):
            evidence.add(idx)
    return evidence


def _reusable_existing_web_prompt_files(
    output_root: Path,
    files: list[str],
    usable_indices: set[int],
) -> list[str]:
    """Return existing prompt parts only when they exactly cover usable SRTs.

    Resume discovery runs before any new ASR work.  Rewriting a complete prompt
    at that point changes its mtime and, when the caller only knows a partial
    target set, can also drop already-finished entries.  Exact filename
    coverage lets us preserve the existing bytes until a genuinely new SRT is
    imported.
    """
    expected = {Path(files[index]).name for index in usable_indices}
    if not expected:
        return []
    candidates: list[Path] = []
    for path in sorted(output_root.glob("网页搜歌提示词*.txt")):
        if path.name.endswith("_索引.txt") or not path.is_file() or path.stat().st_size <= 0:
            continue
        text = _read_text_if_exists(path)
        if _is_prompt_placeholder_text(text):
            continue
        if any(marker in text for marker in ("转写失败", "转写超时", "单独重跑该文件")):
            return []
        candidates.append(path)
    if not candidates:
        return []
    observed: set[str] = set()
    for path in candidates:
        for value in re.findall(r"(?m)^文件:\s*([^\r\n]+?)\s*$", _read_text_if_exists(path)):
            name = Path(value.strip()).name
            if name in expected:
                observed.add(name)
    if observed != expected:
        return []
    return [str(path.resolve()) for path in candidates]


def _reused_compare_output_paths(output_root: Path, prompt_files: list[str]) -> dict:
    return {
        "merged_txt": str((output_root / TXT_MERGED_LYRICS).resolve())
        if (output_root / TXT_MERGED_LYRICS).is_file()
        else "",
        "summary_csv": "",
        "summary_json": "",
        "screenshot_manifest_json": "",
        "screenshot_manifest_txt": "",
        "web_search_prompt": prompt_files[0] if prompt_files else "",
        "web_search_prompt_files": prompt_files,
        "codex_prompt": "",
        "codex_prompt_files": [],
    }


def _resume_start_text(resume_start_index: int, total_files: int) -> str:
    if total_files <= 0:
        return "none"
    if resume_start_index >= total_files:
        return f"complete/{total_files}"
    return f"{resume_start_index + 1}/{total_files}"


def _srt_to_plain_text(path: Path) -> str:
    text = _read_text_if_exists(path)
    lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.isdigit():
            continue
        if "-->" in line:
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def _output_from_existing_srt(file_path: str, srt_path: Path, primary_label: str) -> dict:
    video = Path(file_path)
    text = _srt_to_plain_text(srt_path)
    if not text:
        text = "已有 SRT 无可用正文，请重跑该文件。"
    model_item = {
        "engine": "existing_srt",
        "model_size": primary_label,
        "text": text,
        "confidence": 0.0,
    }
    segments = build_search_segments_from_models([model_item])
    if not segments:
        segments = [text]
    prompt_item = {
        "file_name": video.name,
        "models": [model_item],
        "segments": segments,
    }
    return {
        "file_result": {
            "file_path": str(video.resolve()),
            "models": [model_item],
            "screenshots": [],
        },
        "merged_lines": [
            f"===== {video.name} =====",
            f"[existing_srt.{primary_label}]",
            text,
            "",
        ],
        "summary_rows": [
            {
                "file": video.name,
                "engine": "existing_srt",
                "model_size": primary_label,
                "confidence": 0.0,
                "segments": 0,
                "srt_path": str(srt_path.resolve()),
                "input_path": str(video.resolve()),
                "used_separation": False,
                "screenshot_count": 0,
                "rerun_reason": "resume_existing_srt",
            }
        ],
        "prompt_item": prompt_item,
    }


def _existing_srt_outputs_for_prefix(
    files: list[str],
    srt_root: Path,
    primary_label: str,
    stop_index: int,
) -> list[dict]:
    outputs: list[dict] = []
    for file_path in files[:stop_index]:
        outputs.append(
            _output_from_existing_srt(
                file_path,
                _primary_srt_path(srt_root, file_path, primary_label),
                primary_label,
            )
        )
    return outputs


def _existing_srt_outputs_for_indices(
    files: list[str],
    srt_root: Path,
    primary_label: str,
    indices: set[int],
) -> dict[int, dict]:
    outputs: dict[int, dict] = {}
    for idx in sorted(indices):
        if idx < 0 or idx >= len(files):
            continue
        file_path = files[idx]
        outputs[idx] = _output_from_existing_srt(
            file_path,
            _primary_srt_path(srt_root, file_path, primary_label),
            primary_label,
        )
    return outputs


def get_media_duration(media_path: str) -> float:
    try:
        output = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                media_path,
            ],
            text=True,
            encoding="utf-8",
            errors="ignore",
        ).strip()
        return max(0.0, float(output))
    except Exception:
        return 0.0


def ensure_segments_for_srt(transcription: dict, media_path: str) -> list[dict]:
    segments = transcription.get("segments") or []
    if segments:
        return segments
    text = (transcription.get("text") or "").strip()
    if not text:
        return []
    duration = get_media_duration(media_path)
    if duration <= 0:
        duration = 1.0
    return [
        {
            "start": 0.0,
            "end": duration,
            "text": text,
            "confidence": transcription.get("confidence", 0.0),
        }
    ]


def parse_model_specs(raw_specs: str | None) -> list[dict]:
    if not raw_specs:
        return [
            {"engine": "whisper_transformers", "model_size": "ja_760m"},
        ]
    specs = []
    for item in raw_specs.split(","):
        part = item.strip()
        if not part:
            continue
        if ":" in part:
            engine, model_size = part.split(":", 1)
        else:
            engine, model_size = "faster_whisper", part
        specs.append({"engine": engine.strip(), "model_size": model_size.strip()})
    return specs


def _needs_gpu_lock(device: str) -> bool:
    return device in {"cuda", "auto"}


def _as_bool(value: object, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _transcribe_with_spec(
    file_path: str,
    spec: dict,
    config: dict,
    device: str,
    *,
    inference_workers: int = 1,
) -> dict:
    engine = spec["engine"]
    model_size = spec["model_size"]
    def _run() -> dict:
        if engine == "openai_whisper":
            return transcribe_ja_openai_whisper(
                file_path,
                model_size=model_size,
                language=config["asr"]["language"],
                device=device,
                model_root=config.get("paths", {}).get("model_root"),
            )
        if engine == "cohere_asr":
            paths = config.get("paths", {})
            return transcribe_ja(
                file_path,
                engine="cohere_asr",
                model_size=model_size,
                language=config["asr"]["language"],
                device=device,
                model_root=config.get("paths", {}).get("model_root"),
                num_workers=int(inference_workers),
                cohere_runtime_python=paths.get("cohere_asr_ja_runtime_python"),
                cohere_model_path=paths.get("cohere_asr_ja_model_path"),
                cohere_processor_path=paths.get("cohere_asr_ja_processor_path"),
            )
        if engine == "whisper_transformers":
            paths = config.get("paths", {})
            return transcribe_ja(
                file_path,
                engine="whisper_transformers",
                model_size=model_size,
                language=config["asr"]["language"],
                device=device,
                whisper_runtime_python=paths.get("whisper_ja_760m_runtime_python"),
                whisper_model_path=paths.get("whisper_ja_760m_model_path"),
            )
        if engine == "moss":
            result = transcribe_ja(
                file_path,
                engine="moss",
                model_size=model_size,
                language=config["asr"]["language"],
                device=device,
                model_root=config.get("paths", {}).get("model_root"),
            )
            result["engine"] = "moss"
            result["model_size"] = model_size
            return result
        if engine == "faster_whisper":
            transcription_args = {
                "engine": "faster_whisper",
                "model_size": model_size,
                "language": config["asr"]["language"],
                "device": device,
                "model_root": config.get("paths", {}).get("model_root"),
            }
            if int(inference_workers) > 1:
                transcription_args["num_workers"] = int(inference_workers)
            result = transcribe_ja(file_path, **transcription_args)
            result["engine"] = "faster_whisper"
            result["model_size"] = model_size
            return result
        raise ValueError(f"Unsupported engine: {engine}")

    if _needs_gpu_lock(device):
        with _GPU_TRANSCRIBE_LOCK:
            return _run()
    return _run()


def _compact_for_quality(text: str) -> str:
    return re.sub(r"\s+", "", text or "").lower()


def _most_common_char_ratio(text: str) -> float:
    if not text:
        return 0.0
    counts: dict[str, int] = {}
    for char in text:
        counts[char] = counts.get(char, 0) + 1
    return max(counts.values()) / len(text)


def _repeated_clause_count(text: str) -> int:
    clauses = [
        _compact_for_quality(clause)
        for clause in re.split(r"[。！？!?…\n]+", text or "")
        if len(_compact_for_quality(clause)) >= 10
    ]
    counts: dict[str, int] = {}
    for clause in clauses:
        counts[clause] = counts.get(clause, 0) + 1
    return max(counts.values(), default=0)


def _mixed_foreign_noise_count(text: str) -> int:
    return len(FOREIGN_WORD_RE.findall(text or ""))


def _mixed_foreign_noise_chars(text: str) -> int:
    return sum(len(match.group(0)) for match in FOREIGN_WORD_RE.finditer(text or ""))


def _transcription_quality_score(transcription: dict) -> float:
    text = transcription.get("text", "") or ""
    compact = _compact_for_quality(text)
    if not compact:
        return -1000.0
    language = str(transcription.get("language") or "").lower()
    jp_chars = len(JP_CHAR_RE.findall(compact))
    hangul_chars = len(HANGUL_RE.findall(compact))
    target_chars = hangul_chars if language in {"ko", "korean"} else jp_chars
    emoji_chars = len(EMOJI_RE.findall(compact))
    foreign_noise = (
        0
        if language in {"ko", "korean"}
        else len(HANGUL_ARABIC_CYRILLIC_RE.findall(compact))
    )
    foreign_words = 0 if language in {"ko", "korean"} else _mixed_foreign_noise_count(text)
    garbage_hits = sum(compact.count(pattern) for pattern in KNOWN_GARBAGE_PATTERNS)
    repeated_hallucination_hits = sum(
        max(0, compact.count(pattern) - 1)
        for pattern in KNOWN_REPEATED_HALLUCINATION_PATTERNS
    )
    repeated_hits = 1 if re.search(r"(.{2,16})\1{4,}", compact) else 0
    repeated_clause_hits = max(0, _repeated_clause_count(text) - 2)
    repeated_char_hits = 1 if len(compact) >= 24 and (len(set(compact)) <= 3 or _most_common_char_ratio(compact) >= 0.72) else 0
    confidence = float(transcription.get("confidence") or 0.0)
    score = target_chars * 1.6 + min(len(compact), 500) * 0.1 + confidence * 20.0
    score -= garbage_hits * 150.0
    score -= repeated_hallucination_hits * 150.0
    score -= compact.count(TIGER_EMOJI) * 40.0
    score -= emoji_chars * 3.0
    score -= foreign_noise * 2.5
    score -= foreign_words * 12.0
    score -= repeated_hits * 80.0
    score -= repeated_clause_hits * 120.0
    score -= repeated_char_hits * 300.0
    return score


def _low_quality_transcription_reason(transcription: dict) -> str:
    text = transcription.get("text", "") or ""
    compact = _compact_for_quality(text)
    if not compact:
        return "empty"
    garbage_hits = sum(compact.count(pattern) for pattern in KNOWN_GARBAGE_PATTERNS)
    if garbage_hits:
        return "known_garbage"
    if any(
        compact.count(pattern) >= 3
        for pattern in KNOWN_REPEATED_HALLUCINATION_PATTERNS
    ):
        return "known_repeated_hallucination"
    language = str(transcription.get("language") or "").lower()
    jp_chars = len(JP_CHAR_RE.findall(compact))
    hangul_chars = len(HANGUL_RE.findall(compact))
    foreign_noise_chars = sum(
        len(match) for match in HANGUL_ARABIC_CYRILLIC_RE.findall(compact)
    )
    foreign_words = _mixed_foreign_noise_count(text)
    foreign_word_chars = _mixed_foreign_noise_chars(text)
    tiger_count = compact.count(TIGER_EMOJI)
    if tiger_count >= 2:
        return "tiger_emoji_noise"
    emoji_chars = len(EMOJI_RE.findall(compact))
    if emoji_chars >= 8 and emoji_chars >= max(2, jp_chars // 8):
        return "emoji_noise"
    if (
        language not in {"ko", "korean"}
        and len(compact) >= 40
        and jp_chars < max(8, len(compact) * 0.25)
    ):
        return "low_japanese_ratio"
    if (
        language not in {"ko", "korean"}
        and jp_chars >= 30
        and (
            (
                foreign_noise_chars >= 2
                and foreign_words >= 5
            )
            or (
                len(compact) >= 120
                and foreign_words >= 5
                and foreign_word_chars >= max(24, int(jp_chars * 0.25))
            )
        )
    ):
        return "mixed_foreign_noise"
    if _repeated_clause_count(text) >= 4:
        return "repeated_clause"
    if len(compact) >= 24 and (len(set(compact)) <= 3 or _most_common_char_ratio(compact) >= 0.72):
        return "repeated_character"
    if re.search(r"(.{2,16})\1{6,}", compact):
        return "repeated_phrase"
    confidence = float(transcription.get("confidence") or 0.0)
    target_chars = hangul_chars if language in {"ko", "korean"} else jp_chars
    if confidence < 0.2 and target_chars < 30:
        return "low_confidence"
    return ""


def _transcription_has_any_output(transcription: dict) -> bool:
    """Treat generated text or segment objects as output, regardless of quality."""
    if str(transcription.get("text") or "").strip():
        return True
    segments = transcription.get("segments")
    return isinstance(segments, (list, tuple)) and bool(segments)


def _nonnegative_timing_seconds(value: object) -> float:
    try:
        seconds = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return seconds if math.isfinite(seconds) and seconds >= 0 else 0.0


def _config_with_language(config: dict, language: str) -> dict:
    updated = deepcopy(config)
    updated.setdefault("asr", {})["language"] = language
    return updated


def _transcribe_with_quality_retry(
    video: Path,
    input_path: str,
    spec: dict,
    config: dict,
    device: str,
    logger,
) -> tuple[dict, str, dict]:
    retry_started_at = time.monotonic()
    transcription = _transcribe_with_spec(input_path, spec, config=config, device=device)
    attempted_inference_seconds = _nonnegative_timing_seconds(
        transcription.get("attempted_inference_seconds", transcription.get("inference_seconds"))
    )
    model_load_seconds = _nonnegative_timing_seconds(transcription.get("model_load_seconds"))
    startup_seconds = _nonnegative_timing_seconds(transcription.get("startup_seconds"))
    initial_elapsed_sec = time.monotonic() - retry_started_at
    reason = _low_quality_transcription_reason(transcription)
    retry_info = {
        "rerun_reason": reason,
        "rerun_used": False,
        "rerun_input_path": "",
        "rerun_model": "",
        "rerun_language": "",
        "model_output_present": _transcription_has_any_output(transcription),
        "retry_suppressed_reason": "",
    }
    if not reason:
        return transcription, input_path, retry_info

    if retry_info["model_output_present"]:
        retry_info["retry_suppressed_reason"] = "model_output_present"
        logger.warning(
            "quality heuristic marked %s with %s.%s as %s, but model output exists; retaining it without retry",
            video.name,
            spec["engine"],
            spec["model_size"],
            reason,
        )
        return transcription, input_path, retry_info

    songfind_cfg = config.get("songfind", {})
    # A retry is reserved for a truly empty model response. One alternate
    # language attempt is enough; quality labels never schedule more decoding.
    max_retry_attempts = min(1, max(0, int(songfind_cfg.get("quality_retry_max_attempts", 1))))
    retry_time_budget_sec = max(0.0, float(songfind_cfg.get("quality_retry_time_budget_sec", 120)))
    if max_retry_attempts <= 0:
        logger.warning(
            "low quality transcription for %s with %s.%s: %s; retry skipped by quality_retry_max_attempts=0",
            video.name,
            spec["engine"],
            spec["model_size"],
            reason,
        )
        return transcription, input_path, retry_info
    if retry_time_budget_sec > 0 and initial_elapsed_sec >= retry_time_budget_sec:
        logger.warning(
            "low quality transcription for %s with %s.%s: %s; retry skipped because first pass took %.1fs >= %.1fs",
            video.name,
            spec["engine"],
            spec["model_size"],
            reason,
            initial_elapsed_sec,
            retry_time_budget_sec,
        )
        return transcription, input_path, retry_info

    best = transcription
    best_input_path = input_path
    best_score = _transcription_quality_score(transcription)
    original_path = input_path if Path(input_path).suffix.lower() in AUDIO_INPUT_EXTS else str(video.resolve())
    current_language = str(config.get("asr", {}).get("language", "ja")).lower()
    retry_variants: list[tuple[str, dict, dict]] = []
    # Never substitute a different model based on a quality heuristic. A truly
    # empty response may receive one same-model language retry below.
    auto_config = _config_with_language(config, "auto")
    if current_language != "auto":
        retry_variants.append((original_path, auto_config, spec))
    else:
        retry_variants.append(
            (original_path, _config_with_language(config, "ja"), spec)
        )

    tried: set[tuple[str, str, str, str]] = {
        (
            str(Path(input_path).resolve()),
            current_language,
            spec["engine"],
            spec["model_size"],
        )
    }
    retry_attempts = 0
    best_spec = spec
    for retry_path, retry_config, retry_spec in retry_variants:
        if retry_attempts >= max_retry_attempts:
            break
        if retry_time_budget_sec > 0 and time.monotonic() - retry_started_at >= retry_time_budget_sec:
            logger.warning(
                "low quality retry budget exhausted for %s with %s.%s after %.1fs",
                video.name,
                spec["engine"],
                spec["model_size"],
                time.monotonic() - retry_started_at,
            )
            break
        retry_language = str(retry_config.get("asr", {}).get("language", "ja")).lower()
        key = (
            str(Path(retry_path).resolve()),
            retry_language,
            retry_spec["engine"],
            retry_spec["model_size"],
        )
        if key in tried:
            continue
        tried.add(key)
        retry_attempts += 1
        logger.warning(
            "low quality transcription for %s with %s.%s: %s; retrying model=%s.%s input=%s language=%s",
            video.name,
            spec["engine"],
            spec["model_size"],
            reason,
            retry_spec["engine"],
            retry_spec["model_size"],
            retry_path,
            retry_language,
        )
        retry = _transcribe_with_spec(
            retry_path,
            retry_spec,
            config=retry_config,
            device=device,
        )
        attempted_inference_seconds += _nonnegative_timing_seconds(
            retry.get("attempted_inference_seconds", retry.get("inference_seconds"))
        )
        model_load_seconds += _nonnegative_timing_seconds(retry.get("model_load_seconds"))
        startup_seconds += _nonnegative_timing_seconds(retry.get("startup_seconds"))
        retry_score = _transcription_quality_score(retry)
        if retry_score > best_score:
            best = retry
            best_input_path = retry_path
            best_score = retry_score
            best_spec = retry_spec

    best["attempted_inference_seconds"] = round(attempted_inference_seconds, 4)
    best["model_load_seconds"] = round(model_load_seconds, 4)
    best["startup_seconds"] = round(startup_seconds, 4)
    if best is not transcription:
        retry_info.update(
            {
                "rerun_used": True,
                "rerun_input_path": best_input_path,
                "rerun_model": (
                    f"{best_spec['engine']}.{best_spec['model_size']}"
                ),
                "rerun_language": str(best.get("language") or "").lower(),
            }
        )
    return best, best_input_path, retry_info


def _fallback_prompt_item(file_name: str, reason: str) -> dict:
    message = f"转写{reason}：请结合截图/OCR证据或单独重跑该文件。"
    return {
        "file_name": file_name,
        "models": [
            {
                "engine": "fallback",
                "model_size": reason,
                "text": message,
                "confidence": 0.0,
            }
        ],
        "segments": [message],
    }


def _fallback_chunk_summary(file_name: str, reason: str) -> dict:
    return {
        "files": 1,
        "models": [],
        "output_root": "",
        "primary_model": "",
        "merged_txt": "",
        "summary_csv": "",
        "summary_json": "",
        "web_search_prompt": "",
        "web_search_prompt_files": [],
        "screenshot_manifest_json": "",
        "screenshot_manifest_txt": "",
        "num_workers": 0,
        "prompt_items": [_fallback_prompt_item(file_name, reason)],
    }


def _terminate_process_tree(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return
    process.terminate()


def _cache_key_for_video(video: Path) -> str:
    digest = hashlib.sha1(str(video.resolve()).encode("utf-8")).hexdigest()[:10]
    return f"{_slug(video.stem)}_{digest}"


def _prepare_transcription_input(video: Path, config: dict, cache_root: Path, logger) -> tuple[str, dict]:
    prep_info: dict[str, str | bool] = {"used_separation": False}
    if not config.get("separation", {}).get("enabled", False):
        return str(video.resolve()), prep_info

    work_root = ensure_dir(cache_root / _cache_key_for_video(video))
    if video.suffix.lower() in AUDIO_INPUT_EXTS:
        audio_path = video
        prep_info["input_is_audio"] = True
    else:
        audio_path = work_root / f"{video.stem}.wav"
        if not audio_path.exists():
            logger.info("extracting audio for %s", video.name)
            extract_audio(
                str(video),
                str(audio_path),
                sr=config["audio"]["sample_rate"],
                mono=config["audio"].get("mono", True),
            )
    vocals_path = separate_vocals(
        str(audio_path),
        str(work_root / "separation"),
        model=config["separation"].get("model", "htdemucs"),
    )
    prep_info.update(
        {
            "used_separation": True,
            "audio_path": str(audio_path.resolve()),
            "vocals_path": vocals_path,
        }
    )
    return vocals_path, prep_info


def _capture_screenshots(video: Path, config: dict, screenshot_root: Path, logger) -> list[str]:
    shot_cfg = config.get("screenshots", {})
    if not shot_cfg.get("enabled", False):
        return []
    try:
        return extract_video_screenshots(
            str(video),
            screenshot_root / video.stem,
            interval_sec=int(shot_cfg.get("interval_sec", 40)),
            max_samples=int(shot_cfg.get("max_samples", 12)),
        )
    except Exception as exc:
        logger.warning("screenshot extraction failed for %s: %s", video.name, exc)
        return []


def _process_video_for_compare(
    file_path: str,
    specs: list[dict],
    config: dict,
    device: str,
    primary_label: str,
    prep_cache_root: Path,
    screenshot_root: Path,
    srt_root: Path,
    logger,
) -> dict:
    video = Path(file_path)
    file_result = {"file_path": str(video.resolve()), "models": []}
    primary_written = False
    merged_lines = [f"===== {video.name} ====="]
    screenshot_paths = (
        []
        if video.suffix.lower() in AUDIO_INPUT_EXTS
        else _capture_screenshots(video, config, screenshot_root, logger)
    )
    file_result["screenshots"] = screenshot_paths
    input_path, prep_info = _prepare_transcription_input(video, config, prep_cache_root, logger)
    file_result["prep"] = prep_info
    for spec in specs:
        label = f"{spec['engine']}.{spec['model_size']}"
        slug = _slug(label)
        logger.info("transcribing %s with %s", video.name, label)
        transcription: dict = {}
        actual_input_path = input_path
        retry_info = {
            "rerun_reason": "",
            "rerun_used": False,
            "rerun_input_path": "",
            "rerun_model": "",
            "rerun_language": "",
            "model_output_present": False,
            "retry_suppressed_reason": "",
        }
        try:
            transcription, actual_input_path, retry_info = _transcribe_with_quality_retry(
                video,
                input_path,
                spec,
                config=config,
                device=device,
                logger=logger,
            )
            norm = normalize_ja_lyrics(transcription.get("text", ""))
            model_segments = ensure_segments_for_srt(transcription, actual_input_path)
            srt_path = ""
            if label == primary_label and model_segments:
                srt_target = srt_root / f"{video.stem}.{slug}.srt"
                write_srt(srt_target, model_segments)
                srt_path = str(srt_target.resolve())
                primary_written = True
            merged_lines.append(f"[{label}]")
            merged_lines.append(norm["raw"])
            merged_lines.append("")
            row = {
                "file_path": str(video.resolve()),
                "engine": transcription.get("engine", spec["engine"]),
                "model_size": transcription.get("model_size", spec["model_size"]),
                "model_revision": transcription.get("model_revision", ""),
                "timestamp_method": transcription.get(
                    "timestamp_method",
                    "model_native_segments" if transcription.get("segments") else "synthetic_full_clip_cue",
                ),
                "device": transcription.get("device", device),
                "confidence": transcription.get("confidence", 0.0),
                "inference_seconds": _nonnegative_timing_seconds(transcription.get("inference_seconds")),
                "attempted_inference_seconds": _nonnegative_timing_seconds(
                    transcription.get("attempted_inference_seconds", transcription.get("inference_seconds"))
                ),
                "model_load_seconds": _nonnegative_timing_seconds(transcription.get("model_load_seconds")),
                "startup_seconds": _nonnegative_timing_seconds(transcription.get("startup_seconds")),
                "segments": len(transcription.get("segments", [])),
                "srt_path": srt_path,
                "input_path": actual_input_path,
                "used_separation": prep_info.get("used_separation", False),
                "screenshot_count": len(screenshot_paths),
                "rerun_reason": retry_info["rerun_reason"],
                "rerun_used": retry_info["rerun_used"],
                "rerun_input_path": retry_info["rerun_input_path"],
                "rerun_model": retry_info["rerun_model"],
                "rerun_language": retry_info["rerun_language"],
                "model_output_present": retry_info["model_output_present"],
                "retry_suppressed_reason": retry_info["retry_suppressed_reason"],
                "error": "",
            }
            file_result["models"].append({**row, "text": norm["raw"], "kana": norm["kana"]})
        except Exception as exc:
            logger.error("transcribing %s with %s failed: %s", video.name, label, exc)
            raw_text = str(transcription.get("text") or "")
            try:
                norm = normalize_ja_lyrics(raw_text)
                retained_text = norm["raw"]
                retained_kana = norm["kana"]
            except Exception as normalize_exc:
                logger.warning(
                    "normalization failed for %s with %s; keeping raw model text: %s",
                    video.name,
                    label,
                    normalize_exc,
                )
                retained_text = raw_text
                retained_kana = ""
            retained_segments = transcription.get("segments") or []
            retained_srt_path = ""
            if label == primary_label and retained_segments:
                try:
                    srt_target = srt_root / f"{video.stem}.{slug}.srt"
                    write_srt(srt_target, retained_segments)
                    retained_srt_path = str(srt_target.resolve())
                    primary_written = True
                except Exception as srt_exc:
                    logger.warning(
                        "could not persist timestamped output for %s with %s: %s",
                        video.name,
                        label,
                        srt_exc,
                    )
            merged_lines.append(f"[{label}]")
            if retained_text:
                merged_lines.append(retained_text)
            merged_lines.append(f"ERROR: {exc}")
            merged_lines.append("")
            row = {
                "file_path": str(video.resolve()),
                "engine": transcription.get("engine", spec["engine"]),
                "model_size": transcription.get("model_size", spec["model_size"]),
                "model_revision": transcription.get("model_revision", ""),
                "timestamp_method": transcription.get(
                    "timestamp_method",
                    "model_native_segments" if retained_segments else "synthetic_full_clip_cue",
                ),
                "device": transcription.get("device", device),
                "confidence": transcription.get("confidence", 0.0),
                "inference_seconds": _nonnegative_timing_seconds(transcription.get("inference_seconds")),
                "attempted_inference_seconds": _nonnegative_timing_seconds(
                    transcription.get("attempted_inference_seconds", transcription.get("inference_seconds"))
                ),
                "model_load_seconds": _nonnegative_timing_seconds(transcription.get("model_load_seconds")),
                "startup_seconds": _nonnegative_timing_seconds(transcription.get("startup_seconds")),
                "segments": len(retained_segments),
                "srt_path": retained_srt_path,
                "input_path": actual_input_path,
                "used_separation": prep_info.get("used_separation", False),
                "screenshot_count": len(screenshot_paths),
                "rerun_reason": retry_info["rerun_reason"],
                "rerun_used": retry_info["rerun_used"],
                "rerun_input_path": retry_info["rerun_input_path"],
                "rerun_model": retry_info["rerun_model"],
                "rerun_language": retry_info["rerun_language"],
                "model_output_present": _transcription_has_any_output(transcription),
                "retry_suppressed_reason": retry_info["retry_suppressed_reason"],
                "error": str(exc),
            }
            file_result["models"].append({**row, "text": retained_text, "kana": retained_kana})
    if not primary_written:
        logger.warning("primary model %s produced no subtitle output for %s", primary_label, video.name)
    prompt_segments = build_search_segments_from_models(file_result["models"], max_segments=5)
    return {
        "file_result": file_result,
        "summary_rows": [
            {
                "file_path": model["file_path"],
                "engine": model["engine"],
                "model_size": model["model_size"],
                "model_revision": model.get("model_revision", ""),
                "timestamp_method": model.get("timestamp_method", ""),
                "device": model["device"],
                "confidence": model["confidence"],
                "inference_seconds": model.get("inference_seconds", 0.0),
                "attempted_inference_seconds": model.get("attempted_inference_seconds", 0.0),
                "model_load_seconds": model.get("model_load_seconds", 0.0),
                "startup_seconds": model.get("startup_seconds", 0.0),
                "segments": model["segments"],
                "srt_path": model["srt_path"],
                "input_path": model["input_path"],
                "used_separation": model["used_separation"],
                "screenshot_count": model["screenshot_count"],
                "rerun_reason": model["rerun_reason"],
                "rerun_used": model["rerun_used"],
                "rerun_input_path": model["rerun_input_path"],
                "rerun_model": model["rerun_model"],
                "rerun_language": model["rerun_language"],
                "model_output_present": model["model_output_present"],
                "retry_suppressed_reason": model["retry_suppressed_reason"],
                "error": model["error"],
            }
            for model in file_result["models"]
        ],
        "merged_lines": merged_lines,
        "prompt_item": {
            "file_name": video.name,
            "models": file_result["models"],
            "segments": prompt_segments,
        },
    }


def _cleanup_prompt_outputs(output_root: Path) -> None:
    backup_root = output_root / BACKUP_DIR_NAME / time.strftime("%Y%m%d_%H%M%S")
    for stale in output_root.glob("web_search_prompt_part*.txt"):
        _backup_existing_file(stale, backup_root=backup_root, reason="cleanup")
        stale.unlink(missing_ok=True)
    for stale in output_root.glob("网页搜歌提示词_第*组.txt"):
        _backup_existing_file(stale, backup_root=backup_root, reason="cleanup")
        stale.unlink(missing_ok=True)
    for stale in output_root.glob("Codex搜歌任务_第*组.md"):
        _backup_existing_file(stale, backup_root=backup_root, reason="cleanup")
        stale.unlink(missing_ok=True)
    for stale_name in [
        "web_search_prompt_index.txt",
        "web_search_prompt.txt",
        TXT_PROMPT_INDEX,
        TXT_PROMPT_MAIN,
        MD_CODEX_PROMPT_INDEX,
        MD_CODEX_PROMPT_MAIN,
    ]:
        stale = output_root / stale_name
        _backup_existing_file(stale, backup_root=backup_root, reason="cleanup")
        stale.unlink(missing_ok=True)


def _balanced_chunk_sizes(total_items: int, part_count: int) -> list[int]:
    part_count = min(max(1, part_count), total_items)
    base = total_items // part_count
    remainder = total_items % part_count
    return [base + (1 if idx < remainder else 0) for idx in range(part_count)]


def _build_prompt_chunk_sizes(total_items: int, split_threshold: int, target_items_per_group: int) -> list[int]:
    if total_items <= 0:
        return []
    if total_items <= max(1, split_threshold):
        return [total_items]
    target = max(1, target_items_per_group)
    part_count = max(1, math.ceil(total_items / target))
    return _balanced_chunk_sizes(total_items, part_count)


def _build_parallel_prompt_chunk_sizes(
    total_items: int,
    split_threshold: int,
    target_items_per_group: int,
    max_parallel_windows: int,
) -> list[int]:
    return _build_prompt_chunk_sizes(total_items, split_threshold, target_items_per_group)


def _write_prompt_outputs(
    output_root: Path,
    web_prompt_items: list[dict],
    split_threshold: int,
    target_items_per_group: int,
    start_index: int = 1,
    part_number: int = 1,
    total_parts: int = 1,
    force_single_prompt: bool = False,
    prompt_file_name: str = TXT_PROMPT_MAIN,
    prompt_numbered_output: bool = True,
    write_codex_prompts: bool = True,
) -> tuple[str, list[str], str, list[str]]:
    _cleanup_prompt_outputs(output_root)
    codex_prompt_file_name = (
        MD_CODEX_PROMPT_MAIN if prompt_file_name == TXT_PROMPT_MAIN else f"{Path(prompt_file_name).stem}.md"
    )
    if force_single_prompt:
        prompt_path = _write_text_safely(
            output_root / prompt_file_name,
            build_web_prompt(
                web_prompt_items,
                start_index=start_index,
                part_number=part_number,
                total_parts=total_parts,
                numbered_output=prompt_numbered_output,
            ),
            backup_existing=True,
        )
        codex_prompt_path = None
        if write_codex_prompts:
            codex_prompt_path = _write_text_safely(
                output_root / codex_prompt_file_name,
                build_codex_prompt(
                    web_prompt_items,
                    start_index=start_index,
                    part_number=part_number,
                    total_parts=total_parts,
                    numbered_output=prompt_numbered_output,
                ),
                backup_existing=True,
            )
        return (
            str(prompt_path.resolve()),
            [str(prompt_path.resolve())],
            str(codex_prompt_path.resolve()) if codex_prompt_path else "",
            [str(codex_prompt_path.resolve())] if codex_prompt_path else [],
        )

    chunk_sizes = _build_prompt_chunk_sizes(
        total_items=len(web_prompt_items),
        split_threshold=split_threshold,
        target_items_per_group=target_items_per_group,
    )
    if len(chunk_sizes) <= 1:
        prompt_path = _write_text_safely(
            output_root / TXT_PROMPT_MAIN,
            build_web_prompt(
                web_prompt_items,
                start_index=start_index,
                part_number=part_number,
                total_parts=total_parts,
                numbered_output=prompt_numbered_output,
            ),
            backup_existing=True,
        )
        codex_prompt_path = None
        if write_codex_prompts:
            codex_prompt_path = _write_text_safely(
                output_root / MD_CODEX_PROMPT_MAIN,
                build_codex_prompt(
                    web_prompt_items,
                    start_index=start_index,
                    part_number=part_number,
                    total_parts=total_parts,
                    numbered_output=prompt_numbered_output,
                ),
                backup_existing=True,
            )
        return (
            str(prompt_path.resolve()),
            [str(prompt_path.resolve())],
            str(codex_prompt_path.resolve()) if codex_prompt_path else "",
            [str(codex_prompt_path.resolve())] if codex_prompt_path else [],
        )

    total_parts = len(chunk_sizes)
    prompt_paths: list[str] = []
    codex_prompt_paths: list[str] = []
    index_lines = [
        "Prompt parts",
        "",
        f"total_files={len(web_prompt_items)}",
        f"split_threshold={split_threshold}",
        f"target_items_per_group={target_items_per_group}",
        f"parts={total_parts}",
        f"chunk_sizes={','.join(str(size) for size in chunk_sizes)}",
        "",
    ]
    md_index_lines = [
        "# Codex 搜歌任务索引",
        "",
        f"- total_files: {len(web_prompt_items)}",
        f"- parts: {total_parts}",
        f"- chunk_sizes: {','.join(str(size) for size in chunk_sizes)}",
        "",
        "## 分组",
        "",
    ]
    start = 0
    for part_idx, size in enumerate(chunk_sizes):
        chunk = web_prompt_items[start : start + size]
        start_index = start + 1
        end_index = start + len(chunk)
        path = _write_text_safely(
            output_root / f"网页搜歌提示词_第{part_idx + 1:02d}组.txt",
            build_web_prompt(
                chunk,
                start_index=start_index,
                part_number=part_idx + 1,
                total_parts=total_parts,
                numbered_output=prompt_numbered_output,
            ),
            backup_existing=True,
        )
        resolved = str(path.resolve())
        prompt_paths.append(resolved)
        codex_resolved = ""
        if write_codex_prompts:
            codex_path = _write_text_safely(
                output_root / f"Codex搜歌任务_第{part_idx + 1:02d}组.md",
                build_codex_prompt(
                    chunk,
                    start_index=start_index,
                    part_number=part_idx + 1,
                    total_parts=total_parts,
                    numbered_output=prompt_numbered_output,
                ),
                backup_existing=True,
            )
            codex_resolved = str(codex_path.resolve())
            codex_prompt_paths.append(codex_resolved)
        index_lines.extend(
            [
                f"part {part_idx + 1:02d}: items {start_index:02d}-{end_index:02d}",
                resolved,
                "",
            ]
        )
        md_index_lines.extend(
            [
                f"- 第 {part_idx + 1:02d} 组：{start_index:02d}-{end_index:02d}",
                f"  - Web TXT: `{resolved}`",
                f"  - Codex MD: `{codex_resolved}`",
            ]
        )
        start = end_index
    index_text = "\n".join(index_lines).rstrip() + "\n"
    index_path = _write_text_safely(output_root / TXT_PROMPT_MAIN, index_text, backup_existing=True)
    _write_text_safely(output_root / TXT_PROMPT_INDEX, index_text, backup_existing=True)
    md_index_path = None
    if write_codex_prompts:
        md_index_text = "\n".join(md_index_lines).rstrip() + "\n"
        md_index_path = _write_text_safely(output_root / MD_CODEX_PROMPT_MAIN, md_index_text, backup_existing=True)
        _write_text_safely(output_root / MD_CODEX_PROMPT_INDEX, md_index_text, backup_existing=True)
    return str(index_path.resolve()), prompt_paths, str(md_index_path.resolve()) if md_index_path else "", codex_prompt_paths


def _write_compare_outputs(
    output_root: Path,
    ordered_outputs: list[dict | None],
    primary_label: str,
    split_threshold: int,
    target_items_per_group: int,
    export_transcription_summary: bool,
    export_screenshot_manifest_json: bool,
    prompt_start_index: int = 1,
    prompt_part_number: int = 1,
    prompt_total_parts: int = 1,
    force_single_prompt: bool = False,
    prompt_file_name: str = TXT_PROMPT_MAIN,
    prompt_numbered_output: bool = True,
    write_codex_prompts: bool = True,
) -> dict[str, str | list[str]]:
    merged_lines: list[str] = []
    summary_rows = []
    results = []
    web_prompt_items = []
    screenshot_manifest = []
    for output in ordered_outputs:
        if not output:
            continue
        merged_lines.extend(output["merged_lines"])
        summary_rows.extend(output["summary_rows"])
        results.append(output["file_result"])
        web_prompt_items.append(output["prompt_item"])
        screenshot_manifest.append(
            {
                "file_path": output["file_result"]["file_path"],
                "screenshots": output["file_result"].get("screenshots", []),
            }
        )

    # Remove legacy English names to keep output directory clean.
    for stale_name in ["merged_lyrics.txt", "screenshot_manifest.txt"]:
        (output_root / stale_name).unlink(missing_ok=True)

    merged_txt = write_text(output_root / TXT_MERGED_LYRICS, "\n".join(merged_lines).strip() + "\n")
    summary_csv_path = ""
    summary_json_path = ""
    if export_transcription_summary:
        csv_path = output_root / "transcription_summary.csv"
        with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(
                fh,
                fieldnames=[
                    "file_path",
                    "engine",
                    "model_size",
                    "model_revision",
                    "timestamp_method",
                    "device",
                    "confidence",
                    "segments",
                    "srt_path",
                    "input_path",
                    "used_separation",
                    "screenshot_count",
                    "rerun_reason",
                    "rerun_used",
                    "rerun_input_path",
                    "rerun_model",
                    "rerun_language",
                    "model_output_present",
                    "retry_suppressed_reason",
                    "error",
                ],
            )
            writer.writeheader()
            writer.writerows(summary_rows)
        summary_csv_path = str(csv_path.resolve())
        summary_json_path = str(write_json(output_root / "transcription_summary.json", results).resolve())
    else:
        (output_root / "transcription_summary.csv").unlink(missing_ok=True)
        (output_root / "transcription_summary.json").unlink(missing_ok=True)

    screenshot_json_path = ""
    if export_screenshot_manifest_json:
        screenshot_json_path = str(write_json(output_root / "screenshot_manifest.json", screenshot_manifest).resolve())
    else:
        (output_root / "screenshot_manifest.json").unlink(missing_ok=True)

    screenshot_lines = []
    for item in screenshot_manifest:
        screenshot_lines.append(item["file_path"])
        if item["screenshots"]:
            screenshot_lines.extend(item["screenshots"])
        else:
            screenshot_lines.append("(no screenshots)")
        screenshot_lines.append("")
    screenshot_txt = write_text(output_root / TXT_SCREENSHOT_MANIFEST, "\n".join(screenshot_lines).rstrip() + "\n")
    web_prompt_txt, prompt_files, codex_prompt_md, codex_prompt_files = _write_prompt_outputs(
        output_root,
        web_prompt_items,
        split_threshold=split_threshold,
        target_items_per_group=target_items_per_group,
        start_index=prompt_start_index,
        part_number=prompt_part_number,
        total_parts=prompt_total_parts,
        force_single_prompt=force_single_prompt,
        prompt_file_name=prompt_file_name,
        prompt_numbered_output=prompt_numbered_output,
        write_codex_prompts=write_codex_prompts,
    )
    return {
        "merged_txt": str(merged_txt.resolve()),
        "summary_csv": summary_csv_path,
        "summary_json": summary_json_path,
        "screenshot_manifest_json": screenshot_json_path,
        "screenshot_manifest_txt": str(screenshot_txt.resolve()),
        "web_search_prompt": web_prompt_txt,
        "web_search_prompt_files": prompt_files,
        "codex_prompt": codex_prompt_md,
        "codex_prompt_files": codex_prompt_files,
    }


def build_existing_srt_prompt_summary(
    root_dir: str,
    recursive: bool = False,
    config_path: str | None = None,
    config_overrides: dict | None = None,
    primary_model: str | None = None,
    prompt_numbered_output: bool = True,
    files_override: list[str] | None = None,
) -> dict:
    config = override_config(load_config(config_path), config_overrides)
    files = list(files_override) if files_override is not None else scan_videos(root_dir, recursive=recursive, exts=config["batch"]["exts"])
    specs = parse_model_specs(None)
    output_root = ensure_dir(Path(root_dir) / "_lyrics_compare")
    srt_root = ensure_dir(output_root / "srt")
    songfind_cfg = config.get("songfind", {})
    prompt_target_items = max(
        1,
        int(
            songfind_cfg.get(
                "prompt_target_items",
                songfind_cfg.get("prompt_max_items", songfind_cfg.get("prompt_group_size", 10)),
            )
        ),
    )
    prompt_split_threshold = max(
        1,
        int(songfind_cfg.get("prompt_split_threshold", min(20, prompt_target_items * 2))),
    )
    primary_label = primary_model or f"{specs[0]['engine']}.{specs[0]['model_size']}"
    existing_srt_indices = _usable_srt_indices(files, srt_root, primary_label)
    present_srt_indices = _existing_srt_indices(files, srt_root, primary_label)
    evidence_srt_indices = _evidence_srt_indices(files, srt_root, primary_label)
    if not evidence_srt_indices:
        return {
            "root_dir": str(Path(root_dir).resolve()),
            "files": len(files),
            "existing_srt_prefill_count": 0,
            "resume_start_index": 1 if not present_srt_indices else len(files),
            "asr_prompt_status": (
                f"ASR 未完成：未发现可回填的已有 SRT；将转写 {len(files):02d}/{len(files):02d}。"
                if files and not present_srt_indices
                else f"ASR 完成但低质量：已发现 SRT {len(present_srt_indices):02d}/{len(files):02d}，可用搜索片段 00/{len(files):02d}。"
                if files
                else "ASR 未完成：未发现本地视频文件。"
            ),
            "web_search_prompt": "",
            "web_search_prompt_files": [],
            "codex_prompt": "",
            "codex_prompt_files": [],
        }
    outputs_by_index = _existing_srt_outputs_for_indices(files, srt_root, primary_label, evidence_srt_indices)
    outputs = [output for _idx, output in sorted(outputs_by_index.items())]
    reusable_prompt_files = _reusable_existing_web_prompt_files(
        output_root,
        files,
        evidence_srt_indices,
    )
    if reusable_prompt_files:
        paths = _reused_compare_output_paths(output_root, reusable_prompt_files)
    else:
        paths = _write_compare_outputs(
            output_root,
            outputs,
            primary_label,
            split_threshold=prompt_split_threshold,
            target_items_per_group=prompt_target_items,
            export_transcription_summary=False,
            export_screenshot_manifest_json=False,
            prompt_numbered_output=prompt_numbered_output,
            write_codex_prompts=False,
        )
    summary = {
        "root_dir": str(Path(root_dir).resolve()),
        "files": len(files),
        "existing_srt_prefill_count": len(evidence_srt_indices),
        "resume_start_index": min(
            next((idx for idx in range(len(files)) if idx not in evidence_srt_indices), len(files)) + 1,
            len(files),
        ),
        "existing_prompt_reused": bool(reusable_prompt_files),
        **paths,
    }
    missing_evidence_count = len(files) - len(evidence_srt_indices)
    low_quality_count = len(evidence_srt_indices) - len(existing_srt_indices)
    if missing_evidence_count > 0:
        summary["asr_prompt_status"] = (
            f"ASR 未完成：已回填有正文 SRT {len(evidence_srt_indices):02d}/{len(files):02d}；"
            f"仍缺 {missing_evidence_count:02d} 个有正文 SRT，其中低质量失败证据 {low_quality_count:02d} 个。"
        )
    elif low_quality_count > 0:
        summary["asr_prompt_status"] = (
            f"{TERMINAL_LOW_QUALITY_STATUS}：已回填 SRT {len(evidence_srt_indices):02d}/{len(files):02d}；"
            f"质量通过 {len(existing_srt_indices):02d}/{len(files):02d}，"
            f"低质量失败证据 {low_quality_count:02d}/{len(files):02d}。"
            "失败正文保留有限重试后的最佳结果，只作弱证据，不冒充质量通过。"
        )
    return summary


def batch_transcribe_compare(
    root_dir: str,
    recursive: bool = True,
    model_specs: list[dict] | None = None,
    device: str = "cpu",
    config_path: str | None = None,
    config_overrides: dict | None = None,
    primary_model: str | None = None,
    num_workers: int | None = None,
    files_override: list[str] | None = None,
    output_root_override: str | Path | None = None,
    artifact_root_override: str | Path | None = None,
    prompt_start_index: int = 1,
    prompt_part_number: int = 1,
    prompt_total_parts: int = 1,
    force_single_prompt: bool = False,
    prompt_file_name: str = TXT_PROMPT_MAIN,
    prompt_numbered_output: bool = True,
    write_codex_prompts: bool = True,
    include_prompt_items: bool = False,
    progress_callback=None,
    progress_context: dict | None = None,
) -> dict:
    config = override_config(load_config(config_path), config_overrides)
    files = list(files_override) if files_override is not None else scan_videos(root_dir, recursive=recursive, exts=config["batch"]["exts"])
    logger = setup_logger(Path(config["paths"]["output_root"]) / "music_id_local.log")
    specs = model_specs or parse_model_specs(None)
    output_root = ensure_dir(Path(output_root_override) if output_root_override else Path(root_dir) / "_lyrics_compare")
    artifact_root = ensure_dir(Path(artifact_root_override) if artifact_root_override else output_root)
    prep_cache_root = ensure_dir(artifact_root / "_cache")
    screenshot_root = ensure_dir(artifact_root / "screenshots")
    srt_root = ensure_dir(artifact_root / "srt")
    songfind_cfg = config.get("songfind", {})
    prompt_target_items = max(
        1,
        int(
            songfind_cfg.get(
                "prompt_target_items",
                songfind_cfg.get("prompt_max_items", songfind_cfg.get("prompt_group_size", 10)),
            )
        ),
    )
    prompt_split_threshold = max(
        1,
        int(songfind_cfg.get("prompt_split_threshold", min(20, prompt_target_items * 2))),
    )
    export_transcription_summary = _as_bool(songfind_cfg.get("export_transcription_summary"), default=False)
    export_screenshot_manifest_json = _as_bool(songfind_cfg.get("export_screenshot_manifest_json"), default=False)
    worker_count = max(1, int(num_workers or config.get("batch", {}).get("num_workers", 1)))
    primary_label = primary_model or f"{specs[0]['engine']}.{specs[0]['model_size']}"
    original_file_count = len(files)
    existing_srt_indices = _evidence_srt_indices(files, srt_root, primary_label)
    existing_srt_outputs = _existing_srt_outputs_for_indices(files, srt_root, primary_label, existing_srt_indices)
    jobs_to_run = [(idx, file_path) for idx, file_path in enumerate(files) if idx not in existing_srt_indices]
    if existing_srt_indices:
        logger.info(
            "batch compare existing SRT evidence: %s/%s files; pending=%s",
            len(existing_srt_indices),
            original_file_count,
            len(jobs_to_run),
        )
    ordered_outputs: list[dict | None] = [None] * len(files)
    for idx, output in existing_srt_outputs.items():
        ordered_outputs[idx] = output
    logger.info(
        "batch compare start: files=%s original_files=%s existing_srt=%s workers=%s separation=%s",
        len(jobs_to_run),
        original_file_count,
        len(existing_srt_indices),
        worker_count,
        config.get("separation", {}).get("enabled", False),
    )

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        future_map = {
            executor.submit(
                _process_video_for_compare,
                file_path,
                specs,
                config,
                device,
                primary_label,
                prep_cache_root,
                screenshot_root,
                srt_root,
                logger,
            ): idx
            for idx, file_path in jobs_to_run
        }
        for future in as_completed(future_map):
            idx = future_map[future]
            try:
                ordered_outputs[idx] = future.result()
            except Exception as exc:  # noqa: BLE001 - keep batch output moving on one bad ASR item.
                file_name = Path(files[idx]).name if idx < len(files) else f"item_{idx + 1}"
                logger.exception("batch compare failed for %s; using fallback prompt item", file_name)
                fallback = _fallback_prompt_item(file_name, f"失败：{type(exc).__name__}: {exc}")
                ordered_outputs[idx] = {
                    "file_result": {
                        "file_path": str(Path(files[idx]).resolve()) if idx < len(files) else file_name,
                        "models": fallback["models"],
                        "screenshots": [],
                    },
                    "merged_lines": [f"===== {file_name} =====", fallback["segments"][0], ""],
                    "summary_rows": [],
                    "prompt_item": fallback,
                }
            completed = sum(1 for item in ordered_outputs if item)
            partial_paths = _write_compare_outputs(
                output_root,
                ordered_outputs,
                primary_label,
                split_threshold=prompt_split_threshold,
                target_items_per_group=prompt_target_items,
                export_transcription_summary=export_transcription_summary,
                export_screenshot_manifest_json=export_screenshot_manifest_json,
                prompt_start_index=prompt_start_index,
                prompt_part_number=prompt_part_number,
                prompt_total_parts=prompt_total_parts,
                force_single_prompt=force_single_prompt,
                prompt_file_name=prompt_file_name,
                prompt_numbered_output=prompt_numbered_output,
                write_codex_prompts=write_codex_prompts,
            )
            logger.info(
                "batch compare progress: %s/%s files written%s; prompt=%s",
                completed,
                len(files),
                _global_progress_text(progress_context, completed),
                partial_paths["web_search_prompt"],
            )
            if progress_callback:
                payload = {
                    "files": len(files),
                    "completed": completed,
                    "output_root": str(output_root.resolve()),
                    "web_search_prompt": partial_paths["web_search_prompt"],
                    "web_search_prompt_files": partial_paths["web_search_prompt_files"],
                }
                status = _asr_incomplete_status(completed, len(files))
                if status:
                    payload["asr_prompt_status"] = status
                progress_callback(payload)

    final_paths = _write_compare_outputs(
        output_root,
        ordered_outputs,
        primary_label,
        split_threshold=prompt_split_threshold,
        target_items_per_group=prompt_target_items,
        export_transcription_summary=export_transcription_summary,
        export_screenshot_manifest_json=export_screenshot_manifest_json,
        prompt_start_index=prompt_start_index,
        prompt_part_number=prompt_part_number,
        prompt_total_parts=prompt_total_parts,
        force_single_prompt=force_single_prompt,
        prompt_file_name=prompt_file_name,
        prompt_numbered_output=prompt_numbered_output,
        write_codex_prompts=write_codex_prompts,
    )
    summary = {
        "files": len(files),
        "models": specs,
        "output_root": str(output_root.resolve()),
        "primary_model": primary_label,
        "merged_txt": final_paths["merged_txt"],
        "summary_csv": final_paths["summary_csv"],
        "summary_json": final_paths["summary_json"],
        "web_search_prompt": final_paths["web_search_prompt"],
        "web_search_prompt_files": final_paths["web_search_prompt_files"],
        "codex_prompt": final_paths["codex_prompt"],
        "codex_prompt_files": final_paths["codex_prompt_files"],
        "screenshot_manifest_json": final_paths["screenshot_manifest_json"],
        "screenshot_manifest_txt": final_paths["screenshot_manifest_txt"],
        "num_workers": worker_count,
    }
    if include_prompt_items:
        summary["prompt_items"] = [output["prompt_item"] for output in ordered_outputs if output]
    return summary


def _split_by_sizes(items: list[str], chunk_sizes: list[int]) -> list[list[str]]:
    chunks: list[list[str]] = []
    start = 0
    for size in chunk_sizes:
        end = start + size
        chunks.append(items[start:end])
        start = end
    return chunks


def _read_text(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8-sig", errors="ignore")


def _remove_dir_if_safe(path: Path, expected_parent: Path) -> None:
    try:
        resolved = path.resolve()
        parent = expected_parent.resolve()
        if parent not in resolved.parents:
            return
        shutil.rmtree(resolved, ignore_errors=True)
        try:
            parent.rmdir()
        except OSError:
            pass
    except Exception:
        return


def _write_parallel_prompt_index(
    output_root: Path,
    prompt_paths: list[str],
    codex_prompt_paths: list[str],
    total_files: int,
    chunk_sizes: list[int],
) -> tuple[str, str]:
    index_lines = [
        "Prompt parts",
        "",
        f"total_files={total_files}",
        f"parts={len(prompt_paths)}",
        f"chunk_sizes={','.join(str(size) for size in chunk_sizes)}",
        "",
    ]
    md_index_lines = [
        "# Codex 搜歌任务索引",
        "",
        f"- total_files: {total_files}",
        f"- parts: {len(prompt_paths)}",
        f"- chunk_sizes: {','.join(str(size) for size in chunk_sizes)}",
        "",
        "## 分组",
        "",
    ]
    start = 1
    for idx, prompt_path in enumerate(prompt_paths, 1):
        end = start + chunk_sizes[idx - 1] - 1
        codex_prompt_path = codex_prompt_paths[idx - 1] if idx - 1 < len(codex_prompt_paths) else ""
        index_lines.extend(
            [
                f"part {idx:02d}: items {start:02d}-{end:02d}",
                prompt_path,
                "",
            ]
        )
        md_index_lines.extend(
            [
                f"- 第 {idx:02d} 组：{start:02d}-{end:02d}",
                f"  - Web TXT: `{prompt_path}`",
                f"  - Codex MD: `{codex_prompt_path}`",
            ]
        )
        start = end + 1
    index_text = "\n".join(index_lines).rstrip() + "\n"
    index_path = _write_text_safely(output_root / TXT_PROMPT_INDEX, index_text, backup_existing=True)
    if not any(codex_prompt_paths):
        return str(index_path.resolve()), ""
    md_index_text = "\n".join(md_index_lines).rstrip() + "\n"
    md_index_path = _write_text_safely(output_root / MD_CODEX_PROMPT_INDEX, md_index_text, backup_existing=True)
    return str(index_path.resolve()), str(md_index_path.resolve())


def _published_prompt_name(label: str, part_idx: int, total_parts: int, force_label: bool = False) -> str:
    if total_parts <= 1 and not force_label:
        return TXT_PROMPT_MAIN
    clean_label = re.sub(r"[^0-9A-Za-zぁ-んァ-ン一-龯ー]+", "_", label).strip("_") or "folder"
    return f"网页搜歌提示词_{clean_label}_第{part_idx:02d}组.txt"


def _published_codex_prompt_name(label: str, part_idx: int, total_parts: int, force_label: bool = False) -> str:
    if total_parts <= 1 and not force_label:
        return MD_CODEX_PROMPT_MAIN
    clean_label = re.sub(r"[^0-9A-Za-zぁ-んァ-ン一-龯ー]+", "_", label).strip("_") or "folder"
    return f"Codex搜歌任务_{clean_label}_第{part_idx:02d}组.md"


def _progress_context_value(progress_context: dict | None, key: str, default: int = 0) -> int:
    if not progress_context:
        return default
    try:
        return int(progress_context.get(key, default) or default)
    except (TypeError, ValueError):
        return default


def _global_progress_text(progress_context: dict | None, folder_completed: int) -> str:
    total_files = _progress_context_value(progress_context, "total_files", 0)
    if total_files <= 0:
        return ""
    completed_before = _progress_context_value(progress_context, "total_completed_before", 0)
    total_completed = min(total_files, completed_before + max(0, folder_completed))
    percent = total_completed * 100.0 / max(1, total_files)
    return f" total_progress={total_completed}/{total_files} ({percent:.1f}%)"


def _global_started_progress_text(progress_context: dict | None, folder_file_index: int) -> str:
    total_files = _progress_context_value(progress_context, "total_files", 0)
    if total_files <= 0:
        return ""
    completed_before = _progress_context_value(progress_context, "total_completed_before", 0)
    total_index = min(total_files, completed_before + max(1, folder_file_index))
    percent = total_index * 100.0 / max(1, total_files)
    return f" total_progress={total_index}/{total_files} ({percent:.1f}%)"


def _global_index_text(progress_context: dict | None, folder_file_index: int) -> str:
    total_files = _progress_context_value(progress_context, "total_files", 0)
    if total_files <= 0:
        return ""
    completed_before = _progress_context_value(progress_context, "total_completed_before", 0)
    total_index = min(total_files, completed_before + max(1, folder_file_index))
    return f" total_index={total_index}/{total_files}"


def _folder_progress_text(completed: int, total: int) -> str:
    percent = completed * 100.0 / max(1, total)
    return f"folder_progress={completed}/{total} ({percent:.1f}%)"


def _folder_context_text(progress_context: dict | None) -> str:
    if not progress_context:
        return ""
    video_id = str(progress_context.get("folder_video_id") or "").strip()
    folder_index = _progress_context_value(progress_context, "folder_index", 0)
    folder_count = _progress_context_value(progress_context, "folder_count", 0)
    parts: list[str] = []
    if video_id:
        parts.append(f"video={video_id}")
    if folder_index > 0 and folder_count > 0:
        parts.append(f"folder={folder_index}/{folder_count}")
    return (" " + " ".join(parts)) if parts else ""


def _short_folder_label(progress_context: dict | None, fallback: str = "") -> str:
    if not progress_context:
        return fallback
    label = str(progress_context.get("folder_label") or "").strip()
    if not label:
        return fallback
    return label if len(label) <= 72 else label[:69] + "..."


def _asr_incomplete_status(
    completed: int,
    total: int,
    *,
    failed_count: int = 0,
    failed_files: list[str] | None = None,
) -> str:
    safe_total = max(0, total)
    safe_completed = max(0, min(completed, safe_total))
    safe_failed = max(0, failed_count)
    if safe_failed:
        listed = [name for name in (failed_files or []) if name]
        detail = ""
        if listed:
            shown = "、".join(listed[:3])
            if len(listed) > 3:
                shown += f" 等 {len(listed)} 个"
            detail = f"；失败文件：{shown}"
        return (
            f"ASR 未完成：失败 {safe_failed:02d} 个；"
            f"已回填/完成 {safe_completed:02d}/{safe_total:02d}{detail}。"
        )
    if safe_total <= 0:
        return "ASR 未完成：未发现本地视频文件。"
    if safe_completed >= safe_total:
        return ""
    next_index = safe_completed + 1
    if safe_completed <= 0:
        return f"ASR 未完成：将从 01/{safe_total:02d} 开始转写。"
    return (
        f"ASR 未完成：已回填/完成 1~{safe_completed:02d}/{safe_total:02d}；"
        f"将从 {next_index:02d} 开始继续。"
    )


def _build_prompt_placeholder_text(
    prompt_idx: int,
    total_prompt_parts: int,
    range_start: int,
    range_end: int,
    completed_items: int,
    total_items: int,
) -> str:
    return "\n".join(
        [
            "本组搜歌提示词正在生成中，暂时不要发给 AI。",
            "",
            f"进度: {completed_items}/{total_items}",
            f"编号范围: {range_start + 1:02d}-{range_end:02d}",
            f"分组: {prompt_idx}/{total_prompt_parts}",
            "",
            "等本组内所有视频完成后，程序会自动把这个文件覆盖成正式可复制给网页 AI 的提示词。",
            "如果主窗口已关闭或任务被中断，本占位文件不会继续更新；重新运行会自动覆盖它。",
        ]
    ).rstrip() + "\n"


def batch_transcribe_compare_from_manifest(manifest_path: str) -> dict:
    manifest = json.loads(_read_text(manifest_path))
    summary = batch_transcribe_compare(
        manifest["root_dir"],
        recursive=False,
        model_specs=manifest["model_specs"],
        device=manifest["device"],
        config_path=manifest.get("config_path"),
        config_overrides=manifest.get("config_overrides"),
        primary_model=manifest.get("primary_model"),
        num_workers=manifest.get("num_workers"),
        files_override=manifest["files"],
        output_root_override=manifest["output_root"],
        artifact_root_override=manifest["artifact_root"],
        prompt_start_index=int(manifest["prompt_start_index"]),
        prompt_part_number=int(manifest["prompt_part_number"]),
        prompt_total_parts=int(manifest["prompt_total_parts"]),
        force_single_prompt=True,
        prompt_file_name=manifest["prompt_file_name"],
        prompt_numbered_output=bool(manifest.get("prompt_numbered_output", True)),
        write_codex_prompts=bool(manifest.get("write_codex_prompts", True)),
        include_prompt_items=True,
    )
    result_path = Path(manifest["result_path"])
    write_json(result_path, summary)
    return summary


def batch_transcribe_compare_parallel_windows(
    root_dir: str,
    recursive: bool = True,
    model_specs: list[dict] | None = None,
    device: str = "cpu",
    config_path: str | None = None,
    config_overrides: dict | None = None,
    primary_model: str | None = None,
    num_workers: int | None = None,
    files_override: list[str] | None = None,
    output_root_override: str | Path | None = None,
    artifact_root_override: str | Path | None = None,
    prompt_publish_root: str | Path | None = None,
    prompt_publish_label: str | None = None,
    prompt_publish_force_label: bool = False,
    prompt_numbered_output: bool = True,
    write_codex_prompts: bool = True,
    progress_callback=None,
    progress_context: dict | None = None,
) -> dict:
    config = override_config(load_config(config_path), config_overrides)
    files = list(files_override) if files_override is not None else scan_videos(root_dir, recursive=recursive, exts=config["batch"]["exts"])
    specs = model_specs or parse_model_specs(None)
    artifact_base = output_root_override or artifact_root_override
    # Overrides use the same contract as batch_transcribe_compare: callers pass
    # the actual `_lyrics_compare` directory, not its parent folder.
    output_root = ensure_dir(
        Path(artifact_base) if artifact_base else Path(root_dir) / "_lyrics_compare"
    )
    srt_root = ensure_dir(output_root / "srt")
    primary_label = primary_model or f"{specs[0]['engine']}.{specs[0]['model_size']}"
    original_file_count = len(files)
    existing_srt_indices = _evidence_srt_indices(files, srt_root, primary_label)
    existing_srt_outputs = _existing_srt_outputs_for_indices(files, srt_root, primary_label, existing_srt_indices)
    songfind_cfg = config.get("songfind", {})
    prompt_target_items = max(
        1,
        int(
            songfind_cfg.get(
                "prompt_target_items",
                songfind_cfg.get("prompt_max_items", songfind_cfg.get("prompt_group_size", 10)),
            )
        ),
    )
    prompt_split_threshold = max(
        1,
        int(songfind_cfg.get("prompt_split_threshold", min(20, prompt_target_items * 2))),
    )
    configured_max_transcribe_workers = max(1, int(songfind_cfg.get("parallel_transcribe_workers", 2)))
    prompt_chunk_sizes = _build_parallel_prompt_chunk_sizes(
        total_items=original_file_count,
        split_threshold=prompt_split_threshold,
        target_items_per_group=prompt_target_items,
        max_parallel_windows=configured_max_transcribe_workers,
    )
    if original_file_count <= 1:
        return batch_transcribe_compare(
            root_dir,
            recursive=recursive,
            model_specs=specs,
            device=device,
            config_path=config_path,
            config_overrides=config_overrides,
            primary_model=primary_model,
            num_workers=num_workers,
            files_override=files,
            output_root_override=output_root_override,
            artifact_root_override=artifact_root_override,
            prompt_numbered_output=prompt_numbered_output,
            write_codex_prompts=write_codex_prompts,
            progress_callback=progress_callback,
            progress_context=progress_context,
        )

    logger = setup_logger(Path(config["paths"]["output_root"]) / "music_id_local.log")
    _cleanup_prompt_outputs(output_root)
    for stale_name in [TXT_MERGED_LYRICS, TXT_SCREENSHOT_MANIFEST]:
        (output_root / stale_name).unlink(missing_ok=True)

    run_id = time.strftime("%Y%m%d_%H%M%S")
    chunk_root = ensure_dir(output_root / PARALLEL_CHUNK_ROOT)
    run_root = ensure_dir(chunk_root / run_id)
    job_entries = [(idx + 1, [files[idx]]) for idx in range(len(files)) if idx not in existing_srt_indices]
    total_jobs = len(job_entries)
    total_prompt_parts = len(prompt_chunk_sizes)
    child_workers = max(1, int(songfind_cfg.get("parallel_chunk_workers", 1)))
    if num_workers is not None:
        child_workers = max(1, int(num_workers))
    max_parallel_windows = min(max(1, total_jobs), configured_max_transcribe_workers)
    job_timeout_sec = max(0.0, float(songfind_cfg.get("parallel_job_timeout_sec", 600)))
    published_prompt_root = ensure_dir(Path(prompt_publish_root)) if prompt_publish_root else None
    published_prompt_label = prompt_publish_label or "folder"

    logger.info(
        "parallel single-file queue start: files=%s original_files=%s existing_srt=%s jobs=%s prompt_groups=%s prompt_sizes=%s child_workers=%s max_workers=%s",
        total_jobs,
        original_file_count,
        len(existing_srt_indices),
        total_jobs,
        total_prompt_parts,
        ",".join(str(size) for size in prompt_chunk_sizes),
        child_workers,
        max_parallel_windows,
    )
    print(
        f"parallel transcription start: files={total_jobs} original_files={original_file_count} existing_srt={len(existing_srt_indices)}/{original_file_count} workers={max_parallel_windows} prompt_groups={total_prompt_parts}",
        flush=True,
    )

    project_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    creationflags = 0
    startupinfo = None
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
    jobs: list[tuple[int, list[str], Path, str]] = []
    for part_idx, chunk in job_entries:
        chunk_output_root = ensure_dir(run_root / f"job_{part_idx:04d}")
        prompt_file_name = f"网页搜歌提示词_单项_{part_idx:04d}.txt"
        manifest_path = run_root / f"job_{part_idx:04d}.json"
        result_path = run_root / f"job_{part_idx:04d}_result.json"
        manifest = {
            "root_dir": str(Path(root_dir).resolve()),
            "files": chunk,
            "model_specs": specs,
            "device": device,
            "config_path": config_path,
            "config_overrides": config_overrides,
            "primary_model": primary_label,
            "num_workers": child_workers,
            "output_root": str(chunk_output_root.resolve()),
            "artifact_root": str(output_root.resolve()),
            "prompt_start_index": part_idx,
            "prompt_part_number": part_idx,
            "prompt_total_parts": original_file_count,
            "prompt_file_name": prompt_file_name,
            "prompt_numbered_output": prompt_numbered_output,
            "write_codex_prompts": write_codex_prompts,
            "result_path": str(result_path.resolve()),
        }
        write_json(manifest_path, manifest)
        cmd = [
            sys.executable,
            "-m",
            "app.cli",
            "_batch-transcribe-compare-chunk",
            "--manifest",
            str(manifest_path.resolve()),
        ]
        jobs.append((part_idx, cmd, result_path, Path(chunk[0]).name))

    completed_summaries: dict[int, dict] = {}
    prompt_paths: list[str] = [""] * total_prompt_parts
    codex_prompt_paths: list[str] = [""] * total_prompt_parts
    prompt_items_by_file: list[dict | None] = [None] * original_file_count
    for idx, output in existing_srt_outputs.items():
        prompt_items_by_file[idx] = output["prompt_item"]
    published_prompt_parts: set[int] = set()
    prompt_ranges: list[tuple[int, int]] = []
    prompt_start = 0
    for size in prompt_chunk_sizes:
        prompt_ranges.append((prompt_start, prompt_start + size))
        prompt_start += size
    pending_jobs = list(jobs)
    running: dict[int, tuple[subprocess.Popen, Path, str, object, float]] = {}
    retry_counts: dict[int, int] = {}
    failed_files: list[str] = []
    timeout_files: list[str] = []
    child_job_handle = _create_kill_on_close_job(logger)

    def _completed_child_prompt_files() -> list[str]:
        files_out: list[str] = []
        for idx, _chunk in job_entries:
            summary = completed_summaries.get(idx)
            if not summary:
                continue
            files_out.extend(str(path) for path in summary.get("web_search_prompt_files", []) if path)
        return files_out

    def _published_prompt_files() -> list[str]:
        return [
            prompt_paths[idx - 1]
            for idx in sorted(published_prompt_parts)
            if 0 <= idx - 1 < len(prompt_paths) and prompt_paths[idx - 1]
        ]

    def _notify_progress(completed_count: int) -> None:
        if not progress_callback:
            return
        effective_completed = min(original_file_count, len(existing_srt_indices) + completed_count)
        failed_all = failed_files + timeout_files
        status = _asr_incomplete_status(
            effective_completed,
            original_file_count,
            failed_count=len(failed_all),
            failed_files=failed_all,
        )
        prompt_files = _completed_child_prompt_files() or _published_prompt_files() or [path for path in prompt_paths if path]
        payload = {
            "files": len(files),
            "completed": effective_completed,
            "output_root": str(output_root.resolve()),
            "web_search_prompt": str((output_root / TXT_PROMPT_MAIN).resolve()),
            "web_search_prompt_files": prompt_files,
        }
        if status:
            payload["asr_prompt_status"] = status
        progress_callback(
            payload
        )

    def _write_prompt_group_text(prompt_idx: int, prompt_text: str, codex_prompt_text: str | None = None) -> Path:
        internal_name = TXT_PROMPT_MAIN if total_prompt_parts <= 1 else f"网页搜歌提示词_第{prompt_idx:02d}组.txt"
        internal_codex_name = MD_CODEX_PROMPT_MAIN if total_prompt_parts <= 1 else f"Codex搜歌任务_第{prompt_idx:02d}组.md"
        is_placeholder = _is_prompt_placeholder_text(prompt_text)
        internal_prompt = _write_text_safely(
            output_root / internal_name,
            prompt_text,
            backup_existing=not is_placeholder,
            skip_placeholder_over_final=is_placeholder,
        )
        target_prompt = internal_prompt
        target_codex_prompt = None
        codex_text = codex_prompt_text if codex_prompt_text is not None else prompt_text
        if write_codex_prompts:
            target_codex_prompt = _write_text_safely(
                output_root / internal_codex_name,
                codex_text,
                backup_existing=not is_placeholder,
                skip_placeholder_over_final=is_placeholder,
            )
        if published_prompt_root:
            target_prompt = _write_text_safely(
                published_prompt_root
                / _published_prompt_name(
                    published_prompt_label,
                    prompt_idx,
                    total_prompt_parts,
                    force_label=prompt_publish_force_label,
                ),
                prompt_text,
                backup_existing=not is_placeholder,
                skip_placeholder_over_final=is_placeholder,
                backup_root=published_prompt_root / BACKUP_DIR_NAME / time.strftime("%Y%m%d_%H%M%S"),
            )
            if write_codex_prompts:
                target_codex_prompt = _write_text_safely(
                    published_prompt_root
                    / _published_codex_prompt_name(
                        published_prompt_label,
                        prompt_idx,
                        total_prompt_parts,
                        force_label=prompt_publish_force_label,
                    ),
                    codex_text,
                    backup_existing=not is_placeholder,
                    skip_placeholder_over_final=is_placeholder,
                    backup_root=published_prompt_root / BACKUP_DIR_NAME / time.strftime("%Y%m%d_%H%M%S"),
                )
        prompt_paths[prompt_idx - 1] = str(target_prompt.resolve())
        codex_prompt_paths[prompt_idx - 1] = str(target_codex_prompt.resolve()) if target_codex_prompt else ""
        return target_prompt

    def _write_prompt_placeholder(prompt_idx: int, range_start: int, range_end: int) -> Path:
        completed_items = sum(
            1 for item_idx in range(range_start, range_end) if prompt_items_by_file[item_idx] is not None
        )
        placeholder_text = _build_prompt_placeholder_text(
            prompt_idx,
            total_prompt_parts,
            range_start,
            range_end,
            completed_items,
            range_end - range_start,
        )
        return _write_prompt_group_text(
            prompt_idx,
            placeholder_text,
            "# Codex 搜歌任务生成中\n\n" + placeholder_text,
        )

    def _write_initial_prompt_placeholders() -> None:
        for prompt_idx, (range_start, range_end) in enumerate(prompt_ranges, 1):
            target_prompt = _write_prompt_placeholder(prompt_idx, range_start, range_end)
            logger.info("prompt group %s/%s placeholder: %s", prompt_idx, total_prompt_parts, target_prompt)

    def _publish_ready_prompt_groups() -> None:
        for prompt_idx, (range_start, range_end) in enumerate(prompt_ranges, 1):
            if prompt_idx in published_prompt_parts:
                continue
            if any(prompt_items_by_file[item_idx] is None for item_idx in range(range_start, range_end)):
                _write_prompt_placeholder(prompt_idx, range_start, range_end)
                continue
            prompt_items = [
                item
                for item in prompt_items_by_file[range_start:range_end]
                if item is not None
            ]
            prompt_text = build_web_prompt(
                prompt_items,
                start_index=range_start + 1,
                part_number=prompt_idx,
                total_parts=total_prompt_parts,
                numbered_output=prompt_numbered_output,
            ).rstrip() + "\n"
            codex_prompt_text = None
            if write_codex_prompts:
                codex_prompt_text = build_codex_prompt(
                    prompt_items,
                    start_index=range_start + 1,
                    part_number=prompt_idx,
                    total_parts=total_prompt_parts,
                    numbered_output=prompt_numbered_output,
                ).rstrip() + "\n"
            target_prompt = _write_prompt_group_text(prompt_idx, prompt_text, codex_prompt_text)
            published_prompt_parts.add(prompt_idx)
            logger.info(
                "prompt group %s/%s ready%s%s: %s",
                prompt_idx,
                total_prompt_parts,
                _folder_context_text(progress_context),
                _global_started_progress_text(progress_context, range_end),
                target_prompt,
            )
            print(
                f"prompt ready: {prompt_idx}/{total_prompt_parts}"
                f"{_folder_context_text(progress_context)}"
                f"{_global_started_progress_text(progress_context, range_end)} "
                f"{_short_folder_label(progress_context, str(target_prompt))}",
                flush=True,
            )

    def _start_available_jobs() -> None:
        while pending_jobs and len(running) < max_parallel_windows:
            part_idx, cmd, result_path, file_name = pending_jobs.pop(0)
            log_handle = (run_root / f"job_{part_idx:02d}.log").open("w", encoding="utf-8", errors="ignore")
            try:
                process = subprocess.Popen(
                    cmd,
                    cwd=str(project_root),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    creationflags=creationflags,
                    startupinfo=startupinfo,
                )
                _assign_process_to_job(child_job_handle, process, logger)
                running[part_idx] = (
                    process,
                    result_path,
                    file_name,
                    log_handle,
                    time.monotonic(),
                )
            except Exception:
                try:
                    log_handle.close()
                except Exception:
                    pass
                raise
            logger.info(
                "started transcription job%s %s%s actual_jobs=%s file=%s running=%s/%s",
                _folder_context_text(progress_context),
                _folder_progress_text(part_idx, original_file_count),
                _global_started_progress_text(progress_context, part_idx),
                total_jobs,
                file_name,
                len(running),
                max_parallel_windows,
            )

    def _retry_job_once(part_idx: int, reason: str) -> bool:
        if retry_counts.get(part_idx, 0) >= 1:
            return False
        retry_counts[part_idx] = retry_counts.get(part_idx, 0) + 1
        job = next((item for item in jobs if item[0] == part_idx), None)
        if job is None:
            return False
        _job_idx, _cmd, result_path, file_name = job
        result_path.unlink(missing_ok=True)
        pending_jobs.insert(0, job)
        logger.warning(
            "retrying transcription job file_index=%s/%s once after %s: file=%s",
            part_idx,
            original_file_count,
            reason,
            file_name,
        )
        print(f"retry once: {part_idx}/{original_file_count} {file_name} reason={reason}", flush=True)
        return True

    try:
        _write_initial_prompt_placeholders()
        _publish_ready_prompt_groups()
        _notify_progress(0)
        _start_available_jobs()
        while running:
            now = time.monotonic()
            for part_idx, (process, result_path, file_name, log_handle, started_at) in list(running.items()):
                exit_code = process.poll()
                if exit_code is None:
                    if job_timeout_sec > 0 and now - started_at >= job_timeout_sec:
                        logger.warning(
                            "transcription job %s/%s timed out after %.1fs: file=%s",
                            part_idx,
                            total_jobs,
                            now - started_at,
                            file_name,
                        )
                        try:
                            log_handle.write(f"\nTIMEOUT after {now - started_at:.1f}s\n")
                            log_handle.flush()
                        except Exception:
                            pass
                        _terminate_process_tree(process)
                        try:
                            log_handle.close()
                        except Exception:
                            pass
                        if _retry_job_once(part_idx, "timeout"):
                            del running[part_idx]
                            _start_available_jobs()
                            continue
                        timeout_files.append(file_name)
                        summary = _fallback_chunk_summary(file_name, "超时")
                        completed_summaries[part_idx] = summary
                        prompt_items_by_file[part_idx - 1] = summary["prompt_items"][0]
                        _publish_ready_prompt_groups()
                        completed_count = len(completed_summaries)
                        _notify_progress(completed_count)
                        effective_completed = min(original_file_count, len(existing_srt_indices) + completed_count)
                        percent = effective_completed * 100.0 / max(1, original_file_count)
                        print(
                            f"progress:{_folder_context_text(progress_context)} "
                            f"{_folder_progress_text(effective_completed, original_file_count)} timeout={file_name} "
                            f"running={len(running) - 1} prompts={len(published_prompt_parts)}/{total_prompt_parts}"
                            f"{_global_progress_text(progress_context, effective_completed)}",
                            flush=True,
                        )
                        del running[part_idx]
                        _start_available_jobs()
                    continue
                try:
                    log_handle.close()
                except Exception:
                    pass
                recovered_summary: dict[str, Any] | None = None
                if result_path.exists():
                    try:
                        candidate_summary = json.loads(_read_text(result_path))
                        if isinstance(candidate_summary, dict) and candidate_summary.get("prompt_items"):
                            recovered_summary = candidate_summary
                    except (OSError, ValueError, TypeError):
                        recovered_summary = None
                if recovered_summary is None:
                    logger.warning(
                        "transcription job %s/%s failed: exit=%s file=%s result_exists=%s",
                        part_idx,
                        total_jobs,
                        exit_code,
                        file_name,
                        result_path.exists(),
                    )
                    if _retry_job_once(part_idx, "failed"):
                        del running[part_idx]
                        _start_available_jobs()
                        continue
                    failed_files.append(file_name)
                    summary = _fallback_chunk_summary(file_name, "失败")
                    completed_summaries[part_idx] = summary
                    prompt_items_by_file[part_idx - 1] = summary["prompt_items"][0]
                    _publish_ready_prompt_groups()
                    completed_count = len(completed_summaries)
                    _notify_progress(completed_count)
                    effective_completed = min(original_file_count, len(existing_srt_indices) + completed_count)
                    percent = effective_completed * 100.0 / max(1, original_file_count)
                    print(
                        f"progress:{_folder_context_text(progress_context)} "
                        f"{_folder_progress_text(effective_completed, original_file_count)} failed={file_name} "
                        f"running={len(running) - 1} prompts={len(published_prompt_parts)}/{total_prompt_parts}"
                        f"{_global_progress_text(progress_context, effective_completed)}",
                        flush=True,
                    )
                else:
                    if exit_code != 0:
                        logger.warning(
                            "transcription job %s/%s exited %s but produced a usable result; accepting it: file=%s",
                            part_idx,
                            total_jobs,
                            exit_code,
                            file_name,
                        )
                    summary = recovered_summary
                    completed_summaries[part_idx] = summary
                    prompt_items = summary.get("prompt_items") or []
                    if prompt_items:
                        prompt_items_by_file[part_idx - 1] = prompt_items[0]
                    _publish_ready_prompt_groups()
                    completed_count = len(completed_summaries)
                    _notify_progress(completed_count)
                    effective_completed = min(original_file_count, len(existing_srt_indices) + completed_count)
                    percent = effective_completed * 100.0 / max(1, original_file_count)
                    print(
                        f"progress:{_folder_context_text(progress_context)} "
                        f"{_folder_progress_text(effective_completed, original_file_count)} finished={file_name} "
                        f"running={len(running) - 1} prompts={len(published_prompt_parts)}/{total_prompt_parts}"
                        f"{_global_progress_text(progress_context, effective_completed)}",
                        flush=True,
                    )
                del running[part_idx]
                _start_available_jobs()
            if running:
                time.sleep(2)
    except BaseException:
        for process, _result_path, _file_name, log_handle, _started_at in running.values():
            try:
                log_handle.close()
            except Exception:
                pass
            _terminate_process_tree(process)
        _close_job_handle(child_job_handle)
        raise

    _publish_ready_prompt_groups()
    chunk_summaries = [completed_summaries[idx] for idx, _chunk in job_entries if idx in completed_summaries]
    merged_texts = [
        "\n".join(output.get("merged_lines", [])).strip()
        for _idx, output in sorted(existing_srt_outputs.items())
        if output.get("merged_lines")
    ]
    merged_texts.extend(
        _read_text(summary["merged_txt"]).strip() for summary in chunk_summaries if summary.get("merged_txt")
    )
    screenshot_texts = [
        _read_text(summary["screenshot_manifest_txt"]).strip()
        for summary in chunk_summaries
        if summary.get("screenshot_manifest_txt")
    ]
    merged_txt = write_text(output_root / TXT_MERGED_LYRICS, "\n".join(text for text in merged_texts if text).strip() + "\n")
    screenshot_txt = write_text(
        output_root / TXT_SCREENSHOT_MANIFEST,
        "\n".join(text for text in screenshot_texts if text).strip() + "\n",
    )

    index_path, codex_index_path = _write_parallel_prompt_index(
        output_root,
        prompt_paths,
        codex_prompt_paths,
        original_file_count,
        prompt_chunk_sizes,
    )
    _close_job_handle(child_job_handle)
    if _as_bool(songfind_cfg.get("cleanup_parallel_chunks"), default=True):
        _remove_dir_if_safe(run_root, chunk_root)

    failed_all = failed_files + timeout_files
    result = {
        "files": original_file_count,
        "models": specs,
        "output_root": str(output_root.resolve()),
        "primary_model": primary_label,
        "merged_txt": str(merged_txt.resolve()),
        "summary_csv": "",
        "summary_json": "",
        "web_search_prompt": index_path,
        "web_search_prompt_files": prompt_paths,
        "codex_prompt": codex_index_path,
        "codex_prompt_files": codex_prompt_paths,
        "screenshot_manifest_json": "",
        "screenshot_manifest_txt": str(screenshot_txt.resolve()),
        "num_workers": child_workers,
        "parallel_prompt_groups": total_prompt_parts,
        "prompt_max_items_per_file": prompt_target_items,
        "parallel_transcribe_workers": max_parallel_windows,
        "parallel_job_timeout_sec": job_timeout_sec,
        "parallel_transcription_jobs": total_jobs,
        "chunk_sizes": prompt_chunk_sizes,
    }
    if failed_all:
        result["failed_files"] = failed_files
        result["timeout_files"] = timeout_files
        result["failed_count"] = len(failed_files)
        result["timeout_count"] = len(timeout_files)
        result["asr_prompt_status"] = _asr_incomplete_status(
            original_file_count,
            original_file_count,
            failed_count=len(failed_all),
            failed_files=failed_all,
        )
    return result
