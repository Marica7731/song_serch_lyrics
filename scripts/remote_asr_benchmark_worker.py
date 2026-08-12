"""Standalone single-worker ASR benchmark used inside an ephemeral remote task.

The coordinator copies this file, a manifest, and anonymized 16 kHz mono WAVs
into one task-scoped archive.  This worker deliberately has no project imports.
"""

from __future__ import annotations

import argparse
import json
import os
import time
import wave
from pathlib import Path
from typing import Any


def _audio_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as source:
        rate = source.getframerate()
        return source.getnframes() / rate if rate else 0.0


def _run_faster_whisper(manifest: dict[str, Any], manifest_path: Path) -> dict[str, Any]:
    imported_at = time.monotonic()
    from faster_whisper import WhisperModel

    import_seconds = time.monotonic() - imported_at
    model_name = str(manifest.get("model") or "small")
    model_started = time.monotonic()
    model = WhisperModel(
        model_name,
        device="cpu",
        compute_type="int8",
        download_root=os.environ.get("HF_HOME"),
        cpu_threads=max(1, int(manifest.get("cpu_threads") or 1)),
        num_workers=1,
    )
    model_load_seconds = time.monotonic() - model_started
    language_value = str(manifest.get("language") or "auto").strip().lower()
    language = None if language_value == "auto" else language_value
    items: list[dict[str, Any]] = []
    for item in manifest.get("items", []):
        path = (manifest_path.parent / str(item["input"])).resolve()
        started = time.monotonic()
        segments, info = model.transcribe(
            str(path),
            language=language,
            vad_filter=False,
            condition_on_previous_text=False,
        )
        text = " ".join(segment.text.strip() for segment in segments if segment.text.strip())
        items.append(
            {
                "name": str(item["name"]),
                "audio_seconds": round(_audio_duration(path), 3),
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "text_characters": len(text),
                "language": str(getattr(info, "language", language_value)),
            }
        )
    return {
        "backend": "faster_whisper",
        "model": model_name,
        "device": "cpu",
        "compute_type": "int8",
        "cpu_threads": max(1, int(manifest.get("cpu_threads") or 1)),
        "import_seconds": round(import_seconds, 3),
        "model_load_seconds": round(model_load_seconds, 3),
        "items": items,
    }


def _load_pcm_wav(path: Path):
    import numpy as np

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


def _run_mlx_whisper(manifest: dict[str, Any], manifest_path: Path) -> dict[str, Any]:
    imported_at = time.monotonic()
    import mlx_whisper

    import_seconds = time.monotonic() - imported_at
    model_name = str(manifest.get("model") or "mlx-community/whisper-small-mlx")
    language_value = str(manifest.get("language") or "auto").strip().lower()
    language = None if language_value == "auto" else language_value
    items: list[dict[str, Any]] = []
    for item in manifest.get("items", []):
        path = (manifest_path.parent / str(item["input"])).resolve()
        started = time.monotonic()
        result = mlx_whisper.transcribe(
            _load_pcm_wav(path),
            path_or_hf_repo=model_name,
            language=language,
            task="transcribe",
            verbose=None,
            condition_on_previous_text=False,
        )
        text = str(result.get("text") or "").strip()
        items.append(
            {
                "name": str(item["name"]),
                "audio_seconds": round(_audio_duration(path), 3),
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "text_characters": len(text),
                "language": str(result.get("language") or language_value),
            }
        )
    return {
        "backend": "mlx_whisper",
        "model": model_name,
        "device": "metal",
        "compute_type": "mlx",
        "import_seconds": round(import_seconds, 3),
        "model_load_seconds": None,
        "items": items,
    }


def run(manifest_path: Path, output_path: Path) -> dict[str, Any]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    started = time.monotonic()
    backend = str(manifest.get("backend") or "")
    if backend == "faster_whisper":
        result = _run_faster_whisper(manifest, manifest_path)
    elif backend == "mlx_whisper":
        result = _run_mlx_whisper(manifest, manifest_path)
    else:
        raise ValueError(f"unsupported backend: {backend}")
    result["worker_seconds"] = round(time.monotonic() - started, 3)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = run(args.manifest.resolve(), args.output.resolve())
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
