from __future__ import annotations

import math
from typing import Iterable

import numpy as np

from app.db.song_store import SongStore


def _cosine(a: Iterable[float], b: Iterable[float]) -> float:
    va = np.array(list(a), dtype=float)
    vb = np.array(list(b), dtype=float)
    denom = (math.sqrt(float(np.dot(va, va))) * math.sqrt(float(np.dot(vb, vb)))) or 1.0
    return float(np.dot(va, vb) / denom)


def search_melody(vec: list[float], top_k: int = 50, song_store: SongStore | None = None) -> list[dict]:
    if not song_store:
        return []
    candidates = []
    for song in song_store.iter_songs():
        ref_vec = song.get("melody_vector")
        if not ref_vec:
            continue
        score = _cosine(vec, ref_vec)
        candidates.append(
            {
                "song_id": song["song_id"],
                "title": song.get("title", ""),
                "artist": song.get("artist", ""),
                "melody_score": round(score, 6),
            }
        )
    return sorted(candidates, key=lambda item: item["melody_score"], reverse=True)[:top_k]
