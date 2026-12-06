"""Read-only verification and counts for the reduced LRCLIB SQLite file."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

from snapshot_audit import audit, uri


def verify(snapshot, coverage):
    with closing(sqlite3.connect(uri(snapshot), uri=True)) as db:
        track_count = db.execute("SELECT count(*) FROM tracks").fetchone()[0]
        lyrics_count, instrumental, empty = db.execute("""
            SELECT count(*),sum(CASE WHEN instrumental=1 THEN 1 ELSE 0 END),
                   sum(CASE WHEN coalesce(trim(plain_lyrics),'')=''
                                 AND coalesce(trim(synced_lyrics),'')=''
                                 AND coalesce(trim(lyricsfile),'')=''
                            THEN 1 ELSE 0 END)
            FROM lyrics
        """).fetchone()
        removed = db.execute("""
            SELECT count(*) FROM tracks WHERE id IN (13145,13146,13152,13154,13155,13163,13170,13238)
        """).fetchone()[0]
        fts = db.execute("SELECT count(*) FROM tracks_fts WHERE tracks_fts MATCH 'heavenly' AND rowid=15145465").fetchone()[0]
        ready = db.execute("SELECT ready FROM prune_checkpoint WHERE id=1").fetchone()
    observed = audit(snapshot, coverage)["counts"]
    if not (ready == (1,) and track_count == lyrics_count > 0 and not (instrumental or empty or removed)
            and fts == 1 and observed["present"] == 1058):
        raise ValueError("reduced snapshot did not pass retention, content, or full-text verification")
    return {"complete": "reduced_snapshot_verified", "tracks": track_count, "lyrics": lyrics_count,
            "instrumental": instrumental, "empty": empty, "verified_culua_ids_retained": observed["present"],
            "confirmed_chinese_examples_remaining": removed, "fts_positive": fts,
            "bytes": Path(snapshot).stat().st_size}


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("Usage: verify_reduced_snapshot.py SNAPSHOT COVERAGE")
    try:
        print(json.dumps(verify(*sys.argv[1:]), ensure_ascii=True), flush=True)
    except (OSError, ValueError, sqlite3.Error) as error:
        sys.exit(f"Error: {error}")
