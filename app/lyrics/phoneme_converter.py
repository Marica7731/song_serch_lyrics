from __future__ import annotations

import re


def to_phoneme(text: str) -> str:
    kana = re.sub(r"[^\wぁ-んァ-ンー]+", " ", text)
    kana = re.sub(r"\s+", " ", kana).strip()
    return kana
