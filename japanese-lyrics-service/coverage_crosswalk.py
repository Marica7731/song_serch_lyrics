"""Find reusable lyric references across the two frozen song catalogues."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import sys

from catalogue import normalized


def key(song):
    return normalized(song["title"]), normalized(song["artist"])


def group_songs(songs):
    grouped = defaultdict(list)
    for song in songs:
        identity = key(song)
        if all(identity):
            grouped[identity].append(song)
    return grouped


def reconcile(inventory_path: Path, audit_path: Path) -> dict:
    raw = inventory_path.read_bytes()
    snapshot = hashlib.sha256(raw).hexdigest()
    inventory = json.loads(raw)
    if inventory["schema"] != 1:
        raise ValueError("unsupported inventory schema")
    libraries = {row["library"]: row for row in inventory["libraries"]}
    small = libraries["culua"]
    large = libraries["daily-song-list"]
    for library in (small, large):
        if len({item["id"] for item in library["items"]}) != library["total"] or len(library["items"]) != library["total"]:
            raise ValueError(f"invalid unique count for {library['library']}")

    small_ids = {item["id"]: item for item in small["items"]}
    small_keys = group_songs(small["items"])
    large_keys = group_songs(large["items"])
    with closing(sqlite3.connect(audit_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        probes = dict(db.execute(
            "SELECT work_id, reference_id FROM probes WHERE snapshot = ? AND library = 'culua' "
            "AND outcome = 'japanese_lyric_found' AND reference_id IS NOT NULL", (snapshot,),
        ))
    if not probes or not probes.keys() <= small_ids.keys():
        raise ValueError("no matching, verified Culua references in the checkpoint")

    counts = Counter()
    pairs = []
    for small_id, reference in probes.items():
        song = small_ids[small_id]
        identity = key(song)
        candidates = large_keys.get(identity, [])
        if not candidates:
            counts["no_exact_target_identity"] += 1
        elif len(candidates) != 1 or len(small_keys[identity]) != 1:
            counts["ambiguous_normalized_identity"] += 1
        else:
            target = candidates[0]
            counts["reference_candidates"] += 1
            pairs.append({
                "culua_id": small_id, "daily_song_list_id": target["id"],
                "title": target["title"], "artist": target["artist"], "lrclib_record_id": reference,
            })

    return {
        "snapshot_sha256": snapshot,
        "culua": {"total": small["total"], "required": math.ceil(small["total"] * small["requiredCoverage"]),
                  "observed_lyric_references": len(probes)},
        "daily_song_list": {"total": large["total"], "required": math.ceil(large["total"] * large["requiredCoverage"]),
                            "blank_artist_rows": sum(not artist.strip() for artist in (row["artist"] for row in large["items"])),
                            **counts},
        "candidate_pairs": sorted(pairs, key=lambda row: row["daily_song_list_id"]),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", type=Path, required=True)
    parser.add_argument("--audit", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        report = reconcile(args.inventory, args.audit)
        if args.output:
            with args.output.open("x", encoding="utf-8") as stream:
                json.dump(report, stream, ensure_ascii=True, indent=2)
                stream.write("\n")
        print(json.dumps({"complete": "coverage_crosswalk", **{k: v for k, v in report.items() if k != "candidate_pairs"}}))
        return 0
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
