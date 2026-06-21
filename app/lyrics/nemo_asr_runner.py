from __future__ import annotations

import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from app.utils.io import ensure_dir


@contextmanager
def _ascii_tempdir(model_root: str | None):
    base_dir = Path(model_root) if model_root else Path("D:/music_id_models")
    temp_dir = ensure_dir(base_dir / "_nemo_tmp")
    old_tempdir = tempfile.tempdir
    old_tmp = os.environ.get("TMP")
    old_temp = os.environ.get("TEMP")
    tempfile.tempdir = str(temp_dir)
    os.environ["TMP"] = str(temp_dir)
    os.environ["TEMP"] = str(temp_dir)
    try:
        yield temp_dir
    finally:
        tempfile.tempdir = old_tempdir
        if old_tmp is None:
            os.environ.pop("TMP", None)
        else:
            os.environ["TMP"] = old_tmp
        if old_temp is None:
            os.environ.pop("TEMP", None)
        else:
            os.environ["TEMP"] = old_temp


def transcribe_ja_nemo_asr(
    media_path: str,
    model_name: str = "nvidia/parakeet-tdt_ctc-0.6b-ja",
    device: str = "auto",
    model_root: str | None = None,
) -> dict:
    try:
        import torch
        import torchaudio
        from nemo.collections.asr.models import ASRModel
    except ImportError as exc:
        raise RuntimeError("NeMo ASR backend is not installed") from exc

    if not hasattr(torchaudio, "io"):
        raise RuntimeError(
            "NeMo ASR is not usable in the current Windows environment because torchaudio.io is unavailable. "
            "Skip this backend for batch runs or use a separate compatible environment."
        )

    if device == "auto":
        run_device = "cuda" if torch.cuda.is_available() else "cpu"
    else:
        run_device = device

    with _ascii_tempdir(model_root):
        if model_root:
            local_candidate = Path(model_root) / model_name.replace("/", "\\")
            if local_candidate.exists():
                model = ASRModel.restore_from(str(local_candidate))
            else:
                model = ASRModel.from_pretrained(model_name=model_name)
        else:
            model = ASRModel.from_pretrained(model_name=model_name)
    model = model.to(run_device)
    output = model.transcribe([media_path], batch_size=1)
    text = ""
    if isinstance(output, list) and output:
        first = output[0]
        if isinstance(first, str):
            text = first
        elif isinstance(first, dict):
            text = first.get("text", "")
    text = (text or "").strip()
    return {
        "engine": "nemo_asr",
        "model_size": model_name.split("/")[-1],
        "device": run_device,
        "text": text,
        "confidence": 0.0,
        "segments": [],
        "language": "ja",
    }
