"""HTTP and import entry points for the Japanese lyrics catalogue."""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
from wsgiref.simple_server import make_server

from catalogue import SCHEMA, catalogue_status, identify, import_record, open_catalogue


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
    def app(environ, start_response):
        method, route = environ["REQUEST_METHOD"], environ["PATH_INFO"]
        if route == "/healthz":
            if method != "GET":
                return reply(start_response, "405 Method Not Allowed", {"error": "use_get"})
            try:
                with closing(open_catalogue(catalogue, readonly=True)) as db, db:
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
        segments = payload.get("segments") if isinstance(payload, dict) else None
        if not isinstance(segments, list) or not segments or any(
            not isinstance(segment, str) for segment in segments
        ):
            return reply(start_response, "400 Bad Request", {"error": "segments_must_be_text_array"})
        include_handoff = payload.get("include_web_handoff", False)
        if not isinstance(include_handoff, bool):
            return reply(start_response, "400 Bad Request", {"error": "include_web_handoff_must_be_boolean"})
        try:
            with closing(open_catalogue(catalogue, readonly=True)) as db, db:
                db.execute("BEGIN")
                result = identify(db, segments, include_review_candidates=include_handoff)
        except sqlite3.Error:
            return reply(start_response, "503 Service Unavailable", {"error": "catalogue_unavailable"})
        if include_handoff and result["status"] != "confirmed" and any(map(str.strip, segments)):
            result["handoff"] = web_search_handoff(segments, result)
        return reply(start_response, "200 OK", result)
    return app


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
    parser.add_argument("--db", required=True, type=Path, help="explicit catalogue SQLite path")
    modes = parser.add_subparsers(dest="mode", required=True)
    importer = modes.add_parser("import", help="transactionally import authorized JSONL records")
    importer.add_argument("input", type=Path)
    server = modes.add_parser("serve", help="run the local HTTP verification server")
    server.add_argument("--host", default="127.0.0.1")
    server.add_argument("--port", type=int, default=8768)
    modes.add_parser("stats", help="read work and lyric-record counts")
    args = parser.parse_args(argv)
    try:
        if args.mode == "import":
            print(json.dumps(load_jsonl(args.db, args.input), ensure_ascii=False))
        else:
            with closing(open_catalogue(args.db, readonly=True)) as db:
                stats = catalogue_status(db)
            if args.mode == "stats":
                print(json.dumps(stats, ensure_ascii=False))
            else:
                with make_server(args.host, args.port, application(args.db)) as httpd:
                    print(f"Serving http://{args.host}:{httpd.server_port}", flush=True)
                    httpd.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
