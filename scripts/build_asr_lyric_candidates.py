"""Batch-search existing ASR SRT lyric snippets without rerunning ASR."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import time
import unicodedata
from pathlib import Path
from typing import Any


FILLER_RE = re.compile(
    r"(?:ありがとうございました|ありがとうございます|ご視聴|ジョイサウンド|音量|音は|ちょっと|聞こえ|マイク|テスト|"
    r"せーの|せーのっ|歌います|歌うね|曲です|次の曲|ローリングスターでした|配信|コメント)"
)
TIME_RE = re.compile(r"^\d{2}:\d{2}:\d{2}[,\.]\d{3}\s*-->\s*")


def _clean(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).strip()
    value = FILLER_RE.sub("", value)
    value = re.sub(r"[\[\]【】()（）「」『』、，。！？!?…~～♪♫]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _srt_texts(path: str, fallback: str) -> list[tuple[int, str]]:
    try:
        raw = Path(path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return [(index, text) for index, text in enumerate(fallback.splitlines()) if text.strip()]
    blocks = re.split(r"\n\s*\n", raw.replace("\r\n", "\n"))
    values: list[tuple[int, str]] = []
    for block_index, block in enumerate(blocks):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if len(lines) < 3:
            continue
        body = [line for line in lines[2:] if not TIME_RE.match(line)]
        text = _clean(" ".join(body))
        if text:
            values.append((block_index, text))
    return values


def _phrases(item: dict[str, Any]) -> list[str]:
    texts = _srt_texts(str(item.get("srt") or ""), str(item.get("text") or ""))
    if len(texts) == 1 and len(texts[0][1]) >= 60:
        long_text = texts[0][1]
        window = 28
        phrases: list[str] = []
        for ratio in (0.30, 0.55, 0.80):
            start = min(len(long_text) - window, max(0, int(len(long_text) * ratio)))
            phrase = long_text[start : start + window].strip()
            if len(phrase) >= 16 and phrase not in phrases:
                phrases.append(phrase)
        if phrases:
            return phrases

    candidates: list[tuple[int, str]] = []
    for pos, (cue, text) in enumerate(texts):
        if len(text) >= 12:
            candidates.append((cue, text[:30]))
        joined = text
        for next_pos in range(pos + 1, min(pos + 4, len(texts))):
            joined = _clean(f"{joined} {texts[next_pos][1]}")
            if len(joined) >= 12:
                candidates.append((cue, joined[:30]))
            if len(joined) >= 30:
                break
    unique: list[tuple[int, str]] = []
    seen: set[str] = set()
    for cue, text in candidates:
        key = re.sub(r"\s+", "", text)
        if len(key) < 12 or key in seen:
            continue
        seen.add(key)
        unique.append((cue, text))
    if not unique:
        return []
    first = unique[0]
    second = max(
        (candidate for candidate in unique[1:] if abs(candidate[0] - first[0]) >= 5),
        key=lambda candidate: (abs(candidate[0] - first[0]), len(candidate[1])),
        default=unique[min(1, len(unique) - 1)],
    )
    if second[1] == first[1] and len(unique) > 1:
        second = unique[1]
    return [first[1], second[1]]


def _search_phrase(phrase: str, timeout: int) -> dict[str, Any]:
    query = f'ytsearch5:"{phrase}" 歌詞'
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
        with yt_dlp.YoutubeDL(options) as ydl:
            payload = ydl.extract_info(query, download=False) or {}
        entries = payload.get("entries") if isinstance(payload, dict) else []
        candidates = []
        for entry in (entries or []):
            if not isinstance(entry, dict):
                continue
            video_id = str(entry.get("id") or "")
            url = str(entry.get("webpage_url") or entry.get("url") or "")
            if video_id and not url.startswith("http"):
                url = f"https://www.youtube.com/watch?v={video_id}"
            candidates.append(
                {
                    "url": url,
                    "video_id": video_id,
                    "title": str(entry.get("title") or ""),
                    "channel": str(entry.get("channel") or ""),
                    "uploader": str(entry.get("uploader") or ""),
                    "channel_url": str(entry.get("channel_url") or ""),
                }
            )
        return {
            "phrase": phrase,
            "query": query,
            "status": "candidates" if candidates else "no_candidate",
            "candidates": candidates,
            "elapsed_seconds": round(time.time() - started, 3),
        }
    except Exception as exc:
        return {
            "phrase": phrase,
            "query": query,
            "status": "error",
            "reason": f"{type(exc).__name__}: {exc}",
            "candidates": [],
            "elapsed_seconds": round(time.time() - started, 3),
        }


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("inventory_json", type=Path)
    parser.add_argument("working_json", type=Path)
    parser.add_argument("output_json", type=Path)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--timeout", type=int, default=15)
    args = parser.parse_args()

    inventory_payload = _load(args.inventory_json)
    inventory = (
        inventory_payload.get("records", [])
        if isinstance(inventory_payload, dict)
        else inventory_payload
    )
    working = _load(args.working_json)
    skip = {(str(row.get("video_id")), int(row.get("event_number"))) for row in working.get("records", [])}
    targets = [
        item
        for item in inventory
        if (str(item.get("video_id")), int(item.get("event_number"))) not in skip
    ]
    phrase_map: dict[tuple[str, int], list[str]] = {}
    jobs: list[tuple[tuple[str, int], str]] = []
    for item in targets:
        key = (str(item.get("video_id")), int(item.get("event_number")))
        phrases = _phrases(item)
        phrase_map[key] = phrases
        jobs.extend((key, phrase) for phrase in phrases)

    results: dict[tuple[str, int], list[dict[str, Any]]] = {key: [] for key in phrase_map}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(args.workers, 12))) as pool:
        futures = {pool.submit(_search_phrase, phrase, args.timeout): key for key, phrase in jobs}
        for future in concurrent.futures.as_completed(futures):
            results[futures[future]].append(future.result())

    events: list[dict[str, Any]] = []
    for item in targets:
        key = (str(item.get("video_id")), int(item.get("event_number")))
        phrase_results = results[key]
        events.append(
            {
                "video_id": item.get("video_id"),
                "event_number": item.get("event_number"),
                "source_in": item.get("source_in"),
                "source_out": item.get("source_out"),
                "srt": item.get("srt"),
                "matched_comment": item.get("matched_comment"),
                "phrases": phrase_map[key],
                "phrase_results": sorted(phrase_results, key=lambda row: row.get("phrase", "")),
                "candidate_status": (
                    "no_candidate"
                    if not phrase_results or all(row.get("status") in {"no_candidate", "error"} for row in phrase_results)
                    else "needs_model_confirmation"
                ),
            }
        )
    events.sort(key=lambda row: (str(row.get("video_id")), int(row.get("event_number"))))
    payload = {
        "schema": "asr-lyric-ytsearch-candidates-v1",
        "inventory_json": str(args.inventory_json),
        "working_json": str(args.working_json),
        "asr_rerun": False,
        "skipped_working_count": len(skip),
        "target_event_count": len(targets),
        "query_count": len(jobs),
        "events_with_candidates": sum(row["candidate_status"] == "needs_model_confirmation" for row in events),
        "events_without_candidates": sum(row["candidate_status"] == "no_candidate" for row in events),
        "events": events,
    }
    _write(args.output_json, payload)
    print(json.dumps({
        "output": str(args.output_json),
        "asr_rerun": False,
        "skipped_working": len(skip),
        "targets": len(targets),
        "queries": len(jobs),
        "with_candidates": payload["events_with_candidates"],
        "without_candidates": payload["events_without_candidates"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
