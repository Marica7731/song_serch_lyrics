from __future__ import annotations

from app.media.segment_audio import sliding_windows


def detect_vocal_segments(
    vocals_path: str,
    vad_min_speech_ms: int = 800,
    window_sec: float = 12.0,
    hop_sec: float = 4.0,
) -> list[dict]:
    try:
        from silero_vad import get_speech_timestamps, load_silero_vad, read_audio
    except ImportError:
        return sliding_windows(vocals_path, window_sec=window_sec, hop_sec=hop_sec)

    model = load_silero_vad()
    wav = read_audio(vocals_path)
    timestamps = get_speech_timestamps(wav, model, min_speech_duration_ms=vad_min_speech_ms)
    if not timestamps:
        return sliding_windows(vocals_path, window_sec=window_sec, hop_sec=hop_sec)
    segments = []
    for item in timestamps:
        segments.append({"start": round(item["start"] / 16000.0, 3), "end": round(item["end"] / 16000.0, 3)})
    return segments
