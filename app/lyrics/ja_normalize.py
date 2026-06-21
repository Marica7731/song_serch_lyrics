from __future__ import annotations

import re

from app.lyrics.kana_converter import to_kana
from app.lyrics.phoneme_converter import to_phoneme


def normalize_ja_lyrics(text: str) -> dict:
    raw = re.sub(r"\s+", " ", (text or "")).strip()
    kana = to_kana(raw)
    phoneme = to_phoneme(kana)
    return {"raw": raw, "kana": kana, "phoneme": phoneme}
