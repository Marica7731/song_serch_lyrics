"""Batch full-snapshot ASR candidate retrieval with one read-only lyrics pass."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
import heapq
import json
from pathlib import Path
import re
import sqlite3

from catalogue import normalized, shards
from compare_ordered_matches import ordered_anchors
from replay_archive import srt_segments
from snapshot_audit import KANA, LRC_TAG, uri

ANCHOR_LENGTH = 7
PER_QUERY_SHORTLIST = 64


def anchor_hits(reference, owners):
    return {token for index in range(len(reference) - ANCHOR_LENGTH + 1)
            if (token := reference[index:index + ANCHOR_LENGTH]) in owners}


def asr_queries(report, run_root):
    queries = {}
    for case in report["cases"]:
        run, event = case["id"].split("/")
        if not re.fullmatch(r"\d{8}T\d+_\d+_Timeline\d+_\d+", run) or not re.fullmatch(r"V1-\d+", event):
            raise ValueError("invalid replay event ID")
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", case["source"]):
            raise ValueError("invalid video ID")
        paths = list((run_root / run / "asr_work").rglob(f"{event}_{case['source']}.*.srt"))
        if len(paths) != 1 or sha256(paths[0].read_bytes()).hexdigest() != case["srt_sha256"]:
            raise ValueError(f"archived ASR has changed for {case['id']}")
        segments = list(map(normalized, srt_segments(paths[0])))
        anchors = {
            cue[i:i + ANCHOR_LENGTH] for cue in segments for i in range(0, len(cue) - ANCHOR_LENGTH + 1, 2)
            if len(set(cue[i:i + ANCHOR_LENGTH])) >= 4 and KANA.search(cue[i:i + ANCHOR_LENGTH])
        }
        queries[case["id"]] = "".join(segments), anchors
    return queries


def lyric_body(plain, synced, yaml_text):
    if KANA.search(plain or ""):
        return plain
    if KANA.search(synced or ""):
        return LRC_TAG.sub("", synced)
    if not KANA.search(yaml_text or ""):
        return None
    import yaml

    try:
        parsed = yaml.safe_load(yaml_text)
    except yaml.YAMLError:
        return None
    if not isinstance(parsed, dict):
        return None
    pieces = [parsed[key] for key in ("plain", "synced", "lyrics") if isinstance(parsed.get(key), str)]
    if isinstance(parsed.get("lines"), list):
        pieces.extend(line["text"] for line in parsed["lines"]
                      if isinstance(line, dict) and isinstance(line.get("text"), str))
    body = LRC_TAG.sub("", "\n".join(pieces))
    return body if KANA.search(body) else None


def scan(db, queries):
    owners = defaultdict(list)
    for case_id, (_, anchors) in queries.items():
        for anchor in anchors:
            owners[anchor].append(case_id)
    if not owners:
        raise ValueError("no distinctive ASR anchors")
    candidates = defaultdict(list)
    weights = {anchor: 1 / len(cases) for anchor, cases in owners.items()}
    scanned = japanese = 0
    for lyric_id, track_id, plain, synced, yaml_text in db.execute(
        "SELECT id,track_id,plain_lyrics,synced_lyrics,lyricsfile FROM lyrics",
    ):
        scanned += 1
        if scanned % 100000 == 0:
            print(json.dumps({"scanned": scanned, "japanese_text_rows": japanese}), flush=True)
        body = lyric_body(plain, synced, yaml_text)
        if not body:
            continue
        japanese += 1
        reference = normalized(body)
        matched = anchor_hits(reference, owners)
        scores = defaultdict(float)
        for anchor in sorted(matched):
            for case_id in owners[anchor]:
                scores[case_id] += weights[anchor]
        for case_id, score in scores.items():
            if score < 2.0:
                continue
            shortlist = candidates[case_id]
            entry = score, lyric_id, track_id, reference
            if len(shortlist) < PER_QUERY_SHORTLIST:
                heapq.heappush(shortlist, entry)
            else:
                heapq.heappushpop(shortlist, entry)
    return candidates, scanned, japanese


def candidates_for(db, queries, shortlist, credits):
    track_ids = sorted({row[2] for rows in shortlist.values() for row in rows if row[2] is not None})
    metadata = {}
    for batch in shards(track_ids):
        placeholders = ",".join("?" for _ in batch)
        for row in db.execute(
            f"SELECT id, name, artist_name, album_name, last_lyrics_id FROM tracks WHERE id IN ({placeholders})",
            batch,
        ):
            track, title, artist, album, lyric = row
            metadata[track] = title, artist, album, lyric
    output = {}
    for case_id, (query, _) in queries.items():
        best = {}
        for _, lyric, track, body in shortlist.get(case_id, ()):
            title, artist, album, active_lyric = metadata.get(track, (None, None, None, None))
            if not title or not artist or lyric != active_lyric:
                continue
            official = credits.get((track, normalized(title), normalized(artist)))
            if official:
                title, artist, album = official["title"], official["artist"], official.get("release") or album
            key = normalized(title), normalized(artist)
            covered, longest, count, ratio = ordered_anchors(query, body)
            evidence = covered + longest / 4, covered, longest, count, ratio
            row = {"track_id": track, "title": title, "artist": artist, "release_candidate": album,
                   "official_source": official.get("releaseSource") if official else None,
                   "source": f"https://lrclib.net/api/get/{track}", "evidence": evidence}
            previous = best.get(key)
            if previous is None or (evidence, -track) > (tuple(previous["evidence"]), -previous["track_id"]):
                best[key] = row
        output[case_id] = sorted(best.values(), key=lambda item: (item["evidence"], -item["track_id"]), reverse=True)[:10]
    return output


def run(args):
    raw_benchmark = args.replay.read_bytes()
    benchmark = json.loads(raw_benchmark)
    raw_credits = args.credits.read_bytes()
    if sha256(raw_credits).hexdigest() != benchmark["credits_sha256"]:
        raise ValueError("credits must be the same reviewed version as the benchmark")
    credits = {
        (item["referenceId"], normalized(item.get("referenceTitle") or item["title"]), normalized(item["referenceArtist"])): item
        for item in json.loads(raw_credits)["items"]
    }
    queries = asr_queries(benchmark, args.run_root)
    if len(queries) != len(benchmark["cases"]):
        raise ValueError("replay contains duplicate ASR event IDs")
    print(json.dumps({"start": "snapshot_lyrics_batch", "queries": len(queries)}), flush=True)
    source = args.snapshot.stat()
    with closing(sqlite3.connect(uri(args.snapshot), uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        shortlist, scanned, japanese = scan(db, queries)
        candidates = candidates_for(db, queries, shortlist, credits)
    after = args.snapshot.stat()
    if (source.st_size, source.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError("SQLite file changed during replay")
    results = defaultdict(Counter)
    details = []
    for case in benchmark["cases"]:
        rows = candidates[case["id"]]
        expected = normalized(case["title"]), normalized(case["artist"])
        rank = next((i for i, row in enumerate(rows, 1) if
                     (normalized(row["title"]), normalized(row["artist"])) == expected), None)
        for group in ("all", case["reference_state"]):
            counts = results[group]
            counts["cases"] += 1
            counts["top_1"] += rank == 1
            counts["top_3"] += rank is not None and rank <= 3
            counts["top_10"] += rank is not None
            counts["no_candidate"] += not rows
        details.append({"id": case["id"], "title": case["title"], "artist": case["artist"],
                        "original_reference_state": case["reference_state"], "rank": rank, "candidates": rows})
    return {"replay_sha256": sha256(raw_benchmark).hexdigest(), "snapshot_bytes": source.st_size,
            "snapshot_mtime_ns": source.st_mtime_ns, "lyric_rows_scanned": scanned,
            "lyric_rows_with_kana": japanese, "results": dict(results), "cases": details}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("snapshot", "replay", "credits", "run-root", "output"):
        parser.add_argument(f"--{flag}", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output already exists")
    report = run(args)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(json.dumps({"complete": "snapshot_lyrics_batch", **{k: v for k, v in report.items() if k != "cases"}}))


if __name__ == "__main__":
    main()
