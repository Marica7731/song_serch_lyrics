from __future__ import annotations

import re


def to_kana(text: str) -> str:
    try:
        import jaconv

        return jaconv.kata2hira(jaconv.normalize(text))
    except ImportError:
        cleaned = re.sub(r"\s+", " ", text).strip().lower()
        return cleaned
