"""Measure lyric availability for the two frozen songlists using the local snapshot."""

from collections import Counter, defaultdict
from contextlib import closing
import argparse
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import sys

from catalogue import normalized, shards
from snapshot_audit import KANA, LRC_TAG, uri


def identity(title, artist):
    return normalized(title or ""), normalized(artist or "")


def load_inputs(inventory_path, aliases_path):
    raw = inventory_path.read_bytes()
    doc = json.loads(raw)
    if doc.get("schema") != 1:
        raise ValueError("unsupported inventory version")
    libraries = doc["libraries"]
    if {lib["library"] for lib in libraries} != {"culua", "daily-song-list"} or len(libraries) != 2:
        raise ValueError("both frozen libraries are required")
    for lib in libraries:
        ids = {row["id"] for row in lib["items"]}
        if len(ids) != len(lib["items"]) or len(ids) != lib["total"]:
            raise ValueError("inventory total does not agree with its IDs")
    aliases = defaultdict(lambda: defaultdict(set))
    if aliases_path:
        review = json.loads(aliases_path.read_bytes())
        if review.get("provider") != "lrclib" or review.get("inventory") != inventory_path.name:
            raise ValueError("alias review does not match this inventory")
        for row in review["items"]:
            title, artist = identity(row["title"], row["artist"])
            alt = normalized(row["referenceArtist"])
            reference_title = normalized(row.get("referenceTitle") or row["title"])
            if row.get("verification") == "official_artist_alias_and_exact_title":
                if not row.get("artistAliasSource") or reference_title != title or not all((title, artist, alt)):
                    raise ValueError("artist profile evidence requires the exact song title")
            elif not (row.get("creditSource") or row.get("releaseSource")):
                raise ValueError("alias requires an approved source")
            aliases[int(row["referenceId"])][(reference_title, alt)].add((title, artist))
    return libraries, aliases, hashlib.sha256(raw).hexdigest()


def candidate_index(db, identities, alias_records):
    wanted_titles = {title for title, artist in identities}
    seen_titles = set()
    choices = defaultdict(list)
    for track_id, title, artist, lyric_id in db.execute("SELECT id,name,artist_name,last_lyrics_id FROM tracks"):
        title_key, artist_key = identity(title, artist)
        exact = title_key, artist_key
        if title_key in wanted_titles:
            seen_titles.add(title_key)
            if exact in identities and lyric_id:
                choices[exact].append((lyric_id, track_id, False))
        if lyric_id:
            for alias in alias_records.get(track_id, {}).get(exact, ()):
                if alias in identities and alias != exact:
                    seen_titles.add(alias[0])
                    choices[alias].append((lyric_id, track_id, True))
    return seen_titles, choices


def lyrics_in_yaml(text):
    if not text or not KANA.search(text):
        return False
    try:
        import yaml
        value = yaml.safe_load(text)
    except (ImportError, ValueError):
        return False
    except yaml.YAMLError:
        return False
    if not isinstance(value, dict):
        return False
    for key in ("plain", "synced", "lines", "lyrics"):
        body = value.get(key)
        if isinstance(body, str) and KANA.search(body):
            return True
        if isinstance(body, list) and any(
            isinstance(line, dict) and isinstance(line.get("text"), str) and KANA.search(line["text"])
            for line in body
        ):
            return True
    return False


def classify_lyrics(db, lyrics_ids):
    verified = {}
    for part in shards(sorted(lyrics_ids)):
        placeholders = ",".join("?" for _ in part)
        rows = db.execute(
            f"SELECT id,plain_lyrics,synced_lyrics,lyricsfile FROM lyrics WHERE id IN ({placeholders}) ORDER BY id",
            part,
        )
        for lyric, plain, synced, yaml in rows:
            if KANA.search(plain or ""):
                verified[lyric] = "plain"
            elif KANA.search(LRC_TAG.sub("", synced or "")):
                verified[lyric] = "synced"
            elif not (plain or synced) and lyrics_in_yaml(yaml):
                verified[lyric] = "yaml"
    return verified


def measure(snapshot, inventory, aliases):
    libraries, alias_records, digest = load_inputs(inventory, aliases)
    before = snapshot.stat()
    ids = {identity(row["title"], row["artist"]) for lib in libraries for row in lib["items"]}
    ids = {key for key in ids if all(key)}
    with closing(sqlite3.connect(uri(snapshot), uri=True)) as db:
        seen_titles, choices = candidate_index(db, ids, alias_records)
        verified = classify_lyrics(db, {lyric for candidates in choices.values() for lyric, _, _ in candidates})
    after = snapshot.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError("snapshot changed while measuring coverage")
    results = []
    for lib in libraries:
        rows = []
        counts = Counter()
        within = Counter(identity(row["title"], row["artist"]) for row in lib["items"])
        for song in lib["items"]:
            key = identity(song["title"], song["artist"])
            refs = choices.get(key, [])
            picked = min(((via_alias, track, lyric) for lyric, track, via_alias in refs if lyric in verified),
                         default=None)
            value = {"id": song["id"], "title": song["title"], "artist": song["artist"]}
            if not all(key):
                reason = "missing_title_or_artist"
            elif within[key] != 1 and picked:
                reason = "ambiguous_catalogue_identity"
            elif picked:
                via_alias, track, lyric = picked
                reason = "japanese_lyric_found"
                value.update(track_id=track, lyric_id=lyric, lyrics_format=verified[lyric],
                             match="reviewed_alias" if via_alias else "normalized_title_artist")
            elif refs:
                reason = "no_verified_japanese_lyrics"
            elif key[0] in seen_titles:
                reason = "artist_not_matched"
            else:
                reason = "title_not_matched"
            counts[reason] += 1
            rows.append(value | {"outcome": reason})
        if counts["japanese_lyric_found"] == 0:
            raise ValueError(f"no positive matches in {lib['library']}")
        results.append({"library": lib["library"], "total": lib["total"], "counts": counts,
                        "required_covered": math.ceil(lib["total"] * lib["requiredCoverage"]),
                        "items": rows})
    return {"snapshot": snapshot.name, "snapshot_bytes": before.st_size,
            "snapshot_mtime_ns": before.st_mtime_ns, "inventory_sha256": digest,
            "aliases_sha256": hashlib.sha256(aliases.read_bytes()).hexdigest() if aliases else None,
            "libraries": results}

def extend_coverage(snapshot, inventory, aliases, baseline, baseline_aliases):
    libraries, reviewed, inventory_digest = load_inputs(inventory, aliases)
    _, previous, _ = load_inputs(inventory, baseline_aliases)
    report = json.loads(baseline.read_bytes())
    info = snapshot.stat()
    if (report["snapshot"], report["snapshot_bytes"], report["snapshot_mtime_ns"], report["inventory_sha256"]) != (
        snapshot.name, info.st_size, info.st_mtime_ns, inventory_digest,
    ):
        raise ValueError("baseline belongs to a different SQLite file or inventory")
    prior_digest = hashlib.sha256(baseline_aliases.read_bytes()).hexdigest()
    if "aliases_sha256" in report and report["aliases_sha256"] != prior_digest:
        raise ValueError("baseline belongs to a different alias review")
    if any(not canonical <= reviewed.get(track, {}).get(key, set())
           for track, variants in previous.items() for key, canonical in variants.items()):
        raise ValueError("incremental review must preserve existing aliases")
    added = {
        track: {key: canonical - previous.get(track, {}).get(key, set()) for key, canonical in variants.items()
                if canonical - previous.get(track, {}).get(key, set())}
        for track, variants in reviewed.items()
    }
    added = {track: variants for track, variants in added.items() if variants}
    review_digest = hashlib.sha256(aliases.read_bytes()).hexdigest()
    if not added and review_digest == prior_digest:
        raise ValueError("incremental review did not change")

    choices = defaultdict(list)
    checked_tracks = set()
    with closing(sqlite3.connect(uri(snapshot), uri=True)) as db:
        for part in shards(sorted(added)):
            placeholders = ",".join("?" for _ in part)
            for track, title, artist, lyric in db.execute(
                f"SELECT id,name,artist_name,last_lyrics_id FROM tracks WHERE id IN ({placeholders})", part,
            ):
                canonical = added[track].get(identity(title, artist), ())
                if canonical and lyric is not None:
                    checked_tracks.add(track)
                    for work in canonical:
                        choices[work].append((track, lyric))
        verified = classify_lyrics(db, {lyric for candidates in choices.values() for _, lyric in candidates})
    missing_track_ids = set(added) - checked_tracks
    unverified_lyric_ids = {lyric for refs in choices.values() for _, lyric in refs if lyric not in verified}
    if missing_track_ids or unverified_lyric_ids:
        raise ValueError(f"new review does not resolve to the stated track with Japanese lyrics "
                         f"(missing tracks: {sorted(missing_track_ids)[:10]}, "
                         f"unverified lyrics: {sorted(unverified_lyric_ids)[:10]})")
    after = snapshot.stat()
    if (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
        raise ValueError("snapshot changed while extending coverage")

    baseline_libraries = {entry["library"]: entry for entry in report["libraries"]}
    changes = []
    for lib in libraries:
        existing = baseline_libraries[lib["library"]]
        rows = existing["items"]
        if existing["total"] != lib["total"] or [
            (row["id"], row["title"], row["artist"]) for row in rows
        ] != [(song["id"], song["title"], song["artist"]) for song in lib["items"]]:
            raise ValueError("baseline rows do not match the inventory")
        within = Counter(identity(row["title"], row["artist"]) for row in rows)
        for row in rows:
            key = identity(row["title"], row["artist"])
            if key not in choices or not all(key) or row["outcome"] == "japanese_lyric_found":
                continue
            previous_outcome = row["outcome"]
            if within[key] > 1:
                row["outcome"] = "ambiguous_catalogue_identity"
            else:
                track, lyric = min(choices[key])
                row.update(outcome="japanese_lyric_found", track_id=track, lyric_id=lyric,
                           lyrics_format=verified[lyric], match="reviewed_alias")
            if row["outcome"] != previous_outcome:
                changes.append({"library": lib["library"], "id": row["id"], "before": previous_outcome,
                                "after": row["outcome"], "track_id": row.get("track_id")})
        existing["counts"] = Counter(row["outcome"] for row in rows)
    report["aliases_sha256"] = review_digest
    report["incremental_review"] = {
        "baseline_sha256": hashlib.sha256(baseline.read_bytes()).hexdigest(),
        "prior_aliases_sha256": prior_digest,
        "review_sha256": report["aliases_sha256"],
        "checked_tracks": sorted(checked_tracks), "changes": changes,
    }
    return report

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--inventory", type=Path, required=True)
    parser.add_argument("--aliases", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--baseline-aliases", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if bool(args.baseline) != bool(args.baseline_aliases) or (args.baseline and not args.aliases):
            parser.error("incremental review requires --baseline, --baseline-aliases and --aliases")
        if args.baseline:
            result = extend_coverage(args.snapshot, args.inventory, args.aliases, args.baseline, args.baseline_aliases)
        else:
            result = measure(args.snapshot, args.inventory, args.aliases)
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, ensure_ascii=False, separators=(",", ":"))
            stream.write("\n")
        print(json.dumps({"complete": "local_snapshot_coverage", "size_bytes": result["snapshot_bytes"],
                          "libraries": [{k: v for k, v in lib.items() if k != "items"} for lib in result["libraries"]]}), flush=True)
        return 0
    except (OSError, KeyError, ValueError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
