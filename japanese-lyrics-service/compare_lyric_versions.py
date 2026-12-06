"""Replay ASR with additional lyric versions tied to the same catalogue work."""

from collections import Counter
from contextlib import closing
import argparse
import json
from pathlib import Path
import sqlite3
import sys
import time

from catalogue import SCHEMA, grams, import_record, normalized, shards
from evaluate import evaluate
from replay_archive import load_archive
from replay_snapshot_coverage import build_index, chosen_references
from snapshot_audit import KANA, LRC_TAG, uri


def lyric_text(plain, synced):
    body = plain if KANA.search(plain or "") else LRC_TAG.sub("", synced or "")
    return body if KANA.search(body or "") else None


def variant_distance(candidate, existing):
    if not candidate or candidate in existing:
        return False
    new = grams(candidate)
    if len(new) < 25:
        return False
    similarities = []
    for text in existing:
        old = grams(text)
        similarities.append(len(old & new) / len(old | new))
    return 0.28 <= max(similarities, default=0) < 0.97


def import_variants(snapshot, target, report, limit, credits):
    works = chosen_references(report, credits)
    by_track = {row["track_id"]: (work_id, row) for work_id, row in works.items()}
    if len(by_track) != len(works):
        raise ValueError("baseline has overlapping source track IDs")
    texts = {row["work_id"]: [normalized(row["body"])] for row in target.execute("SELECT work_id,body FROM lyrics")}
    used_tracks = set(by_track)
    counts = Counter()
    with closing(sqlite3.connect(uri(snapshot), uri=True)) as source:
        for block in shards(sorted(by_track), 100):
            placeholders = ",".join("?" for _ in block)
            matches = source.execute(f"""
                SELECT seed.id, t.id, l.plain_lyrics, l.synced_lyrics
                FROM tracks seed
                CROSS JOIN tracks t INDEXED BY idx_tracks_metadata_no_album
                JOIN lyrics l ON l.id=t.last_lyrics_id
                WHERE seed.id IN ({placeholders})
                  AND seed.name_lower=t.name_lower AND seed.artist_name_lower=t.artist_name_lower
                  AND t.id<>seed.id
                ORDER BY seed.id,t.id
            """, block)
            with target:
                for anchor, track, plain, synced in matches:
                    counts["candidate_tracks"] += 1
                    work_id, item = by_track[anchor]
                    known = texts[work_id]
                    if track in used_tracks or len(known) > limit:
                        continue
                    body = lyric_text(plain, synced)
                    if not body:
                        continue
                    text = normalized(body)
                    if not variant_distance(text, known):
                        continue
                    import_record(target, {
                        "language": "ja", "provider": "lrclib", "source_id": str(track),
                        "source_url": f"https://lrclib.net/api/get/{track}", "lyrics": body,
                        "work": {"id": work_id, "title": item["title"], "artist": item["artist"]},
                    })
                    used_tracks.add(track)
                    known.append(text)
                    counts["extra_versions"] += 1
    counts["works_with_extra_versions"] = sum(len(versions) > 1 for versions in texts.values())
    return dict(counts)


def compare(snapshot, report_path, credits_path, baseline_path, evidence, run_root, songlists, limit):
    report = json.loads(report_path.read_bytes())
    credits_doc = json.loads(credits_path.read_bytes())
    if credits_doc.get("provider") != "lrclib":
        raise ValueError("unexpected credit provider")
    credits = {(entry["workId"], entry["referenceId"]): entry for entry in credits_doc["items"]}
    baseline_doc = json.loads(baseline_path.read_bytes())
    before = {row["id"]: row for row in baseline_doc["cases"]}
    cases, readiness = load_archive(evidence, run_root, songlists)
    if len(cases) != len(before) or {row["id"] for row in cases} != before.keys():
        raise ValueError("archived events do not match the baseline")
    totals = Counter()
    comparison = Counter()
    cohort = {"reference_present": Counter(), "reference_absent": Counter()}
    recorded = []
    with closing(sqlite3.connect(":memory:")) as target:
        target.row_factory = sqlite3.Row
        target.execute("PRAGMA foreign_keys=ON")
        target.executescript(SCHEMA)
        imported = build_index(snapshot, report, target, credits)
        if len(imported) != baseline_doc["indexed_works"]:
            raise ValueError("baseline work count changed")
        variations = import_variants(snapshot, target, report, limit, credits)
        print(json.dumps({"start": "variant_replay", "indexed_works": len(imported),
                          "events": len(cases), "variants": variations}), flush=True)
        started = time.monotonic()
        for batch in shards(cases, 50):
            outcome = evaluate(target, batch)
            totals.update(outcome["summary"])
            for case, result in zip(batch, outcome["cases"], strict=True):
                old = before[result["id"]]
                expected = case["expected"]["id"]
                has_reference = expected in imported
                if old["expected_work"] != expected or old["reference_present"] != has_reference:
                    raise ValueError("baseline labels or work coverage changed")
                stats = cohort["reference_present"] if has_reference else cohort["reference_absent"]
                stats["events"] += 1
                stats["correct"] += result["correct_work"]
                stats["wrong"] += result["status"] != "needs_review" and not result["correct_work"]
                stats["rejected"] += result["status"] == "needs_review"
                comparison["newly_correct"] += result["correct_work"] and not old["correct_work"]
                comparison["lost_correct"] += old["correct_work"] and not result["correct_work"]
                recorded.append(result | {"expected_work": expected, "reference_present": has_reference,
                                          "baseline_observed_work": old["observed_work"]})
            if len(recorded) % 500 == 0:
                print(json.dumps({"checkpoint": len(recorded), "events": len(cases),
                                  "elapsed_seconds": round(time.monotonic() - started)}), flush=True)
    return {"archive": readiness, "indexed_works": len(imported), "variations": variations, "summary": totals,
            "baseline_summary": baseline_doc["summary"], "changes": comparison, "cohorts": cohort, "cases": recorded}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("snapshot", "coverage", "credits", "baseline", "evidence", "run-root", "songlists", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--max-extra-per-work", type=int, choices=range(1, 7), default=3)
    args = parser.parse_args()
    try:
        result = compare(args.snapshot, args.coverage, args.credits, args.baseline, args.evidence, args.run_root,
                         args.songlists, args.max_extra_per_work)
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, ensure_ascii=True, separators=(",", ":"))
            stream.write("\n")
        print(json.dumps({"complete": "variant_replay", **{key: val for key, val in result.items() if key != "cases"}}))
        return 0
    except (OSError, KeyError, ValueError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
