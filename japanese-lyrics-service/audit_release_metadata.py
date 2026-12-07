"""Match localized release metadata to verified Japanese lyrics in the existing SQLite."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from audit_artist_aliases import compatible
from catalogue import normalized, shards
from discover_release_albums import Storefront
from search_snapshot_asr import lyric_body
from snapshot_audit import uri

def storefront(albums, country, language, store):
    tracks = {}
    confirmed = {}
    for batch in shards(sorted(albums), 8):
        rows = store.query("lookup", id=",".join(map(str, batch)), entity="song",
                           country=country, lang=language, limit=200)
        for row in rows:
            album = row.get("collectionId")
            if album not in batch:
                continue
            if row.get("wrapperType") == "collection" and row.get("collectionType") == "Album":
                confirmed[album] = row["artistId"], row["trackCount"]
            elif row.get("wrapperType") == "track" and row.get("kind") == "song":
                track_id = album, row["trackId"]
                if track_id in tracks:
                    raise ValueError(f"duplicate iTunes track {track_id} in {country}")
                tracks[track_id] = row
    return confirmed, tracks


def tracklist(albums, *, japanese_only=False):
    store = Storefront()
    jp_albums, jp = storefront(albums, "jp", "ja_jp", store)
    other_albums, other = (jp_albums, jp) if japanese_only else storefront(albums, "us", "en_us", store)
    counts = Counter()
    jp_counts = Counter(row["collectionId"] for row in jp.values())
    other_counts = Counter(row["collectionId"] for row in other.values())
    for collection in jp_albums:
        counts["japanese_store_albums"] += 1
        if not japanese_only:
            counts["paired_store_albums"] += jp_albums[collection] == other_albums.get(collection)
        counts["fully_enumerated_store_albums"] += jp_counts[collection] == other_counts[collection] == jp_albums[collection][1]
    shared_fields = ("trackId", "collectionId", "artistId", "discNumber", "trackNumber", "trackTimeMillis")
    pairs = defaultdict(list)
    for track, japanese in jp.items():
        alternate = other.get(track)
        album = japanese["collectionId"]
        if (not alternate or not jp_albums.get(album) or jp_albums[album] != other_albums.get(album)
                or jp_albums[album][0] != japanese["artistId"]
                or any(japanese.get(key) is None or japanese.get(key) != alternate.get(key) for key in shared_fields)):
            counts["track_without_valid_store_metadata" if japanese_only else "track_without_same_recording_in_both_stores"] += 1
            continue
        identity = normalized(japanese["trackName"]), normalized(japanese["artistName"])
        pairs[identity].append((japanese, alternate))
        counts["japanese_store_recordings" if japanese_only else "paired_recordings"] += 1
    return pairs, counts


def album_key(name):
    for suffix in (" - single", " - ep"):
        if name.lower().endswith(suffix):
            name = name[:-len(suffix)]
            break
    return normalized(name)


def release_candidates(japanese, english, local):
    titles = {normalized(row["trackName"]) for row in (japanese, english)}
    releases = {album_key(row["collectionName"]) for row in (japanese, english)}
    artists = {normalized(row["artistName"]) for row in (japanese, english)}
    duration = japanese["trackTimeMillis"] / 1000
    return [row for row in local if normalized(row[2] or "") in artists and row[5] is not None
            and normalized(row[1] or "") in titles and album_key(row[3]) in releases and abs(row[4] - duration) <= 3]


def read_lyric(db, lyric_id, cache):
    if lyric_id not in cache:
        result = db.execute(
            "SELECT plain_lyrics,synced_lyrics,lyricsfile FROM lyrics WHERE id=?", (lyric_id,),
        ).fetchone()
        body = lyric_body(*result) if result else None
        cache[lyric_id] = normalized(body) if body else None
    return cache[lyric_id]


def same_work_reference(current, japanese, other, current_text, candidate_text):
    if not (current and current_text and candidate_text):
        return False
    return (
        normalized(current[1] or "") in {normalized(row["trackName"]) for row in (japanese, other)}
        and normalized(current[2] or "") in {normalized(row["artistName"]) for row in (japanese, other)}
        and compatible([current_text, candidate_text])
    )


def reconcile(snapshot, baseline, previous, albums, *, japanese_only=False, allow_equivalent_lyrics=False):
    report = json.loads(baseline.read_bytes())
    review = json.loads(previous.read_bytes())
    previous_sha = sha256(previous.read_bytes()).hexdigest()
    info = snapshot.stat()
    if (report["snapshot"], report["snapshot_bytes"], report["snapshot_mtime_ns"], report.get("aliases_sha256")) != (
        snapshot.name, info.st_size, info.st_mtime_ns, previous_sha,
    ):
        raise ValueError("coverage, track review and SQLite snapshot must match")
    tracks, counts = tracklist(albums, japanese_only=japanese_only)
    artist_names = {row["artistName"].lower() for pairs in tracks.values() for pair in pairs for row in pair}
    old = {(item["workId"], item["referenceId"]): item for item in review["items"]}
    claims = defaultdict(set)
    for item in review["items"]:
        claims[item["referenceId"]].add((normalized(item["title"]), normalized(item["artist"])))
    local = defaultdict(list)
    verified_text = {}
    updated = {}
    with closing(sqlite3.connect(uri(snapshot), uri=True)) as db:
        for name in sorted(artist_names):
            for row in db.execute(
                "SELECT id,name,artist_name,COALESCE(album_name,''),duration,last_lyrics_id "
                "FROM tracks WHERE artist_name_lower=? AND duration IS NOT NULL", (name,),
            ):
                local[normalized(row[1] or "")].append(row)
        for lib in report["libraries"]:
            multiplicity = Counter((normalized(row["title"]), normalized(row["artist"])) for row in lib["items"])
            for target in lib["items"]:
                key = normalized(target["title"]), normalized(target["artist"])
                if multiplicity[key] != 1 or key not in tracks or target.get("match") == "catalogue_annotation":
                    continue
                current = target.get("track_id")
                work_id = target["id"] if lib["library"] == "culua" else "daily-song-list/" + target["id"]
                if current and old.get((work_id, current), {}).get("releaseSource"):
                    continue
                current_track = None
                if current and allow_equivalent_lyrics:
                    current_track = db.execute(
                        "SELECT id,name,artist_name,COALESCE(album_name,''),duration,last_lyrics_id FROM tracks WHERE id=?",
                        (current,),
                    ).fetchone()
                    if not current_track or current_track[5] != target["lyric_id"]:
                        raise ValueError(f"coverage reference changed for {work_id}")
                matches = {}
                for jp, us in tracks[key]:
                    indexed = [row for title in {normalized(jp["trackName"]), normalized(us["trackName"])}
                               for row in local.get(title, ())]
                    for track in release_candidates(jp, us, indexed):
                        if track[0] in claims and key not in claims[track[0]]:
                            continue
                        if current and track[0] != current and not current_track:
                            continue
                        text = read_lyric(db, track[5], verified_text)
                        if current_track and track[0] != current and not same_work_reference(
                            current_track, jp, us, read_lyric(db, current_track[5], verified_text), text,
                        ):
                            continue
                        if text:
                            matches.setdefault(track[0], (track, jp, us))
                if not matches:
                    counts["no_same_title_artist_release_duration_and_japanese_lyrics"] += 1
                    continue
                if not current and not compatible([verified_text[track[5]] for track, _, _ in matches.values()]):
                    counts["ambiguous_lyrics"] += 1
                    continue
                if current and current not in matches and len({album_key(jp["collectionName"])
                                                               for _, jp, _ in matches.values()}) != 1:
                    counts["multiple_eligible_releases_for_existing_lyrics"] += 1
                    continue
                track, jp, us = matches[current if current in matches else min(matches)]
                reference = current_track if current and track[0] != current else track
                entry_key = work_id, reference[0]
                updated[entry_key] = old.get(entry_key, {}) | {
                    "workId": work_id, "title": target["title"], "artist": target["artist"],
                    "referenceId": reference[0], "referenceTitle": reference[1], "referenceArtist": reference[2],
                    "officialTitle": jp["trackName"], "officialArtist": jp["artistName"],
                    "creditSource": f"https://music.apple.com/jp/song/{jp['trackId']}",
                    "release": jp["collectionName"],
                    "releaseSource": f"https://music.apple.com/jp/album/{jp['collectionId']}",
                    "referenceAlbum": reference[3], "itunesArtistId": jp["artistId"], "itunesTrackId": jp["trackId"],
                    "itunesCollectionId": jp["collectionId"],
                    "verification": "itunes_japanese_recording" if japanese_only else "paired_itunes_recording",
                }
                if not japanese_only:
                    updated[entry_key]["localizedTitleSource"] = f"https://music.apple.com/us/song/{us['trackId']}"
                if reference[0] != track[0]:
                    updated[entry_key]["releaseEvidenceReferenceId"] = track[0]
                    counts[f"{lib['library']}/metadata_via_equivalent_lyrics"] += 1
                claims[reference[0]].add(key)
                counts[f"{lib['library']}/" + ("metadata_completed" if current else "new_lyric_match")] += 1
    after = snapshot.stat()
    if (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
        raise ValueError("SQLite changed during the indexed lookup")
    if not updated:
        raise ValueError("no new release evidence")
    items = [updated.pop((entry["workId"], entry["referenceId"]), entry) for entry in review["items"]]
    return review | {"items": items + list(updated.values()), "release_metadata_pass": {
        "previous_review_sha256": previous_sha, "collection_ids": sorted(albums), "results": dict(counts),
        "storefronts": ["jp"] if japanese_only else ["jp", "us"],
    }}


def merge_archive_credits(archive, reviewed):
    if archive.get("inventory") != reviewed.get("inventory") or (
        archive.get("provider"), reviewed.get("provider")
    ) != ("lrclib", "lrclib"):
        raise ValueError("archive credits belong to another inventory or provider")
    work_items = {(row["workId"], row["referenceId"]): row for row in archive["items"]}
    if len(work_items) != len(archive["items"]):
        raise ValueError("archive credits repeat a work and lyric reference")
    release_pass = reviewed["release_metadata_pass"]
    albums = set(release_pass["collection_ids"])
    counts = Counter()
    for row in reviewed["items"]:
        if row.get("itunesCollectionId") not in albums or not row.get("releaseSource"):
            continue
        key = row["workId"], row["referenceId"]
        previous = work_items.get(key)
        if previous and previous.get("releaseSource"):
            continue
        work_items[key] = (previous or {}) | row
        counts["completed" if previous else "added"] += 1
    return archive | {"items": list(work_items.values()), "release_metadata_pass": release_pass,
                      "release_metadata_merge": counts}


def write_json(path, result):
    with path.open("x", encoding="utf-8") as destination:
        json.dump(result, destination, ensure_ascii=False, indent=2)
        destination.write("\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("snapshot", "baseline", "review", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--album", type=int, action="append", default=[])
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--japanese-only", action="store_true")
    parser.add_argument("--allow-equivalent-lyrics", action="store_true")
    parser.add_argument("--archive-credits", type=Path)
    parser.add_argument("--archive-output", type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output already exists")
    if bool(args.archive_credits) != bool(args.archive_output) or (
        args.archive_output and (args.archive_output.exists() or args.archive_output.resolve() == args.output.resolve())
    ):
        parser.error("provide both archive paths and use separate new outputs")
    albums = set(args.album)
    if args.manifest:
        document = json.loads(args.manifest.read_bytes())
        albums.update(row["collectionId"] for row in document["albums"])
    if not albums or any(type(album) is not int or album <= 0 for album in albums):
        parser.error("supply positive collection IDs using --album or --manifest")
    result = reconcile(args.snapshot, args.baseline, args.review, albums, japanese_only=args.japanese_only,
                       allow_equivalent_lyrics=args.allow_equivalent_lyrics)
    if args.manifest:
        result["release_metadata_pass"]["manifest_sha256"] = sha256(args.manifest.read_bytes()).hexdigest()
    if args.archive_credits:
        archive = merge_archive_credits(json.loads(args.archive_credits.read_bytes()), result)
        write_json(args.archive_output, archive)
    write_json(args.output, result)
    print(json.dumps({"complete": "release_metadata", **result["release_metadata_pass"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
