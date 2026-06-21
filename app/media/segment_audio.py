from __future__ import annotations

import math
import wave
from pathlib import Path

from app.utils.io import ensure_dir


def get_audio_duration(audio_path: str) -> float:
    with wave.open(str(audio_path), "rb") as wav:
        frames = wav.getnframes()
        rate = wav.getframerate()
        return frames / float(rate)


def slice_wav(audio_path: str, start_sec: float, end_sec: float, out_path: str) -> str:
    target = Path(out_path)
    ensure_dir(target.parent)
    with wave.open(str(audio_path), "rb") as src:
        params = src.getparams()
        frame_rate = src.getframerate()
        start_frame = max(0, int(start_sec * frame_rate))
        end_frame = max(start_frame, int(end_sec * frame_rate))
        src.setpos(start_frame)
        frames = src.readframes(end_frame - start_frame)
    with wave.open(str(target), "wb") as dst:
        dst.setparams(params)
        dst.writeframes(frames)
    return str(target.resolve())


def sliding_windows(audio_path: str, window_sec: float, hop_sec: float) -> list[dict]:
    duration = get_audio_duration(audio_path)
    if duration <= window_sec:
        return [{"start": 0.0, "end": duration}]
    windows = []
    steps = max(1, math.ceil((duration - window_sec) / hop_sec) + 1)
    for idx in range(steps):
        start = idx * hop_sec
        end = min(duration, start + window_sec)
        windows.append({"start": round(start, 3), "end": round(end, 3)})
        if end >= duration:
            break
    return windows
