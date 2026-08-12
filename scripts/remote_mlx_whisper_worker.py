"""Run a bounded MLX-Whisper ASR bundle on an Apple Silicon worker.

This file is copied into a task-scoped remote directory by the Windows
coordinator.  It deliberately has no project imports so that the remote host
only needs a pinned ``mlx-whisper`` runtime.  Inputs are 16 kHz mono PCM WAV
files produced by ``materialize_edl_audio_slices.py``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import wave
from pathlib import Path
from typing import Any

import numpy as np


EVENT_PREFIX = "SONG_ASR_EVENT "


def _emit_event(
    event: str,
    *,
    job_id: str,
    planned: int,
    completed: int,
    failed_attempts: int,
    elapsed_seconds: float,
    task_id: str = "",
    source_name: str = "",
    current_task_ids: list[str] | None = None,
    success: bool | None = None,
) -> None:
    payload: dict[str, Any] = {
        "schema_version": 1,
        "job_id": job_id,
        "event": event,
        "host": "mac",
        "phase": "asr",
        "planned": planned,
        "completed": completed,
        "failed_attempts": failed_attempts,
        "task_id": task_id,
        "source_name": source_name,
        "current_task_ids": list(current_task_ids or []),
        "elapsed_seconds": round(max(0.0, float(elapsed_seconds)), 3),
    }
    if success is not None:
        payload["success"] = success
    print(
        EVENT_PREFIX + json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        file=sys.stderr,
        flush=True,
    )


def _event_source_name(source_name: str) -> str:
    return str(source_name).replace("\\", "/").rsplit("/", 1)[-1]


def _format_srt_time(seconds: float) -> str:
    total_ms = max(0, int(round(float(seconds) * 1000)))
    hours, remainder = divmod(total_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _load_pcm_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as source:
        channels = source.getnchannels()
        sample_width = source.getsampwidth()
        sample_rate = source.getframerate()
        frames = source.readframes(source.getnframes())
    if channels != 1 or sample_width != 2 or sample_rate != 16_000:
        raise ValueError(
            f"expected 16 kHz mono PCM16 WAV, got channels={channels} "
            f"sample_width={sample_width} sample_rate={sample_rate}"
        )
    return np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0


def _write_srt(path: Path, segments: list[dict[str, Any]]) -> None:
    lines: list[str] = []
    for index, segment in enumerate(segments, 1):
        text = str(segment.get("text") or "").strip()
        if not text:
            continue
        lines.extend(
            [
                str(index),
                f"{_format_srt_time(segment.get('start', 0.0))} --> "
                f"{_format_srt_time(segment.get('end', 0.0))}",
                text,
                "",
            ]
        )
    if not lines:
        raise ValueError("transcription returned no timestamped text")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def _write_prompt(path: Path, source_name: str, model: str, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(
            [
                f"文件: {source_name}",
                "转写质量提示:",
                "- Mac MLX-Whisper 初步转写；回传 Windows 后仍执行统一质量门禁。",
                "",
                "转写文本:",
                f"[mlx_whisper.{model}] {text.strip()}",
                "",
            ]
        ),
        encoding="utf-8",
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run(manifest_path: Path, output_dir: Path) -> dict[str, Any]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    model = str(manifest.get("model") or "mlx-community/whisper-small-mlx")
    language_value = str(manifest.get("language") or "auto").strip().lower()
    language = None if language_value == "auto" else language_value
    job_id = str(manifest.get("job_id") or "")
    items = list(manifest.get("items") or [])
    planned = len(items)
    worker_started = time.monotonic()
    completed = 0
    failed_attempts = 0
    _emit_event(
        "worker_started",
        job_id=job_id,
        planned=planned,
        completed=completed,
        failed_attempts=failed_attempts,
        elapsed_seconds=0.0,
    )

    import mlx_whisper

    output_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    for item in items:
        task_id = str(item["task_id"])
        audio_path = (manifest_path.parent / str(item["input"])).resolve()
        srt_path = output_dir / "srt" / f"{task_id}.srt"
        prompt_path = output_dir / "prompts" / f"{task_id}.txt"
        started = time.monotonic()
        source_name = str(item.get("source_name") or audio_path.name)
        event_source_name = _event_source_name(source_name)
        result_row: dict[str, Any] = {
            "task_id": task_id,
            "source_name": source_name,
            "status": "failed",
            "model": model,
        }
        _emit_event(
            "task_started",
            job_id=job_id,
            planned=planned,
            completed=completed,
            failed_attempts=failed_attempts,
            task_id=task_id,
            source_name=event_source_name,
            current_task_ids=[task_id],
            elapsed_seconds=time.monotonic() - worker_started,
        )
        try:
            audio = _load_pcm_wav(audio_path)
            transcription = mlx_whisper.transcribe(
                audio,
                path_or_hf_repo=model,
                language=language,
                task="transcribe",
                verbose=None,
                condition_on_previous_text=False,
            )
            segments = list(transcription.get("segments") or [])
            text = str(transcription.get("text") or "").strip()
            _write_srt(srt_path, segments)
            _write_prompt(prompt_path, result_row["source_name"], model, text)
            result_row.update(
                {
                    "status": "complete",
                    "language": str(transcription.get("language") or language_value),
                    "srt": str(srt_path.relative_to(output_dir)),
                    "prompt": str(prompt_path.relative_to(output_dir)),
                    "srt_bytes": srt_path.stat().st_size,
                    "srt_sha256": _sha256(srt_path),
                }
            )
        except Exception as exc:  # noqa: BLE001 - each slice is independently resumable.
            result_row["error"] = f"{type(exc).__name__}: {exc}"
        result_row["elapsed_seconds"] = round(time.monotonic() - started, 3)
        results.append(result_row)
        success = result_row["status"] == "complete"
        if success:
            completed += 1
        else:
            failed_attempts += 1
        _emit_event(
            "task_finished",
            job_id=job_id,
            planned=planned,
            completed=completed,
            failed_attempts=failed_attempts,
            task_id=task_id,
            source_name=event_source_name,
            current_task_ids=[],
            elapsed_seconds=time.monotonic() - worker_started,
            success=success,
        )
        (output_dir / "result.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "model": model,
                    "items": results,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    report = {
        "schema_version": 1,
        "model": model,
        "planned": len(results),
        "completed": completed,
        "failed": len(results) - completed,
        "items": results,
    }
    _emit_event(
        "worker_finished",
        job_id=job_id,
        planned=planned,
        completed=completed,
        failed_attempts=failed_attempts,
        elapsed_seconds=time.monotonic() - worker_started,
        success=failed_attempts == 0,
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    report = run(args.manifest.resolve(), args.output_dir.resolve())
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["failed"] == 0 else 3


if __name__ == "__main__":
    raise SystemExit(main())
