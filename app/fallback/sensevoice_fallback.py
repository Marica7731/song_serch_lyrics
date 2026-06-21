from __future__ import annotations

from app.fallback.faster_whisper_fallback import FasterWhisperFallback


class SenseVoiceFallback(FasterWhisperFallback):
    def transcribe(self, file_path: str) -> dict:
        result = super().transcribe(file_path)
        result["engine"] = "sensevoice"
        return result
