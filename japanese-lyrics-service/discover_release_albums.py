"""Discover official album IDs for exact artist names in the Japanese storefront."""

import argparse
from collections import Counter
import json
from pathlib import Path
import time
from urllib.parse import urlencode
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


def discover(artists, limit, excluded, store):
    report, counts = [], Counter()
    for name in artists:
        candidates = {
            row["artistId"] for row in store.query("search", term=name, media="music", entity="musicArtist", limit=25)
            if row["wrapperType"] == "artist" and normalized(row["artistName"]) == normalized(name)
        }
        if len(candidates) != 1:
            counts["missing_or_ambiguous_artist"] += 1
            report.append({"artistName": name, "candidates": sorted(candidates)})
            continue
        artist_id = next(iter(candidates))
        response = store.query("lookup", id=artist_id, entity="album", limit=limit)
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
        report.append({"artistName": name, "artistId": artist_id, "albums": list(ids.values())})
        counts["artist_lookup"] += 1
        counts["album_candidates"] += len(ids)
        print(json.dumps({"artist": name, "new_album_candidates": len(ids)}, ensure_ascii=False), flush=True)
    albums = {album["collectionId"]: album for group in report for album in group.get("albums", ())}
    if not albums:
        raise ValueError("no album IDs passed the artist identity check")
    return {"source": DOCUMENTATION, "counts": counts, "artists": report, "albums": list(albums.values())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artist", action="append", required=True)
    parser.add_argument("--album-limit", type=int, default=12)
    parser.add_argument("--exclude-manifest", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if not 1 <= args.album_limit <= 200 or any(not normalized(name) for name in args.artist):
        parser.error("supply artist names and an album limit from 1 to 200")
    if args.output.exists():
        parser.error("output already exists")
    excluded = set()
    if args.exclude_manifest:
        excluded = {row["collectionId"] for row in json.loads(args.exclude_manifest.read_bytes())["albums"]}
    result = discover(args.artist, args.album_limit, excluded, Storefront())
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(json.dumps({"complete": "official_album_discovery", **result["counts"]}))


if __name__ == "__main__":
    main()
