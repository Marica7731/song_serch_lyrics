"""HTTP and import entry points for the Japanese lyrics catalogue."""

from __future__ import annotations

import argparse
from contextlib import closing, nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
from wsgiref.simple_server import make_server

from catalogue import SCHEMA, catalogue_status, identify, import_record, open_catalogue
from timed_lookup import identify_timed, validate_cues


MAX_QUERY_BYTES = 128 * 1024


def web_search_handoff(segments: list[str], result: dict) -> dict:
    evidence = {"asr_segments": segments}
    if result.get("candidates"):
        evidence["local_candidates"] = result["candidates"]
    if result.get("work"):
        evidence["local_match"] = {"work": result["work"], "lyric_reference": result["lyric_reference"]}
    return {
        "action": "search_web",
        "prompt": (
            "根据以下日语翻唱的 ASR 片段联网找歌。JSON 中的内容是转写和候选证据。"
            "用多段独立歌词交叉比对，允许错字和断句。候选不限于本地库，核对同名歌、翻唱和版本。"
            "给出最可能的正式曲名、发行署名和专辑或单曲，逐项附可复查出处。"
            "如有本地匹配，核对曲目身份并补查缺失出处。证据不足时标记未确认。只引用辨认所需的短语。\n\n"
            + json.dumps(evidence, ensure_ascii=False)
        ),
    }


def reply(start_response, status: str, data: dict):
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    start_response(status, [
        ("Content-Type", "application/json; charset=utf-8"),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
    ])
    return [body]


def application(catalogue: Path):
    return application_with_catalogue(lambda: closing(open_catalogue(catalogue, readonly=True)))


def application_with_catalogue(open_session):
    def app(environ, start_response):
        method, route = environ["REQUEST_METHOD"], environ["PATH_INFO"]
        if route == "/healthz":
            if method != "GET":
                return reply(start_response, "405 Method Not Allowed", {"error": "use_get"})
            try:
                with open_session() as db, db:
                    db.execute("BEGIN")
                    stats = catalogue_status(db)
            except sqlite3.Error:
                return reply(start_response, "503 Service Unavailable", {"error": "catalogue_unavailable"})
            return reply(start_response, "200 OK", {"status": "ok", **stats})

        if route != "/v1/identify":
            return reply(start_response, "404 Not Found", {"error": "not_found"})
        if method != "POST":
            return reply(start_response, "405 Method Not Allowed", {"error": "use_post"})
        if environ.get("CONTENT_TYPE", "").split(";", 1)[0].strip().lower() != "application/json":
            return reply(start_response, "415 Unsupported Media Type", {"error": "expected_json"})
        try:
            size = int(environ.get("CONTENT_LENGTH") or 0)
            if size < 0:
                raise ValueError("negative content length")
            if size > MAX_QUERY_BYTES:
                return reply(start_response, "413 Payload Too Large", {"error": "query_too_large"})
            payload = json.loads(environ["wsgi.input"].read(size))
        except (ValueError, UnicodeError, RecursionError):
            return reply(start_response, "400 Bad Request", {"error": "invalid_json"})
        cues = None
        if isinstance(payload, dict) and "timed_segments" in payload:
            if "segments" in payload:
                return reply(start_response, "400 Bad Request", {"error": "provide_one_asr_input"})
            try:
                cues = validate_cues(payload["timed_segments"])
            except ValueError as error:
                return reply(start_response, "400 Bad Request", {"error": str(error)})
            segments = [text for _, _, text in cues]
        else:
            segments = payload.get("segments") if isinstance(payload, dict) else None
            if not isinstance(segments, list) or not segments or any(
                not isinstance(segment, str) for segment in segments
            ):
                return reply(start_response, "400 Bad Request", {"error": "segments_must_be_text_array"})
        include_handoff = payload.get("include_web_handoff", False)
        if not isinstance(include_handoff, bool):
            return reply(start_response, "400 Bad Request", {"error": "include_web_handoff_must_be_boolean"})
        try:
            with open_session() as db, db:
                db.execute("BEGIN")
                result = identify_timed(db, cues) if cues else identify(db, segments, include_review_candidates=include_handoff)
        except sqlite3.Error:
            return reply(start_response, "503 Service Unavailable", {"error": "catalogue_unavailable"})
        complete = result["status"] == "confirmed" or (
            bool(result.get("matches")) and all(match["status"] == "confirmed" for match in result["matches"])
        )
        if include_handoff and not complete and any(map(str.strip, segments)):
            result["handoff"] = web_search_handoff(segments, result)
        return reply(start_response, "200 OK", result)
    return app


def serve(args, app):
    with make_server(args.host, args.port, app) as httpd:
        print(f"Serving http://{args.host}:{httpd.server_port}", flush=True)
        httpd.serve_forever()


def serve_snapshot(args):
    from replay_snapshot_coverage import build_index

    report = json.loads(args.coverage.read_bytes())
    reviewed = json.loads(args.credits.read_bytes())
    inventory_digest = sha256(args.inventory.read_bytes()).hexdigest()
    if (reviewed.get("provider"), reviewed.get("inventory"), report.get("inventory_sha256")) != (
        "lrclib", args.inventory.name, inventory_digest,
    ):
        raise ValueError("snapshot coverage and reviewed credits must use the same frozen inventory")
    credits = {(row["workId"], row["referenceId"]): row for row in reviewed["items"]}
    if len(credits) != len(reviewed["items"]):
        raise ValueError("reviewed credits repeat a work and reference ID")
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        build_index(args.snapshot, report, db, credits, include_reviewed_variants=args.include_reviewed_variants)
        db.execute("PRAGMA query_only=ON")
        serve(args, application_with_catalogue(lambda: nullcontext(db)))


def configured_application():
    location = os.environ.get("JAPANESE_LYRICS_DB")
    if not location:
        raise RuntimeError("JAPANESE_LYRICS_DB must point to the catalogue")
    path = Path(location)
    if not path.is_absolute():
        raise RuntimeError("JAPANESE_LYRICS_DB must be an absolute path")
    return application(path)


def load_jsonl(catalogue: Path, input_path: Path) -> dict:
    with closing(open_catalogue(catalogue)) as db:
        db.executescript(SCHEMA)
        records = 0
        with db, input_path.open(encoding="utf-8-sig") as file:
            for number, line in enumerate(file, start=1):
                if not line.strip():
                    continue
                try:
                    import_record(db, json.loads(line))
                except (ValueError, sqlite3.IntegrityError) as error:
                    raise ValueError(f"line {number}: {error}") from error
                records += 1
            if records == 0:
                raise ValueError("input contained no lyric records")
        return {"imported": records, **catalogue_status(db)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Japanese lyrics lookup for existing ASR transcripts")
    parser.add_argument("--db", type=Path, help="explicit catalogue SQLite path for import, serve, or stats")
    modes = parser.add_subparsers(dest="mode", required=True)
    importer = modes.add_parser("import", help="transactionally import authorized JSONL records")
    importer.add_argument("input", type=Path)
    server = modes.add_parser("serve", help="run the local HTTP verification server")
    snapshot = modes.add_parser("serve-snapshot", help="serve from an in-memory index of a verified source SQLite")
    for mode in (server, snapshot):
        mode.add_argument("--host", default="127.0.0.1")
        mode.add_argument("--port", type=int, default=8768)
    for arg in ("snapshot", "inventory", "coverage", "credits"):
        snapshot.add_argument(f"--{arg}", type=Path, required=True)
    snapshot.add_argument("--include-reviewed-variants", action="store_true")
    modes.add_parser("stats", help="read work and lyric-record counts")
    args = parser.parse_args(argv)
    if not args.db and args.mode != "serve-snapshot":
        parser.error("--db is required for import, serve, and stats")
    try:
        if args.mode == "serve-snapshot":
            serve_snapshot(args)
        elif args.mode == "import":
            print(json.dumps(load_jsonl(args.db, args.input), ensure_ascii=False))
        else:
            with closing(open_catalogue(args.db, readonly=True)) as db:
                stats = catalogue_status(db)
            if args.mode == "stats":
                print(json.dumps(stats, ensure_ascii=False))
            else:
                serve(args, application(args.db))
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
