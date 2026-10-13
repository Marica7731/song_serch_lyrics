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
