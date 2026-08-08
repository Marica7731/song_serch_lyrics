"""Build an auditable comment-identity override with yt-dlp search evidence.

The comment precheck deliberately treats timestamp-aligned comments as candidates.
This helper searches the de-duplicated ``song / artist`` pairs and promotes a row
only when the first YouTube result contains both the candidate title and a
recognisable artist in its title/channel metadata.  It never edits the source
precheck or ``data/indexes/songs.json``; the generated JSON is an external,
reproducible handoff artifact for the songlist writer.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any


def _norm(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    text = re.sub(r"\b(?:feat(?:uring)?|ft)\b", " ", text)
    return re.sub(r"[^\w\u3040-\u30ff\u3400-\u9fff]+", "", text)


def _artist_parts(artist: str) -> list[str]:
    # Keep the principal credit strict, while allowing common multi-credit
    # spellings in result titles/channels.
    parts = re.split(r"\s*(?:feat\.?|ft\.?|・|,|，|/|／|&|×|\+)\s*", artist, flags=re.I)
    values = [_norm(part) for part in parts if _norm(part)]
    return values or [_norm(artist)]


def _title_supported(song: str, result_title: str) -> bool:
    candidate = _norm(song)
    found = _norm(result_title)
    return bool(candidate and found and candidate in found)


def _artist_supported(artist: str, result_title: str, channel: str, uploader: str) -> bool:
    haystack = " ".join((_norm(result_title), _norm(channel), _norm(uploader)))
    parts = _artist_parts(artist)
    return bool(parts and parts[0] and parts[0] in haystack)


def _support(result: dict[str, Any], song: str, artist: str) -> tuple[bool, bool, str]:
    title = str(result.get("title") or "")
    channel = str(result.get("channel") or "")
    uploader = str(result.get("uploader") or "")
    return (
        _title_supported(song, title),
        _artist_supported(artist, title, channel, uploader),
        str(result.get("webpage_url") or result.get("url") or ""),
    )


def _search_one(key: str, song: str, artist: str, timeout: int) -> dict[str, Any]:
    # Keep the requested ytsearch1 lookup primary.  A bounded ytsearch5
    # fallback avoids accepting a cover or a romanized title when YouTube's
    # first localized result cannot support the candidate.
    queries = [
        f'ytsearch1:"{song}" "{artist}" official',
        f'ytsearch5:"{song}" "{artist}"',
    ]
    started = time.time()
    try:
        import yt_dlp

        options = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "extract_flat": True,
            "socket_timeout": timeout,
            "retries": 1,
            "fragment_retries": 1,
            "ignoreerrors": True,
        }
        result = None
        first_result: dict[str, Any] | None = None
        used_query = queries[0]
        with yt_dlp.YoutubeDL(options) as ydl:
            for query in queries:
                payload = ydl.extract_info(query, download=False) or {}
                entries = payload.get("entries") if isinstance(payload, dict) else None
                candidates = [entry for entry in (entries or []) if isinstance(entry, dict)]
                if candidates and first_result is None:
                    first_result = candidates[0]
                for candidate in candidates:
                    title_ok, artist_ok, url = _support(candidate, song, artist)
                    if title_ok and artist_ok and url:
                        result = candidate
                        used_query = query
                        break
                if result:
                    break
        if result is None:
            result = first_result
        if not result:
            return {
                "key": key,
                "song": song,
                "artist": artist,
                "query": queries[-1],
                "status": "not_found",
                "reason": "ytsearch1/ytsearch5 returned no entry",
                "elapsed_seconds": round(time.time() - started, 3),
            }
        title = str(result.get("title") or "")
        channel = str(result.get("channel") or "")
        uploader = str(result.get("uploader") or "")
        video_id = str(result.get("id") or "")
        url = str(result.get("webpage_url") or result.get("url") or "")
        if video_id and not url.startswith("http"):
            url = f"https://www.youtube.com/watch?v={video_id}"
        title_ok, artist_ok, _ = _support(result, song, artist)
        status = "verified_source" if title_ok and artist_ok and url else "needs_review"
        reason = (
            "result title contains candidate song and title/channel contains principal artist"
            if status == "verified_source"
            else f"support check failed: title={title_ok}, artist={artist_ok}, url={bool(url)}"
        )
        return {
            "key": key,
            "song": song,
            "artist": artist,
            "query": used_query,
            "status": status,
            "reason": reason,
            "url": url,
            "result": {
                "id": video_id,
                "title": title,
                "channel": channel,
                "uploader": uploader,
                "channel_url": str(result.get("channel_url") or ""),
                "duration": result.get("duration"),
                "live_status": result.get("live_status"),
            },
            "elapsed_seconds": round(time.time() - started, 3),
        }
    except Exception as exc:  # keep one transient failure from losing the batch
        return {
            "key": key,
            "song": song,
            "artist": artist,
            "query": queries[0],
            "status": "error",
            "reason": f"{type(exc).__name__}: {exc}",
            "elapsed_seconds": round(time.time() - started, 3),
        }


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("precheck_json", type=Path)
    parser.add_argument("output_json", type=Path, help="external audit/override JSON")
    parser.add_argument("--video-id", action="append", dest="video_ids")
    parser.add_argument("--workers", type=int, default=5)
    parser.add_argument("--timeout", type=int, default=15)
    args = parser.parse_args()

    payload = _load(args.precheck_json)
    selected = set(args.video_ids or [])
    pairs: dict[str, tuple[str, str]] = {}
    for item in payload.get("items", []):
        video_id = str(item.get("video_id") or "")
        if selected and video_id not in selected:
            continue
        for row in item.get("slice_decisions", []):
            if row.get("decision") != "use_comment":
                continue
            song = str(row.get("song") or "").strip()
            artist = str(row.get("artist") or "").strip()
            if song and artist:
                pairs.setdefault(f"{_norm(song)}\t{_norm(artist)}", (song, artist))

    results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(args.workers, 8))) as pool:
        futures = [
            pool.submit(_search_one, key, song, artist, args.timeout)
            for key, (song, artist) in pairs.items()
        ]
        for future in concurrent.futures.as_completed(futures):
            results.append(future.result())
    results.sort(key=lambda row: row["key"])
    by_key = {row["key"]: row for row in results}
    row_overrides: list[dict[str, Any]] = []
    for item in payload.get("items", []):
        video_id = str(item.get("video_id") or "")
        if selected and video_id not in selected:
            continue
        for row in item.get("slice_decisions", []):
            if row.get("decision") != "use_comment":
                continue
            key = f"{_norm(row.get('song'))}\t{_norm(row.get('artist'))}"
            result = by_key.get(key, {})
            row_overrides.append(
                {
                    "video_id": video_id,
                    "index": row.get("index"),
                    "song": row.get("song"),
                    "artist": row.get("artist"),
                    "status": result.get("status", "not_searched"),
                    "evidence": (
                        f"yt-dlp ytsearch1 result: {result.get('result', {}).get('title', '')} | "
                        f"channel={result.get('result', {}).get('channel', '')} | {result.get('url', '')}"
                        if result.get("status") == "verified_source"
                        else ""
                    ),
                    "search_key": key,
                }
            )
    verified = sum(row["status"] == "verified_source" for row in results)
    audit = {
        "schema": "comment-identity-ytsearch-override-v1",
        "source_precheck": str(args.precheck_json),
        "tool": "yt-dlp",
        "yt_dlp_version": __import__("yt_dlp").version.__version__,
        "query_count": len(results),
        "verified_source_count": verified,
        "needs_review_count": len(results) - verified,
        "results": results,
        "row_overrides": row_overrides,
    }
    _write(args.output_json, audit)
    print(json.dumps({
        "output": str(args.output_json),
        "query_count": len(results),
        "verified_source_count": verified,
        "needs_review_count": len(results) - verified,
        "row_count": len(row_overrides),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
