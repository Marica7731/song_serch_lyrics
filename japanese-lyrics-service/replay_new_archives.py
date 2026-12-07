"""Replay new timeline archives without using their settled songlists as queries."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import sys

from catalogue import SCHEMA, identify, normalized
from compare_ordered_matches import decision, rerank, retrieve
from replay_archive import srt_segments, srt_time, timed_srt_segments
from replay_snapshot_coverage import build_index, covered_identities, reference_selection
from timed_lookup import identify_timed, validate_cues

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.songfind.comment_precheck import TimelinePair, _group_all_timeline_pairs
from scripts.archive_timeline_songlists import SOURCE
from scripts.validate_final_songlists import (
    MAIN_LINE_RE, PENDING_MARKERS, RANGE_LINE_RE, START_LINE_RE,
    TEXT_BLOCK_RE, UNRESOLVED_MARKERS, _parse_block,
)

SRT_NAME = re.compile(r"(V1-\d+)_([A-Za-z0-9_-]{11})\..*\.srt")


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def collect(run_dir, songlist, known_events, known_titles, counts, *, medleys=None):
    run_number = int(re.search(r"_Timeline(\d+)_", run_dir.name)[1])
    stem = f"Timeline {run_number}"
    groups = _group_all_timeline_pairs([
        TimelinePair(stem, run_dir / f"{stem}.edl", run_dir / f"{stem}.ale"),
    ])
    srt_paths = defaultdict(list)
    for srt in sorted((run_dir / "asr_work").rglob("*.srt")):
        match = SRT_NAME.fullmatch(srt.name)
        if match:
            srt_paths[match.groups()].append(srt)
    block = songlist.read_text(encoding="utf-8-sig")
    headers = list(SOURCE.finditer(block))
    if not headers or len({header[2] for header in headers}) != len(headers):
        raise ValueError(f"{songlist.name}: missing or duplicate source headings")
    for index, header in enumerate(headers):
        source = header[2]
        section = block[header.end():headers[index + 1].start() if index + 1 < len(headers) else len(block)]
        blocks = TEXT_BLOCK_RE.findall(section)
        if len(blocks) != 3 or source not in groups:
            raise ValueError(f"{songlist.name}: missing source or songlist blocks for {source}")
        main, starts, ranges = (
            _parse_block(value, pattern, songlist, source)
            for value, pattern in zip(blocks, (MAIN_LINE_RE, START_LINE_RE, RANGE_LINE_RE), strict=True)
        )
        event_by_span = defaultdict(list)
        for event in groups[source]:
            event_by_span[event.src_in, event.src_out].append(f"V1-{event.index:04d}")
        claimed = set()
        partial = defaultdict(list)
        for title, start, span in zip(main, starts, ranges, strict=True):
            counts["settled_songlist_rows"] += 1
            identity = title["index"], title["title"], title["artist"]
            if any(tuple(row[k] for k in ("index", "title", "artist")) != identity for row in (start, span)):
                raise ValueError(f"{songlist.name}: songlist blocks disagree for {source} {title['index']}")
            if start["start"] != span["start"]:
                raise ValueError(f"{songlist.name}: songlist starting times disagree for {source}")
            if any(marker in value for value in identity[1:] for marker in UNRESOLVED_MARKERS + PENDING_MARKERS):
                counts["unresolved_songlist_row"] += 1
                continue
            events = event_by_span[span["start"], span["end"]]
            if len(events) != 1 or events[0] in claimed:
                counts["no_unique_exact_edl_range"] += 1
                if medleys is not None and not events:
                    left, right = srt_time(span["start"]), srt_time(span["end"])
                    enclosing = [event for event in groups[source]
                                 if srt_time(event.src_in) <= left < right <= srt_time(event.src_out)]
                    if len(enclosing) == 1:
                        partial[f"V1-{enclosing[0].index:04d}"].append({
                            "title": title["title"], "artist": title["artist"], "start": left, "end": right,
                        })
                continue
            event = events[0]
            claimed.add(event)
            if (run_dir.name, event) in known_events:
                counts["previously_seen_event"] += 1
                continue
            paths = srt_paths[event, source]
            if len(paths) != 1:
                counts["missing_or_multiple_srt"] += 1
                continue
            timed = timed_srt_segments(paths[0]) if medleys is not None else None
            segments = srt_segments(paths[0]) if timed is None else [cue["text"] for cue in timed]
            if not segments:
                counts["no_japanese_cues"] += 1
                continue
            pair = tuple(map(normalized, identity[1:]))
            counts["replayed"] += 1
            yield {
                "id": f"{run_dir.name}/{event}",
                "source": source,
                "start": span["start"], "end": span["end"],
                "archive": songlist.name, "srt_sha256": digest(paths[0]),
                "title": title["title"], "artist": title["artist"], "identity": pair,
                "title_absent_from_previous_archive": pair[0] not in known_titles,
                "segments": segments,
                **({"timed": timed} if timed is not None else {}),
            }
        if medleys is not None:
            for event, rows in partial.items():
                paths = srt_paths[event, source]
                final = sorted(rows, key=lambda row: row["start"])
                if (len(final) < 2 or event in claimed or (run_dir.name, event) in known_events
                        or len(paths) != 1 or any(a["end"] > b["start"] for a, b in zip(final, final[1:]))):
                    continue
                cues = timed_srt_segments(paths[0])
                if cues:
                    medleys.append({"id": f"{run_dir.name}/{event}", "source": source, "archive": songlist.name,
                                    "srt_sha256": digest(paths[0]), "expected": final, "timed": cues})


def score_timed(db, cues, expected, totals):
    result = identify_timed(db, validate_cues(cues))
    actual_order = [match["work"]["id"] for match in result["matches"]]
    collapsed = list(dict.fromkeys(actual_order))
    totals["clips"] += 1
    totals["expected_works"] += len(expected)
    if any(len(group) != 1 for group in expected):
        totals["clips_without_unique_reference"] += 1
    known = [next(iter(group)) for group in expected if len(group) == 1]
    totals["matched_works"] += len(set(known) & set(collapsed))
    totals["unmatched_or_extra_outputs"] += len(set(collapsed) - set().union(*expected))
    totals["fully_correct_in_order"] += len(known) == len(expected) and actual_order == known
    totals["clips_without_answer"] += not actual_order
    return result


def run(args):
    old = json.loads(args.previous.read_bytes())
    known_events = {(e["run"], e["event"]) for entry in old["entries"] for e in entry["evidence"]}
    known_titles = {
        normalized(row["title"]) for entry in old["entries"] for row in (entry, *entry["evidence"])
    }
    reviewed = json.loads(args.credits.read_bytes())
    coverage = json.loads(args.coverage.read_bytes())
    if reviewed["inventory"] != old["inventory"] or digest(args.previous.with_name(old["inventory"])) != coverage["inventory_sha256"]:
        raise ValueError("coverage, credits and previous evidence must use the same inventory")
    credits = {(e["workId"], e["referenceId"]): e for e in reviewed["items"]}
    for credit in credits.values():
        known_titles.update(normalized(credit[key]) for key in ("title", "officialTitle", "referenceTitle") if credit.get(key))
    counts = Counter()
    medleys = [] if args.compare_timed else None
    cases = [
        case for run_dir, songlist in args.archive
        for case in collect(Path(run_dir), Path(songlist), known_events, known_titles, counts, medleys=medleys)
    ]
    if not cases or len({case["id"] for case in cases}) != len(cases):
        raise ValueError("no unique new archived ASR events")
    print(json.dumps({"start": "new_archive_replay", "admission": counts}), flush=True)
    results = defaultdict(Counter)
    endpoint_results = Counter()
    timed_results, medley_results = Counter(), Counter()
    medley_cases = []
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        imported = build_index(args.snapshot, coverage, db, credits,
                               include_reviewed_variants=args.include_reviewed_variants)
        lyric_record_count = db.execute("SELECT count(*) FROM lyrics").fetchone()[0]
        _, linked = reference_selection(coverage, credits)
        identities = covered_identities(linked, credits)
        for row in db.execute("SELECT id,title,artist FROM works"):
            identities[normalized(row["title"]), normalized(row["artist"])].add(row["id"])
        print(json.dumps({"indexed_works": len(imported)}), flush=True)
        cache = {}
        output = []
        for case in cases:
            answer = identities[case["identity"]]
            segments = case.pop("segments")
            timed = case.pop("timed", None)
            case.pop("identity")
            baseline = identify(db, segments, include_review_candidates=True)
            shortlist = baseline.get("candidates", [])
            if baseline["status"] == "needs_review" and shortlist:
                endpoint_results["review_with_candidates"] += 1
                if len(answer) == 1 and any(row["work_id"] in answer for row in shortlist):
                    endpoint_results["review_with_correct_catalogue_candidate"] += 1
            returned = baseline.get("work", {})
            endpoint_results[baseline["status"]] += 1
            if baseline["status"] == "confirmed":
                if not all(returned.get(field) and returned.get("sources", {}).get(field)
                           for field in ("title", "artist", "release")):
                    raise ValueError("confirmed response is missing official metadata")
                if returned["id"] in answer and len(answer) == 1:
                    endpoint_results["confirmed_correct_catalogue_work"] += 1
                else:
                    endpoint_results["confirmed_work_without_exact_songlist_match"] += 1
            query = "".join(map(normalized, segments))
            ranked = rerank(db, query, retrieve(db, query, lyric_record_count), cache)
            candidates = {
                "baseline": baseline.get("work", {}).get("id"),
                "ordered": decision(ranked, False),
                "ordered_strict": decision(ranked, True),
            }
            answer_state = ("exact_reference_missing" if not answer else
                            "exact_reference_ambiguous" if len(answer) > 1 else "exact_reference_present")
            cohorts = ["all", answer_state]
            if case["title_absent_from_previous_archive"]:
                cohorts.append("title_absent_from_previous_archive")
            for method, candidate in candidates.items():
                if not candidate:
                    status = "rejected"
                elif len(answer) > 1:
                    status = "ambiguous_label"
                elif candidate in answer:
                    status = "correct_title_artist"
                else:
                    status = "title_artist_mismatch"
                for cohort in cohorts:
                    results[f"{method}/{cohort}"][status] += 1
            output.append(case | {
                "reference_state": answer_state, "expected_exact_ids": sorted(answer),
                "candidates": candidates, "top_candidate_ids": [work for work, _ in ranked[:3]],
                "endpoint": {"status": baseline["status"], "work": returned, "review_candidates": shortlist,
                             "lyric_reference": baseline.get("lyric_reference")},
                **({"timed_result": score_timed(db, timed, [answer], timed_results)} if timed is not None else {}),
            })
        for case in medleys or ():
            timed = case.pop("timed")
            expected = [identities[normalized(row["title"]), normalized(row["artist"])] for row in case["expected"]]
            medley_cases.append(case | {"timed_result": score_timed(db, timed, expected, medley_results)})
    return {
        "archive_inputs": [{"run": Path(run).name, "file": Path(md).name, "sha256": digest(Path(md))}
                           for run, md in args.archive],
        "coverage_sha256": digest(args.coverage), "credits_sha256": digest(args.credits),
        "previous_archive_sha256": digest(args.previous), "indexed_works": len(imported),
        "indexed_lyric_records": lyric_record_count,
        "admission": counts, "results": dict(results), "endpoint_results": endpoint_results, "cases": output,
        **({"timed_results": timed_results, "medley_results": medley_results, "medley_cases": medley_cases}
           if medleys is not None else {}),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("snapshot", "coverage", "previous", "credits", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--archive", action="append", nargs=2, metavar=("RUN_DIR", "SONGLIST"), required=True)
    parser.add_argument("--include-reviewed-variants", action="store_true")
    parser.add_argument("--compare-timed", action="store_true")
    args = parser.parse_args()
    report = run(args)
    with args.output.open("x", encoding="utf-8") as destination:
        json.dump(report, destination, ensure_ascii=False, indent=2)
        destination.write("\n")
    print(json.dumps({"complete": "new_archive_replay", **{k: v for k, v in report.items() if k != "cases"}}))


if __name__ == "__main__":
    main()
