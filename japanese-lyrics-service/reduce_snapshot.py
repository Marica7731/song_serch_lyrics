"""Rebuild the LRCLIB snapshot with current Japanese and catalogue-linked lyrics."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
import time

from catalogue import normalized
from snapshot_audit import KANA, LRC_TAG, uri


HAN = re.compile(r"[㐀-鿿豈-﫿]")
LATEST = """
SELECT l.*, t.id AS current_track, t.name AS track_name, t.artist_name AS track_artist
FROM lyrics l CROSS JOIN tracks t INDEXED BY idx_tracks_last_lyrics_id
WHERE l.id > ? AND l.id <= ? AND t.last_lyrics_id=l.id
ORDER BY l.id
"""


def load_protection(inventory_path, coverage_path):
    raw = inventory_path.read_bytes()
    inventory = json.loads(raw)
    if inventory["schema"] != 1:
        raise ValueError("unsupported coverage inventory")
    identities = {
        (normalized(row["title"]), normalized(row["artist"]))
        for library in inventory["libraries"] for row in library["items"]
        if row["title"].strip() and row["artist"].strip()
    }
    snapshot = hashlib.sha256(raw).hexdigest()
    with closing(sqlite3.connect(uri(coverage_path), uri=True)) as coverage:
        known_ids = {
            row[0] for row in coverage.execute("""
                SELECT reference_id FROM probes
                WHERE snapshot=? AND outcome='japanese_lyric_found' AND reference_id IS NOT NULL
            """, (snapshot,))
        }
    if not known_ids:
        raise ValueError("coverage evidence does not match the inventory")
    return identities, known_ids


def select_lyrics(lyric, identities, known_ids):
    plain = lyric["plain_lyrics"] or ""
    synced = lyric["synced_lyrics"] or ""
    yaml = lyric["lyricsfile"] or ""
    if lyric["instrumental"] or not (plain.strip() or synced.strip() or yaml.strip()):
        return "instrumental_or_empty", None

    track = lyric["current_track"]
    title, artist = lyric["track_name"] or "", lyric["track_artist"] or ""
    body = plain + synced
    if track in known_ids:
        reason = "verified_culua_reference"
    elif KANA.search(body):
        reason = "kana_in_lyrics"
    elif not body.strip() and KANA.search(yaml):
        reason = "kana_in_yaml_only"
    elif (normalized(title), normalized(artist)) in identities:
        reason = "catalogue_identity"
    elif KANA.search(title):
        reason = "japanese_title_ambiguous_lyrics"
    elif HAN.search(body) and len(HAN.findall(body)) >= len(normalized(body)) / 2:
        reason = "han_lyrics_needs_review"
    else:
        return "outside_selection", None

    selected = {name: lyric[name] for name in lyric.keys()
                if name not in {"current_track", "track_name", "track_artist"}}
    plain_text = normalized(plain)
    if plain_text and plain_text == normalized(LRC_TAG.sub("", synced)):
        selected["synced_lyrics"] = None
        selected["has_synced_lyrics"] = 0
    return reason, selected


def copy_schema(source, target, index):
    rows = source.execute("""
        SELECT name,sql FROM sqlite_schema WHERE type='table' AND name IN
        ('tracks','lyrics','flags','missing_tracks','tracks_fts') ORDER BY name
    """)
    for name, sql in rows:
        if (name == "tracks_fts") == index:
            target.execute(sql)
    if not index:
        return
    target.execute("INSERT INTO tracks_fts(tracks_fts) VALUES('rebuild')")
    for (sql,) in source.execute("""
        SELECT sql FROM sqlite_schema WHERE type IN ('index','trigger') AND sql IS NOT NULL
        AND tbl_name IN ('tracks','lyrics','flags','missing_tracks') ORDER BY type,name
    """):
        target.execute(sql)


def insert(target, table, row):
    columns = tuple(row.keys())
    values = tuple(row[name] for name in columns)
    fields = ",".join('"' + name + '"' for name in columns)
    placeholders = ",".join("?" for _ in columns)
    target.execute(f"INSERT INTO {table}({fields}) VALUES ({placeholders})", values)


def rebuild(source, target, identities, known_ids, *, probe_ids=None, fingerprint=None):
    latest_id = source.execute("SELECT max(id) FROM lyrics").fetchone()[0]
    track_resume = probe_ids is None
    if track_resume:
        target.execute("""CREATE TABLE IF NOT EXISTS prune_checkpoint (
            id INTEGER PRIMARY KEY CHECK(id=1), fingerprint TEXT NOT NULL, last_id INTEGER NOT NULL,
            counts TEXT NOT NULL, ready INTEGER NOT NULL DEFAULT 0)
        """)
        state = target.execute("SELECT fingerprint,last_id,counts,ready FROM prune_checkpoint WHERE id=1").fetchone()
    else:
        state = None
    resume_from = 0
    totals = Counter()
    if state is None:
        with target:
            target.execute("BEGIN")
            copy_schema(source, target, index=False)
            if track_resume:
                target.execute("INSERT INTO prune_checkpoint VALUES (1,?,?,?,0)", (fingerprint, 0, '{}'))
    else:
        old_fingerprint, resume_from, saved_counts, ready = state
        if old_fingerprint != fingerprint:
            raise ValueError("replacement checkpoint belongs to another source or selection")
        totals.update(json.loads(saved_counts))
        if ready:
            return dict(totals)
    started = time.monotonic()
    if probe_ids is not None:
        batches = (source.execute("""
            SELECT l.*, t.id AS current_track, t.name AS track_name, t.artist_name AS track_artist
            FROM tracks t JOIN lyrics l ON l.id=t.last_lyrics_id WHERE t.id=?
        """, (track_id,)) for track_id in sorted(probe_ids))
    else:
        batch = 100_000
        batches = (source.execute(LATEST, (base, min(base + batch, latest_id)))
                   for base in range(resume_from, latest_id, batch))
        print(json.dumps({"start": "replacement", "last_lyrics_id": resume_from,
                          "max_lyrics_id": latest_id}), flush=True)

    for batch_number, rows in enumerate(batches, start=1):
        with target:
            for row in rows:
                totals["current_lyrics_checked"] += 1
                state, lyric = select_lyrics(row, identities, known_ids)
                totals[state] += 1
                if lyric is None:
                    continue
                track_id = row["current_track"]
                track = source.execute("SELECT * FROM tracks WHERE id=?", (track_id,)).fetchone()
                if lyric["track_id"] != track_id:
                    raise ValueError(f"unexpected track/lyrics relation at track {track_id}")
                insert(target, "tracks", track)
                insert(target, "lyrics", lyric)
                totals["kept_tracks"] += 1
            if track_resume:
                last_id = min(resume_from + batch_number * batch, latest_id)
                target.execute("UPDATE prune_checkpoint SET last_id=?, counts=? WHERE id=1",
                               (last_id, json.dumps(totals)))
        if track_resume and batch_number % 5 == 0:
            print(json.dumps({"checkpoint": batch_number, "latest_lyrics_id": last_id,
                              "total_lyrics_id": latest_id, "counts": totals,
                              "elapsed_seconds": round(time.monotonic() - started)}), flush=True)

    expected_positives = set()
    selected_positive = set()
    for track_id in (known_ids if probe_ids is None else (known_ids & probe_ids)):
        result = source.execute("SELECT last_lyrics_id FROM tracks WHERE id=?", (track_id,)).fetchone()
        if result and result[0] is not None:
            expected_positives.add(track_id)
        if target.execute("SELECT 1 FROM tracks WHERE id=?", (track_id,)).fetchone():
            selected_positive.add(track_id)
    if not selected_positive or expected_positives != selected_positive:
        raise ValueError(f"verified track loss: {sorted(expected_positives - selected_positive)[:20]}")
    with target:
        target.execute("BEGIN")
        copy_schema(source, target, index=True)
        if target.execute("PRAGMA foreign_key_check").fetchone() or target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("SQLite verification failed")
        totals["verified_ids_retained"] = len(selected_positive)
        if track_resume:
            target.execute("UPDATE prune_checkpoint SET ready=1, counts=? WHERE id=1", (json.dumps(totals),))
    return dict(totals)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--inventory", required=True, type=Path)
    parser.add_argument("--coverage", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--probe", action="store_true", help="verify all audited references in memory")
    mode.add_argument("--output", type=Path, help="write one replacement snapshot, with the source left intact")
    args = parser.parse_args()
    try:
        identities, known = load_protection(args.inventory, args.coverage)
        with closing(sqlite3.connect(uri(args.source), uri=True)) as source:
            source.row_factory = sqlite3.Row
            source.execute("PRAGMA query_only=ON")
            fingerprint = None
            if args.output:
                source_stat = args.source.stat()
                fingerprint = hashlib.sha256(json.dumps({
                    "source": str(args.source.resolve()), "bytes": source_stat.st_size, "mtime_ns": source_stat.st_mtime_ns,
                    "inventory": hashlib.sha256(args.inventory.read_bytes()).hexdigest(),
                    "coverage": hashlib.sha256(args.coverage.read_bytes()).hexdigest(),
                    "selection_version": 1,
                }, sort_keys=True).encode()).hexdigest()
                if args.output.resolve() in {args.source.resolve(), args.coverage.resolve(), args.inventory.resolve()}:
                    raise ValueError("replacement must have its own output filename")
                if args.output.exists():
                    with closing(sqlite3.connect(uri(args.output), uri=True)) as check:
                        if not check.execute("SELECT 1 FROM sqlite_schema WHERE name='prune_checkpoint'").fetchone():
                            raise ValueError("existing output is not a resumable replacement")
            with closing(sqlite3.connect(args.output or ":memory:")) as target:
                target.execute("PRAGMA temp_store=MEMORY")
                target.execute("PRAGMA synchronous=NORMAL")
                totals = rebuild(source, target, identities, known, probe_ids=known if args.probe else None,
                                 fingerprint=fingerprint)
                byte_count = target.execute("PRAGMA page_count").fetchone()[0] * target.execute("PRAGMA page_size").fetchone()[0]
        print(json.dumps({"complete": "probe" if args.probe else "replacement", "counts": totals,
                          "output_bytes": byte_count}, ensure_ascii=True), flush=True)
        return 0
    except (OSError, KeyError, ValueError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
