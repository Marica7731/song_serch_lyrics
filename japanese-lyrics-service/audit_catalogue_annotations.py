"""Link clearly labelled performance annotations to an existing lyric reference."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import unicodedata

from audit_local_coverage import classify_lyrics, identity
from snapshot_audit import uri


PERFORMANCE_NOTE = (
    r"※\s*(?:JOYSOUND|DAM|初出し)|"
    r"\((?:アカペラ(?:\s*一部のみ)?|ピアノ伴奏(?:\s*Ver\.?)?|弾き語り|"
    r"[1-9]\d*回目|[1-9]\d*番(?:のみ|まで|だけ)?|[1-9]\d*(?:コーラス|cho)|"
    r"ワンコーラス|ワンフレーズ|途中まで|少し|ちょっと|練習|うろ覚え|初見|リクエスト)\)"
)
TITLE_ANNOTATION = re.compile(rf"\s*(?P<note>{PERFORMANCE_NOTE})\s*$", re.IGNORECASE)
CREDIT_ANNOTATION = re.compile(rf"\s*(?P<note>{PERFORMANCE_NOTE}|さん|サン|\s\*)\s*$", re.IGNORECASE)
ELIGIBLE = {"artist_not_matched", "title_not_matched", "no_verified_japanese_lyrics"}


def split_annotation(value, pattern):
    folded = unicodedata.normalize("NFKC", value)
    match = pattern.search(folded)
    if match and folded[:match.start()].strip():
        return folded[:match.start()].strip(), match["note"]
    return None


def annotated_credit(artist):
    return split_annotation(artist, CREDIT_ANNOTATION)


def reconcile(snapshot, baseline):
    raw = baseline.read_bytes()
    report = json.loads(raw)
    info = snapshot.stat()
    if (report["snapshot"], report["snapshot_bytes"], report["snapshot_mtime_ns"]) != (
        snapshot.name, info.st_size, info.st_mtime_ns,
    ):
        raise ValueError("baseline belongs to a different SQLite file")
    references = defaultdict(dict)
    for group in report["libraries"]:
        for row in group["items"]:
            if row["outcome"] == "japanese_lyric_found" and row.get("match") != "catalogue_annotation":
                key = identity(row["title"], row["artist"])
                references[key].setdefault(row["track_id"], (group["library"], row))
    proposed = []
    outcomes = Counter()
    for group in report["libraries"]:
        rows = group["items"]
        if len(rows) != group["total"] or len({row["id"] for row in rows}) != group["total"]:
            raise ValueError("baseline catalogue does not have the declared denominator")
        multiplicity = Counter(identity(row["title"], row["artist"]) for row in rows)
        for row in rows:
            if row["outcome"] not in ELIGIBLE or multiplicity[identity(row["title"], row["artist"])] != 1:
                continue
            title_note = split_annotation(row["title"], TITLE_ANNOTATION)
            artist_note = annotated_credit(row["artist"])
            if not title_note and not artist_note:
                continue
            title, title_marker = title_note or (row["title"], None)
            artist, artist_marker = artist_note or (row["artist"], None)
            candidates = references.get(identity(title, artist), {})
            if len(candidates) != 1:
                outcomes["no_unique_existing_reference"] += 1
                continue
            source_library, source = next(iter(candidates.values()))
            proposed.append((group["library"], row, (title_marker, artist_marker), source_library, source))
    if not proposed:
        raise ValueError("no catalogue annotations resolve to unique lyric references")
    with closing(sqlite3.connect(uri(snapshot), uri=True)) as db:
        verified = classify_lyrics(db, {source["lyric_id"] for _, _, _, _, source in proposed})
    if any(verified.get(source["lyric_id"]) != source["lyrics_format"] for _, _, _, _, source in proposed):
        raise ValueError("a linked lyric record did not pass the Japanese evidence readback")
    after = snapshot.stat()
    if (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
        raise ValueError("snapshot changed during the audit")
    changes = []
    for library, row, markers, source_library, source in proposed:
        title_marker, artist_marker = markers
        basis = {"library": source_library, "id": source["id"], "title": source["title"], "artist": source["artist"],
                 "title_annotation": title_marker, "artist_annotation": artist_marker}
        changes.append({"library": library, "id": row["id"], "before": row["outcome"], "track_id": source["track_id"],
                        "basis": basis})
        row.update({name: source[name] for name in ("track_id", "lyric_id", "lyrics_format")})
        row["outcome"] = "japanese_lyric_found"
        row["match"] = "catalogue_annotation"
        row["annotation_basis"] = basis
        outcomes[library + "/added"] += 1
    for group in report["libraries"]:
        group["counts"] = Counter(row["outcome"] for row in group["items"])
    report["catalogue_annotation_review"] = {"baseline_sha256": sha256(raw).hexdigest(),
                                             "counts": outcomes, "changes": changes}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("snapshot", "baseline", "output"):
        parser.add_argument(f"--{field}", type=Path, required=True)
    args = parser.parse_args()
    result = reconcile(args.snapshot, args.baseline)
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(result, output, ensure_ascii=False, separators=(",", ":"))
        output.write("\n")
    print(json.dumps({"complete": "catalogue_annotations", **result["catalogue_annotation_review"]["counts"]}))


if __name__ == "__main__":
    main()
