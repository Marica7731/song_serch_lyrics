"""Audit live LRCLIB references against a frozen user catalogue."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import math
from pathlib import Path
import random
import re
import sqlite3
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from catalogue import normalized


SCHEMA = """
PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS probes (
    snapshot TEXT NOT NULL,
    library TEXT NOT NULL,
    work_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    reference_id INTEGER,
    checked_at TEXT NOT NULL,
    PRIMARY KEY (snapshot, library, work_id)
);
CREATE TABLE IF NOT EXISTS options (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""
API = "https://lrclib.net/api/search"
USER_AGENT = "Japanese Lyrics Catalogue Audit/1.0 (https://openai.com/codex/)"
KANA = re.compile(r"[ぁ-んァ-ヶ]")
CONTINUE_AFTER = "lrclib_continue_after"


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_inventory(path: Path, library: str) -> tuple[str, dict]:
    raw = path.read_bytes()
    doc = json.loads(raw)
    if doc.get("schema") != 1:
        raise ValueError("unsupported inventory schema")
    matched = [row for row in doc.get("libraries", []) if row.get("library") == library]
    if len(matched) != 1:
        raise ValueError(f"expected one inventory for {library}")
    info = matched[0]
    items = info["items"]
    if not items or info["total"] != len(items):
        raise ValueError("inventory size does not match its declared total")
    if len({row["id"] for row in items}) != len(items):
        raise ValueError("inventory contains duplicate IDs")
    target = info["requiredCoverage"]
    if not isinstance(target, (int, float)) or not 0 < target <= 1:
        raise ValueError("invalid required coverage")
    return hashlib.sha256(raw).hexdigest(), info


def classify(title: str, artist: str, candidates: list[dict]) -> tuple[str, int | None]:
    if not candidates:
        return "no_results", None
    titles = [item for item in candidates if normalized(item.get("trackName") or "") == normalized(title)]
    if not titles:
        return "title_mismatch", None
    exact = [item for item in titles if normalized(item.get("artistName") or "") == normalized(artist)]
    if not exact:
        return "artist_mismatch", None
    for item in exact:
        lyrics = " ".join(item.get(field) or "" for field in ("plainLyrics", "syncedLyrics"))
        reference = item.get("id")
        if KANA.search(lyrics) and isinstance(reference, int):
            return "japanese_lyric_found", reference
    return "no_japanese_lyric", None


def probe(title: str, artist: str) -> tuple[str, int | None]:
    url = API + "?" + urlencode({"track_name": title, "artist_name": artist})
    req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urlopen(req, timeout=12) as response:
        candidates = json.load(response)
    if not isinstance(candidates, list) or any(not isinstance(item, dict) for item in candidates):
        raise ValueError("invalid LRCLIB search response")
    return classify(title, artist, candidates)


def retry_after(value: str | None) -> float:
    if value:
        if value.isdigit():
            return time.time() + int(value)
        try:
            result = parsedate_to_datetime(value)
            if result.tzinfo:
                return max(time.time(), result.timestamp())
        except (TypeError, ValueError, OverflowError):
            pass
    return time.time() + 60


def evidence_ids(path: Path | None, inventory: Path, library: str, info: dict) -> set[str]:
    if path is None:
        return set()
    source = json.loads(path.read_bytes())
    if (source.get("source") != library or source.get("total") != info["total"]
            or source.get("inventory") != inventory.name):
        raise ValueError("ASR evidence does not match the inventory")
    valid = {row["id"] for row in info["items"]}
    paired = {row["libraryId"] for row in source["entries"] if row.get("evidence")}
    if not paired.issubset(valid):
        raise ValueError("ASR evidence refers to an unknown inventory ID")
    return paired


def outcomes(db: sqlite3.Connection, snapshot: str, library: str) -> dict:
    return dict(db.execute(
        "SELECT work_id, outcome FROM probes WHERE snapshot=? AND library=?", (snapshot, library)
    ))


def report(db: sqlite3.Connection, snapshot: str, info: dict, paired: set[str]) -> dict:
    result = outcomes(db, snapshot, info["library"])
    found = {work for work, state in result.items() if state == "japanese_lyric_found"}
    minimum = math.ceil(info["total"] * info["requiredCoverage"])
    return {
        "library": info["library"], "inventory_sha256": snapshot, "total": info["total"],
        "required_covered": minimum, "checked": len(result), "remaining": info["total"] - len(result),
        "online_japanese_lyrics_found": len(found), "outcomes": dict(Counter(result.values())),
        "with_existing_asr": len(paired), "lyrics_found_and_existing_asr": len(found & paired),
    }


def run_probes(
    db: sqlite3.Connection,
    snapshot: str,
    info: dict,
    paired: set[str],
    seconds: int,
) -> str:
    library = info["library"]
    saved = outcomes(db, snapshot, library)
    pending = sorted(
        (row for row in info["items"] if row["id"] not in saved),
        key=lambda row: (row["id"] not in paired, not bool(row["artist"])),
    )
    deadline = time.monotonic() + seconds
    checkpoint = db.execute("SELECT value FROM options WHERE name=?", (CONTINUE_AFTER,)).fetchone()
    if checkpoint and float(checkpoint[0]) > time.time():
        print(json.dumps({"checkpoint": "retry_after", "resume_at": checkpoint[0]}), flush=True)
        return "rate_wait"

    surveyed = len(saved)
    next_request = time.monotonic()
    transient = 0
    print(json.dumps({"start": timestamp(), "checked": surveyed, "total": info["total"]}), flush=True)
    for item in pending:
        if time.monotonic() >= deadline:
            return "checkpoint"
        title, artist = item["title"].strip(), item["artist"].strip()
        if not title or not artist:
            outcome, reference = "missing_title_or_artist", None
        else:
            time.sleep(max(0.0, next_request - time.monotonic()))
            next_request = time.monotonic() + 0.9
            try:
                outcome, reference = probe(title, artist)
            except HTTPError as error:
                error.close()
                if error.code in {429, 503}:
                    retry_at = retry_after(error.headers.get("Retry-After"))
                    resume = retry_at + random.uniform(0, max(1.0, retry_at - time.time()) * 0.2)
                    with db:
                        db.execute("INSERT OR REPLACE INTO options VALUES (?,?)", (CONTINUE_AFTER, str(resume)))
                    print(json.dumps({"checkpoint": error.code, "resume_at": resume}), flush=True)
                    return "rate_wait"
                transient += 1
                print(json.dumps({"work_id": item["id"], "http": error.code}), file=sys.stderr, flush=True)
                if transient >= 3:
                    return "network_checkpoint"
                continue
            except (URLError, TimeoutError, ValueError) as error:
                transient += 1
                print(json.dumps({"work_id": item["id"], "error": type(error).__name__}), file=sys.stderr, flush=True)
                if transient >= 3:
                    return "network_checkpoint"
                continue
        transient = 0
        with db:
            db.execute(
                "INSERT INTO probes VALUES (?,?,?,?,?,?)",
                (snapshot, library, item["id"], outcome, reference, timestamp()),
            )
        surveyed += 1
        if surveyed % 25 == 0:
            print(json.dumps({"checkpoint": timestamp(), "checked": surveyed, "total": info["total"]}), flush=True)
    return "complete" if surveyed == info["total"] else "network_checkpoint"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", type=Path, required=True)
    parser.add_argument("--library", default="culua")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--asr-evidence", type=Path)
    parser.add_argument("--seconds", type=int, default=600)
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.seconds < 1:
            raise ValueError("seconds must be positive")
        snapshot, info = load_inventory(args.inventory, args.library)
        paired = evidence_ids(args.asr_evidence, args.inventory, args.library, info)
        location = args.db.resolve().as_uri() + "?mode=ro" if args.report_only else args.db
        with closing(sqlite3.connect(location, uri=args.report_only)) as db:
            if args.report_only:
                status = "report"
            else:
                db.executescript(SCHEMA)
                status = run_probes(db, snapshot, info, paired, args.seconds)
            data = report(db, snapshot, info, paired)
        print(json.dumps({"terminal": timestamp(), "state": status, **data}), flush=True)
        return 0 if status != "network_checkpoint" else 2
    except (OSError, KeyError, TypeError, ValueError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
