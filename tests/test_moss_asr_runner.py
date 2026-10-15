from __future__ import annotations

import wave
from pathlib import Path

import pytest

from app.lyrics import asr_runner


def _write_test_wav(path: Path) -> None:
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16_000)
        audio.writeframes(b"\0\0" * 16_000)


def _patch_required_files(monkeypatch: pytest.MonkeyPatch) -> None:
    original_is_file = Path.is_file

    def is_file(path: Path) -> bool:
        return path.name == "libmoss_td.so" or original_is_file(path)

    monkeypatch.setattr(Path, "is_file", is_file)


def test_moss_retries_empty_output_once_with_auto_language(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_required_files(monkeypatch)
    wav_path = tmp_path / "input.wav"
    model_root = tmp_path / "models"
    model_root.mkdir()
    (model_root / "moss-transcribe-base-q4mix-v2.gguf").write_bytes(b"fixture")
    _write_test_wav(wav_path)

    calls: list[tuple[tuple, dict]] = []
    responses = iter(
        [
            {"text": "", "segments": []},
            {"text": "歌詞", "segments": [{"start": 0.2, "end": 0.8, "text": "歌詞"}]},
        ]
    )

    def request(*args, **kwargs):
        calls.append((args, kwargs))
        return next(responses)

    monkeypatch.setattr(asr_runner._MOSS_WSL_SERVER, "request", request)
    result = asr_runner._transcribe_moss_wsl(str(wav_path), "q4mix-v2", "ja", str(model_root))

    assert [call[0][1] for call in calls] == ["ja", "auto"]
    assert result["text"] == "歌詞"
    assert result["language_review"] == "auto_after_empty_output"
    assert result["device"] == "wsl2-cuda"


def test_moss_auto_language_review_remains_bounded_when_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_required_files(monkeypatch)
    wav_path = tmp_path / "input.wav"
    model_root = tmp_path / "models"
    model_root.mkdir()
    (model_root / "moss-transcribe-base-q4mix-v2.gguf").write_bytes(b"fixture")
    _write_test_wav(wav_path)

    calls: list[tuple[tuple, dict]] = []

    def request(*args, **kwargs):
        calls.append((args, kwargs))
        return {"text": "", "segments": []}

    monkeypatch.setattr(asr_runner._MOSS_WSL_SERVER, "request", request)
    with pytest.raises(RuntimeError, match="after one language=auto review"):
        asr_runner._transcribe_moss_wsl(str(wav_path), "q4mix-v2", "ja", str(model_root))

    assert [call[0][1] for call in calls] == ["ja", "auto"]
