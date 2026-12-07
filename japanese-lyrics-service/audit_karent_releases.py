"""Cross-check local Japanese lyric references against KARENT's credited releases."""

import argparse
from collections import Counter, defaultdict, deque
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import unquote, urlsplit
from urllib.request import urlopen

from bs4 import BeautifulSoup

from audit_artist_aliases import compatible
from audit_local_coverage import identity
from catalogue import grams, normalized, shards, url_field
from search_snapshot_asr import lyric_body
from snapshot_audit import uri


BASE = "https://karent.jp"
FEATURE = re.compile(r"^(?P<title>.+?)\s*\(feat\.\s*(?P<vocal>[^()]+)\)\s*$", re.IGNORECASE)


def page(path):
    with urlopen(BASE + path, timeout=15) as response:
        return BeautifulSoup(response.read(), "html.parser", from_encoding="utf-8")


def album_ids(artist, include_older=False):
    if not re.fullmatch(r"pp\d{6}", artist):
        raise ValueError("invalid KARENT artist ID")
    albums = {}
    pending = deque([f"/artist/{artist}"])
    seen = set()
    while pending:
        path = pending.popleft()
        if path in seen:
            continue
        seen.add(path)
        for link in page(path).select("a[href]"):
            url = urlsplit(link["href"])
            if url.netloc not in ("", "karent.jp"):
                continue
            match = re.fullmatch(r"/album/(\d+)", url.path)
            if match:
                albums.setdefault(int(match[1]), None)
            elif include_older and re.fullmatch(rf"/artist_albums/{artist}/\d+", url.path):
                pending.append(url.path)
    return albums


def approved_names(document):
    by_name = {}
    for entry in document["artists"]:
        names = tuple(dict.fromkeys([entry["name"], *entry["aliases"]]))
        source = url_field(entry, "source")
        for key in {normalized(name) for name in names}:
            if not key or key in by_name:
                raise ValueError("missing or conflicting producer alias")
            by_name[key] = names, source
    return by_name


def credited_names(producer, vocal, aliases):
    names, source = aliases.get(normalized(producer), ((producer,), None))
    return {name for name in names} | ({f"{name} feat. {vocal}" for name in names} if vocal else set()), source


def album_tracks(album):
    path = f"/album/{album}"
    soup = page(path)
    release = soup.select_one(".album__title")
    if release is None:
        raise ValueError(f"KARENT release has no tracklist header: {album}")
    for track in soup.select(".songlist__box .songlist__info"):
        title = track.select_one(".songlist__title")
        artist = track.select_one(".songlist__artist")
        marker = title.select_one(".songlist__num") if title else None
        if not marker or not artist:
            continue
        number = marker.get_text(strip=True)
        if not number.isdecimal():
            continue
        marker.decompose()
        line = title.get_text(strip=True)
        name = artist.get_text(strip=True)
        if not (line and name):
            continue
        lyric = soup.find("input", id=f"lyricStr{int(number)}")
        feature = FEATURE.fullmatch(line)
        base = feature["title"].strip() if feature else line
        vocal = feature["vocal"].strip() if feature else ""
        form = unquote(lyric.get("value", "")) if lyric else ""
        body = normalized(BeautifulSoup(form, "html.parser").get_text(" ", strip=True)) if form else ""
        yield base, name, vocal, line, release.get_text(strip=True), BASE + path, int(number), body


def indexed_artist_keys(artist):
    folded = artist.lower()
    return {folded, " ".join(re.sub(r"[^\w]+", " ", folded).split())}


def reconcile(snapshot, coverage_path, review_path, albums, aliases=None, *, allow_release_only=False):
    info = snapshot.stat()
    coverage = json.loads(coverage_path.read_bytes())
    review = json.loads(review_path.read_bytes())
    review_hash = sha256(review_path.read_bytes()).hexdigest()
    if (coverage["snapshot"], coverage["snapshot_bytes"], coverage["snapshot_mtime_ns"], coverage["aliases_sha256"]) != (
        snapshot.name, info.st_size, info.st_mtime_ns, review_hash,
    ):
        raise ValueError("KARENT audit must use the matching snapshot and review")
    targets = defaultdict(list)
    existing = {(row["workId"], row["referenceId"]): row for row in review["items"]}
    for lib in coverage["libraries"]:
        counts = Counter(identity(row["title"], row["artist"]) for row in lib["items"])
        for row in lib["items"]:
            key = identity(row["title"], row["artist"])
            work = row["id"] if lib["library"] == "culua" else f"{lib['library']}/{row['id']}"
            if (all(key) and counts[key] == 1 and row.get("match") != "catalogue_annotation"
                    and not existing.get((work, row.get("track_id")), {}).get("releaseSource")):
                targets[key].append((lib["library"], work, row))
    releases = defaultdict(list)
    aliases = aliases or {}
    counts = Counter()
    for album in sorted(albums):
        for track in album_tracks(album):
            base, artist, vocal, line, *_ = track
            has_lyrics = bool(track[-1])
            counts["label_tracks_with_lyrics" if has_lyrics else "label_tracks_without_lyrics"] += 1
            if not has_lyrics and not allow_release_only:
                continue
            names, _ = credited_names(artist, vocal, aliases)
            credits = {(title, name) for title in (base, line) for name in names}
            for key in {identity(*credit) for credit in credits} & targets.keys():
                releases[key].append(track)
        counts["album_pages"] += 1
        if counts["album_pages"] % 20 == 0:
            print(json.dumps({"checked_album_pages": counts["album_pages"], "expected_album_pages": len(albums)}),
                  flush=True)
    new = {}
    with closing(sqlite3.connect(uri(snapshot), uri=True)) as db:
        local = defaultdict(list)
        names = {lookup for records in releases.values() for _, artist, vocal, *_ in records
                 for name in credited_names(artist, vocal, aliases)[0]
                 for lookup in indexed_artist_keys(name)}
        for batch in shards(sorted(names)):
            sql = ",".join("?" for _ in batch)
            for row in db.execute(f"SELECT id,name,artist_name,album_name,last_lyrics_id FROM tracks "
                                  f"WHERE artist_name_lower IN ({sql}) AND last_lyrics_id IS NOT NULL", batch):
                local[normalized(row[2])].append(row)
        lyrics = {}
        for key, tracks in sorted(releases.items()):
            matches = defaultdict(list)
            for base, artist, vocal, line, release, source, number, official_body in tracks:
                raw_names, alias_source = credited_names(artist, vocal, aliases)
                names = set(map(normalized, raw_names))
                official_grams = grams(official_body)
                official_titles = {normalized(base), normalized(line)}
                for ref in (row for name in names for row in local[name]):
                    track, ref_title, _, album, lyric = ref
                    same_album = normalized(album or "") == normalized(release)
                    if not official_body and (not same_album or normalized(ref_title) not in official_titles):
                        continue
                    if lyric not in lyrics:
                        raw = db.execute("SELECT plain_lyrics,synced_lyrics,lyricsfile FROM lyrics WHERE id=?",
                                         (lyric,)).fetchone()
                        body = lyric_body(*raw) if raw else None
                        text = normalized(body) if body else ""
                        lyrics[lyric] = text, grams(text)
                    local_grams = lyrics[lyric][1]
                    if len(local_grams) >= 20 and (
                        not official_body or len(official_grams & local_grams) >= .85 * len(official_grams | local_grams)
                    ):
                        official_artist = f"{artist} feat. {vocal}" if vocal else artist
                        matches[track].append((same_album, ref, base, official_artist, release, source, number,
                                               sha256(official_body.encode()).hexdigest() if official_body else None,
                                               alias_source))
            if not matches:
                counts["no_local_match_with_label_lyrics"] += 1
                continue
            for library, work, row in targets[key]:
                current = row.get("track_id")
                selected = matches.get(current, ()) if current else [item for entries in matches.values() for item in entries]
                if not selected:
                    continue
                if len({identity(item[2], item[3]) for item in selected}) != 1:
                    counts["conflicting_release_credit"] += 1
                    continue
                if not compatible([lyrics[item[1][4]][0] for item in selected]):
                    counts["conflicting_local_lyrics"] += 1
                    continue
                _, ref, title, artist, release, source, number, digest, alias_source = min(
                    selected, key=lambda item: (not item[7], not item[0], item[5], item[1][0]),
                )
                record_key = work, ref[0]
                new[record_key] = existing.get(record_key, {}) | {
                    "workId": work, "title": row["title"], "artist": row["artist"],
                    "referenceId": ref[0], "referenceTitle": ref[1], "referenceArtist": ref[2], "referenceAlbum": ref[3],
                    "officialTitle": title, "officialArtist": artist, "creditSource": source,
                    "release": release, "releaseSource": source, "releaseTrackNumber": number,
                    "verification": "karent_release_and_matching_lyrics" if digest else "karent_release_and_exact_reference",
                    **({"labelLyricSha256": digest} if digest else {}),
                    **({"artistAliasSource": alias_source} if alias_source else {}),
                }
                counts[library + ("/metadata_completed" if current else "/new_lyric_match")] += 1
    after = snapshot.stat()
    if (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns) or not new:
        raise ValueError(f"KARENT audit did not finish with verified lyric references: {dict(counts)}")
    items = [new.pop((item["workId"], item["referenceId"]), item) for item in review["items"]]
    return review | {"items": items + list(new.values()), "karent_release_pass": {
        "previous_review_sha256": review_hash, "album_ids": sorted(albums), "counts": counts,
    }}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("snapshot", "coverage", "review", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--artist", action="append", default=[])
    parser.add_argument("--album", type=int, action="append", default=[])
    parser.add_argument("--include-older", action="store_true")
    parser.add_argument("--producer-aliases", type=Path)
    parser.add_argument("--allow-release-only", action="store_true")
    parser.add_argument("--exclude-review", type=Path)
    args = parser.parse_args()
    albums = set(args.album)
    for artist in args.artist:
        albums.update(album_ids(artist, args.include_older))
    if args.exclude_review:
        before = json.loads(args.exclude_review.read_bytes())
        albums.difference_update(before["karent_release_pass"]["album_ids"])
    if not albums:
        parser.error("provide released albums or artist IDs")
    aliases = approved_names(json.loads(args.producer_aliases.read_bytes())) if args.producer_aliases else None
    result = reconcile(args.snapshot, args.coverage, args.review, albums, aliases,
                       allow_release_only=args.allow_release_only)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(json.dumps({"complete": "karent_release_audit", **result["karent_release_pass"]["counts"]}))


if __name__ == "__main__":
    main()
