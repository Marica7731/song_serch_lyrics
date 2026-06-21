from __future__ import annotations


def transcribe_ja_sensevoice_onnx(
    media_path: str,
    language: str = "ja",
    model_name: str = "iic/SenseVoiceSmall",
    model_root: str | None = None,
) -> dict:
    try:
        from funasr_onnx import SenseVoiceSmall
    except ImportError as exc:
        raise RuntimeError("funasr-onnx is not installed") from exc

    model = SenseVoiceSmall(model_name, batch_size=1, device_id="-1", cache_dir=model_root)
    text_list = model(media_path, language=language, textnorm="woitn")
    text = (text_list[0] if text_list else "").strip()
    return {
        "engine": "sensevoice_onnx",
        "model_size": "SenseVoiceSmall",
        "device": "cpu",
        "text": text,
        "confidence": 0.0,
        "segments": [],
        "language": language,
    }
