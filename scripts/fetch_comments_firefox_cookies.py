"""Fetch YouTube comments with yt-dlp using the logged-in Firefox cookies.

The project's InnerTube comment fetcher is anonymous and gets HTTP 429 under
YouTube rate limiting.  This script reads the Firefox profile cookies exactly
like yt-dlp's ``--cookies-from-browser firefox`` and writes each video into
the same ``youtube_comment_raw/<video_id>.info.json`` shape the comment
precheck pipeline consumes, so a later full-folder run (or a comment
precheck with the same comment-json-dir) picks the cached comments up without
hitting YouTube again.

Usage:
    python scripts\\fetch_comments_firefox_cookies.py --video-id RFFfmeevJWo --video-id NutPWjmjOE0
    python scripts\\fetch_comments_firefox_cookies.py --all-missing
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RAW_DIR = Path(r"E:\clip\a\youtube_comment_raw")


def _comment_text(comment: dict) -> str:
    text = str(comment.get("text") or "").strip()
    if text:
        return text
    return ""


def _fetch_video(video_id: str) -> dict:
    import yt_dlp

    opts = {
        "cookiesfrombrowser": ("firefox", None, None, None),
        "skip_download": True,
        "quiet": True,
        "no_warnings": True,
        "getcomments": True,
        "extract_flat": False,
    }
    url = f"https://www.youtube.com/watch?v={video_id}"
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    comments = [_comment_text(c) for c in (info.get("comments") or []) if _comment_text(c)]
    description = str(info.get("description") or "")
    chapters = [
        {
            "start_time": float(ch.get("start_time") or 0.0),
            "title": str(ch.get("title") or ""),
        }
        for ch in (info.get("chapters") or [])
        if ch.get("title")
    ]
    return {
        "id": video_id,
        "webpage_url": url,
        "description": description,
        "comments": [{"text": text} for text in comments],
        "chapters": chapters,
        "comment_fetch_status": "complete",
        "comment_fetch_completed_at": datetime.now(timezone.utc).isoformat(),
        "comment_fetch_count": len(comments),
    }


def _load_all_missing_video_ids(precheck_path: Path, raw_dir: Path) -> list[str]:
    precheck = json.loads(precheck_path.read_text(encoding="utf-8-sig"))
    video_ids: list[str] = []
    for item in precheck.get("items", []):
        video_id = str(item.get("video_id") or "").strip()
        if not video_id:
            continue
        cache = raw_dir / f"{video_id}.info.json"
        try:
            cached = json.loads(cache.read_text(encoding="utf-8-sig")) if cache.is_file() else {}
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            cached = {}
        if cached.get("comment_fetch_status") in {"complete", "empty"}:
            continue
        expected = int(item.get("expected_count") or 0)
        candidates = int(item.get("comment_song_count") or 0)
        if item.get("fetch_error") or not cache.is_file() or (expected > 0 and candidates < expected):
            video_ids.append(video_id)
    return list(dict.fromkeys(video_ids))


def _merge_fetched_payload(existing: dict, fetched: dict) -> dict:
    old_comments = existing.get("comments") or []
    new_comments = fetched.get("comments") or []
    by_text: dict[str, dict] = {}
    for comment in [*old_comments, *new_comments]:
        text = _comment_text(comment) if isinstance(comment, dict) else str(comment).strip()
        if text:
            by_text.setdefault(text, {"text": text})
    merged = {**existing, **fetched}
    merged["comments"] = list(by_text.values())
    if len(merged["description"]) < len(existing.get("description") or ""):
        merged["description"] = existing["description"]
    old_chapters = existing.get("chapters") or []
    new_chapters = fetched.get("chapters") or []
    merged["chapters"] = list({
        (float(chapter.get("start_time") or 0), str(chapter.get("title") or "")): chapter
        for chapter in [*old_chapters, *new_chapters]
        if isinstance(chapter, dict) and chapter.get("title")
    }.values())
    merged["comment_fetch_count"] = len(merged["comments"])
    return merged


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="backslashreplace")
            except (OSError, ValueError):
                pass

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video-id", action="append", default=[], help="要抓取的视频 ID，可重复")
    parser.add_argument("--all-missing", action="store_true", help="按预检缺失候选抓取评论；缓存文件存在但内容为空也会补抓")
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR, help="info.json 输出目录（默认 E:\\clip\\a\\youtube_comment_raw）")
    parser.add_argument("--precheck", type=Path, default=None, help="预检 JSON（默认 <raw-dir 的父目录>\\comment_audit\\precheck_latest.json）")
    args = parser.parse_args(argv)

    raw_dir = args.raw_dir.resolve()
    video_ids = list(args.video_id)

    if args.all_missing:
        precheck_path = args.precheck or raw_dir.parent / "comment_audit" / "precheck_latest.json"
        video_ids.extend(_load_all_missing_video_ids(precheck_path, raw_dir))

    if not video_ids:
        print("没有要抓取的视频 ID", file=sys.stderr)
        return 2

    raw_dir.mkdir(parents=True, exist_ok=True)
    ok: list[str] = []
    failed: list[tuple[str, str]] = []
    for index, video_id in enumerate(dict.fromkeys(video_ids), 1):
        print(f"[{index}/{len(video_ids)}] {video_id} fetching", flush=True)
        try:
            payload = _fetch_video(video_id)
        except Exception as exc:  # noqa: BLE001 - per-video failure is retained
            failed.append((video_id, f"{type(exc).__name__}: {exc}"))
            continue
        output = raw_dir / f"{video_id}.info.json"
        existing: dict = {}
        if output.is_file():
            try:
                loaded = json.loads(output.read_text(encoding="utf-8-sig"))
                existing = loaded if isinstance(loaded, dict) else {}
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                existing = {}
        if not payload.get("comments"):
            if existing.get("comments"):
                failed.append((video_id, "抓取返回 0 条评论；保留原有非空缓存，未覆盖"))
                continue
            payload["comment_fetch_status"] = "empty"
            payload["comment_fetch_count"] = 0
        else:
            payload = _merge_fetched_payload(existing, payload)
        output.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        if payload.get("comments"):
            ok.append(video_id)
            print(f"  [OK] {video_id} comments={len(payload['comments'])} path={output}", flush=True)
        else:
            failed.append((video_id, "抓取完成但返回 0 条评论；已保存为空结果状态，避免反复自动重试"))

    print(f"=== fetch finished: success {len(ok)}, failed {len(failed)} ===")
    for vid, why in failed:
        print(f"  [FAIL] {vid}: {why}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
