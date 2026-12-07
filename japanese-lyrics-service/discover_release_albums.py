"""Discover official album IDs for exact artist names in the Japanese storefront."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import time
from urllib.parse import urlencode, urlsplit
from urllib.request import urlopen

from catalogue import normalized


ROOT = "https://itunes.apple.com/"
DOCUMENTATION = "https://developer.apple.com/library/archive/documentation/AudioVideo/Conceptual/iTuneSearchAPI/LookupExamples.html"


class Storefront:
    def __init__(self):
        self.next_request = 0.0

    def query(self, endpoint, **params):
        remaining = self.next_request - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)
        self.next_request = time.monotonic() + 3.1
        query = urlencode({"country": "jp", "lang": "ja_jp", **params})
        with urlopen(f"{ROOT}{endpoint}?{query}", timeout=15) as response:
            result = json.load(response)
        if result["resultCount"] != len(result["results"]):
            raise ValueError("incomplete Japanese storefront results")
        return result["results"]


def approved_artist(entry):
    source = urlsplit(entry["source"])
    identifier = entry["artistId"]
    if (type(identifier) is not int or identifier <= 0 or not normalized(entry["artistName"])
            or source.scheme != "https" or source.netloc != "music.apple.com"
            or not re.fullmatch(rf"/[a-z]{{2}}/artist/[^/]+/{identifier}/?", source.path)):
        raise ValueError("approved artist requires an Apple Music artist page matching its ID")
    return identifier


def discover(artists, limit, excluded, store, approved=()):
    report, counts = [], Counter()
    for name, evidence in [(name, None) for name in artists] + [(row["artistName"], row) for row in approved]:
        candidates = {approved_artist(evidence)} if evidence else {
            row["artistId"] for row in store.query("search", term=name, media="music", entity="musicArtist", limit=25)
            if row["wrapperType"] == "artist" and normalized(row["artistName"]) == normalized(name)
        }
        if len(candidates) != 1:
            counts["missing_or_ambiguous_artist"] += 1
            report.append({"artistName": name, "candidates": sorted(candidates)})
            continue
        artist_id = next(iter(candidates))
        response = store.query("lookup", id=artist_id, entity="album", limit=limit)
        if evidence:
            accepted_names = {normalized(name), *(normalized(alias) for alias in evidence.get("storeNames", ()))}
            returned = [row for row in response if row["wrapperType"] == "artist" and row.get("artistId") == artist_id]
            if len(returned) != 1 or normalized(returned[0]["artistName"]) not in accepted_names:
                counts["approved_artist_lookup_mismatch"] += 1
                report.append({"artistName": name, "artistId": artist_id, "artistSource": evidence["source"],
                               "returnedArtistNames": [row["artistName"] for row in returned]})
                continue
        ids = {
            row["collectionId"]: {
                "artistId": artist_id, "artistName": row["artistName"], "collectionId": row["collectionId"],
                "collectionName": row["collectionName"], "trackCount": row["trackCount"],
                "releaseDate": row["releaseDate"], "sourceUrl": f"https://music.apple.com/jp/album/{row['collectionId']}",
            }
            for row in response
            if row["wrapperType"] == "collection" and row.get("collectionType") == "Album"
            and row.get("artistId") == artist_id and row["collectionId"] not in excluded
        }
        report.append({"artistName": name, "artistId": artist_id, "albums": list(ids.values()),
                       **({"artistSource": evidence["source"]} if evidence else {})})
        counts["artist_lookup"] += 1
        counts["album_candidates"] += len(ids)
        print(json.dumps({"artist": name, "new_album_candidates": len(ids)}, ensure_ascii=False), flush=True)
    albums = {album["collectionId"]: album for group in report for album in group.get("albums", ())}
    if not albums:
        raise ValueError("no album IDs passed the artist identity check")
    return {"source": DOCUMENTATION, "counts": counts, "artists": report, "albums": list(albums.values())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artist", action="append", default=[])
    parser.add_argument("--approved-artists", type=Path)
    parser.add_argument("--album-limit", type=int, default=12)
    parser.add_argument("--exclude-manifest", type=Path, action="append", default=[])
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if (not (args.artist or args.approved_artists) or not 1 <= args.album_limit <= 200
            or any(not normalized(name) for name in args.artist)):
        parser.error("supply artist names and an album limit from 1 to 200")
    if args.output.exists():
        parser.error("output already exists")
    excluded = set()
    for manifest in args.exclude_manifest:
        excluded.update(row["collectionId"] for row in json.loads(manifest.read_bytes())["albums"])
    approved = json.loads(args.approved_artists.read_bytes())["artists"] if args.approved_artists else ()
    result = discover(args.artist, args.album_limit, excluded, Storefront(), approved)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(json.dumps({"complete": "official_album_discovery", **result["counts"]}))


if __name__ == "__main__":
    main()
