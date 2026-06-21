from __future__ import annotations

import re
from pathlib import Path


def _clean_sensevoice_text(text: str) -> str:
    return re.sub(r"<\|[^|]+?\|>", "", text or "").strip()


def transcribe_ja_funasr_sensevoice(
    media_path: str,
    language: str = "ja",
    model_name: str = "iic/SenseVoiceSmall",
    model_root: str | None = None,
) -> dict:
    try:
        from funasr import AutoModel
    except ImportError as exc:
        raise RuntimeError("funasr is not installed") from exc

    model_path = model_name
    if model_root:
        local_candidate = Path(model_root) / model_name.replace("/", "\\")
        if local_candidate.exists():
            model_path = str(local_candidate)
    model = AutoModel(model=model_path, device="cpu", disable_update=True)
    result = model.generate(input=media_path, language=language)
    text = ""
    if isinstance(result, list) and result:
        text = result[0].get("text", "")
    text = _clean_sensevoice_text(text)
    return {
        "engine": "funasr_sensevoice",
        "model_size": "SenseVoiceSmall",
        "device": "cpu",
        "text": text,
        "confidence": 0.0,
        "segments": [],
        "language": language,
    }
