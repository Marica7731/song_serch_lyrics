from __future__ import annotations

from app.fallback.base import FallbackEngine
from app.lyrics.asr_runner import transcribe_ja
from app.lyrics.ja_normalize import normalize_ja_lyrics


class WhisperTransformersFallback(FallbackEngine):
    def __init__(
        self,
        model_size: str = "ja_760m",
        language: str = "ja",
        runtime_python: str | None = None,
        model_path: str | None = None,
    ) -> None:
        self.model_size = model_size
        self.language = language
        self.runtime_python = runtime_python
        self.model_path = model_path

    def transcribe(self, file_path: str) -> dict:
        result = transcribe_ja(
            file_path,
            engine="whisper_transformers",
            model_size=self.model_size,
            language=self.language,
            device="auto",
            whisper_runtime_python=self.runtime_python,
            whisper_model_path=self.model_path,
        )
        normalized = normalize_ja_lyrics(result.get("text", ""))
        return {
            "engine": "whisper_transformers",
            "model_size": self.model_size,
            "text": normalized["raw"],
            "kana": normalized["kana"],
            "segments": result.get("segments", []),
            "confidence": result.get("confidence", 0.0),
        }
