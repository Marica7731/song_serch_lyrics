from __future__ import annotations

from functools import lru_cache
from typing import Any


def _collect_segments(model, segment_wav: str, language: str) -> dict:
    run_language = None if str(language).lower() == "auto" else language
    segments, info = model.transcribe(segment_wav, language=run_language, vad_filter=False)
    collected: list[dict[str, Any]] = []
    texts = []
    probs = []
    for seg in segments:
        texts.append(seg.text.strip())
        seg_prob = 1.0 - float(getattr(seg, "avg_logprob", -1.0) / -5.0)
        probs.append(max(0.0, min(1.0, seg_prob)))
        collected.append(
            {
                "start": round(float(seg.start), 3),
                "end": round(float(seg.end), 3),
                "text": seg.text.strip(),
                "confidence": round(probs[-1], 4),
            }
        )
    confidence = round(sum(probs) / len(probs), 4) if probs else 0.0
    return {
        "text": " ".join(part for part in texts if part).strip(),
        "confidence": confidence,
        "segments": collected,
        "language": getattr(info, "language", language),
    }


@lru_cache(maxsize=8)
def _load_faster_whisper_model(
    model_size: str,
    run_device: str,
    compute_type: str,
    model_root: str | None,
    num_workers: int = 1,
):
    from faster_whisper import WhisperModel

    return WhisperModel(
        model_size,
        device=run_device,
        compute_type=compute_type,
        download_root=model_root,
        num_workers=max(1, int(num_workers)),
    )


def transcribe_ja(
    segment_wav: str,
    engine: str = "faster_whisper",
    model_size: str = "medium",
    language: str = "ja",
    device: str = "auto",
    model_root: str | None = None,
    num_workers: int = 1,
) -> dict:
    if engine != "faster_whisper":
        raise ValueError(f"Unsupported ASR engine: {engine}")
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError("faster-whisper is not installed") from exc

    if device == "cpu":
        device_candidates = [("cpu", "int8")]
    elif device == "cuda":
        device_candidates = [("cuda", "float16"), ("cpu", "int8")]
    else:
        device_candidates = [("cuda", "float16"), ("cpu", "int8")]
    errors = []
    for run_device, compute_type in device_candidates:
        try:
            model = _load_faster_whisper_model(
                model_size,
                run_device,
                compute_type,
                model_root,
                max(1, int(num_workers)),
            )
            result = _collect_segments(model, segment_wav, language)
            result["device"] = run_device
            return result
        except Exception as exc:
            errors.append(f"{run_device}/{compute_type}: {exc}")
            continue
    raise RuntimeError("ASR failed on all backends: " + " | ".join(errors))
