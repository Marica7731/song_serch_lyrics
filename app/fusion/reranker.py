from __future__ import annotations

from app.fusion.scorer import score_candidate


def fuse_candidates(melody_candidates: list[dict], lyrics_candidates: list[dict], segment_meta: dict, weights: dict | None = None) -> list[dict]:
    weights = weights or {}
    merged: dict[str, dict] = {}
    for item in melody_candidates:
        merged[item["song_id"]] = {**item}
    for item in lyrics_candidates:
        merged.setdefault(item["song_id"], {}).update(item)
    for item in merged.values():
        melody_score = float(item.get("melody_score", 0.0))
        lyrics_score = float(item.get("lyrics_score", 0.0))
        consistency = 1.0 if melody_score > 0 and lyrics_score > 0 else 0.0
        confidence = float(segment_meta.get("confidence", 0.0))
        item["final_score"] = score_candidate(melody_score, lyrics_score, consistency, confidence, weights)
    return sorted(merged.values(), key=lambda candidate: candidate.get("final_score", 0.0), reverse=True)
