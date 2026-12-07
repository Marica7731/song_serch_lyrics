"""Compare ordered lyric alignment with archived baseline ASR results."""

from collections import Counter, defaultdict
from contextlib import closing
import argparse
import json
import math
from pathlib import Path
import sqlite3
import sys
import time

from audit_published_asr import load_published_cases
from catalogue import SCHEMA, normalized, shards
from replay_archive import load_archive
from replay_snapshot_coverage import build_index


def retrieve(db, query, total, limit=12):
    tokens = sorted({query[index:index + 4] for index in range(len(query) - 3)})
    matches = defaultdict(list)
    for batch in shards(tokens):
        placeholders = ",".join("?" for _ in batch)
        for gram, lyric in db.execute(f"SELECT gram,lyric_id FROM postings WHERE gram IN ({placeholders})", batch):
            matches[gram].append(lyric)
    scores = defaultdict(float)
    for hits in matches.values():
        weight = math.log2(1 + total / len(hits))
        for lyric in hits:
            scores[lyric] += weight
    return sorted(scores, key=lambda lyric: (-scores[lyric], lyric))[:limit]


def ordered_anchors(query, reference):
    positions = defaultdict(list)
    for pos in range(len(reference) - 3):
        positions[reference[pos:pos + 4]].append(pos)
    anchors = []
    for query_at in range(len(query) - 6):
        matches = positions.get(query[query_at:query_at + 4], ())
        if len(matches) > 12:
            continue
        for ref_at in matches:
            if query_at and ref_at and query[query_at - 1] == reference[ref_at - 1]:
                continue
            length = 4
            while (query_at + length < len(query) and ref_at + length < len(reference)
                   and query[query_at + length] == reference[ref_at + length]):
                length += 1
            if length >= 7 and len(set(query[query_at:query_at + length])) >= 4:
                anchors.append((query_at, ref_at, length))
    best = []
    for i, (query_at, ref_at, length) in enumerate(anchors):
        previous = max(
            (best[j] for j, (q, r, old_len) in enumerate(anchors[:i])
             if q + old_len <= query_at and r + old_len <= ref_at),
            default=(0, 0, 0),
        )
        best.append((previous[0] + length, max(length, previous[1]), previous[2] + 1))
    if not best:
        return 0, 0, 0, 0.0
    covered, longest, count = max(best)
    return covered, longest, count, covered / len(reference)


def rerank(db, query, retrieved, cache):
    missing = [lyric for lyric in retrieved if lyric not in cache]
    if missing:
        placeholders = ",".join("?" for _ in missing)
        for lyric, work, body in db.execute(f"SELECT id,work_id,body FROM lyrics WHERE id IN ({placeholders})", missing):
            cache[lyric] = work, normalized(body)
    best = {}
    for lyric in retrieved:
        work, reference = cache[lyric]
        covered, longest, count, ratio = ordered_anchors(query, reference)
        evidence = (covered + longest / 4, covered, longest, count, ratio)
        if work not in best or evidence > best[work]:
            best[work] = evidence
    return sorted(best.items(), key=lambda row: row[1], reverse=True)


def decision(ranked, strict):
    if not ranked:
        return None
    work, (weight, covered, longest, count, ratio) = ranked[0]
    if strict:
        enough = covered >= 53 and longest >= 12 and (count >= 4 or longest >= 36) and ratio >= 0.075
        gap = 0.72
    else:
        enough = covered >= 32 and longest >= 9 and (count >= 3 or longest >= 28) and ratio >= 0.045
        gap = 0.83
    if not enough or (len(ranked) > 1 and ranked[1][1][0] >= gap * weight):
        return None
    return work


def approximate_anchors(query, reference, align):
    """Count disjoint high-similarity windows in the same order in lyric and ASR."""
    anchors = []
    for start in range(0, len(query) - 23, 12):
        window = query[start:start + 24]
        if len(set(window)) < 9:
            continue
        result = align(window, reference, score_cutoff=85)
        if result and result.src_end - result.src_start == len(window) and result.dest_end - result.dest_start >= 19:
            anchors.append((start, result.dest_start, result.dest_end, result.score))
    best = []
    for i, (start, left, right, score) in enumerate(anchors):
        weight, count = max(
            (best[j] for j, (earlier, _, previous_right, _) in enumerate(anchors[:i])
             if earlier + 24 <= start and previous_right <= left),
            default=(0.0, 0),
        )
        best.append((weight + score / 100, count + 1))
    return max(best, default=(0.0, 0))


def approximate_decision(ordered, retrieved, cache, query, align):
    best = {}
    for lyric in retrieved:
        work, reference = cache[lyric]
        result = approximate_anchors(query, reference, align)
        best[work] = max(best.get(work, (0.0, 0)), result)
    ranked = sorted(best.items(), key=lambda row: row[1], reverse=True)
    exact = decision(ordered, False)
    if not ranked or ranked[0][1][1] < 3:
        return None, None
    first, (weight, _) = ranked[0]
    rival = ranked[1][1][0] if len(ranked) > 1 else 0
    clear = first if rival < 0.70 * weight else None
    return clear, clear if clear == exact else None


def count(stats, expected, observed):
    stats["events"] += 1
    stats["correct"] += observed == expected
    stats["wrong"] += bool(observed and observed != expected)
    stats["rejected"] += not observed


def run(args):
    reference_report = json.loads(args.coverage.read_bytes())
    baseline_file = json.loads(args.baseline.read_bytes())
    baseline = {item["id"]: item for item in baseline_file["cases"]}
    if args.published_evidence:
        published = json.loads(args.published_evidence.read_bytes())
        if published.get("inventorySha256") != reference_report["inventory_sha256"]:
            raise ValueError("published benchmark belongs to another inventory")
        cases = load_published_cases(published, args.prompts)
    else:
        cases, _ = load_archive(args.evidence, args.run_root, args.songlists)
    credits = None
    if args.credits:
        credit_doc = json.loads(args.credits.read_bytes())
        if credit_doc.get("provider") != "lrclib":
            raise ValueError("unexpected reference provider")
        credits = {(item["workId"], item["referenceId"]): item for item in credit_doc["items"]}
    if args.approximate:
        from rapidfuzz.fuzz import partial_ratio_alignment
    if len(cases) != len(baseline) or {case["id"] for case in cases} != set(baseline):
        raise ValueError("the replay and baseline must use exactly the same archived events")
    totals = defaultdict(Counter)
    output = []
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        imported = build_index(args.snapshot, reference_report, db, credits)
        if len(imported) != baseline_file["indexed_works"]:
            raise ValueError("the replay and baseline must use the same reference corpus")
        print(json.dumps({"start": "ordered_matches", "events": len(cases), "indexed_works": len(imported)}), flush=True)
        started = time.monotonic()
        cache = {}
        for case in cases:
            original = baseline[case["id"]]
            if original["expected_work"] != case["expected"]["id"]:
                raise ValueError("baseline work labels changed")
            expected = original.get("expected_index_work", original["expected_work"])
            if "reference_present" in original and original["reference_present"] != (expected in imported):
                raise ValueError("baseline work and candidate index disagree")
            cohort = "reference_present" if expected in imported else "reference_absent"
            query = "".join(map(normalized, case["segments"]))
            retrieved = retrieve(db, query, len(imported))
            ranked = rerank(db, query, retrieved, cache)
            labels = {"baseline": original["observed_work"], "ordered": decision(ranked, False),
                      "ordered_strict": decision(ranked, True)}
            if args.approximate:
                labels["approximate"], labels["agreement"] = approximate_decision(
                    ranked, retrieved[:6], cache, query, partial_ratio_alignment,
                )
                labels["baseline_then_approximate"] = labels["baseline"] or labels["approximate"]
            rank = next((i for i, (work, _) in enumerate(ranked, 1) if work == expected), None)
            totals[cohort]["in_retrieved"] += rank is not None
            totals[cohort]["ranked_first"] += rank == 1
            for method, answer in labels.items():
                count(totals[method], expected, answer)
                count(totals[f"{method}_{cohort}"], expected, answer)
            output.append({"id": case["id"], "expected_work": expected, "reference_present": expected in imported,
                           "candidate_rank": rank, **labels})
            if len(output) % 500 == 0:
                print(json.dumps({"checkpoint": len(output), "events": len(cases),
                                  "elapsed_seconds": round(time.monotonic() - started)}), flush=True)
    return {"events": len(cases), "indexed_works": len(imported), "results": dict(totals), "cases": output}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("snapshot", "coverage", "baseline", "evidence", "run-root", "songlists", "output"):
        parser.add_argument("--" + flag, type=Path, required=True)
    for flag in ("credits", "published-evidence", "prompts"):
        parser.add_argument("--" + flag, type=Path)
    parser.add_argument("--approximate", action="store_true")
    args = parser.parse_args()
    if bool(args.published_evidence) != bool(args.prompts):
        parser.error("published benchmark requires --published-evidence and --prompts")
    try:
        report = run(args)
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, ensure_ascii=True, separators=(",", ":"))
            stream.write("\n")
        print(json.dumps({"complete": "ordered_snapshot_benchmark", **{k: v for k, v in report.items() if k != "cases"}}))
        return 0
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
