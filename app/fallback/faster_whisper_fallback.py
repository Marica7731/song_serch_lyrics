from __future__ import annotations

from app.fallback.base import FallbackEngine
from app.lyrics.asr_runner import transcribe_ja
from app.lyrics.ja_normalize import normalize_ja_lyrics


class FasterWhisperFallback(FallbackEngine):
    def __init__(self, model_size: str = "large-v3", language: str = "ja"):
        self.model_size = model_size
        self.language = language

    def transcribe(self, file_path: str) -> dict:
        result = transcribe_ja(file_path, engine="faster_whisper", model_size=self.model_size, language=self.language)
        norm = normalize_ja_lyrics(result.get("text", ""))
        return {
            "engine": "faster_whisper",
            "text": norm["raw"],
            "kana": norm["kana"],
            "segments": result.get("segments", []),
            "confidence": result.get("confidence", 0.0),
        }
