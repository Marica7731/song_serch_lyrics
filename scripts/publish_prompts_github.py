"""Publish a prompt and any available source-matched comments to the private GitHub repo.

Copies the merged prompt and any available sanitized comment bodies into
``published_prompts/<YYYY-MM-DD>/<batch-root>/``. For a complete V3 prompt,
source prompts are validation inputs only because their contents are already
embedded in the merged file. Legacy non-V3 publishing may still copy individual
prompts. Comment JSON is candidate evidence only: missing or invalid comment
metadata is reported as a warning and never blocks publishing the verified
prompt. After push, the CLI prints only the links needed for one GPT handoff.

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
        if not isinstance(items, list):
            raise ValueError("V3 prompt items must be a list")
        video_ids = [str(item.get("video_id") or "").strip() for item in items if isinstance(item, dict)]
        if len(video_ids) != len(items) or any(not re.fullmatch(r"[A-Za-z0-9_-]{11}", value) for value in video_ids):
            raise ValueError("V3 prompt contains a missing or invalid video_id")
        if len(set(video_ids)) != len(video_ids):
            raise ValueError("V3 prompt contains duplicate video_id entries")
        return video_ids
    # A V3 search prompt may have no matched Biliup drafts. It still needs to
    # be published and sent so the song-search work can proceed; in that case
    # there is no naming JSON and comments remain candidate evidence only.
    return []


def _v3_context_source_ids(prompt: str) -> tuple[list[str], list[str]]:
    heading = "## 本机 Biliup V3 命名上下文"
    start = prompt.find(heading)
    if start < 0:
        return [], []
    end = prompt.find("## 输入文件", start)
    context = prompt[start:end if end >= 0 else len(prompt)]
    naming_heading = re.search(r"(?im)^\s*待命名稿件\s*[:：]\s*$", context)
    if naming_heading is None:
        return [], []
    naming_context = context[naming_heading.end():]
    naming_end = re.search(
        r"(?im)^(?:\s*v3\s*输出结构如下\s*[:：]?|\s*#{1,6}\s+)",
        naming_context,
    )
    if naming_end is not None:
        naming_context = naming_context[:naming_end.start()]
    matches = list(
        re.finditer(
            r"(?m)^\s*(?:\d+\.\s*)?video_id:\s*([A-Za-z0-9_-]{11})\s*$",
            naming_context,
        )
    )
    video_ids: list[str] = []
    incomplete: list[str] = []
    required_labels = ("原标题：", "APP 模板：", "变量已展开的完整标题骨架：")
    for index, match in enumerate(matches):
        video_id = match.group(1)
        block_end = matches[index + 1].start() if index + 1 < len(matches) else len(naming_context)
        item_block = naming_context[match.start():block_end]
        video_ids.append(video_id)
        fields = [
            re.search(rf"(?m)^\s*{re.escape(label)}\s*(.*?)\s*$", item_block)
            for label in required_labels
        ]
        if any(field is None or not field.group(1).strip() for field in fields):
            incomplete.append(video_id)
    return video_ids, incomplete


def _source_prompt_video_ids(prompts: list[Path]) -> list[str]:
    found: list[str] = []
    pattern = re.compile(r"\[(\d{4}-\d{2}-\d{2})\]\[([A-Za-z0-9_-]{11})\]")
    for prompt in prompts:
        for parent in (prompt.parent, prompt.parent.parent, *prompt.parents):
            match = pattern.search(parent.name)
            if match:
                found.append(match.group(2))
                break
    return list(dict.fromkeys(found))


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
    command = ["git", "-C", str(REPO_DIR), *args]
    try:
        return subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else str(exc.stdout or "")
        stderr = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else str(exc.stderr or "")
        return subprocess.CompletedProcess(command, 124, stdout, (stderr + f"\nGit command timed out after {timeout}s").strip())
    except OSError as exc:
        return subprocess.CompletedProcess(command, 127, "", f"{type(exc).__name__}: {exc}")


def _safe_git_output(value: str) -> str:
    text = str(value or "")
    text = re.sub(r"(?i)(https?://)[^/@\s]+:[^/@\s]+@", r"\1[redacted]@", text)
    text = re.sub(r"(?i)(authorization\s*:\s*|(?:token|password)\s*[=:]\s*)\S+", r"\1[redacted]", text)
    text = re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b", "[redacted]", text)
    return text[-12000:]


def _git_failure(published: int, stage: str, args: tuple[str, ...], result: subprocess.CompletedProcess[str]) -> dict[str, object]:
    command = ["git", "-C", str(REPO_DIR), *args]
    stdout = _safe_git_output(result.stdout or "")
    stderr = _safe_git_output(result.stderr or "")
    output_parts = [f"git exited with code {result.returncode}"]
    if stdout.strip():
        output_parts.append(f"stdout:\n{stdout.strip()}")
    if stderr.strip():
        output_parts.append(f"stderr:\n{stderr.strip()}")
    reason = "\n".join(output_parts)
    return {
        "published": published,
        "pushed": False,
        "failed_stage": stage,
        "command": command,
        "returncode": result.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "reason": reason[-1200:],
    }


def _is_remote_advance_rejection(result: subprocess.CompletedProcess[str]) -> bool:
    detail = f"{result.stdout or ''}\n{result.stderr or ''}".lower()
    return any(
        marker in detail
        for marker in (
            "non-fast-forward",
            "fetch first",
            "updates were rejected because the remote contains work",
            "tip of your current branch is behind",
            "cannot lock ref",
            "but expected",
        )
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
    warnings: list[str] = []
    merged_is_v3 = False
    if merged is not None and merged.is_file():
        try:
            prompt_text = merged.read_text(encoding="utf-8-sig")
            expected_video_ids = _v3_video_ids(prompt_text)
            merged_is_v3 = expected_video_ids is not None
            if expected_video_ids is not None:
                context_ids, incomplete_ids = _v3_context_source_ids(prompt_text)
                input_source_ids = _source_prompt_video_ids(prompts)
                source_ids = input_source_ids or context_ids
                if not source_ids and not prompts:
                    source_ids = expected_video_ids
                # Per-source prompt paths can be enumerated independently of
                # the timeline's original source order. Preserve the order in
                # the V3 prompt itself, and compare file-derived IDs by
                # coverage so a harmless filesystem ordering cannot reject a
                # complete prompt.
                missing_context_ids = [video_id for video_id in source_ids if video_id not in context_ids]
                duplicate_context_ids = sorted(
                    {video_id for video_id in context_ids if context_ids.count(video_id) > 1}
                )
                unexpected_context_ids = [video_id for video_id in context_ids if video_id not in source_ids]
                has_source_evidence = bool(input_source_ids or context_ids or expected_video_ids)
                context_invalid = has_source_evidence and (
                    not context_ids
                    or set(context_ids) != set(source_ids)
                    or bool(expected_video_ids) and context_ids != expected_video_ids
                    or missing_context_ids
                    or incomplete_ids
                    or duplicate_context_ids
                    or unexpected_context_ids
                )
                json_invalid = (
                    bool(expected_video_ids)
                    and bool(source_ids)
                    and set(expected_video_ids) != set(source_ids)
                )
                if context_invalid or json_invalid:
                    details = {
                        "expected_source_video_ids": source_ids,
                        "context_video_ids": context_ids,
                        "v3_json_video_ids": expected_video_ids,
                        "missing_context_video_ids": missing_context_ids,
                        "incomplete_context_video_ids": incomplete_ids,
                        "duplicate_context_video_ids": duplicate_context_ids,
                        "unexpected_context_video_ids": unexpected_context_ids,
                    }
                    raise ValueError(f"V3 prompt is missing complete source naming context: {details}")
            for path in comment_jsons:
                try:
                    payload = _sanitized_comment_payload(path, allow_unverified=allow_unverified_comments)
                    video_id = str(payload["video_id"])
                    if not video_id or video_id in comment_payloads:
                        warnings.append(f"Skipped duplicate or missing comment source in {path}")
                        continue
                    comment_payloads[video_id] = payload
                except ValueError as exc:
                    warnings.append(str(exc))
            if expected_video_ids is not None:
                missing = [video_id for video_id in expected_video_ids if video_id not in comment_payloads]
                if missing:
                    warnings.append(f"Comment candidates unavailable for V3 source IDs: {missing}")
        except ValueError as exc:
            return {
                "published": 0,
                "pushed": False,
                "failed_stage": "validate_v3_prompt",
                "reason": str(exc),
            }
    if merged is not None and merged.is_file():
        target = target_root / merged.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(merged.read_bytes())
        copied.append(target)
    if not merged_is_v3:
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
    add_args = ("add", "--", *rel_paths)
    add = _git(*add_args, timeout=120)
    if add.returncode != 0:
        return _git_failure(len(copied), "stage_prompt_files", add_args, add)
    staged_diff_args = ("diff", "--cached", "--quiet", "--", *rel_paths)
    staged_diff = _git(*staged_diff_args, timeout=60)
    if staged_diff.returncode not in (0, 1):
        return _git_failure(len(copied), "inspect_staged_prompt_files", staged_diff_args, staged_diff)
    commit_created = staged_diff.returncode == 1
    if commit_created:
        commit_args = (
            "commit",
            "--only",
            "-m",
            f"prompts: {batch_label} {date_dir}（{len(copied)} 个文件）",
            "--",
            *rel_paths,
        )
        commit = _git(*commit_args, timeout=120)
        if commit.returncode != 0:
            after_commit_diff = _git(*staged_diff_args, timeout=60)
            commit_detail = f"{commit.stdout or ''}\n{commit.stderr or ''}".lower()
            if not (after_commit_diff.returncode == 0 or "nothing to commit" in commit_detail):
                return _git_failure(len(copied), "commit_prompt_files", commit_args, commit)

    branch = "song_serch_lyrics"
    push_args = ("push", "origin", branch)
    push_attempts: list[dict[str, object]] = []
    push: subprocess.CompletedProcess[str] | None = None
    for attempt in range(1, 4):
        push = _git(*push_args, timeout=300)
        push_attempts.append({
            "attempt": attempt,
            "returncode": push.returncode,
            "stdout": _safe_git_output(push.stdout or ""),
            "stderr": _safe_git_output(push.stderr or ""),
        })
        if push.returncode == 0:
            break
        if not _is_remote_advance_rejection(push) or attempt == 3:
            failure = _git_failure(
                len(copied),
                "push_prompt_files" if attempt == 1 else "push_prompt_files_after_remote_update",
                push_args,
                push,
            )
            failure["push_attempts"] = push_attempts
            return failure

        fetch_args = ("fetch", "origin", branch)
        fetch = _git(*fetch_args, timeout=300)
        if fetch.returncode != 0:
            failure = _git_failure(len(copied), "fetch_remote_branch", fetch_args, fetch)
            failure["push_attempts"] = push_attempts
            return failure

        rebase_args = ("rebase", "--autostash", f"origin/{branch}")
        rebase = _git(*rebase_args, timeout=300)
        if rebase.returncode != 0:
            failure = _git_failure(len(copied), "rebase_remote_branch", rebase_args, rebase)
            abort = _git("rebase", "--abort", timeout=60)
            failure["rebase_abort_returncode"] = abort.returncode
            failure["rebase_abort_stderr"] = _safe_git_output(abort.stderr or "")
            failure["push_attempts"] = push_attempts
            return failure

    raw_links = [
        "https://raw.githubusercontent.com/Marica7731/song_serch_lyrics/song_serch_lyrics/"
        + quote(path, safe="/")
        for path in rel_paths
    ]
    return {
        "published": len(copied),
        "pushed": True,
        "target": str(target_root),
        "raw_links": raw_links,
        "warnings": warnings,
        "commit_created": commit_created,
        "push_attempts": push_attempts,
    }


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
        help="可选的 youtube_comment_raw/<video_id>.info.json 候选证据，可重复；缺失或不可读时只记录警告",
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
