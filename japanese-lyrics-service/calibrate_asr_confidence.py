"""Calibrate an experimental lyric reranker on disjoint archived song groups."""

from collections import Counter
from copy import deepcopy
from contextlib import closing
import argparse
from hashlib import sha256
import json
import math
import re
from pathlib import Path
import sqlite3
import sys
import time

from sklearn.ensemble import HistGradientBoostingClassifier

from catalogue import SCHEMA, normalized
from compare_ordered_matches import decision, ordered_anchors, rerank, retrieve
from replay_archive import load_archive
from replay_snapshot_coverage import build_index


def group(work):
    bucket = int.from_bytes(sha256(work.encode()).digest()[:4], "big") % 10
    return "train" if bucket < 6 else "calibration" if bucket < 8 else "holdout"


def candidate_features(ranked, query_length):
    rows = []
    for index, (_, evidence) in enumerate(ranked):
        score, covered, longest, anchors, fraction = evidence
        other = ranked[1 if index == 0 else 0][1][0] if len(ranked) > 1 else 0
        rows.append((
            score, covered, longest, anchors, fraction, covered / max(1, query_length), math.log1p(query_length),
            score - other, score / max(1, other), covered / max(1, anchors), longest / max(1, covered),
            index + 1,
        ))
    return rows


KANA_ONLY = re.compile(r"[^ぁ-ゖ]")


def kana_features(query, retrieved, reference_cache, kana_cache, ranked):
    kana_query = KANA_ONLY.sub("", query)
    best = {}
    for lyric_id in retrieved:
        work, reference = reference_cache[lyric_id]
        if lyric_id not in kana_cache:
            kana_cache[lyric_id] = KANA_ONLY.sub("", reference)
        covered, longest, anchors, fraction = ordered_anchors(kana_query, kana_cache[lyric_id])
        features = covered, longest, anchors, fraction
        if work not in best or features > best[work]:
            best[work] = features
    rows = []
    strongest = sorted(best.items(), key=lambda item: item[1], reverse=True)[:2]
    for work, _ in ranked:
        covered, longest, anchors, fraction = best[work]
        competitor = next((evidence[0] for alternative, evidence in strongest if alternative != work), 0)
        rows.append((covered, longest, anchors, fraction, covered / max(1, len(kana_query)),
                     covered - competitor, len(kana_query) / max(1, len(query))))
    return rows


def collect(snapshot, report, raw_credits, cases, *, compare_kana=False):
    if raw_credits.get("provider") != "lrclib":
        raise ValueError("unexpected credit provider")
    credits = {(entry["workId"], entry["referenceId"]): entry for entry in raw_credits["items"]}
    rows = []
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        indexed = build_index(snapshot, report, db, credits)
        print(json.dumps({"start": "calibration_features", "indexed_works": len(indexed), "events": len(cases)}), flush=True)
        started = time.monotonic()
        cache = {}
        kana_cache = {}
        for case in cases:
            expected = case["expected"]["id"]
            query = "".join(map(normalized, case["segments"]))
            retrieved = retrieve(db, query, len(indexed))
            ranked = rerank(db, query, retrieved, cache)
            rows.append({"id": case["id"], "work": expected, "group": group(expected),
                         "reference_present": expected in indexed, "candidates": [work for work, _ in ranked],
                         "features": candidate_features(ranked, len(query)), "ordered_strict": decision(ranked, True)})
            if compare_kana:
                rows[-1]["kana_features"] = kana_features(query, retrieved, cache, kana_cache, ranked)
            if len(rows) % 1000 == 0:
                print(json.dumps({"checkpoint": len(rows), "elapsed_seconds": round(time.monotonic() - started)}), flush=True)
    return len(indexed), rows


def train_classifier(rows):
    samples = [row for row in rows if row["group"] == "train"]
    features = [candidate for row in samples for candidate in row["features"]]
    labels = [candidate == row["work"] for row in samples for candidate in row["candidates"]]
    if not labels or len(set(labels)) != 2:
        raise ValueError("calibration needs both real positive and negative archived candidates")
    estimator = HistGradientBoostingClassifier(
        max_leaf_nodes=15, max_iter=120, min_samples_leaf=25, l2_regularization=1.0,
        # Validation comes from complete works held out below.
        early_stopping=False, random_state=31,
    )
    estimator.fit(features, labels)
    return estimator


def score(estimator, rows):
    features = [candidate for row in rows for candidate in row["features"]]
    scores = iter(estimator.predict_proba(features)[:, 1].tolist())
    for row in rows:
        scored = [(next(scores), candidate) for candidate in row["candidates"]]
        probability, best = max(scored, default=(None, None))
        row["candidate_work"] = best
        row["candidate_score"] = probability
        del row["features"]
        del row["candidates"]


def tally(rows, answer_for):
    result = Counter()
    for row in rows:
        answer = answer_for(row)
        result["events"] += 1
        result["reference_absent"] += not row["reference_present"]
        if answer is None:
            result["rejected"] += 1
        elif answer == row["work"]:
            result["correct"] += 1
        else:
            result["wrong"] += 1
            result["wrong_when_reference_absent"] += not row["reference_present"]
    accepted = result["correct"] + result["wrong"]
    return {**result, "accepted": accepted,
            "precision": result["correct"] / accepted if accepted else None,
            "overall_correct_rate": result["correct"] / result["events"],
            "acceptance_rate": accepted / result["events"]}


def choose_threshold(rows, target):
    candidates = sorted(
        (row for row in rows if row["candidate_score"] is not None),
        key=lambda row: row["candidate_score"], reverse=True,
    )
    count = correct = 0
    chosen = None
    for index, row in enumerate(candidates):
        count += 1
        correct += row["candidate_work"] == row["work"]
        value = row["candidate_score"]
        if index + 1 < len(candidates) and candidates[index + 1]["candidate_score"] == value:
            continue
        if count >= 30 and correct / count >= target:
            chosen = value
    return chosen


def threshold_answer(row, threshold):
    score = row["candidate_score"]
    return row["candidate_work"] if threshold is not None and score is not None and score >= threshold else None


def fit_and_evaluate(rows):
    model = train_classifier(rows)
    score(model, rows)
    calibration = [row for row in rows if row["group"] == "calibration"]
    holdout = [row for row in rows if row["group"] == "holdout"]
    policies = {}
    for precision in (0.95, 0.97, 0.99):
        threshold = choose_threshold(calibration, precision)
        policies[str(precision)] = {"threshold": threshold,
                                    "calibration": tally(calibration, lambda row: threshold_answer(row, threshold)),
                                    "holdout": tally(holdout, lambda row: threshold_answer(row, threshold))}
    return {"maximum_score_holdout": tally(holdout, lambda row: row["candidate_work"]),
            "policies": policies}


def benchmark(args):
    coverage = json.loads(args.coverage.read_bytes())
    credits = json.loads(args.credits.read_bytes())
    cases, totals = load_archive(args.evidence, args.run_root, args.songlists)
    indexed_count, rows = collect(args.snapshot, coverage, credits, cases, compare_kana=args.compare_kana)
    report = {"archive": totals, "indexed_works": indexed_count,
              "events_by_partition": dict(Counter(row["group"] for row in rows)),
              "works_by_partition": {name: len({row["work"] for row in rows if row["group"] == name})
                                     for name in ("train", "calibration", "holdout")},
              "ordered_strict_holdout": tally([row for row in rows if row["group"] == "holdout"],
                                               lambda row: row["ordered_strict"])}
    if args.compare_kana:
        augmented = deepcopy(rows)
        for row in augmented:
            row["features"] = [baseline + kana for baseline, kana in
                               zip(row["features"], row.pop("kana_features"), strict=True)]
        for row in rows:
            row.pop("kana_features")
    report.update(fit_and_evaluate(rows))
    if args.compare_kana:
        report["with_kana"] = fit_and_evaluate(augmented)
        for baseline, kana in zip(rows, augmented, strict=True):
            baseline["kana_candidate_work"] = kana["candidate_work"]
            baseline["kana_candidate_score"] = kana["candidate_score"]
    report["cases"] = rows
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("snapshot", "coverage", "credits", "evidence", "run-root", "songlists", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--compare-kana", action="store_true")
    args = parser.parse_args()
    try:
        result = benchmark(args)
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, ensure_ascii=False, separators=(",", ":"))
            stream.write("\n")
        print(json.dumps({"complete": "confidence_calibration", **{k: v for k, v in result.items() if k != "cases"}}))
        return 0
    except (OSError, KeyError, ValueError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
