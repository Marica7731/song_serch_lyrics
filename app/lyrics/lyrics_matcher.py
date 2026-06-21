from __future__ import annotations

from collections import Counter

from app.db.song_store import SongStore


def _char_ngrams(text: str, n: int = 2) -> Counter:
    text = text or ""
    grams = [text[idx : idx + n] for idx in range(max(0, len(text) - n + 1))]
    return Counter(grams)


def _dice(a: Counter, b: Counter) -> float:
    overlap = sum((a & b).values())
    total = sum(a.values()) + sum(b.values())
    return (2.0 * overlap / total) if total else 0.0


def search_lyrics(norm_obj: dict, top_k: int = 50, song_store: SongStore | None = None) -> list[dict]:
    if not song_store:
        return []
    query = _char_ngrams(norm_obj.get("kana") or norm_obj.get("raw") or "")
    results = []
    for song in song_store.iter_songs():
        target = song.get("lyrics_kana") or song.get("lyrics_raw") or ""
        score = _dice(query, _char_ngrams(target))
        if score <= 0:
            continue
        results.append(
            {
                "song_id": song["song_id"],
                "title": song.get("title", ""),
                "artist": song.get("artist", ""),
                "lyrics_score": round(score, 6),
            }
        )
    return sorted(results, key=lambda item: item["lyrics_score"], reverse=True)[:top_k]
