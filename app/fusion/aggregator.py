from __future__ import annotations

from collections import defaultdict


def aggregate_video_results(all_segment_results: list[list[dict]]) -> list[dict]:
    bucket: dict[str, dict] = defaultdict(
        lambda: {"votes": 0, "melody_score": 0.0, "lyrics_score": 0.0, "final_score": 0.0}
    )
    for segment_candidates in all_segment_results:
        for rank, candidate in enumerate(segment_candidates):
            key = candidate["song_id"]
            bucket[key].update(
                {
                    "song_id": candidate["song_id"],
                    "title": candidate.get("title", ""),
                    "artist": candidate.get("artist", ""),
                }
            )
            bucket[key]["votes"] += max(1, 5 - rank)
            bucket[key]["melody_score"] = max(bucket[key]["melody_score"], candidate.get("melody_score", 0.0))
            bucket[key]["lyrics_score"] = max(bucket[key]["lyrics_score"], candidate.get("lyrics_score", 0.0))
            bucket[key]["final_score"] = max(bucket[key]["final_score"], candidate.get("final_score", 0.0))
    results = list(bucket.values())
    return sorted(results, key=lambda item: (item["votes"], item["final_score"]), reverse=True)
