from __future__ import annotations

from functools import lru_cache
from typing import Any


@lru_cache(maxsize=8)
def _load_model(model_size: str, run_device: str, model_root: str | None):
    import whisper

    return whisper.load_model(model_size, device=run_device, download_root=model_root)


def transcribe_ja_openai_whisper(
    media_path: str,
    model_size: str = "medium",
    language: str = "ja",
    device: str = "auto",
    model_root: str | None = None,
) -> dict:
    try:
        import torch
        import whisper
    except ImportError as exc:
        raise RuntimeError("openai-whisper backend is not installed") from exc

    if device == "auto":
        run_device = "cuda" if torch.cuda.is_available() else "cpu"
    else:
        run_device = device
    model = _load_model(model_size, run_device, model_root)
    whisper_language = None if str(language).lower() == "auto" else language
    result = model.transcribe(
        media_path,
        language=whisper_language,
        task="transcribe",
        verbose=False,
        fp16=(run_device == "cuda"),
        # Songlist slices are several minutes long and are processed in bulk.
        # Greedy decoding is both much faster and more predictable for this
        # first-pass ASR; low-quality items remain eligible for the explicit
        # retry/identity-verification stages in the workflow.
        temperature=0,
        beam_size=1,
        best_of=1,
        condition_on_previous_text=False,
    )
    segments = result.get("segments", [])
    collected: list[dict[str, Any]] = []
    texts = []
    probs = []
    for seg in segments:
        text = (seg.get("text") or "").strip()
        texts.append(text)
        avg_logprob = float(seg.get("avg_logprob", -1.0))
        confidence = max(0.0, min(1.0, 1.0 - avg_logprob / -5.0))
        probs.append(confidence)
        collected.append(
            {
                "start": round(float(seg.get("start", 0.0)), 3),
                "end": round(float(seg.get("end", 0.0)), 3),
                "text": text,
                "confidence": round(confidence, 4),
            }
        )
    return {
        "engine": "openai_whisper",
        "model_size": model_size,
        "device": run_device,
        "text": " ".join(part for part in texts if part).strip(),
        "confidence": round(sum(probs) / len(probs), 4) if probs else 0.0,
        "segments": collected,
        "language": result.get("language", language),
    }
