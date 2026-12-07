"""Find uncredited daily-song-list works in a verified single-artist setlist."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
from urllib.request import urlopen

from catalogue import normalized, url_field


ROOT = "https://marica7731.github.io/daily-song-list/data/static/v1/"


def read_json(relative):
    with urlopen(ROOT + relative, timeout=12) as response:
        return json.load(response)


def reconcile(coverage, manifest):
    video = manifest["videoId"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
        raise ValueError("invalid source video ID")
    source_path = f"sources/{video[:2]}/{video}.json"
    source = read_json(source_path)
    if source["videoId"] != video or source["title"] != manifest["sourceTitle"]:
        raise ValueError("setlist source title changed")
    artist = manifest["artist"]
    artist_key = normalized(artist)
    credit_source = url_field(manifest, "creditSource")
    official = {}
    for track in manifest["tracks"]:
        title_key = normalized(track["title"])
        if not title_key or title_key in official:
            raise ValueError("invalid or repeated release title")
        official[title_key] = url_field(track, "releaseSource")
    if not artist_key or not official:
        raise ValueError("the setlist requires a verified artist and release tracklist")
    occurrences = defaultdict(list)
    for song in source["songs"]:
        if not song.get("needsReview") and normalized(song.get("artist") or "") in ("", artist_key):
            occurrences[normalized(song["title"])].append(song)
    references = defaultdict(dict)
    candidates = []
    for library in coverage["libraries"]:
        for row in library["items"]:
            title_key = normalized(row["title"])
            if title_key not in official or title_key not in occurrences:
                continue
            if row["outcome"] == "japanese_lyric_found" and normalized(row["artist"]) == artist_key:
                if row.get("match") != "catalogue_annotation":
                    references[title_key].setdefault(row["track_id"], (library["library"], row))
            elif library["library"] == "daily-song-list" and row["outcome"] == "missing_title_or_artist" and not row["artist"]:
                candidates.append((title_key, row))

    def check(candidate):
        title, row = candidate
        if len(references[title]) != 1:
            return "no_unique_lyric_reference", None
        if not re.fullmatch(r"[a-f0-9]{16}", row["id"]):
            raise ValueError("invalid daily-song-list entity ID")
        detail = read_json(f"entities/songs/{row['id']}.json")
        if detail["id"] != row["id"] or detail["name"] != row["title"] or detail.get("secondary"):
            return "entity_changed", None
        events = detail["occurrences"]
        if detail["occurrenceCount"] != len(events) or not events or any(
            event["videoId"] != video or event["sourcePath"] != source_path
            or normalized(event["songTitle"]) != title
            or not any(song["seconds"] == event["seconds"] for song in occurrences[title])
            for event in events
        ):
            return "occurrence_outside_verified_setlist", None
        library, reference = next(iter(references[title].values()))
        return "linked", {
            "target": {"library": "daily-song-list", **{key: row[key] for key in ("id", "title", "artist")}},
            "reference": {"library": library, **{key: reference[key] for key in ("id", "title", "artist", "track_id")}},
            "creditSource": credit_source, "releaseSource": official[title],
            "catalogueSource": ROOT + source_path, "occurrenceSeconds": events[0]["seconds"],
        }

    counts, links = Counter(), []
    with ThreadPoolExecutor(max_workers=4) as executor:
        for outcome, link in executor.map(check, candidates):
            counts[outcome] += 1
            if link:
                links.append(link)
    return counts, links


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("coverage", "manifest", "output"):
        parser.add_argument(f"--{field}", type=Path, required=True)
    args = parser.parse_args()
    counts, links = reconcile(json.loads(args.coverage.read_bytes()), json.loads(args.manifest.read_bytes()))
    if not links:
        raise ValueError(f"no verified links: {dict(counts)}")
    with args.output.open("x", encoding="utf-8") as destination:
        json.dump(links, destination, ensure_ascii=False, indent=2)
        destination.write("\n")
    print(json.dumps({"complete": "daily_setlist_review", **counts}))


if __name__ == "__main__":
    main()
