"""Compare selected local references to publicly displayed lyrics without copying the text."""

import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit
from urllib.request import urlopen

from bs4 import BeautifulSoup

from catalogue import grams, normalized
from search_snapshot_asr import lyric_body
from snapshot_audit import uri


LYRIC_SELECTORS = {"utaten.com": ".hiragana", "www.uta-net.com": "#kashi_area"}


def public_lyric(url):
    parsed = urlsplit(url)
    selector = LYRIC_SELECTORS.get(parsed.hostname)
    if parsed.scheme != "https" or not selector or parsed.netloc != parsed.hostname:
        raise ValueError("use a public HTTPS lyric reference")
    with urlopen(url, timeout=12) as response:
        page = BeautifulSoup(response.read(), "html.parser")
    matches = page.select(selector)
    if len(matches) != 1:
        raise ValueError(f"expected one lyric body at {url}")
    for tag in matches[0].select("rt, .rt"):
        tag.decompose()
    return normalized(matches[0].get_text(" ", strip=True))


def measure(snapshot, tracks, sources):
    official = {}
    for url in sources:
        text = public_lyric(url)
        tokens = grams(text)
        if len(tokens) < 25:
            raise ValueError(f"reference lyric body is missing or incomplete at {url}")
        official[url] = {"sha256": sha256(text.encode()).hexdigest(), "grams": tokens}
    receipts = []
    with closing(sqlite3.connect(uri(snapshot), uri=True)) as db:
        for track in tracks:
            row = db.execute("""
                SELECT name, artist_name, album_name, plain_lyrics, synced_lyrics, lyricsfile
                FROM tracks JOIN lyrics ON lyrics.id=tracks.last_lyrics_id WHERE tracks.id=?
            """, (track,)).fetchone()
            if not row:
                raise ValueError(f"unknown local lyric reference {track}")
            title, artist, release = row[:3]
            local_text = normalized(lyric_body(*row[3:]) or "")
            local = grams(local_text)
            matches = []
            for url, reference in official.items():
                other = reference["grams"]
                shared = len(local & other)
                matches.append({"source": url, "lyric_sha256": reference["sha256"], "jaccard": shared / len(local | other),
                                "source_coverage": shared / len(other)})
            receipts.append({"track_id": track, "title": title, "artist": artist, "album": release,
                             "local_grams": len(local), "local_lyric_sha256": sha256(local_text.encode()).hexdigest(),
                             "matches": matches})
    return receipts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--track", type=int, action="append", required=True)
    parser.add_argument("--source", action="append", required=True)
    args = parser.parse_args()
    receipts = measure(args.snapshot, args.track, args.source)
    print(json.dumps({"complete": "public_lyric_comparison", "receipts": receipts}, ensure_ascii=False))


if __name__ == "__main__":
    main()
