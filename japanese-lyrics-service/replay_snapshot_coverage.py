"""Replay archived ASR against the database-derived lyrics, with no persistent test index."""

from collections import Counter, defaultdict
from contextlib import closing
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
import time

from catalogue import SCHEMA, grams, import_record, lyric_postings, normalized, shards, url_field
from evaluate import evaluate
from replay_archive import load_archive
from snapshot_audit import KANA, LRC_TAG, uri


def reference_selection(report, credits=None):
    credit_aliases = {}
    for entry in (credits or {}).values():
        if not entry.get("sameArtistAlias"):
            continue
        if not (entry.get("creditSource") and entry.get("releaseSource")):
            raise ValueError("artist equivalence requires a credit and release source")
        title = normalized(entry["title"])
        key = normalized(entry.get("referenceTitle") or entry["title"]), normalized(entry["referenceArtist"])
        canonical = title, normalized(entry["artist"])
        if key in credit_aliases and credit_aliases[key] != canonical:
            raise ValueError("conflicting approved artist alias")
        credit_aliases[key] = canonical
    works, by_track, by_identity, linked = {}, {}, {}, {}
    annotations = []
    for library in sorted(report["libraries"], key=lambda row: row["library"] != "culua"):
        for item in library["items"]:
            if item["outcome"] != "japanese_lyric_found":
                continue
            identity = normalized(item["title"]), normalized(item["artist"])
            track = item["track_id"]
            catalogue_id = item["id"] if library["library"] == "culua" else "daily-song-list/" + item["id"]
            if item.get("match") == "catalogue_annotation":
                annotations.append((catalogue_id, identity, track, item["annotation_basis"]))
                continue
            canonical = credit_aliases.get(identity, identity)
            work_id = by_track.get(track) or by_identity.get(canonical) or catalogue_id
            by_track[track] = work_id
            by_identity[canonical] = work_id
            works.setdefault(work_id, item)
            linked[catalogue_id, track] = work_id, identity
    for catalogue_id, identity, track, basis in annotations:
        source_id = basis["id"] if basis["library"] == "culua" else "daily-song-list/" + basis["id"]
        source = linked.get((source_id, track))
        source_identity = normalized(basis["title"]) if "title" in basis else identity[0]
        if source is None or source[1] != (source_identity, normalized(basis["artist"])):
            raise ValueError(f"catalogue annotation lacks its verified source: {catalogue_id}")
        linked[catalogue_id, track] = source[0], identity
    return works, linked


def chosen_references(report, credits=None):
    works, _ = reference_selection(report, credits)
    return works


def verified_work_credits(works, linked, credits):
    selected = {}
    for (catalogue_id, track), entry in (credits or {}).items():
        alias = linked.get((catalogue_id, track))
        if alias is None:
            continue
        work_id, expected = alias
        if expected != (normalized(entry["title"]), normalized(entry["artist"])):
            raise ValueError(f"verified credits disagree with catalogue work {catalogue_id}")
        if track != works[work_id]["track_id"]:
            continue
        priority = (entry.get("verification") != "official_artist_alias_and_exact_title",
                    catalogue_id == work_id, bool(entry.get("release") and entry.get("releaseSource")))
        previous = selected.get(work_id)
        if previous is None or priority > previous[0]:
            selected[work_id] = priority, entry
    return {work_id: entry for work_id, (_, entry) in selected.items()}


def covered_identities(linked, credits=None):
    identities = defaultdict(set)
    for work_id, identity in linked.values():
        identities[identity].add(work_id)
    for key, entry in (credits or {}).items():
        if key not in linked or not entry.get("archiveArtistAliases"):
            continue
        work_id, identity = linked[key]
        if identity != (normalized(entry["title"]), normalized(entry["artist"])):
            raise ValueError("archive artist alias belongs to a different work")
        for alias in entry["archiveArtistAliases"]:
            url_field(alias, "source")
            variant = normalized(alias["artist"])
            if not variant:
                raise ValueError("archive artist alias is empty")
            identities[identity[0], variant].add(work_id)
    return identities


def distinct_same_work_lyrics(primary, alternate, *, verified_edition=False):
    first, second = (normalized(text) for text in (primary, alternate))
    if first == second:
        return len(first) >= 103 and lyric_postings(primary) != lyric_postings(alternate)
    left, right = sorted((grams(first), grams(second)), key=len)
    shared = len(left & right)
    if len(left) < 100:
        return False
    if verified_edition and shared >= .90 * len(left):
        return True
    return shared >= .85 * len(left | right) or (shared >= .95 * len(left) and len(left) >= .8 * len(right))


def reviewed_alternates(report, works, linked):
    canonical_tracks = {item["track_id"] for item in works.values()}
    claims = defaultdict(dict)
    for library in report["libraries"]:
        for item in library["items"]:
            basis = item.get("annotation_basis", {})
            proof = basis.get("verified_variant", {})
            previous = proof.get("track_id") or basis.get("previous_track_id")
            if not previous or previous in canonical_tracks:
                continue
            url_field(basis, "creditSource")
            url_field(basis, "releaseSource")
            if proof:
                url_field(proof, "lyricSource")
            catalogue_id = item["id"] if library["library"] == "culua" else f"{library['library']}/{item['id']}"
            work, _ = linked[catalogue_id, item["track_id"]]
            digest = proof.get("local_lyric_sha256")
            existing = claims[previous].get(work)
            if existing and digest and existing != digest:
                raise ValueError(f"competing lyric attestations for track {previous}")
            claims[previous][work] = digest or existing
    return {track: next(iter(owners.items())) for track, owners in claims.items() if len(owners) == 1}


def add_reviewed_alternates(source, target, variants):
    for part in shards(sorted(variants)):
        placeholders = ",".join("?" for _ in part)
        rows = source.execute(f"""
            SELECT tracks.id, plain_lyrics, synced_lyrics
            FROM tracks JOIN lyrics ON lyrics.id=tracks.last_lyrics_id
            WHERE tracks.id IN ({placeholders})
            ORDER BY tracks.id
        """, part)
        for track, plain, synced in rows:
            body = plain if KANA.search(plain or "") else LRC_TAG.sub("", synced or "")
            if not KANA.search(body):
                continue
            work_id, verified_digest = variants[track]
            if verified_digest and sha256(normalized(body).encode()).hexdigest() != verified_digest:
                raise ValueError(f"lyric variant differs from its reviewed digest: {track}")
            primary = target.execute(
                "SELECT lyrics.body, works.title FROM lyrics JOIN works ON works.id = lyrics.work_id "
                "WHERE work_id=? ORDER BY lyrics.id LIMIT 1", (work_id,),
            ).fetchone()
            if distinct_same_work_lyrics(primary["body"], body, verified_edition=bool(verified_digest)):
                import_record(target, {
                    "language": "ja", "provider": "lrclib", "source_id": str(track),
                    "source_url": f"https://lrclib.net/api/get/{track}", "lyrics": body,
                    "work": {"id": work_id, "title": primary["title"]},
                })


def build_index(snapshot, report, target, credits=None, *, include_reviewed_variants=False):
    works, linked = reference_selection(report, credits)
    official_by_work = verified_work_credits(works, linked, credits)
    if not works:
        raise ValueError("coverage report has no verified lyrics")
    source_info = snapshot.stat()
    if (source_info.st_size, source_info.st_mtime_ns) != (report["snapshot_bytes"], report["snapshot_mtime_ns"]):
        raise ValueError("coverage report and current source SQLite do not match")
    refs_by_lyric = {item["lyric_id"]: (work_id, item) for work_id, item in works.items()}
    if len(refs_by_lyric) != len(works):
        raise ValueError("one lyric reference resolved to multiple work identities")
    imported = set()
    with closing(sqlite3.connect(uri(snapshot), uri=True)) as source:
        for part in shards(sorted(refs_by_lyric)):
            placeholders = ",".join("?" for _ in part)
            rows = source.execute(
                f"SELECT id,plain_lyrics,synced_lyrics,lyricsfile FROM lyrics WHERE id IN ({placeholders}) ORDER BY id", part
            )
            with target:
                for lyric_id, plain, synced, yaml_text in rows:
                    work_id, item = refs_by_lyric[lyric_id]
                    field = item["lyrics_format"]
                    if field == "plain":
                        body = plain
                    elif field == "synced":
                        body = synced
                    elif field == "yaml":
                        import yaml

                        parsed = yaml.safe_load(yaml_text)
                        if not isinstance(parsed, dict):
                            raise ValueError(f"invalid YAML for lyric {lyric_id}")
                        body = "\n".join(value for value in (parsed.get("plain"), parsed.get("synced"), parsed.get("lyrics"))
                                         if isinstance(value, str))
                        body += "\n" + "\n".join(
                            line["text"] for line in parsed.get("lines", [])
                            if isinstance(line, dict) and isinstance(line.get("text"), str)
                        )
                    else:
                        raise ValueError(f"unknown lyrics format: {field}")
                    if not isinstance(body, str) or not body.strip():
                        raise ValueError(f"verified lyric record {lyric_id} has no usable text")
                    link = f"https://lrclib.net/api/get/{item['track_id']}"
                    work = {"id": work_id, "title": item["title"], "artist": item["artist"]}
                    official = official_by_work.get(work_id)
                    if official and official.get("verification") == "official_artist_alias_and_exact_title":
                        work["artist"] = official.get("officialArtist") or official["artist"]
                        work["sources"] = {"artist": official["artistAliasSource"]}
                    elif official:
                        credit_source = official.get("creditSource") or official["releaseSource"]
                        work["sources"] = {"title": credit_source, "artist": credit_source}
                        work["title"] = official.get("officialTitle") or official["title"]
                        work["artist"] = official.get("officialArtist") or official["artist"]
                        if official.get("release") and official.get("releaseSource"):
                            work["release"] = official["release"]
                            work["sources"]["release"] = official["releaseSource"]
                    import_record(target, {
                        "language": "ja", "provider": "lrclib", "source_id": str(item["track_id"]),
                        "source_url": link, "lyrics": body, "work": work,
                    })
                    imported.add(work_id)
        if imported != works.keys():
            raise ValueError("coverage report references missing lyrics")
        if include_reviewed_variants:
            with target:
                add_reviewed_alternates(source, target, reviewed_alternates(report, works, linked))
    return imported


def run(snapshot, report_path, evidence, run_root, songlists, credit_path=None, *, include_review_candidates=False,
        published_evidence=None, prompts=None, include_reviewed_variants=False):
    report = json.loads(report_path.read_bytes())
    manifest = json.loads(evidence.read_bytes())
    inventory_file = evidence.with_name(manifest["inventory"])
    credits = {}
    if credit_path:
        reviewed = json.loads(credit_path.read_bytes())
        if reviewed.get("inventory") != inventory_file.name or reviewed.get("provider") != "lrclib":
            raise ValueError("official credit review belongs to another inventory")
        credits = {(entry["workId"], entry["referenceId"]): entry for entry in reviewed["items"]}
    if sha256(inventory_file.read_bytes()).hexdigest() != report["inventory_sha256"]:
        raise ValueError("ASR evidence and lyrics report refer to different song inventories")
    if published_evidence:
        from audit_published_asr import load_published_cases

        published = json.loads(published_evidence.read_bytes())
        if (published.get("schema") != 1 or published.get("inventorySha256") != report["inventory_sha256"]
                or published.get("previousSha256") != sha256(evidence.read_bytes()).hexdigest()):
            raise ValueError("published ASR evidence refers to a different inventory or baseline")
        cases = load_published_cases(published, prompts)
        readiness = {key: val for key, val in published.items() if key != "cases"}
        readiness["input"] = "published_prompt_transcripts"
    else:
        cases, readiness = load_archive(evidence, run_root, songlists)
    if not cases:
        raise ValueError("no archived ASR cases to replay")
    _, linked = reference_selection(report, credits)
    index_ids = {catalogue_id: work_id for (catalogue_id, _), (work_id, _) in linked.items()
                 if not catalogue_id.startswith("daily-song-list/")}
    for case in cases:
        expected = case["expected"]
        case["catalogue_work"] = expected["id"]
        expected["id"] = index_ids.get(expected["id"], expected["id"])
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        imported = build_index(snapshot, report, db, credits, include_reviewed_variants=include_reviewed_variants)
        lyric_record_count = db.execute("SELECT count(*) FROM lyrics").fetchone()[0]
        official_titles_and_artists, official_complete = db.execute("""
            SELECT count(CASE WHEN title_url IS NOT NULL AND artist_url IS NOT NULL THEN 1 END),
                   count(CASE WHEN title_url IS NOT NULL AND artist_url IS NOT NULL AND release_url IS NOT NULL THEN 1 END)
            FROM works
        """).fetchone()
        start = time.monotonic()
        print(json.dumps({"start": "replay", "indexed_works": len(imported), "events": len(cases)}), flush=True)
        totals = Counter()
        review_totals = Counter()
        present_totals = Counter()
        missing_totals = Counter()
        recorded = []
        for batch in shards(cases, 50):
            result = evaluate(db, batch, include_review_candidates=include_review_candidates)
            totals.update(result["summary"])
            for case, observed in zip(batch, result["cases"], strict=True):
                present = case["expected"]["id"] in imported
                if include_review_candidates and observed["status"] == "needs_review":
                    candidates = observed["review_candidates"]
                    expected = case["expected"]["id"]
                    review_totals["needs_review"] += 1
                    review_totals["with_candidates"] += bool(candidates)
                    review_totals["expected_in_candidates"] += expected in candidates
                    review_totals["expected_first_candidate"] += bool(candidates and candidates[0] == expected)
                segment_count = len({value for value in map(normalized, case["segments"]) if len(value) >= 7})
                stats = present_totals if present else missing_totals
                stats["events"] += 1
                stats["correct_work"] += observed["correct_work"]
                stats["rejected"] += observed["status"] == "needs_review"
                stats["wrong_work"] += observed["status"] != "needs_review" and not observed["correct_work"]
                stats["fewer_than_four_segments"] += segment_count < 4
                recorded.append(observed | {"expected_work": case["catalogue_work"],
                                            "expected_index_work": case["expected"]["id"],
                                            "reference_present": present, "asr_segments_length_7": segment_count})
            if len(recorded) % 500 == 0:
                print(json.dumps({"checkpoint": len(recorded), "events": len(cases),
                                  "elapsed_seconds": round(time.monotonic() - start)}), flush=True)
    return {"archive": readiness, "indexed_works": len(imported), "indexed_lyric_records": lyric_record_count,
            "official_title_artist_works": official_titles_and_artists,
            "official_complete_works": official_complete, "summary": totals,
            "reference_present": present_totals, "reference_absent": missing_totals, "cases": recorded,
            **({"review_candidates": review_totals} if include_review_candidates else {})}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--coverage", required=True, type=Path)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--run-root", required=True, type=Path)
    parser.add_argument("--songlists", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--credits", type=Path)
    parser.add_argument("--published-evidence", type=Path)
    parser.add_argument("--prompts", type=Path)
    parser.add_argument("--include-review-candidates", action="store_true")
    parser.add_argument("--include-reviewed-variants", action="store_true")
    args = parser.parse_args()
    if bool(args.published_evidence) != bool(args.prompts):
        parser.error("published prompt replay requires --published-evidence and --prompts")
    try:
        result = run(args.snapshot, args.coverage, args.evidence, args.run_root, args.songlists, args.credits,
                     include_review_candidates=args.include_review_candidates,
                     published_evidence=args.published_evidence, prompts=args.prompts,
                     include_reviewed_variants=args.include_reviewed_variants)
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, ensure_ascii=True, separators=(",", ":"))
            stream.write("\n")
        print(json.dumps({"complete": "snapshot_archive_replay", **{k: v for k, v in result.items() if k != "cases"}}), flush=True)
        return 0
    except (OSError, KeyError, ValueError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
