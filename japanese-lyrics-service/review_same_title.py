"""Triage same-title ASR decisions without changing their grades."""

from collections import Counter, defaultdict
from contextlib import closing
import argparse
import json
from pathlib import Path
import sqlite3
import sys

from catalogue import grams, normalized
from snapshot_audit import LRC_TAG, uri


def labels(report):
    return {
        (item["id"] if library["library"] == "culua" else f"daily-song-list/{item['id']}"): item
        for library in report["libraries"] for item in library["items"]
    }


def text_from_fields(plain, synced):
    return normalized(plain or LRC_TAG.sub("", synced or ""))


def overlap(left, right):
    if not left or not right:
        return 0.0
    a, b = grams(left), grams(right)
    if not a or not b:
        return 0.0
    return min(len(a & b) / max(len(a), len(b)), min(len(left), len(right)) / max(len(left), len(right)))


def compare(db, accepted, expected):
    observed = db.execute("""
        SELECT t.name_lower,t.artist_name,l.plain_lyrics,l.synced_lyrics FROM tracks t
        JOIN lyrics l ON l.id=t.last_lyrics_id WHERE t.id=?
    """, (accepted["track_id"],)).fetchone()
    if observed is None:
        raise ValueError("accepted track no longer exists")
    title_key, actual_artist, plain, synced = observed
    expected_artist = normalized(expected["artist"])
    if expected_artist == normalized(actual_artist):
        return "same_normalized_artist", []
    source_text = text_from_fields(plain, synced)
    candidates = []
    for track, artist, album, candidate_plain, candidate_sync in db.execute("""
        SELECT t.id,t.artist_name,t.album_name,l.plain_lyrics,l.synced_lyrics FROM tracks t
        JOIN lyrics l ON l.id=t.last_lyrics_id WHERE t.name_lower=?
    """, (title_key,)):
        if normalized(artist or "") != expected_artist:
            continue
        candidate_text = text_from_fields(candidate_plain, candidate_sync)
        if len(candidate_text) < 60 or len(source_text) < 60:
            continue
        candidates.append({"track_id": track, "album": album,
                           "lyric_overlap": round(overlap(source_text, candidate_text), 4),
                           "exact_lyric_text": candidate_text == source_text})
    if not candidates:
        kind = "expected_artist_lyric_not_found"
    elif max(item["lyric_overlap"] for item in candidates) < 0.45:
        kind = "different_lyric_text"
    elif min(item["lyric_overlap"] for item in candidates) >= 0.86:
        kind = "same_or_near_identical_lyric_text"
    else:
        kind = "mixed_or_inconclusive_lyric_text"
    return kind, sorted(candidates, key=lambda item: -item["lyric_overlap"])


def run(snapshot, coverage, benchmark):
    coverage_doc = json.loads(coverage.read_bytes())
    benchmark_doc = json.loads(benchmark.read_bytes())
    labels_by_key = labels(coverage_doc)
    groups = defaultdict(list)
    for case in benchmark_doc["cases"]:
        accepted = case.get("ordered_strict")
        if case["reference_present"] or not accepted:
            continue
        expected = case["expected_work"]
        if normalized(labels_by_key[expected]["title"]) == normalized(labels_by_key[accepted]["title"]):
            groups[(expected, accepted)].append(case["id"])
    case_counts = Counter()
    pair_counts = Counter()
    pairs = []
    with closing(sqlite3.connect(uri(snapshot), uri=True)) as db:
        for (left, right), events in groups.items():
            expected, accepted = labels_by_key[left], labels_by_key[right]
            outcome, examples = compare(db, accepted, expected)
            case_counts[outcome] += len(events)
            pair_counts[outcome] += 1
            pairs.append({"expected_id": left, "expected_title": expected["title"],
                          "expected_artist": expected["artist"], "accepted_id": right,
                          "accepted_artist": accepted["artist"], "accepted_track_id": accepted["track_id"],
                          "events": events, "outcome": outcome, "other_candidate_tracks": examples})
    return {"same_title_events": sum(case_counts.values()), "same_title_pairs": sum(pair_counts.values()),
            "case_counts": case_counts, "pair_counts": pair_counts,
            "pairs": sorted(pairs, key=lambda pair: (-len(pair["events"]), pair["expected_id"]))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("snapshot", "coverage", "benchmark", "output"):
        parser.add_argument("--" + flag, type=Path, required=True)
    args = parser.parse_args()
    try:
        report = run(args.snapshot, args.coverage, args.benchmark)
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        print(json.dumps({"complete": "same_title_review", **{k: v for k, v in report.items() if k != "pairs"}},
                         ensure_ascii=True), flush=True)
        return 0
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
