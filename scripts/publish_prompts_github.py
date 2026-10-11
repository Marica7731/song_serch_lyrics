"""Publish a prompt and its source-matched comments to the private GitHub repo.

Copies the merged prompt, per-video prompts, and sanitized comment bodies into
``published_prompts/<YYYY-MM-DD>/<batch-root>/``. A V3 prompt is not published
unless every source ID has matching comment JSON. Unverified completeness must
be explicitly allowed and remains labeled ``unverified``. After push, the CLI
prints raw GitHub links for one GPT handoff.

Usage:
    python scripts\\publish_prompts_github.py --root E:\\clip\\a --merged "E:\\clip\\a\\网页版GPT大搜歌提示词_V3.md" --comment-json "E:\\clip\\a\\youtube_comment_raw\\videoid12345.info.json"
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

REPO_DIR = Path(__file__).resolve().parents[1]
PUBLISHED_ROOT = "published_prompts"
V3_MARKER = "biliup-songlist-prompt-protocol: biliup-title-naming/v3"
V3_SCHEMA = "biliup-title-naming/v3"


def _v3_video_ids(prompt: str) -> list[str] | None:
    if V3_MARKER not in prompt:
        return None
    for block in reversed(re.findall(r"```json\s*(.*?)\s*```", prompt, flags=re.IGNORECASE | re.DOTALL)):
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict) or data.get("schema") != V3_SCHEMA:
            continue
        items = data.get("items")
        if not isinstance(items, list) or not items:
            raise ValueError("V3 prompt has no source items")
        video_ids = [str(item.get("video_id") or "").strip() for item in items if isinstance(item, dict)]
        if len(video_ids) != len(items) or any(not re.fullmatch(r"[A-Za-z0-9_-]{11}", value) for value in video_ids):
            raise ValueError("V3 prompt contains a missing or invalid video_id")
        if len(set(video_ids)) != len(video_ids):
            raise ValueError("V3 prompt contains duplicate video_id entries")
        return video_ids
    raise ValueError("V3 marker exists but no valid biliup-title-naming/v3 JSON block was found")


def _comment_text(item: object) -> str:
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, dict):
        for key in ("text", "text_ext", "content", "message", "body", "comment"):
            value = item.get(key)
            text = _comment_text(value)
            if text:
                return text
    if isinstance(item, list):
        return "".join(_comment_text(value) for value in item).strip()
    return ""


def _sanitized_comment_payload(path: Path, *, allow_unverified: bool = False) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read comment JSON {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"comment JSON {path} is not an object")
    video_id = str(data.get("id") or data.get("video_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ValueError(f"comment JSON {path} has a missing or invalid video_id")
    status = str(data.get("comment_fetch_status") or "").strip().lower()
    comments = data.get("comments")
    if isinstance(comments, dict):
        comment_items = list(comments.values())
    elif isinstance(comments, list):
        comment_items = comments
    else:
        raise ValueError(f"comment JSON for {video_id} has no comments array")
    texts = [_comment_text(item) for item in comment_items]
    if any(not text for text in texts):
        raise ValueError(f"comment JSON for {video_id} contains an unreadable comment entry")
    declared_count = data.get("comment_fetch_count")
    if declared_count is None and not status and allow_unverified:
        status = "unverified"
    else:
        if not isinstance(declared_count, int) or declared_count != len(texts):
            raise ValueError(f"comment JSON for {video_id} has an incomplete comment count")
        expected_status = "complete" if texts else "empty"
        if status != expected_status:
            raise ValueError(f"comment JSON for {video_id} is not marked {expected_status}")
    return {
        "schema": "youtube-comments/v1",
        "video_id": video_id,
        "source_url": str(data.get("webpage_url") or f"https://www.youtube.com/watch?v={video_id}"),
        "comment_fetch_status": status,
        "comment_fetch_completed_at": str(data.get("comment_fetch_completed_at") or ""),
        "comment_count": len(texts),
        "comments": [{"text": text} for text in texts],
    }


def _git(*args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(REPO_DIR), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def publish(
    merged: Path | None,
    prompts: list[Path],
    batch_label: str,
    comment_jsons: list[Path] | None = None,
    *,
    allow_unverified_comments: bool = False,
) -> dict[str, object]:
    # Normalize the public boundary: CLI and workflow callers may provide
    # strings even though internal callers use Path objects.
    merged = Path(merged) if merged is not None else None
    prompts = [Path(prompt) for prompt in prompts]
    comment_jsons = [Path(path) for path in (comment_jsons or [])]
    date_dir = time.strftime("%Y-%m-%d")
    target_root = REPO_DIR / PUBLISHED_ROOT / date_dir / batch_label
    copied: list[Path] = []
    comment_payloads: dict[str, dict[str, object]] = {}
    if merged is not None and merged.is_file():
        try:
            expected_video_ids = _v3_video_ids(merged.read_text(encoding="utf-8-sig"))
            if expected_video_ids is not None:
                if not comment_jsons:
                    raise ValueError("V3 prompt requires one complete comment JSON for every source video")
                for path in comment_jsons:
                    payload = _sanitized_comment_payload(path, allow_unverified=allow_unverified_comments)
                    video_id = str(payload["video_id"])
                    if not video_id or video_id in comment_payloads:
                        raise ValueError(f"missing or duplicate comment JSON video_id in {path}")
                    comment_payloads[video_id] = payload
                missing = [video_id for video_id in expected_video_ids if video_id not in comment_payloads]
                extra = [video_id for video_id in comment_payloads if video_id not in expected_video_ids]
                if missing or extra:
                    raise ValueError(f"comment JSON set does not match V3 sources; missing={missing}, extra={extra}")
            elif comment_jsons:
                for path in comment_jsons:
                    payload = _sanitized_comment_payload(path, allow_unverified=allow_unverified_comments)
                    video_id = str(payload["video_id"])
                    if not video_id or video_id in comment_payloads:
                        raise ValueError(f"missing or duplicate comment JSON video_id in {path}")
                    comment_payloads[video_id] = payload
        except ValueError as exc:
            return {"published": 0, "pushed": False, "reason": str(exc)}
    if merged is not None and merged.is_file():
        target = target_root / merged.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(merged.read_bytes())
        copied.append(target)
    for prompt in prompts:
        if not prompt.is_file():
            continue
        video_dir = prompt.parent.parent.name  # [date][id]ASR音频切片
        target = target_root / "prompts" / video_dir / prompt.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(prompt.read_bytes())
        copied.append(target)
    if comment_payloads:
        target = target_root / "comments" / "youtube_comments_merged.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        merged_comments = {"schema": "youtube-comments-batch/v1", "sources": list(comment_payloads.values())}
        target.write_text(json.dumps(merged_comments, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        copied.append(target)
    if not copied:
        return {"published": 0, "pushed": False, "reason": "no prompt files"}

    rel_paths = [str(p.relative_to(REPO_DIR)).replace("\\", "/") for p in copied]
    add = _git("add", "--", *rel_paths, timeout=120)
    if add.returncode != 0:
        return {"published": len(copied), "pushed": False, "reason": (add.stderr or "")[-300:]}
    commit = _git(
        "commit",
        "--only",
        "-m",
        f"prompts: {batch_label} {date_dir}（{len(copied)} 个文件）",
        "--",
        *rel_paths,
        timeout=120,
    )
    if commit.returncode != 0:
        out = commit.stdout or ""
        if "nothing to commit" in out:
            return {"published": len(copied), "pushed": False, "reason": "nothing to commit"}
        return {"published": len(copied), "pushed": False, "reason": (commit.stderr or "")[-300:]}
    push = _git("push", "origin", "song_serch_lyrics", timeout=300)
    if push.returncode != 0:
        return {"published": len(copied), "pushed": False, "reason": (push.stderr or "")[-300:]}
    raw_links = [
        "https://raw.githubusercontent.com/Marica7731/song_serch_lyrics/song_serch_lyrics/"
        + quote(path, safe="/")
        for path in rel_paths
    ]
    return {"published": len(copied), "pushed": True, "target": str(target_root), "raw_links": raw_links}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path, help="批次根目录（E:\\clip\\a），用于目录命名")
    parser.add_argument("--merged", default=None, type=Path, help="合并大提示词路径")
    parser.add_argument("--prompt", action="append", default=[], type=Path, help="小提示词路径，可重复")
    parser.add_argument(
        "--comment-json",
        action="append",
        default=[],
        type=Path,
        help="对应来源的完整 youtube_comment_raw/<video_id>.info.json，可重复；V3 必须覆盖所有来源",
    )
    parser.add_argument(
        "--allow-unverified-comment-metadata",
        action="store_true",
        help="明确允许发布正文可读但缺少抓取完整度元数据的评论，并将其标成 unverified",
    )
    args = parser.parse_args(argv)

    batch_label = args.root.resolve().name
    merged = args.merged if args.merged else None
    result = publish(
        merged,
        list(args.prompt),
        batch_label,
        list(args.comment_json),
        allow_unverified_comments=args.allow_unverified_comment_metadata,
    )
    print(f"GitHub 提示词发布：{result}", flush=True)
    if result.get("pushed"):
        for link in result.get("raw_links", []):
            print(f"GPT raw link: {link}", flush=True)
    return 0 if result.get("pushed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
