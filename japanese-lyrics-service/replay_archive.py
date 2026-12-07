"""Replay existing Japanese SRT against an independent catalogue."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import sys

from catalogue import open_catalogue, text_field
from evaluate import evaluate


STAMP = r"\d{2,}:\d{2}:\d{2}[,.]\d{3}"
TIMING = re.compile(rf"^(?P<start>{STAMP})\s+-->\s+(?P<end>{STAMP})(?:\s.*)?$")
KANA = re.compile(r"[ぁ-ゖァ-ヺ]")


def srt_time(value):
    hour, minute, second = value.replace(",", ".").split(":")
    return int(hour) * 3600 + int(minute) * 60 + float(second)


def timed_srt_segments(path: Path):
    blocks = re.split(r"\n\s*\n", path.read_text(encoding="utf-8-sig").strip())
    segments = []
    for block in blocks:
        lines = block.splitlines()
        for index, line in enumerate(lines):
            if timing := TIMING.fullmatch(line.strip()):
                cue = " ".join(x.strip() for x in lines[index + 1:] if x.strip())
                if KANA.search(cue):
                    segments.append({"start": srt_time(timing["start"]), "end": srt_time(timing["end"]), "text": cue})
                break
    return segments


def srt_segments(path: Path) -> list[str]:
    return [cue["text"] for cue in timed_srt_segments(path)]


def load_archive(manifest: Path, run_root: Path, songlists: Path) -> tuple[list[dict], dict]:
    source = json.loads(manifest.read_bytes())
    if source.get("schema") != 1 or source.get("source") != "culua":
        raise ValueError("unsupported archive evidence manifest")
    run_root = run_root.resolve(strict=True)
    songlists = songlists.resolve(strict=True)

    cases = []
    seen = set()
    work_ids = set()
    eligible_work_ids = set()
    omitted = Counter()
    for entry in source["entries"]:
        work_id = text_field(entry, "libraryId")
        if work_id in work_ids:
            raise ValueError(f"repeated catalogue ID: {work_id}")
        work_ids.add(work_id)
        for evidence in entry["evidence"]:
            run = text_field(evidence, "run")
            event = text_field(evidence, "event")
            key = (run, event)
            if key in seen:
                raise ValueError(f"reused archive event: {run}/{event}")
            seen.add(key)
            run_dir = (run_root / run).resolve()
            srt = (run_dir / text_field(evidence, "evidence")).resolve()
            songlist = (songlists / text_field(evidence, "archive")).resolve()
            if (run_dir.parent != run_root or not srt.is_relative_to(run_dir)
                    or srt.suffix.lower() != ".srt" or not songlist.is_relative_to(songlists)):
                raise ValueError(f"invalid archive path: {run}/{event}")
            if not songlist.is_file():
                omitted["songlist_unavailable"] += 1
                continue
            try:
                segments = srt_segments(srt)
            except OSError:
                omitted["srt_unavailable"] += 1
                continue
            except UnicodeError:
                omitted["srt_unreadable"] += 1
                continue
            if not segments:
                omitted["srt_without_japanese_cues"] += 1
                continue
            eligible_work_ids.add(work_id)
            cases.append({"id": f"{run}/{event}", "segments": segments, "expected": {
                "id": work_id, "title": text_field(evidence, "title"), "artist": text_field(evidence, "artist"),
            }})
    if len(work_ids) != source["titleArtistMatched"]:
        raise ValueError("linked catalogue ID count differs from the evidence manifest")
    return cases, {
        "inventory": source["inventory"], "inventory_works": source["total"],
        "linked_works": len(work_ids), "linked_events": len(seen),
        "replayable_works": len(eligible_work_ids), "replayable_events": len(cases),
        "ambiguous_catalogue_ids": len(set(source["ambiguousCatalogueIds"])),
        "excluded_events": dict(omitted),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--run-root", type=Path, required=True)
    parser.add_argument("--songlists", type=Path, required=True)
    parser.add_argument("--db", type=Path)
    args = parser.parse_args()
    try:
        cases, readiness = load_archive(args.evidence, args.run_root, args.songlists)
        result = {"archive": readiness}
        if args.db:
            with closing(open_catalogue(args.db, readonly=True)) as db, db:
                db.execute("BEGIN")
                result["replay"] = evaluate(db, cases)
        print(json.dumps(result, ensure_ascii=True))
        return 0
    except (OSError, KeyError, TypeError, ValueError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
