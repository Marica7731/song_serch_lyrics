from __future__ import annotations

from pathlib import Path

import pytest

from scripts import cohere_asr_worker


def test_adaptive_budget_uses_previous_successful_audio_ratio() -> None:
    budget = cohere_asr_worker._adaptive_timeout_budget(
        audio_seconds=100.0,
        history_audio_seconds=50.0,
        history_inference_seconds=10.0,
        history_samples=4,
    )

    assert budget["expected_seconds"] == pytest.approx(20.0)
    assert budget["timeout_seconds"] == pytest.approx(40.0)
    assert budget["baseline_samples"] == 4


def test_adaptive_budget_has_a_finite_cold_start() -> None:
    budget = cohere_asr_worker._adaptive_timeout_budget(
        audio_seconds=300.0,
        history_audio_seconds=0.0,
        history_inference_seconds=0.0,
        history_samples=0,
    )

    assert budget["baseline_samples"] == 8
    assert budget["timeout_seconds"] == pytest.approx(
        max(
            cohere_asr_worker.ASR_SAMPLE_TIMEOUT_FLOOR_SECONDS,
            2.0 * 300.0 * cohere_asr_worker.COHERE_ASR_JA_MPS_REFERENCE_RTF,
        )
    )


class _FakeWorker:
    def __init__(self, outcomes: list[dict | Exception]):
        self.outcomes = list(outcomes)
        self.restart_count = 0
        self.timeouts: list[float] = []

    def transcribe(self, _audio_path: Path, _language: str, timeout_seconds: float) -> dict:
        self.timeouts.append(timeout_seconds)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def restart(self) -> float:
        self.restart_count += 1
        return 0.0


def test_adaptive_timeout_retries_one_sample_once() -> None:
    budget = {
        "audio_seconds": 30.0,
        "baseline_samples": 4,
        "rtf": 0.2,
        "expected_seconds": 6.0,
        "timeout_seconds": 15.0,
        "timeout_multiplier": 2.0,
        "retry_limit": 1,
    }
    worker = _FakeWorker(
        [
            cohere_asr_worker._SampleTimeout("first budget exceeded", 16.0),
            {"text": "歌詞", "inference_seconds": 5.0, "device": "mps:0"},
        ]
    )

    result, retry_count, attempted, error, attempts = cohere_asr_worker._transcribe_with_adaptive_budget(
        worker,
        Path("sample.wav"),
        "ja",
        budget,
    )

    assert error is None
    assert retry_count == 1
    assert attempted == pytest.approx(21.0)
    assert result is not None and result["text"] == "歌詞"
    assert result["adaptive_timeout"]["retry_count"] == 1
    assert attempts[0]["status"] == "timeout"
    assert attempts[0]["retry_scheduled"] is True
    assert attempts[1]["status"] == "complete"
    assert worker.restart_count == 1
    assert worker.timeouts == [15.0, 15.0]


def test_two_timeouts_are_terminal_after_one_retry() -> None:
    budget = {
        "audio_seconds": 30.0,
        "baseline_samples": 4,
        "rtf": 0.2,
        "expected_seconds": 6.0,
        "timeout_seconds": 15.0,
        "timeout_multiplier": 2.0,
        "retry_limit": 1,
    }
    worker = _FakeWorker(
        [
            cohere_asr_worker._SampleTimeout("first budget exceeded", 15.0),
            cohere_asr_worker._SampleTimeout("second budget exceeded", 15.0),
        ]
    )

    result, retry_count, attempted, error, attempts = cohere_asr_worker._transcribe_with_adaptive_budget(
        worker,
        Path("sample.wav"),
        "ja",
        budget,
    )

    assert result is None
    assert retry_count == 1
    assert attempted == pytest.approx(30.0)
    assert error and "twice" in error
    assert worker.restart_count == 1
    assert attempts[-1]["retry_scheduled"] is False


def test_non_timeout_error_does_not_retry() -> None:
    worker = _FakeWorker([RuntimeError("decoder error")])
    result, retry_count, attempted, error, attempts = cohere_asr_worker._transcribe_with_adaptive_budget(
        worker,
        Path("sample.wav"),
        "ja",
        {
            "audio_seconds": 30.0,
            "expected_seconds": 6.0,
            "timeout_seconds": 15.0,
        },
    )

    assert result is None
    assert retry_count == 0
    assert attempted >= 0.0
    assert "decoder error" in (error or "")
    assert [attempt["status"] for attempt in attempts] == ["failed"]
    assert worker.restart_count == 0
