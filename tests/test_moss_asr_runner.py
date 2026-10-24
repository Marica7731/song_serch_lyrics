from __future__ import annotations

import json
import wave
from pathlib import Path

import pytest

from app.lyrics import asr_runner


def _write_test_wav(path: Path, seconds: int = 1) -> None:
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16_000)
        audio.writeframes(b"\0\0" * 16_000 * seconds)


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


def test_moss_production_budget_uses_prior_success_and_records_timing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_required_files(monkeypatch)
    wav_path = tmp_path / "input.wav"
    model_root = tmp_path / "models"
    model_root.mkdir()
    (model_root / "moss-transcribe-base-q4mix-v2.gguf").write_bytes(b"fixture")
    _write_test_wav(wav_path, seconds=10)
    monkeypatch.setattr(
        asr_runner._MOSS_WSL_SERVER,
        "_adaptive_samples",
        [{"audio_seconds": 10.0, "inference_seconds": 2.0}],
    )
    calls: list[dict] = []

    def request(*args, **kwargs):
        calls.append(kwargs)
        return {
            "text": "歌詞",
            "segments": [{"start": 0.1, "end": 0.8, "text": "歌詞"}],
            "_request_inference_seconds": 0.15,
        }

    monkeypatch.setattr(asr_runner._MOSS_WSL_SERVER, "request", request)
    result = asr_runner._transcribe_moss_wsl(
        str(wav_path),
        "q4mix-v2",
        "ja",
        str(model_root),
        max_new_tokens=8192,
        timeout_multiplier=4.0,
    )

    assert calls[0]["timeout"] == pytest.approx(8.0)
    assert calls[0]["max_new_tokens"] == 8192
    assert result["adaptive_timeout"]["expected_seconds"] == pytest.approx(2.0)
    assert result["adaptive_timeout"]["timeout_retry_count"] == 0
    assert asr_runner._MOSS_WSL_SERVER._adaptive_samples[-1] == {
        "audio_seconds": 10.0,
        "inference_seconds": 0.15,
    }


def test_moss_acoustic_event_only_output_is_returned_without_auto_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_required_files(monkeypatch)
    wav_path = tmp_path / "input.wav"
    model_root = tmp_path / "models"
    model_root.mkdir()
    (model_root / "moss-transcribe-base-q4mix-v2.gguf").write_bytes(b"fixture")
    _write_test_wav(wav_path)
    monkeypatch.setattr(asr_runner._MOSS_WSL_SERVER, "_adaptive_samples", [])
    calls: list[dict] = []

    def request(*_args, **kwargs):
        calls.append(kwargs)
        return {
            "text": "",
            "transcript_markers": "[0.1][музыка][0.9]",
            "segments": [
                {"start": 0.1, "end": 0.9, "speaker": None, "text": "музыка", "kind": "acoustic_event"}
            ],
            "_request_inference_seconds": 0.2,
        }

    monkeypatch.setattr(asr_runner._MOSS_WSL_SERVER, "request", request)
    result = asr_runner._transcribe_moss_wsl(str(wav_path), "q4mix-v2", "ja", str(model_root))

    assert len(calls) == 1
    assert result["acoustic_event_only"] is True
    assert result["acoustic_event_marker_count"] == 1
    assert result["segments"] == []
    diagnostic = json.loads(Path(result["diagnostic_path"]).read_text(encoding="utf-8"))
    assert diagnostic["parsed_segment_count"] == 1


def test_moss_empty_speaker_timestamps_are_returned_for_shorter_window_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_required_files(monkeypatch)
    wav_path = tmp_path / "input.wav"
    model_root = tmp_path / "models"
    model_root.mkdir()
    (model_root / "moss-transcribe-base-q4mix-v2.gguf").write_bytes(b"fixture")
    _write_test_wav(wav_path)
    monkeypatch.setattr(asr_runner._MOSS_WSL_SERVER, "_adaptive_samples", [])
    calls: list[str] = []

    def request(_audio_path, language, **_kwargs):
        calls.append(language)
        return {
            "text": "",
            "transcript_markers": "[0.1][S01][0.4]",
            "segments": [
                {"start": 0.1, "end": 0.4, "speaker": "S01", "text": "", "kind": "empty_transcription"}
            ],
            "_request_inference_seconds": 0.2,
        }

    monkeypatch.setattr(asr_runner._MOSS_WSL_SERVER, "request", request)
    result = asr_runner._transcribe_moss_wsl(str(wav_path), "q4mix-v2", "ja", str(model_root))

    assert calls == ["ja"]
    assert result["empty_transcription_only"] is True
    assert result["empty_transcription_marker_count"] == 1
    assert result["segments"] == []
    diagnostic = json.loads(Path(result["diagnostic_path"]).read_text(encoding="utf-8"))
    assert diagnostic["error"] == "MOSS returned speaker timestamps without transcription text"


def test_moss_timeout_retries_once_without_polluting_baseline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_required_files(monkeypatch)
    wav_path = tmp_path / "input.wav"
    model_root = tmp_path / "models"
    model_root.mkdir()
    (model_root / "moss-transcribe-base-q4mix-v2.gguf").write_bytes(b"fixture")
    _write_test_wav(wav_path, seconds=10)
    prior = [{"audio_seconds": 10.0, "inference_seconds": 2.0}]
    monkeypatch.setattr(asr_runner._MOSS_WSL_SERVER, "_adaptive_samples", list(prior))
    monkeypatch.setattr(asr_runner.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(asr_runner._MOSS_WSL_SERVER, "reset_after_failure", lambda: None)
    calls: list[dict] = []

    def request(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise TimeoutError("fixture timeout")
        return {
            "text": "lyrics",
            "segments": [{"start": 0.1, "end": 0.8, "text": "lyrics"}],
            "_request_inference_seconds": 1.5,
        }

    monkeypatch.setattr(asr_runner._MOSS_WSL_SERVER, "request", request)
    result = asr_runner._transcribe_moss_wsl(str(wav_path), "q4mix-v2", "ja", str(model_root))

    assert len(calls) == 2
    assert [call["timeout"] for call in calls] == pytest.approx([4.0, 4.0])
    assert result["adaptive_timeout"]["timeout_retry_count"] == 1
    assert asr_runner._MOSS_WSL_SERVER._adaptive_samples == prior


def test_moss_second_timeout_is_terminal_for_only_this_sample(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_required_files(monkeypatch)
    wav_path = tmp_path / "input.wav"
    model_root = tmp_path / "models"
    model_root.mkdir()
    (model_root / "moss-transcribe-base-q4mix-v2.gguf").write_bytes(b"fixture")
    _write_test_wav(wav_path, seconds=10)
    prior = [{"audio_seconds": 10.0, "inference_seconds": 2.0}]
    monkeypatch.setattr(asr_runner._MOSS_WSL_SERVER, "_adaptive_samples", list(prior))
    monkeypatch.setattr(asr_runner.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(asr_runner._MOSS_WSL_SERVER, "reset_after_failure", lambda: None)
    calls = 0

    def request(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise TimeoutError("fixture timeout")

    monkeypatch.setattr(asr_runner._MOSS_WSL_SERVER, "request", request)
    with pytest.raises(TimeoutError, match="exceeded adaptive timeout; attempts=2"):
        asr_runner._transcribe_moss_wsl(str(wav_path), "q4mix-v2", "ja", str(model_root))

    assert calls == 2
    assert asr_runner._MOSS_WSL_SERVER._adaptive_samples == prior


def test_moss_retries_native_runtime_failure_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_required_files(monkeypatch)
    wav_path = tmp_path / "input.wav"
    model_root = tmp_path / "models"
    model_root.mkdir()
    (model_root / "moss-transcribe-base-q4mix-v2.gguf").write_bytes(b"fixture")
    _write_test_wav(wav_path, seconds=10)
    monkeypatch.setattr(asr_runner.time, "sleep", lambda _seconds: None)
    resets: list[bool] = []
    monkeypatch.setattr(asr_runner._MOSS_WSL_SERVER, "reset_after_failure", lambda: resets.append(True))
    calls: list[dict] = []

    def request(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise RuntimeError("transcription failed")
        return {
            "text": "lyrics",
            "segments": [{"start": 0.1, "end": 0.8, "text": "lyrics"}],
            "_request_inference_seconds": 1.25,
        }

    monkeypatch.setattr(asr_runner._MOSS_WSL_SERVER, "request", request)
    result = asr_runner._transcribe_moss_wsl(str(wav_path), "q4mix-v2", "ja", str(model_root))

    assert len(calls) == 2
    assert resets == [True]
    assert result["text"] == "lyrics"
    assert result["adaptive_timeout"]["runtime_retry_count"] == 1


def test_moss_auto_language_review_remains_bounded_when_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_required_files(monkeypatch)
    wav_path = tmp_path / "input.wav"
    model_root = tmp_path / "models"
    model_root.mkdir()
    (model_root / "moss-transcribe-base-q4mix-v2.gguf").write_bytes(b"fixture")
    _write_test_wav(wav_path)

    calls: list[tuple[tuple, dict]] = []
    marker_outputs = iter(["unparsed ja output", "unparsed auto output"])

    def request(*args, **kwargs):
        calls.append((args, kwargs))
        return {"text": "", "segments": [], "transcript_markers": next(marker_outputs)}

    monkeypatch.setattr(asr_runner._MOSS_WSL_SERVER, "request", request)
    with pytest.raises(RuntimeError, match="after one language=auto review; raw_output_present=true") as caught:
        asr_runner._transcribe_moss_wsl(str(wav_path), "q4mix-v2", "ja", str(model_root))

    assert [call[0][1] for call in calls] == ["ja", "auto"]
    diagnostic = wav_path.parent / "asr_diagnostics" / "input.json"
    payload = json.loads(diagnostic.read_text(encoding="utf-8"))
    assert payload["raw_output_present"] is True
    assert payload["raw_output_characters"] == len("unparsed ja output") + len("unparsed auto output")
    assert [item["transcript_markers"] for item in payload["attempts"]] == [
        "unparsed ja output",
        "unparsed auto output",
    ]
    assert f"diagnostic={diagnostic}" in str(caught.value)
