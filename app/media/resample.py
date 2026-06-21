from __future__ import annotations

from app.media.extract_audio import extract_audio


def resample_audio(input_path: str, output_path: str, sr: int = 16000, mono: bool = True) -> str:
    return extract_audio(input_path, output_path, sr=sr, mono=mono)
