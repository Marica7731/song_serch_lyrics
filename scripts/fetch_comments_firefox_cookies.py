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
import time
from pathlib import Path

import yt_dlp

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RAW_DIR = Path(r"E:\clip\a\youtube_comment_raw")


def _comment_text(comment: dict) -> str:
    text = str(comment.get("text") or "").strip()
    if text:
        return text
    return ""


def _fetch_video(video_id: str) -> dict:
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
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video-id", action="append", default=[], help="要抓取的视频 ID，可重复")
    parser.add_argument("--all-missing", action="store_true", help="抓取 comment_audit/precheck_latest.json 中 fetch_error 非空且无缓存的视频")
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR, help="info.json 输出目录（默认 E:\\clip\\a\\youtube_comment_raw）")
    args = parser.parse_args(argv)

    raw_dir = args.raw_dir.resolve()
    video_ids = list(args.video_id)

    if args.all_missing:
        precheck_path = Path(r"E:\clip\a\comment_audit\precheck_latest.json")
        precheck = json.loads(precheck_path.read_text(encoding="utf-8-sig"))
        for item in precheck.get("items", []):
            vid = str(item.get("video_id") or "")
            if not vid:
                continue
            if item.get("fetch_error"):
                cache = raw_dir / f"{vid}.info.json"
                if not cache.is_file():
                    video_ids.append(vid)

    if not video_ids:
        print("没有要抓取的视频 ID", file=sys.stderr)
        return 2

    raw_dir.mkdir(parents=True, exist_ok=True)
    ok: list[str] = []
    failed: list[tuple[str, str]] = []
    for index, video_id in enumerate(dict.fromkeys(video_ids), 1):
        print(f"[{index}/{len(video_ids)}] {video_id} 抓取中…", flush=True)
        try:
            payload = _fetch_video(video_id)
        except Exception as exc:  # noqa: BLE001 - per-video failure is retained
            failed.append((video_id, f"{type(exc).__name__}: {exc}"))
            continue
        output = raw_dir / f"{video_id}.info.json"
        output.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        ok.append(video_id)
        print(f"  ✓ {video_id} 评论 {len(payload['comments'])} 条 → {output}", flush=True)
        time.sleep(1.0)

    print(f"=== 抓取完成：成功 {len(ok)}，失败 {len(failed)} ===")
    for vid, why in failed:
        print(f"  ✗ {vid}: {why}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
