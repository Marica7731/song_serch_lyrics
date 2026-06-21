from __future__ import annotations

from abc import ABC, abstractmethod


class FallbackEngine(ABC):
    @abstractmethod
    def transcribe(self, file_path: str) -> dict:
        raise NotImplementedError
