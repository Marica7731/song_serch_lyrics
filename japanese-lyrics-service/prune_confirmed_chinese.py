"""Identify definite Chinese-language songs in the staged LRCLIB replacement."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import json
import re
from pathlib import Path
import sqlite3
import sys
import unicodedata

from catalogue import normalized
from reduce_snapshot import load_protection
from snapshot_audit import KANA, LRC_TAG, uri


HANGUL = re.compile(r"[ᄀ-ᇿㄱ-ㆎ가-힣]")
HAN = re.compile(r"[㐀-鿿豈-﫿]")
MANDARIN = re.compile(
    r"我们|我們|你们|你們|他们|他們|什么|什麼|怎么|怎麼|這個|这个|這樣|这样|"
    r"沒有|没有|給你|给你|為了你|为了你|不會|不会|我想你|我知道|我的心|你的心|"
    r"我的愛|我的爱|你的愛|你的爱|讓我|让我|讓你|让你|如果你|如果我|說不出|说不出"
)
CANTONESE = re.compile(r"喺|冇|唔|嘅|佢|睇|咁|嘢|乜|嚟|啲|嘥|喎|咗|咩")
CHINESE_ARTIST_KEYS = {
    normalized(name) for name in (
        "周杰倫", "周杰伦", "Jay Chou", "陳奕迅", "陈奕迅", "Eason Chan",
        "王菲", "Faye Wong", "鄧紫棋", "邓紫棋", "G.E.M.", "五月天",
    )
}


def confirmed_chinese(plain, synced, yaml, artist):
    body = unicodedata.normalize("NFKC", (plain or "").strip() or LRC_TAG.sub("", synced or ""))
    auxiliary = unicodedata.normalize("NFKC", (synced or "") + (yaml or ""))
    if not body or KANA.search(body) or HANGUL.search(body):
        return None
    if len(HAN.findall(body)) < 24:
        return None
    count_mandarin = len(set(MANDARIN.findall(body)))
    count_cantonese = len(set(CANTONESE.findall(body)))
    supported_artist = normalized(artist or "") in CHINESE_ARTIST_KEYS
    language = None
    if count_cantonese >= 3 or (supported_artist and count_cantonese >= 2):
        language = "cantonese"
    elif count_mandarin >= 4 or (supported_artist and count_mandarin >= 1):
        language = "mandarin"
    if language and not (KANA.search(auxiliary) or HANGUL.search(auxiliary)):
        return language
    return None


def archived_identities(path):
    archive = json.loads(path.read_bytes())
    return {
        (normalized(item["title"]), normalized(item["artist"]))
        for item in archive["entries"] if item.get("evidence")
    }


def review(db, positive_ids, protected_names):
    candidate_ids = []
    examples = []
    counts = Counter()
    rows = db.execute("""
        SELECT t.id,t.name,t.artist_name,l.plain_lyrics,l.synced_lyrics,l.lyricsfile
        FROM lyrics l CROSS JOIN tracks t INDEXED BY idx_tracks_last_lyrics_id
        WHERE t.last_lyrics_id=l.id ORDER BY l.id
    """)
    for track, title, artist, plain, synced, yaml in rows:
        counts["checked"] += 1
        if track in positive_ids or (normalized(title or ""), normalized(artist or "")) in protected_names:
            counts["protected"] += 1
            continue
        reason = confirmed_chinese(plain, synced, yaml, artist)
        if reason:
            counts[reason] += 1
            candidate_ids.append(track)
            if len(examples) < 8:
                examples.append({"id": track, "title": title, "artist": artist, "language": reason})
    return counts, candidate_ids, examples


def shrink(path, inventory_path, coverage_path, archive_path, *, apply):
    _, positive_ids = load_protection(inventory_path, coverage_path)
    protected_names = archived_identities(archive_path)
    if apply and not path.name.endswith(".reducing.sqlite3"):
        raise ValueError("Chinese cleanup may only modify a staged replacement")
    location = path.resolve(strict=True) if apply else uri(path)
    with closing(sqlite3.connect(location, uri=not apply)) as db:
        ready = db.execute("SELECT ready FROM prune_checkpoint WHERE id=1").fetchone()
        if ready != (1,):
            raise ValueError("replacement scan and first integrity validation must finish before language cleanup")
        counts, candidates, examples = review(db, positive_ids, protected_names)
        original_size = path.stat().st_size
        if apply and candidates:
            staging_dir = path.resolve().parent.as_posix().replace("'", "''")
            db.execute("PRAGMA temp_store_directory='" + staging_dir + "'")
            if db.execute("PRAGMA temp_store_directory").fetchone() != (path.resolve().parent.as_posix(),):
                raise ValueError("SQLite did not accept the task's staging directory")
            print(json.dumps({"confirmed_chinese":len(candidates),"next":"delete_and_vacuum_staged"}),flush=True)
            with db:
                db.execute("BEGIN")
                db.execute("CREATE TEMP TABLE chinese_remove(id INTEGER PRIMARY KEY)")
                db.executemany("INSERT INTO chinese_remove VALUES (?)", ((track,) for track in candidates))
                db.execute("DELETE FROM lyrics WHERE track_id IN (SELECT id FROM chinese_remove)")
                db.execute("DELETE FROM tracks WHERE id IN (SELECT id FROM chinese_remove)")
            db.execute("VACUUM")
        if apply and (db.execute("PRAGMA foreign_key_check").fetchone()
                      or db.execute("PRAGMA quick_check").fetchone()[0] != "ok"):
            raise ValueError("SQLite verification after Chinese cleanup did not pass")
    return {"mode": "applied" if apply else "report", "counts": counts, "chinese_candidates": len(candidates),
            "examples": examples, "bytes_before": original_size, "bytes_after": path.stat().st_size}


def sample(snapshot):
    chinese = {3050105, 16433, 13239, 8933398}
    japanese = {15145465, 31974388, 7159727, 8133887, 35858226}
    with closing(sqlite3.connect(uri(snapshot), uri=True)) as db:
        records = db.execute("""
            SELECT t.id,t.name,t.artist_name,l.plain_lyrics,l.synced_lyrics,l.lyricsfile
            FROM tracks t JOIN lyrics l ON l.id=t.last_lyrics_id
            WHERE t.id IN (3050105,16433,13239,8933398,15145465,31974388,7159727,8133887,35858226)
            ORDER BY t.id
        """)
        observed = [
            {"id": track, "title": title, "artist": artist, "classification": confirmed_chinese(plain, synced, yaml, artist)}
            for track, title, artist, plain, synced, yaml in records
        ]
    if {row["id"] for row in observed} != chinese | japanese:
        raise ValueError("known sample records are missing")
    if any(row["classification"] for row in observed if row["id"] in japanese):
        raise ValueError("Chinese rule rejects a known Japanese recording")
    return {"known_chinese_classified": sum(bool(row["classification"]) for row in observed if row["id"] in chinese),
            "known_chinese_samples": len(chinese), "known_japanese_false_positives": 0,
            "known_japanese_samples": len(japanese), "examples": observed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--inventory", type=Path)
    parser.add_argument("--coverage", type=Path)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--sample", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.sample and args.apply:
        parser.error("--sample is read-only")
    if not args.sample and not all((args.inventory, args.coverage, args.archive)):
        parser.error("--inventory, --coverage and --archive are required for replacement cleanup")
    try:
        if args.sample:
            print(json.dumps({"complete": "chinese_sample", **sample(args.snapshot)}, ensure_ascii=True))
            return 0
        print(json.dumps({"complete": "chinese_review", **shrink(
            args.snapshot, args.inventory, args.coverage, args.archive, apply=args.apply
        )}, ensure_ascii=True), flush=True)
        return 0
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
