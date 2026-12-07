"""Evaluate ASR queries against frozen songlist answers."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

from catalogue import SCHEMA, identify, import_record, normalized, open_catalogue, text_field


def evaluate(db: sqlite3.Connection, cases: list[dict], *, include_review_candidates: bool = False) -> dict:
    if not isinstance(cases, list) or not cases:
        raise ValueError("cases must be a nonempty array")
    seen = set()
    details = []
    for case in cases:
        if not isinstance(case, dict) or "expected" not in case:
            raise ValueError("each case requires an explicit expected answer")
        case_id = text_field(case, "id")
        if case_id in seen:
            raise ValueError(f"duplicate case ID {case_id}")
        seen.add(case_id)
        segments = case.get("segments")
        if not isinstance(segments, list) or not segments or any(not isinstance(seg, str) for seg in segments):
            raise ValueError(f"{case_id}: segments must be a nonempty array of text")
        expected = case["expected"]
        if expected is not None and not isinstance(expected, dict):
            raise ValueError(f"{case_id}: expected must be a work or null")
        if expected is not None:
            for field in ("id", "title", "artist"):
                text_field(expected, field)
            text_field(expected, "release", required=False)
        response = identify(db, segments, include_review_candidates=include_review_candidates)
        work = response.get("work", {})
        absent = expected is None
        same_work = not absent and work.get("id") == expected["id"]
        same_credits = same_work and all(
            work.get(field) and normalized(work[field]) == normalized(expected[field])
            for field in ("title", "artist")
        )
        release_known = not absent and bool(expected.get("release"))
        complete = bool(
            same_credits and release_known and response["status"] == "confirmed"
            and normalized(work.get("release") or "") == normalized(expected["release"])
        )
        if include_review_candidates and response["status"] == "needs_review":
            review_ids = [candidate["work_id"] for candidate in response.get("candidates", [])]
        else:
            review_ids = []
        details.append({
            "id": case_id, "status": response["status"], "observed_work": work.get("id"),
            "absent_case": absent, "correct_work": same_work, "correct_title_artist": bool(same_credits),
            "expected_release_known": release_known, "correct_complete": complete,
            **({"review_candidates": review_ids} if include_review_candidates else {}),
        })
    songs = [row for row in details if not row["absent_case"]]
    absent = [row for row in details if row["absent_case"]]
    summary = {
        "song_cases": len(songs),
        "correct_work": sum(row["correct_work"] for row in songs),
        "correct_title_artist": sum(row["correct_title_artist"] for row in songs),
        "expected_release_known": sum(row["expected_release_known"] for row in songs),
        "correct_complete": sum(row["correct_complete"] for row in songs),
        "rejected_song_cases": sum(row["status"] == "needs_review" for row in songs),
        "absent_cases": len(absent),
        "false_accepts_when_absent": sum(row["status"] != "needs_review" for row in absent),
    }
    return {"summary": summary, "cases": details}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path)
    args = parser.parse_args()
    try:
        bundle = json.loads(sys.stdin.buffer.read())
        if not isinstance(bundle, dict):
            raise ValueError("input must be a JSON object")
        if args.db:
            with closing(open_catalogue(args.db, readonly=True)) as db, db:
                db.execute("BEGIN")
                result = evaluate(db, bundle.get("cases"))
        else:
            records = bundle.get("references")
            if not isinstance(records, list) or not records:
                raise ValueError("in-memory evaluation requires a nonempty references array")
            with closing(sqlite3.connect(":memory:")) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys = ON")
                db.executescript(SCHEMA)
                with db:
                    for record in records:
                        import_record(db, record)
                result = evaluate(db, bundle.get("cases"))
        print(json.dumps(result, ensure_ascii=True))
        return 0
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
