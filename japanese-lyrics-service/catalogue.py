"""Persistent Japanese lyrics catalogue and ASR matcher."""

from __future__ import annotations

from collections import defaultdict
import math
from pathlib import Path
import re
import sqlite3
import unicodedata
from urllib.parse import urlsplit


SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS works (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    artist TEXT,
    release TEXT,
    title_url TEXT,
    artist_url TEXT,
    release_url TEXT
);

CREATE TABLE IF NOT EXISTS lyrics (
    id INTEGER PRIMARY KEY,
    work_id TEXT NOT NULL REFERENCES works(id),
    provider TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_url TEXT NOT NULL,
    body TEXT NOT NULL,
    UNIQUE (provider, source_id)
);

CREATE TABLE IF NOT EXISTS postings (
    gram TEXT NOT NULL,
    lyric_id INTEGER NOT NULL REFERENCES lyrics(id) ON DELETE CASCADE,
    PRIMARY KEY (gram, lyric_id)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS postings_lyric ON postings(lyric_id);
"""

FIELDS = ("title", "artist", "release")
MIN_EVIDENCE = 4
LRC_TIMESTAMP = re.compile(r"\[(?:\d+:)+\d+(?:\.\d+)?\]")


def open_catalogue(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    location = path.resolve()
    db = sqlite3.connect(
        location.as_uri() + "?mode=ro" if readonly else location,
        uri=readonly,
        timeout=5,
    )
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def normalized(text: str) -> str:
    result = []
    for char in LRC_TIMESTAMP.sub("", unicodedata.normalize("NFKC", text)).casefold():
        if "ァ" <= char <= "ヶ":
            char = chr(ord(char) - 0x60)
        if char.isalnum():
            result.append(char)
    return "".join(result)


def grams(text: str) -> set[str]:
    return {text[i:i + 4] for i in range(len(text) - 3)}


def lyric_postings(body: str) -> set[str]:
    return set().union(*(grams(normalized(line)) for line in body.splitlines()))


def shards(items, size: int = 500):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def text_field(obj: dict, name: str, *, required: bool = True) -> str | None:
    value = obj.get(name)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError(f"{name} must be nonempty text")
    return value.strip()


def url_field(obj: dict, name: str, *, required: bool = True) -> str | None:
    value = text_field(obj, name, required=required)
    if value:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
            raise ValueError(f"{name} must be a public HTTP(S) reference")
    return value


def import_record(db: sqlite3.Connection, item: dict) -> None:
    if not isinstance(item, dict) or not isinstance(item.get("work"), dict):
        raise ValueError("record must contain a work object")
    work = item["work"]
    work_id = text_field(work, "id")
    provider = text_field(item, "provider")
    source_id = text_field(item, "source_id")
    source_url = url_field(item, "source_url")
    body = text_field(item, "lyrics")
    if item.get("language") != "ja":
        raise ValueError("language must be ja")
    corpus = lyric_postings(body)
    if not corpus:
        raise ValueError("lyrics are too short to index")

    sources = work.get("sources", {})
    if not isinstance(sources, dict):
        raise ValueError("work.sources must be an object")
    values = {f: text_field(work, f, required=f == "title") for f in FIELDS}
    urls = {f: url_field(sources, f, required=False) for f in FIELDS}
    if any(urls[f] and not values[f] for f in FIELDS):
        raise ValueError("a field source requires its metadata value")

    old = db.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
    if old is not None:
        for field in FIELDS:
            old_url = old[field + "_url"]
            if old_url:
                if urls[field] and values[field] != old[field]:
                    raise ValueError(f"conflicting verified {field} for work {work_id}")
                values[field], urls[field] = old[field], old_url
            elif not values[field]:
                values[field] = old[field]

    current = db.execute(
        "SELECT id, work_id, body FROM lyrics WHERE provider = ? AND source_id = ?",
        (provider, source_id),
    ).fetchone()
    if current is not None and current["work_id"] != work_id:
        raise ValueError(f"source {provider}/{source_id} belongs to another work")

    db.execute(
        """INSERT INTO works VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET title=excluded.title, artist=excluded.artist,
             release=excluded.release, title_url=excluded.title_url,
             artist_url=excluded.artist_url, release_url=excluded.release_url""",
        (work_id, *(values[f] for f in FIELDS), *(urls[f] for f in FIELDS)),
    )
    if current is None:
        cursor = db.execute(
            "INSERT INTO lyrics(work_id, provider, source_id, source_url, body) VALUES (?, ?, ?, ?, ?)",
            (work_id, provider, source_id, source_url, body),
        )
        lyric_id = cursor.lastrowid
    else:
        lyric_id = current["id"]
        db.execute("UPDATE lyrics SET source_url=?, body=? WHERE id=?", (source_url, body, lyric_id))
        if current["body"] == body:
            return
        db.execute("DELETE FROM postings WHERE lyric_id=?", (lyric_id,))
    db.executemany(
        "INSERT INTO postings (gram, lyric_id) VALUES (?, ?)",
        ((gram, lyric_id) for gram in sorted(corpus)),
    )


def catalogue_status(db: sqlite3.Connection) -> dict:
    counts = db.execute(
        """SELECT COUNT(*) AS works,
                  COUNT(CASE WHEN title_url IS NOT NULL AND artist_url IS NOT NULL
                             AND release_url IS NOT NULL THEN 1 END) AS verified_works
             FROM works"""
    ).fetchone()
    records = db.execute("SELECT COUNT(*) FROM lyrics").fetchone()[0]
    return {"works": counts["works"], "verified_works": counts["verified_works"], "lyric_records": records}


def review_candidates(ordered, *, include_sources):
    candidates = []
    for (_, count, _), row in ordered[:3]:
        candidate = {"work_id": row["id"], "title": row["title"], "lyric_evidence_segments": count}
        if include_sources:
            candidate["lyric_reference"] = {"provider": row["provider"], "id": row["source_id"], "url": row["source_url"]}
            candidate["official_fields"] = {field: {"value": row[field], "source": row[field + "_url"]}
                                            for field in FIELDS if row[field + "_url"]}
        candidates.append(candidate)
    return candidates


def identify(db: sqlite3.Connection, segments: list[str], *, include_review_candidates: bool = False) -> dict:
    cues = [grams(line) for line in dict.fromkeys(map(normalized, segments)) if len(line) >= 7]
    wanted = sorted(set().union(*cues))
    reverse: dict[str, list[int]] = defaultdict(list)
    for part in shards(wanted):
        placeholders = ",".join("?" for _ in part)
        for gram, lyric_id in db.execute(
            f"SELECT gram, lyric_id FROM postings WHERE gram IN ({placeholders})", part
        ):
            reverse[gram].append(lyric_id)

    total = db.execute("SELECT COUNT(*) FROM lyrics").fetchone()[0]
    weights = {gram: math.log2(1 + total / len(ids)) for gram, ids in reverse.items()}
    weighted: dict[int, float] = defaultdict(float)
    evidence: dict[int, int] = defaultdict(int)
    for cue in cues:
        overlaps: dict[int, list[str]] = defaultdict(list)
        for gram in sorted(cue):
            for lyric_id in reverse.get(gram, ()):
                overlaps[lyric_id].append(gram)
        for lyric_id, hit in overlaps.items():
            if len(hit) >= 3 and len(hit) / len(cue) >= 0.35:
                evidence[lyric_id] += 1
                weighted[lyric_id] += sum(weights[gram] for gram in hit)

    matched = sorted(i for i in evidence if evidence[i] >= MIN_EVIDENCE)
    weak_evidence = not matched
    if weak_evidence and include_review_candidates:
        matched = sorted(evidence)
    if not matched:
        return {"status": "needs_review", "reason": "insufficient_lyric_evidence"}

    per_work = {}
    for part in shards(matched):
        placeholders = ",".join("?" for _ in part)
        for ref in db.execute(
            f"""SELECT lyrics.id AS lyric_id, provider, source_id, source_url, works.*
                FROM lyrics JOIN works ON works.id = lyrics.work_id
                WHERE lyrics.id IN ({placeholders})""", part
        ):
            match = ref["lyric_id"]
            current = per_work.get(ref["id"])
            if current is None or (weighted[match], evidence[match], -match) > current[0]:
                per_work[ref["id"]] = ((weighted[match], evidence[match], -match), ref)

    ordered = sorted(per_work.values(), key=lambda entry: entry[0], reverse=True)
    if weak_evidence:
        return {"status": "needs_review", "reason": "insufficient_lyric_evidence",
                "candidates": review_candidates(ordered, include_sources=True)}

    (score, count, _), work = ordered[0]
    if len(ordered) > 1 and ordered[1][0][0] >= 0.85 * score:
        return {"status": "needs_review", "reason": "ambiguous_works",
                "candidates": review_candidates(ordered, include_sources=include_review_candidates)}

    sources = {field: work[field + "_url"] for field in FIELDS if work[field + "_url"]}
    return {
        "status": "confirmed" if len(sources) == len(FIELDS) else "work_identified",
        "work": {
            "id": work["id"], "title": work["title"],
            "artist": work["artist"] if "artist" in sources else None,
            "release": work["release"] if "release" in sources else None,
            "sources": sources,
        },
        "lyric_reference": {
            "provider": work["provider"], "id": work["source_id"], "url": work["source_url"],
        },
        "lyric_evidence_segments": count,
    }
