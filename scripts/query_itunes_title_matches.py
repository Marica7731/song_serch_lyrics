"""Print exact-title Apple Music candidates for manual song-identity review.

This helper never decides whether two recordings are covers of one composition
or different same-title songs.  It only supplies auditable candidate URLs for
the human/web review step.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.request


class CatalogQueryError(RuntimeError):
    """Raised when a catalog returns an error payload instead of search data."""


_MUSICBRAINZ_LOCK = threading.Lock()
_MUSICBRAINZ_LAST_REQUEST = 0.0


def _key(value: str) -> str:
    return "".join(
        ch
        for ch in unicodedata.normalize("NFKC", value or "").casefold()
        if ch.isalnum()
    )


def exact_title_candidates(title: str, *, country: str = "JP", limit: int = 50) -> list[dict[str, str]]:
    query = urllib.parse.urlencode(
        {"term": title, "entity": "song", "country": country, "limit": limit}
    )
    request = urllib.request.Request(
        f"https://itunes.apple.com/search?{query}",
        headers={"User-Agent": "song-serch-lyrics/1.0"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.load(response)
    target = _key(title)
    rows: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in payload.get("results", []):
        track = str(item.get("trackName") or "").strip()
        artist = str(item.get("artistName") or "").strip()
        url = str(item.get("trackViewUrl") or "").strip()
        if _key(track) != target or not artist or not url:
            continue
        identity = (_key(artist), url)
        if identity in seen:
            continue
        seen.add(identity)
        rows.append({"title": track, "artist": artist, "url": url})
    return rows


def exact_deezer_candidates(
    title: str,
    artist: str,
    *,
    limit: int = 25,
) -> list[dict[str, str]]:
    query = urllib.parse.urlencode(
        {
            "q": f'track:"{title}" artist:"{artist}"',
            "limit": limit,
        }
    )
    request = urllib.request.Request(
        f"https://api.deezer.com/search?{query}",
        headers={"User-Agent": "song-serch-lyrics/1.0"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.load(response)
    if payload.get("error"):
        raise CatalogQueryError(f"Deezer API error: {payload['error']}")
    target = _key(title)
    rows: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in payload.get("data", []):
        track = str(item.get("title_short") or item.get("title") or "").strip()
        item_artist = str((item.get("artist") or {}).get("name") or "").strip()
        url = str(item.get("link") or "").strip()
        if _key(track) != target or not item_artist or not url:
            continue
        identity = (_key(item_artist), url)
        if identity in seen:
            continue
        seen.add(identity)
        rows.append({"title": track, "artist": item_artist, "url": url})
    return rows


def _musicbrainz_artist_credit(item: dict[str, object]) -> str:
    names: list[str] = []
    for credit in item.get("artist-credit", []):
        if not isinstance(credit, dict):
            continue
        name = str(credit.get("name") or "").strip()
        if name:
            names.append(name)
        joinphrase = str(credit.get("joinphrase") or "")
        if joinphrase and names:
            names[-1] += joinphrase
    return "".join(names).strip()


def exact_musicbrainz_candidates(
    title: str,
    artist: str,
    *,
    limit: int = 25,
) -> list[dict[str, str]]:
    query = urllib.parse.urlencode(
        {
            "query": f'recording:"{title}" AND artist:"{artist}"',
            "fmt": "json",
            "limit": min(limit, 100),
        }
    )
    request = urllib.request.Request(
        f"https://musicbrainz.org/ws/2/recording/?{query}",
        headers={
            "Accept": "application/json",
            "User-Agent": "song-serch-lyrics/1.0 (local songlist verification)",
        },
    )
    global _MUSICBRAINZ_LAST_REQUEST
    with _MUSICBRAINZ_LOCK:
        delay = 1.05 - (time.monotonic() - _MUSICBRAINZ_LAST_REQUEST)
        if delay > 0:
            time.sleep(delay)
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                payload = json.load(response)
        finally:
            _MUSICBRAINZ_LAST_REQUEST = time.monotonic()

    target = _key(title)
    rows: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in payload.get("recordings", []):
        track = str(item.get("title") or "").strip()
        item_artist = _musicbrainz_artist_credit(item)
        recording_id = str(item.get("id") or "").strip()
        if _key(track) != target or not item_artist or not recording_id:
            continue
        url = f"https://musicbrainz.org/recording/{recording_id}"
        identity = (_key(item_artist), url)
        if identity in seen:
            continue
        seen.add(identity)
        rows.append({"title": track, "artist": item_artist, "url": url})
    return rows


def _artist_matches(expected: str, actual: str) -> bool:
    expected_key = _key(expected)
    actual_key = _key(actual)
    return bool(
        expected_key
        and actual_key
        and (expected_key in actual_key or actual_key in expected_key)
    )


def _query_with_retry(
    title: str,
    *,
    artist: str = "",
    provider: str = "itunes",
    country: str,
    limit: int,
    retries: int = 2,
) -> list[dict[str, str]]:
    for attempt in range(retries + 1):
        try:
            if provider == "deezer":
                return exact_deezer_candidates(title, artist, limit=min(limit, 100))
            if provider == "musicbrainz":
                return exact_musicbrainz_candidates(
                    title,
                    artist,
                    limit=min(limit, 100),
                )
            return exact_title_candidates(title, country=country, limit=limit)
        except Exception:
            if attempt >= retries:
                raise
            time.sleep(1.0 * (2**attempt))
    return []


def audit_precheck_candidates(
    precheck_json: Path,
    *,
    country: str = "JP",
    limit: int = 50,
    concurrency: int = 8,
    provider: str = "itunes",
) -> dict[str, object]:
    payload = json.loads(precheck_json.read_text(encoding="utf-8"))
    rows: list[dict[str, object]] = []
    queries: set[tuple[str, str]] = set()
    for item in payload.get("items", []):
        video_id = str(item.get("video_id") or "")
        for event in item.get("slice_decisions", []):
            if event.get("reason_code") != "comment_candidate":
                continue
            title = str(event.get("song") or "").strip()
            artist = str(event.get("artist") or "").strip()
            row = {
                "video_id": video_id,
                "event_number": int(event.get("event_number") or 0),
                "source_in": str(event.get("source_in") or ""),
                "title": title,
                "artist": artist,
            }
            rows.append(row)
            if title:
                queries.add(
                    (
                        title,
                        artist if provider in {"deezer", "musicbrainz"} else "",
                    )
                )

    candidates_by_query: dict[tuple[str, str], list[dict[str, str]]] = {}
    errors_by_query: dict[tuple[str, str], str] = {}
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as executor:
        futures = {
            executor.submit(
                _query_with_retry,
                title,
                artist=artist,
                provider=provider,
                country=country,
                limit=limit,
            ): (title, artist)
            for title, artist in sorted(queries)
        }
        for future in as_completed(futures):
            query_key = futures[future]
            try:
                candidates_by_query[query_key] = future.result()
            except Exception as exc:
                errors_by_query[query_key] = f"{type(exc).__name__}: {exc}"
                candidates_by_query[query_key] = []

    verified: list[dict[str, object]] = []
    unresolved: list[dict[str, object]] = []
    for row in rows:
        query_key = (
            str(row["title"]),
            (
                str(row["artist"])
                if provider in {"deezer", "musicbrainz"}
                else ""
            ),
        )
        candidates = candidates_by_query.get(query_key, [])
        selected = next(
            (
                candidate
                for candidate in candidates
                if _artist_matches(str(row["artist"]), candidate["artist"])
            ),
            None,
        )
        enriched = {
            **row,
            "selected": selected,
            "candidates": candidates[:5],
        }
        if selected:
            verified.append(enriched)
        else:
            enriched["query_error"] = errors_by_query.get(query_key, "")
            unresolved.append(enriched)

    return {
        "schema_version": 1,
        "source": (
            "Deezer Search API"
            if provider == "deezer"
            else (
                "MusicBrainz Recording Search API"
                if provider == "musicbrainz"
                else "Apple iTunes Search API"
            )
        ),
        "precheck_json": str(precheck_json),
        "candidate_event_count": len(rows),
        "unique_query_count": len(queries),
        "verified_count": len(verified),
        "unresolved_count": len(unresolved),
        "verified": verified,
        "unresolved": unresolved,
    }


def audit_identity_overrides(
    identity_json: Path,
    *,
    country: str = "JP",
    limit: int = 50,
    concurrency: int = 8,
    provider: str = "itunes",
) -> dict[str, object]:
    """Verify an override-shaped title/artist candidate file against a catalog."""
    payload = json.loads(identity_json.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError(f"{identity_json}: expected an object keyed by video ID")
    rows: list[dict[str, object]] = []
    queries: set[tuple[str, str]] = set()
    for video_id, event_map in payload.items():
        if not isinstance(video_id, str) or not isinstance(event_map, dict):
            raise ValueError(f"{identity_json}: invalid video entry")
        for raw_event_number, identity in event_map.items():
            if not isinstance(identity, dict):
                raise ValueError(
                    f"{identity_json}: {video_id} event {raw_event_number} must be an object"
                )
            event_number = int(raw_event_number)
            title = str(identity.get("title") or identity.get("song") or "").strip()
            artist = str(identity.get("artist") or "").strip()
            rows.append(
                {
                    "video_id": video_id,
                    "event_number": event_number,
                    "source_in": "",
                    "title": title,
                    "artist": artist,
                }
            )
            if title:
                queries.add(
                    (
                        title,
                        artist if provider in {"deezer", "musicbrainz"} else "",
                    )
                )

    candidates_by_query: dict[tuple[str, str], list[dict[str, str]]] = {}
    errors_by_query: dict[tuple[str, str], str] = {}
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as executor:
        futures = {
            executor.submit(
                _query_with_retry,
                title,
                artist=artist,
                provider=provider,
                country=country,
                limit=limit,
            ): (title, artist)
            for title, artist in sorted(queries)
        }
        for future in as_completed(futures):
            query_key = futures[future]
            try:
                candidates_by_query[query_key] = future.result()
            except Exception as exc:
                errors_by_query[query_key] = f"{type(exc).__name__}: {exc}"
                candidates_by_query[query_key] = []

    verified: list[dict[str, object]] = []
    unresolved: list[dict[str, object]] = []
    for row in rows:
        query_key = (
            str(row["title"]),
            str(row["artist"]) if provider in {"deezer", "musicbrainz"} else "",
        )
        candidates = candidates_by_query.get(query_key, [])
        selected = next(
            (
                candidate
                for candidate in candidates
                if _artist_matches(str(row["artist"]), candidate["artist"])
            ),
            None,
        )
        enriched = {**row, "selected": selected, "candidates": candidates[:5]}
        if selected:
            verified.append(enriched)
        else:
            enriched["query_error"] = errors_by_query.get(query_key, "")
            unresolved.append(enriched)

    return {
        "schema_version": 1,
        "source": (
            "Deezer Search API"
            if provider == "deezer"
            else (
                "MusicBrainz Recording Search API"
                if provider == "musicbrainz"
                else "Apple iTunes Search API"
            )
        ),
        "identity_json": str(identity_json),
        "candidate_event_count": len(rows),
        "unique_query_count": len(queries),
        "verified_count": len(verified),
        "unresolved_count": len(unresolved),
        "verified": verified,
        "unresolved": unresolved,
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("titles", nargs="*")
    parser.add_argument(
        "--expected",
        action="append",
        default=[],
        metavar="TITLE=ARTIST",
        help="Print the first exact-title result whose artist contains ARTIST.",
    )
    parser.add_argument("--country", default="JP")
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument(
        "--precheck-json",
        type=Path,
        help="Audit every comment_candidate event in a saved comment-precheck JSON.",
    )
    parser.add_argument(
        "--identity-json",
        type=Path,
        help="Audit an override-shaped JSON file containing event title/artist candidates.",
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument(
        "--provider",
        choices=("itunes", "deezer", "musicbrainz"),
        default="itunes",
        help="Catalog used for --precheck-json audits.",
    )
    args = parser.parse_args()
    if args.precheck_json and args.identity_json:
        parser.error("--precheck-json and --identity-json are mutually exclusive")
    if args.precheck_json or args.identity_json:
        if args.identity_json:
            result = audit_identity_overrides(
                args.identity_json.resolve(),
                country=args.country,
                limit=args.limit,
                concurrency=args.concurrency,
                provider=args.provider,
            )
        else:
            result = audit_precheck_candidates(
                args.precheck_json.resolve(),
                country=args.country,
                limit=args.limit,
                concurrency=args.concurrency,
                provider=args.provider,
            )
        rendered = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            args.output.resolve().write_text(rendered, encoding="utf-8")
        else:
            print(rendered, end="")
        return 0
    result: dict[str, object] = {
        title: exact_title_candidates(title, country=args.country, limit=args.limit)
        for title in args.titles
    }
    for spec in args.expected:
        if "=" not in spec:
            parser.error(f"--expected requires TITLE=ARTIST, got: {spec}")
        title, artist_hint = spec.split("=", 1)
        candidates = exact_title_candidates(title, country=args.country, limit=args.limit)
        hint = _key(artist_hint)
        selected = next(
            (row for row in candidates if hint and hint in _key(row["artist"])),
            None,
        )
        result[spec] = selected or {"error": "no exact-title artist match", "candidates": candidates[:5]}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
