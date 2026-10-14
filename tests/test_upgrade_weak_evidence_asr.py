from __future__ import annotations

import sys
from types import SimpleNamespace

from scripts import upgrade_weak_evidence_asr


def test_weak_evidence_upgrade_cleans_cuda_before_exit(monkeypatch):
    events: list[str] = []
    cuda = SimpleNamespace(
        is_available=lambda: True,
        synchronize=lambda: events.append("synchronize"),
        empty_cache=lambda: events.append("empty_cache"),
    )
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=cuda))
    monkeypatch.setattr(upgrade_weak_evidence_asr.gc, "collect", lambda: events.append("collect"))

    upgrade_weak_evidence_asr._release_cuda_resources("cuda")

    assert events == ["synchronize", "empty_cache", "collect"]


def test_cpu_weak_evidence_cleanup_does_not_touch_cuda(monkeypatch):
    events: list[str] = []

    def unexpected_cuda_access():
        raise AssertionError("CPU-only upgrade must not initialize CUDA")

    monkeypatch.setitem(
        sys.modules,
        "torch",
        SimpleNamespace(cuda=SimpleNamespace(is_available=unexpected_cuda_access)),
    )
    monkeypatch.setattr(upgrade_weak_evidence_asr.gc, "collect", lambda: events.append("collect"))

    upgrade_weak_evidence_asr._release_cuda_resources("cpu")

    assert events == ["collect"]


def test_weak_upgrade_transcription_uses_configured_parallel_inference(monkeypatch):
    calls = []

    def fake_transcribe(*args, **kwargs):
        calls.append((args, kwargs))
        return {"text": "日本語の歌詞", "segments": []}

    monkeypatch.setattr(upgrade_weak_evidence_asr, "_transcribe_with_spec", fake_transcribe)
    monkeypatch.setattr(upgrade_weak_evidence_asr, "_low_quality_transcription_reason", lambda _result: "")

    result = upgrade_weak_evidence_asr._transcribe_task(
        {"file_path": "slice.wav"},
        {"engine": "faster_whisper", "model_size": "large-v3"},
        {"asr": {"language": "ja"}},
        "cpu",
        2,
    )

    assert calls[0][1]["inference_workers"] == 2
    assert result["reason"] == ""
    assert result["elapsed_seconds"] >= 0
    assert result["started_at"] and result["finished_at"]
