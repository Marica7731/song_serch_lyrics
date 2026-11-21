"""Reconcile downloaded V3 songlists with saved Timeline runs and archive verified copies."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.songfind.comment_precheck import TimelinePair, _group_all_timeline_pairs  # noqa: E402
from scripts.validate_final_songlists import (  # noqa: E402
    MAIN_LINE_RE,
    PENDING_MARKERS,
    RANGE_LINE_RE,
    START_LINE_RE,
    TEXT_BLOCK_RE,
    UNRESOLVED_MARKERS,
    _parse_block,
)

SOURCE = re.compile(r"^# \[(\d{4}-\d{2}-\d{2})\]\[([A-Za-z0-9_-]{11})\] VTuber\s*$", re.M)
V3_JSON = re.compile(r"^```json\s*\n(.*?)\n```", re.M | re.S)
RUN = re.compile(r"^(\d{8})T\d+_\d+_Timeline(\d+)_\d+$")
POST_START = re.compile(r"自动提交开始: session=([a-f0-9-]{36})")
POST_SEND = re.compile(r"B站投稿请求开始: .*videos_count=(\d+)")
POST_RESULT = re.compile(r"添加稿件请求完成: .*response=(\{.*\})$")
POST_CONFIRMED = re.compile(r"视频(BV[A-Za-z0-9]{10})提交成功")
POST_CLEANUP = re.compile(r"投稿成功自动关闭前已清理上传队列任务: session=([a-f0-9-]{36}) count=(\d+)")
BRANCH = "song_serch_lyrics"


@dataclass
class Download:
    path: Path
    body: bytes
    sections: dict[str, tuple[str, str]]
    items: dict[str, dict]


def load_download(path: Path) -> Download:
    body = path.read_bytes()
    text = body.decode("utf-8-sig").replace("\r\n", "\n")
    blocks = V3_JSON.findall(text)
    if len(blocks) != 1:
        raise ValueError("需要唯一的 V3 JSON")
    payload = json.loads(blocks[0])
    entries = payload["items"]
    items = {item["video_id"]: item for item in entries}
    headings = list(SOURCE.finditer(text))
    sections = {
        heading[2]: (heading[1], text[heading.end():headings[i + 1].start() if i + 1 < len(headings) else len(text)])
        for i, heading in enumerate(headings)
    }
    if not sections or len(sections) != len(headings) or len(items) != len(entries) or list(sections) != list(items):
        raise ValueError("正文与 V3 JSON 的来源集合或顺序不一致")
    return Download(path, body, sections, items)


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def validate(download: Download, run_dir: Path, sources: list[dict], number: int) -> tuple[int, int, int, int]:
    stem = f"Timeline {number}"
    groups = _group_all_timeline_pairs([TimelinePair(stem, run_dir / f"{stem}.edl", run_dir / f"{stem}.ale")])
    if set(download.sections) != {item["video_id"] for item in sources if item["import_expected_count"]}:
        raise ValueError("正文来源与运行清单不一致")
    song_count = 0
    raw_comments = 0
    exact_comments = conflicting_comments = 0
    for source in sources:
        video_id = source["video_id"]
        expected = source["import_expected_count"]
        if not expected:
            continue
        date, section = download.sections[video_id]
        if date != source["clip_date"]:
            raise ValueError(f"{video_id} 来源日期不一致")
        excluded = {item["event_number"] for item in source["short_slice_events"]}
        events = [event for event in groups[video_id] if event.index not in excluded]
        blocks = TEXT_BLOCK_RE.findall(section)
        if len(blocks) != 3:
            raise ValueError(f"{video_id} 需要主歌单和两份索引")
        rows = [
            _parse_block(block, pattern, download.path, video_id)
            for block, pattern in zip(blocks, (MAIN_LINE_RE, START_LINE_RE, RANGE_LINE_RE), strict=True)
        ]
        titles = download.items[video_id]["part_titles"]
        if not (len(events) == expected == len(titles) and all(len(row) == expected for row in rows)):
            raise ValueError(f"{video_id} 转录清单/三段歌单/V3 分 P 数不一致")
        comment = run_dir / "youtube_comment_raw" / f"{video_id}.info.json"
        audit_path = run_dir / "comment_audit" / f"{video_id}.raw_vs_parser.json"
        decisions = {}
        if comment.is_file():
            raw = comment.read_bytes()
            if isinstance(json.loads(raw.decode("utf-8-sig")).get("comments"), list):
                raw_comments += 1
                if audit_path.is_file():
                    audit = read_json(audit_path)
                    if audit.get("comment_raw_sha256") == hashlib.sha256(raw).hexdigest():
                        decisions = {row["event_number"]: row for row in audit.get("code_slice_decisions", [])}
        for index, (main, start, span, event, title) in enumerate(zip(*rows, events, titles, strict=True), 1):
            key = (main["title"], main["artist"])
            if any(marker in value for marker in UNRESOLVED_MARKERS + PENDING_MARKERS for value in key):
                raise ValueError(f"{video_id} 第 {index} 首未定稿")
            if title != main[0] or any(row["index"] != f"{index:02d}" for row in (main, start, span)):
                raise ValueError(f"{video_id} 第 {index} 首 V3 分 P 或序号不一致")
            if any((row["title"], row["artist"]) != key for row in (start, span)):
                raise ValueError(f"{video_id} 第 {index} 首三段歌单内容不一致")
            if (start["start"], span["start"], span["end"]) != (event.src_in, event.src_in, event.src_out):
                raise ValueError(f"{video_id} 第 {index} 首起止时间与 EDL 不一致")
            decision = decisions.get(event.index, {})
            if decision.get("song") and decision.get("artist") and decision.get("matched_comment"):
                if key == (decision["song"], decision["artist"]):
                    exact_comments += 1
                else:
                    conflicting_comments += 1
        song_count += expected
    return song_count, raw_comments, exact_comments, conflicting_comments


def archive(download: Download, run_dir: Path, number: int, counts: tuple[int, int, int, int],
            local_root: Path, archive_root: Path, evidence: str) -> list[Path]:
    songs, raw_comments, exact_comments, conflicting_comments = counts
    dates = sorted({date for date, _ in download.sections.values()})
    date_range = dates[0] if len(dates) == 1 else f"{dates[0]}至{dates[-1]}"
    folder = archive_root / date_range
    name = f"歌单_[{date_range}]_VTuber_第{number:02d}组合并.md"
    outputs = [local_root / name, folder / name]
    for output in outputs:
        if output.exists() and output.read_bytes() != download.body:
            raise ValueError(f"已有不同版本，保留原档 {output}")
    digest = hashlib.sha256(download.body).hexdigest()
    record = folder / f"歌单_[{date_range}]_归档记录.md"
    note = (
        f"## Timeline {number} · {run_dir.name}\n\n"
        f"- 归档副本：{name}\n- 原始下载：{download.path.name}\n"
        f"- SHA-256：`{digest}`；大小：{len(download.body)} 字节\n"
        f"- 核验：{len(download.sections)} 个来源、{songs} 首，主歌单、两份索引、V3 分 P、ALE/EDL 逐项一致。"
        f"评论原始 JSON 可读 {raw_comments}/{len(download.sections)} 个来源，按原始文件校验过的对齐审计逐项比较，"
        f"字面一致 {exact_comments} 项、存在写法或内容差异 {conflicting_comments} 项。\n"
        f"- 定稿依据：{evidence}\n"
    )
    original = record.read_text(encoding="utf-8-sig") if record.exists() else f"# {date_range} 歌单归档\n"
    if digest not in original and name in original:
        raise ValueError(f"归档记录已有不同版本 {record}")
    for output in outputs:
        output.parent.mkdir(parents=True, exist_ok=True)
        if not output.exists():
            with output.open("xb") as stream:
                stream.write(download.body)
        if output.read_bytes() != download.body:
            raise ValueError(f"副本读回不一致 {output}")
    if digest not in original:
        record.write_text(f"{original.rstrip()}\n\n{note}", encoding="utf-8", newline="\n")
    return [*outputs, record]


def post_receipts(log_dir: Path, since: str) -> dict[str, tuple[int, str]]:
    receipts = {}
    for path in sorted(log_dir.glob("biliup-*.log")):
        session = bvid = ""
        count = 0
        with path.open(encoding="utf-8", errors="replace") as lines:
            for line in lines:
                if line[:10].replace("-", "") < since:
                    continue
                if start := POST_START.search(line):
                    session, bvid = start[1], ""
                    count = 0
                elif session and (sent := POST_SEND.search(line)):
                    count = int(sent[1])
                    bvid = ""
                elif session and (result := POST_RESULT.search(line)):
                    bvid = ""
                    try:
                        body = json.loads(result[1])
                        if body.get("code") == 0:
                            bvid = str((body.get("data") or {}).get("bvid") or "")
                    except (ValueError, AttributeError):
                        continue
                elif session and count and bvid and (confirmed := POST_CONFIRMED.search(line)) and confirmed[1] == bvid:
                    receipts[session] = (count, bvid)
                    session = bvid = ""
                elif session and bvid and (cleanup := POST_CLEANUP.search(line)) and cleanup[1] == session:
                    receipts[session] = (count or int(cleanup[2]), bvid)
                    session = bvid = ""
    return receipts


def posted_evidence(run_dir: Path, sources: list[dict], receipts: dict[str, tuple[int, str]]) -> str:
    bvids = []
    for source in sources:
        expected = source["import_expected_count"]
        if not expected:
            continue
        video_id = source["video_id"]
        path = run_dir / "biliup_imports" / f"{video_id}.json"
        if not path.is_file():
            return ""
        imported = read_json(path)
        count, bvid = receipts.get(imported.get("session_id"), (0, ""))
        if imported.get("status") != "completed" or imported.get("queue_readback_count") != expected or count != expected:
            return ""
        bvids.append(f"{video_id} → {bvid}")
    return "Biliup 原会话全部投稿成功，分 P 数与原导入相符，" + "、".join(bvids) if bvids else ""


def publish(paths: set[Path]) -> None:
    def git(*args: str) -> bytes:
        return subprocess.run(
            ["git", "-c", "core.autocrlf=false", *args], cwd=ROOT,
            check=True, stdout=subprocess.PIPE, timeout=40,
        ).stdout

    def names(raw: bytes) -> set[str]:
        return {name for name in raw.decode("utf-8").split("\0") if name}

    if not paths:
        return
    if git("branch", "--show-current").decode().strip() != BRANCH or not re.search(
        rb"github\.com[:/]Marica7731/song_serch_lyrics(?:\.git)?$", git("remote", "get-url", "origin").strip(), re.I
    ):
        raise ValueError("归档发布仅使用项目的私库和既有分支")
    tracking = f"refs/remotes/origin/{BRANCH}"
    branch = f"refs/heads/{BRANCH}"
    git("fetch", "--no-tags", "origin", f"{branch}:{tracking}")
    git("merge-base", "--is-ancestor", tracking, "HEAD")
    allowed = {path.relative_to(ROOT).as_posix() for path in paths}
    ahead = names(git("log", "--format=", "--name-only", "-z", f"{tracking}..HEAD"))
    if ahead - allowed:
        raise ValueError("当前分支有其他待推送提交，保留本地归档")
    selected = sorted(allowed)
    if names(git("status", "--porcelain=v1", "-z", "--", *selected)):
        git("add", "--", *selected)
        git("diff", "--cached", "--check", "--", *selected)
        git("commit", "--only", "-m", "Archive verified Timeline songlists", "--", *selected)
    for path in paths:
        name = path.relative_to(ROOT).as_posix()
        if git("show", f"HEAD:{name}") != path.read_bytes():
            raise ValueError(f"待推送文件字节不一致：{name}")
    if git("rev-parse", "HEAD") != git("rev-parse", tracking):
        git("push", "origin", f"HEAD:{branch}")
        git("fetch", "--no-tags", "origin", f"{branch}:{tracking}")
    commit = git("rev-parse", tracking).decode().strip()
    for path in sorted(paths):
        name = path.relative_to(ROOT).as_posix()
        body = git("show", f"{commit}:{name}")
        if body != path.read_bytes():
            raise ValueError(f"GitHub 回读字节不一致：{name}")
        print("PUSHED_JSON " + json.dumps({
            "path": name, "commit": commit, "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest(),
        }, ensure_ascii=False))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--downloads", type=Path, default=Path(r"D:\Download"))
    parser.add_argument("--runs", type=Path, default=ROOT / "run_artifacts" / "timeline_sop_runs")
    parser.add_argument("--local-root", type=Path, default=Path(r"E:\clip"))
    parser.add_argument("--archive-root", type=Path, default=ROOT / "songlists")
    parser.add_argument("--biliup-logs", type=Path, default=Path(os.environ.get("APPDATA", ".")) / "biliup" / "logs")
    parser.add_argument("--since", default="20261105", help="合并批次的最早运行日 YYYYMMDD")
    parser.add_argument("--evidence", type=Path, help="可选定稿依据 JSON，以完整运行目录名为键，值为定稿依据")
    parser.add_argument("--publish", action="store_true", help="保存已定稿歌单，提交到私库并逐文件读回")
    args = parser.parse_args()
    evidence = read_json(args.evidence) if args.evidence else {}
    receipts = post_receipts(args.biliup_logs, args.since)
    downloads = defaultdict(dict)
    rejected = 0
    for path in sorted(args.downloads.glob("songlist*.md")):
        try:
            download = load_download(path)
        except (ValueError, KeyError, TypeError, OSError):
            rejected += 1
            continue
        downloads[frozenset(download.sections)][hashlib.sha256(download.body).hexdigest()] = download
    archived = 0
    to_publish = set()
    for run_dir in sorted(args.runs.iterdir()):
        match = RUN.fullmatch(run_dir.name)
        if not match or match[1] < args.since or not (plan_path := run_dir / "source_import_plan.json").is_file():
            continue
        number = int(match[2])
        try:
            sources = read_json(plan_path)["sources"]
            key = frozenset(source["video_id"] for source in sources if source["import_expected_count"])
            if not key:
                continue
            versions = []
            for download in downloads.get(key, {}).values():
                try:
                    versions.append((download, validate(download, run_dir, sources, number)))
                except (ValueError, KeyError, TypeError, OSError) as exc:
                    print(f"待处理 {run_dir.name} {download.path.name}：{exc}")
            if len(versions) != 1:
                print(f"待处理 {run_dir.name}：通过结构核验的下载版本 {len(versions)}")
                continue
            download, counts = versions[0]
            reason = evidence.get(run_dir.name) or posted_evidence(run_dir, sources, receipts)
            print(f"已核验 {run_dir.name} {len(key)} 来源 {counts[0]} 首 {download.path.name} 定稿={bool(reason)}")
            if args.publish and reason:
                paths = archive(download, run_dir, number, counts, args.local_root, args.archive_root, reason)
                print("ARCHIVED_JSON " + json.dumps([str(path) for path in paths], ensure_ascii=False))
                to_publish.update(paths[1:])
                archived += 1
        except (ValueError, KeyError, TypeError, OSError) as exc:
            print(f"待处理 {run_dir.name}：{exc}")
    if args.publish:
        publish(to_publish)
    print(f"ARCHIVE_SCAN_OK archived={archived} ignored_non_v3={rejected}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
