"""Extend track-level lyric receipts using official artist profiles and exact song titles."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from catalogue import grams, normalized, url_field
from search_snapshot_asr import lyric_body
from snapshot_audit import uri


def compatible(texts):
    signatures = [grams(text) for text in sorted(set(texts))]
    if not signatures:
        return False
    anchor = max(signatures, key=len)
    return len(anchor) >= 20 and all(len(anchor & signature) >= .85 * len(anchor | signature)
                                     for signature in signatures)


def extend(snapshot, baseline, review, profiles):
    coverage = json.loads(baseline.read_bytes())
    existing = json.loads(review.read_bytes())
    profile_doc = json.loads(profiles.read_bytes())
    if profile_doc["schema"] != 1 or existing.get("provider") != "lrclib":
        raise ValueError("unsupported artist review format")
    if coverage.get("aliases_sha256") != sha256(review.read_bytes()).hexdigest():
        raise ValueError("coverage was built with a different track review")
    before = snapshot.stat()
    if (snapshot.name, before.st_size, before.st_mtime_ns) != (
        coverage["snapshot"], coverage["snapshot_bytes"], coverage["snapshot_mtime_ns"],
    ):
        raise ValueError("coverage belongs to a different SQLite source")
    aliases = {}
    for artist in profile_doc["artists"]:
        canonical = normalized(artist["name"])
        source = url_field(artist, "source")
        for alternative in artist["aliases"]:
            key = alternative.lower()
            if not canonical or not key.strip() or key in aliases:
                raise ValueError("invalid or repeated artist alias")
            aliases[key] = canonical, artist["name"], source
    eligible = defaultdict(list)
    outcomes = {"title_not_matched", "artist_not_matched", "no_verified_japanese_lyrics"}
    canonical_names = {canonical: name for canonical, name, _ in aliases.values()}
    for lib in coverage["libraries"]:
        identities = Counter((normalized(row["title"]), normalized(row["artist"])) for row in lib["items"])
        for row in lib["items"]:
            key = normalized(row["title"]), normalized(row["artist"])
            if key[0] and key[1] in canonical_names and identities[key] == 1 and row["outcome"] in outcomes:
                work_id = row["id"] if lib["library"] == "culua" else "daily-song-list/" + row["id"]
                eligible[key].append((lib["library"], work_id, row))
    by_track = {entry["referenceId"]: (normalized(entry["title"]), normalized(entry["artist"]))
                for entry in existing["items"]}
    candidates = defaultdict(list)
    scanned = Counter()
    with closing(sqlite3.connect(uri(snapshot), uri=True)) as db:
        for lower, (canonical, name, source) in aliases.items():
            for track, title, artist, album, lyric in db.execute(
                "SELECT id,name,artist_name,album_name,last_lyrics_id FROM tracks WHERE artist_name_lower=?",
                (lower,),
            ):
                scanned[name] += 1
                key = normalized(title or ""), canonical
                if (key not in eligible or not lyric or normalized(artist or "") != normalized(lower)
                        or (track in by_track and by_track[track] != key)):
                    continue
                candidates[key].append((track, title, artist, album, lyric, source))
        saved = []
        rejected = Counter()
        for key, rows in sorted(eligible.items()):
            matches = []
            for row in candidates.get(key, ()):
                body = db.execute("SELECT plain_lyrics,synced_lyrics,lyricsfile FROM lyrics WHERE id=?", (row[4],)).fetchone()
                japanese = lyric_body(*body) if body else None
                if japanese:
                    matches.append((row, normalized(japanese)))
            if not matches:
                rejected["no_usable_exact_title"] += 1
                continue
            if not compatible([text for _, text in matches]):
                rejected["conflicting_or_insufficient_lyric_evidence"] += 1
                continue
            (track, title, artist, album, lyric, source), _ = min(matches, key=lambda match: match[0][0])
            _, work_id, target = rows[0]
            saved.append({
                "workId": work_id, "title": target["title"], "artist": target["artist"],
                "referenceId": track, "referenceTitle": title, "referenceArtist": artist,
                "referenceAlbum": album, "artistAliasSource": source, "officialArtist": canonical_names[key[1]],
                "verification": "official_artist_alias_and_exact_title",
                "matchedCatalogues": [lib for lib, _, _ in rows],
            })
    after = snapshot.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError("SQLite changed during the indexed lookup")
    if not saved:
        raise ValueError("no new validated lyric matches")
    return existing | {
        "items": existing["items"] + saved,
        "artist_alias_pass": {
            "previous_review_sha256": sha256(review.read_bytes()).hexdigest(),
            "artist_profiles_sha256": sha256(profiles.read_bytes()).hexdigest(),
            "indexed_tracks_checked": dict(scanned),
            "eligible_identities": len(eligible),
            "added_track_reviews": len(saved),
            "excluded": dict(rejected),
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("snapshot", "baseline", "review", "profiles", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    result = extend(args.snapshot, args.baseline, args.review, args.profiles)
    with args.output.open("x", encoding="utf-8") as destination:
        json.dump(result, destination, ensure_ascii=False, indent=2)
        destination.write("\n")
    print(json.dumps({"complete": "official_artist_alias_pass", **result["artist_alias_pass"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
