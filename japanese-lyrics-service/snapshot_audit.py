"""Check LRCLIB pruning rules against previously verified Culua references."""
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import sys

from catalogue import normalized


KANA = re.compile(r"[ぁ-ゖァ-ヺ]")
LRC_TAG = re.compile(r"(?im)^\[(?:ar|al|ti|au|by|la|length|re|ve|offset|id):[^\r\n\]]*\]\s*$")


def uri(path):
    return Path(path).resolve(strict=True).as_uri() + "?mode=ro&immutable=1"


def audit(snapshot, coverage):
    counts = Counter()
    missing, no_kana, unequal = [], [], []
    with closing(sqlite3.connect(uri(snapshot), uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("ATTACH DATABASE ? AS coverage", (uri(coverage),))
        rows = db.execute("""
            SELECT p.work_id,p.reference_id,t.id,l.id,l.plain_lyrics,l.synced_lyrics,l.lyricsfile
            FROM coverage.probes p
            LEFT JOIN main.tracks t ON t.id=p.reference_id
            LEFT JOIN main.lyrics l ON l.id=t.last_lyrics_id
            WHERE p.library='culua' AND p.outcome='japanese_lyric_found'
            ORDER BY p.work_id
        """)
        for work, reference, track, lyric, plain, synced, yaml in rows:
            counts["checked"] += 1
            identity = {"work": work, "reference_id": reference}
            if track is None or lyric is None:
                missing.append(identity)
                continue
            counts["present"] += 1
            for name, body in (("plain", plain), ("synced", synced), ("yaml", yaml)):
                counts[name + "_bytes"] += len((body or "").encode())
                counts[name + "_records"] += bool(body)
            plain_text = normalized(plain or "")
            synced_text = normalized(LRC_TAG.sub("", synced or ""))
            if not KANA.search(plain_text + synced_text):
                no_kana.append(identity)
            if plain_text and synced_text:
                counts["plain_and_synced"] += 1
                if plain_text == synced_text:
                    counts["equivalent_text"] += 1
                else:
                    unequal.append(identity)
            if not (plain_text or synced_text) and yaml:
                counts["yaml_only"] += 1
    if not counts["present"]:
        raise ValueError("no verified references found in snapshot")
    return {"counts": dict(counts), "missing": missing, "no_kana": no_kana,
            "unequal_text": len(unequal), "unequal_examples": unequal[:10]}


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("Usage: snapshot_audit.py SNAPSHOT COVERAGE")
    try:
        print(json.dumps({"complete": "snapshot_audit", **audit(*sys.argv[1:])}, ensure_ascii=True))
    except (OSError, ValueError, sqlite3.Error) as error:
        sys.exit(f"Error: {error}")
