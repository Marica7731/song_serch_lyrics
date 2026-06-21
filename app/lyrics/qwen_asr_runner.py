from __future__ import annotations

import os
import shutil
import sys
from functools import lru_cache
from pathlib import Path


_QWEN_LANGUAGE_MAP = {
    "ja": "Japanese",
    "jp": "Japanese",
    "japanese": "Japanese",
    "en": "English",
    "english": "English",
    "zh": "Chinese",
    "chinese": "Chinese",
}


def _resolve_ascii_nagisa_root() -> Path:
    target_root = Path("D:/cache_relocated/python_ascii_site")
    target_root.mkdir(parents=True, exist_ok=True)
    nagisa_src = Path(sys.base_prefix) / "Lib" / "site-packages" / "nagisa"
    nagisa_dst = target_root / "nagisa"
    if not nagisa_dst.exists():
        shutil.copytree(nagisa_src, nagisa_dst)
    return target_root


def _prepare_qwen_env(model_root: str | None) -> None:
    if model_root:
        hub_root = Path(model_root)
        os.environ.setdefault("HF_HOME", str(hub_root))
        os.environ.setdefault("HUGGINGFACE_HUB_CACHE", str(hub_root / "hub"))
        os.environ.setdefault("TRANSFORMERS_CACHE", str(hub_root / "hub"))
    ascii_root = _resolve_ascii_nagisa_root()
    ascii_root_str = str(ascii_root)
    if ascii_root_str not in sys.path:
        sys.path.insert(0, ascii_root_str)


@lru_cache(maxsize=4)
def _load_qwen_model(model_size: str, device: str, model_root: str | None):
    _prepare_qwen_env(model_root)
    import torch
    from qwen_asr import Qwen3ASRModel

    if device == "auto":
        run_device = "cuda:0" if torch.cuda.is_available() else "cpu"
    elif device == "cuda":
        run_device = "cuda:0"
    else:
        run_device = device
    dtype = torch.bfloat16 if run_device.startswith("cuda") else torch.float32
    model = Qwen3ASRModel.from_pretrained(
        model_size,
        device_map=run_device,
        dtype=dtype,
        trust_remote_code=True,
        max_inference_batch_size=1,
        max_new_tokens=512,
    )
    return model, run_device


def transcribe_ja_qwen_asr(
    media_path: str,
    model_size: str = "Qwen/Qwen3-ASR-1.7B",
    language: str = "ja",
    device: str = "auto",
    model_root: str | None = None,
) -> dict:
    try:
        model, run_device = _load_qwen_model(model_size, device, model_root)
    except ImportError as exc:
        raise RuntimeError("qwen-asr backend is not installed") from exc

    qwen_language = _QWEN_LANGUAGE_MAP.get(language.lower(), "Japanese")
    result = model.transcribe(media_path, language=qwen_language)[0]
    text = (result.text or "").strip()
    return {
        "engine": "qwen_asr",
        "model_size": model_size,
        "device": run_device,
        "text": text,
        "confidence": 0.0 if not text else 0.5,
        "segments": [],
        "language": result.language or qwen_language,
    }
