from __future__ import annotations

from pathlib import Path

import numpy as np

from app.melody.pitch_postprocess import sanitize_pitch


def extract_pitch_contour(segment_wav: str) -> dict:
    try:
        import librosa
    except ImportError as exc:
        raise RuntimeError("librosa is required for fallback pitch extraction") from exc

    audio, sr = librosa.load(segment_wav, sr=16000, mono=True)
    f0, voiced_flag, _ = librosa.pyin(
        audio,
        fmin=librosa.note_to_hz("C2"),
        fmax=librosa.note_to_hz("C7"),
        sr=sr,
        frame_length=2048,
        hop_length=256,
    )
    frame_times = librosa.times_like(f0, sr=sr, hop_length=256)
    values = sanitize_pitch(f0.tolist())
    voiced = [bool(v) for v in voiced_flag.tolist()]
    return {
        "source": str(Path(segment_wav).resolve()),
        "times": frame_times.tolist(),
        "f0": values,
        "voiced": voiced,
    }
