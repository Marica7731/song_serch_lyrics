from __future__ import annotations

import re


def _dedupe_long_vowels(text: str) -> str:
    return re.sub(r"(.)\1{2,}", r"\1\1", text or "")


def build_search_suggestions(text: str, kana: str) -> list[str]:
    clean_text = _dedupe_long_vowels(re.sub(r"\s+", " ", text or "").strip())
    clean_kana = _dedupe_long_vowels(re.sub(r"\s+", " ", kana or "").strip())
    suggestions = []
    if clean_text:
        suggestions.append(clean_text[:60].strip())
    if clean_kana and clean_kana != clean_text:
        suggestions.append(clean_kana[:40].strip())
    return [item for item in suggestions if item]
