from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from app.utils.io import ensure_dir


def separate_vocals(wav_path: str, out_dir: str, model: str = "htdemucs") -> str:
    out_root = ensure_dir(out_dir)
    wav = Path(wav_path)
    stem_dir = out_root / wav.stem
    vocals_path = stem_dir / "vocals.wav"
    if vocals_path.exists():
        return str(vocals_path.resolve())
    demucs_cmd = shutil.which("demucs")
    if demucs_cmd:
        command = [
            demucs_cmd,
            "--two-stems",
            "vocals",
            "-n",
            model,
            "-o",
            str(out_root),
            str(wav),
        ]
        subprocess.run(command, check=True, capture_output=True)
        model_dir = out_root / model / wav.stem
        actual = model_dir / "vocals.wav"
        if actual.exists():
            ensure_dir(stem_dir)
            shutil.copy2(actual, vocals_path)
            return str(vocals_path.resolve())
    ensure_dir(stem_dir)
    shutil.copy2(wav, vocals_path)
    return str(vocals_path.resolve())
