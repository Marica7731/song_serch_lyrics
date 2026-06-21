from __future__ import annotations

import subprocess
from pathlib import Path

from app.utils.io import ensure_dir


def extract_audio(video_path: str, wav_path: str, sr: int = 16000, mono: bool = True) -> str:
    target = Path(wav_path)
    ensure_dir(target.parent)
    channels = "1" if mono else "2"
    command = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_path),
        "-vn",
        "-acodec",
        "pcm_s16le",
        "-ar",
        str(sr),
        "-ac",
        channels,
        str(target),
    ]
    subprocess.run(command, check=True, capture_output=True)
    return str(target.resolve())
