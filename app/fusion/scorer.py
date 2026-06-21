from __future__ import annotations


def score_candidate(
    melody_score: float,
    lyrics_score: float,
    consistency_score: float,
    confidence_score: float,
    weights: dict,
) -> float:
    return round(
        melody_score * weights.get("melody_weight", 0.5)
        + lyrics_score * weights.get("lyrics_weight", 0.35)
        + consistency_score * weights.get("consistency_weight", 0.10)
        + confidence_score * weights.get("confidence_weight", 0.05),
        6,
    )
