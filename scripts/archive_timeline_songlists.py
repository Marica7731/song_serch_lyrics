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
from dataclasses import dataclass, replace
from pathlib import Path, PureWindowsPath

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
POST_ARCHIVE = "归档投稿回执 v1: "
BRANCH = "song_serch_lyrics"


@dataclass
class Download:
    path: Path
    body: bytes
    sections: dict[str, tuple[str, str]]
    items: dict[str, dict]
    posted_archive_only: bool = False


@dataclass(frozen=True)
class PostReceipt:
    count: int
    bvid: str
    aid: int
    local: dict | None = None
    original_local: dict | None = None


def load_download(path: Path, body: bytes | None = None) -> Download:
    if body is None:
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


def user_excluded_events(run_dir: Path, source: dict) -> set[int]:
    """Map explicitly deleted rendered parts back to their original EDL events."""
    exclusion_path = run_dir / "user_clip_exclusions.json"
    if not exclusion_path.is_file():
        return set()
    excluded = set()
    for row in read_json(exclusion_path):
        if row.get("state") != "deleted" or row.get("reason") != "user_requested_delete":
            continue
        name = PureWindowsPath(row["file"]).name
        match = re.match(r"V1-(\d+)_", name)
        if not match or f"[{source['video_id']}]" not in name:
            continue
        receipt = read_json(run_dir / "biliup_imports" / f"{source['video_id']}.json")
        files = receipt.get("files", [])
        if row["file"] not in files or len(files) != source["import_expected_count"]:
            raise ValueError("用户排除项与原导入回执不一致")
        short = {item["event_number"] for item in source.get("short_slice_events", [])}
        events = [number for number in source["event_numbers"] if number not in short]
        ordinal = files.index(row["file"])
        if not 0 <= ordinal < len(events):
            raise ValueError("用户排除项超出原事件范围")
        excluded.add(events[ordinal])
    return excluded


def validate(download: Download, run_dir: Path, sources: list[dict], number: int,
             *, allow_unresolved: bool = False) -> tuple[int, int, int, int]:
    stem = f"Timeline {number}"
    groups = _group_all_timeline_pairs([TimelinePair(stem, run_dir / f"{stem}.edl", run_dir / f"{stem}.ale")])
    if set(download.sections) != {item["video_id"] for item in sources if item["import_expected_count"]}:
        raise ValueError("正文来源与运行清单不一致")
    song_count = 0
    raw_comments = 0
    exact_comments = conflicting_comments = 0
    for source in sources:
        video_id = source["video_id"]
        user_excluded = user_excluded_events(run_dir, source)
        expected = source["import_expected_count"] - len(user_excluded)
        if not expected:
            continue
        date, section = download.sections[video_id]
        if date != source["clip_date"]:
            raise ValueError(f"{video_id} 来源日期不一致")
        excluded = {item["event_number"] for item in source["short_slice_events"]} | user_excluded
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
            if not allow_unresolved and any(marker in value for marker in UNRESOLVED_MARKERS + PENDING_MARKERS for value in key):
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
    origin = "Biliup 正式投稿 + ALE/EDL" if download.posted_archive_only else download.path.name
    v3_check = "主歌单、两份索引、正式分 P、ALE/EDL" if download.posted_archive_only else "主歌单、两份索引、V3 分 P、ALE/EDL"
    note = (
        f"## Timeline {number} · {run_dir.name}\n\n"
        f"- 归档副本：{name}\n- 歌单来源：{origin}\n"
        f"- SHA-256：`{digest}`；大小：{len(download.body)} 字节\n"
        f"- 核验：{len(download.sections)} 个来源、{songs} 首，{v3_check} 逐项一致。"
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


def post_receipts(log_dir: Path, since: str) -> dict[str, PostReceipt]:
    receipts = {}
    local = {}
    latest_by_post = {}
    for path in sorted(log_dir.glob("biliup-*.log")):
        session = bvid = ""
        count = aid = 0
        with path.open(encoding="utf-8", errors="replace") as lines:
            for line in lines:
                if line[:10].replace("-", "") < since:
                    continue
                if POST_ARCHIVE in line:
                    try:
                        entry = json.loads(line.split(POST_ARCHIVE, 1)[1])
                        key = entry["sessionId"]
                        if (re.fullmatch(r"[a-f0-9-]{36}", key)
                                and re.fullmatch(r"BV[0-9A-Za-z]{10}", entry["bvid"])
                                and int(entry["aid"]) > 0 and isinstance(entry["parts"], list)):
                            post = PostReceipt(len(entry["parts"]), entry["bvid"], int(entry["aid"]), entry)
                            original = local.setdefault(key, post)
                            if (original.bvid, original.aid) != (post.bvid, post.aid):
                                local[key] = post
                            publication = (post.bvid, post.aid)
                            stamp = line.split(" INFO", 1)[0].rstrip()
                            if publication not in latest_by_post or stamp >= latest_by_post[publication][0]:
                                latest_by_post[publication] = stamp, post
                    except (ValueError, KeyError, TypeError):
                        pass
                    continue
                if start := POST_START.search(line):
                    session, bvid = start[1], ""
                    count = aid = 0
                elif session and (sent := POST_SEND.search(line)):
                    count = int(sent[1])
                    bvid = ""
                    aid = 0
                elif session and (result := POST_RESULT.search(line)):
                    bvid = ""
                    try:
                        body = json.loads(result[1])
                        if body.get("code") == 0:
                            payload = body.get("data") or {}
                            bvid = str(payload.get("bvid") or "")
                            aid = int(payload.get("aid") or 0)
                    except (ValueError, AttributeError, TypeError):
                        continue
                elif session and count and bvid and (confirmed := POST_CONFIRMED.search(line)) and confirmed[1] == bvid:
                    receipts[session] = PostReceipt(count, bvid, aid)
                    session = bvid = ""
                elif session and bvid and (cleanup := POST_CLEANUP.search(line)) and cleanup[1] == session:
                    receipts[session] = PostReceipt(count or int(cleanup[2]), bvid, aid)
                    session = bvid = ""
    for session, post in (receipts | local).items():
        latest = latest_by_post.get((post.bvid, post.aid))
        receipts[session] = replace(latest[1], original_local=post.local) if latest else post
    return receipts


def posted_imports(run_dir: Path, sources: list[dict], receipts: dict[str, PostReceipt]) -> dict[str, tuple[dict, PostReceipt]]:
    posts = {}
    for source in sources:
        expected = source["import_expected_count"]
        if not expected:
            continue
        video_id = source["video_id"]
        path = run_dir / "biliup_imports" / f"{video_id}.json"
        if not path.is_file():
            return {}
        imported = read_json(path)
        post = receipts.get(imported.get("session_id"))
        if (imported.get("status") != "completed" or imported.get("source_video_id") != video_id
                or imported.get("queue_readback_count") != expected or not post):
            return {}
        if post.count != expected:
            raise ValueError(f"{video_id} 最终投稿分 P 数为 {post.count}，需要核对改切后的 ALE/EDL 时间点")
        if post.local and (post.local["sourceVideoId"] != video_id or int(post.local["uid"]) != int(imported["uid"])):
            raise ValueError(f"{video_id} 本地投稿回执的来源或账号与原导入不一致")
        if post.local:
            expected_files = [PureWindowsPath(name).name.casefold() for name in imported["expected_file_names"]]
            actual_files = [part["originalFileName"].casefold() for part in post.local["parts"]]
            original = post.original_local
            unchanged_cids = False
            if original and original is not post.local:
                original_parts = original["parts"]
                original_cids = [part.get("cid") for part in original_parts]
                unchanged_cids = (
                    original["sourceVideoId"] == video_id and int(original["uid"]) == int(imported["uid"])
                    and [part["originalFileName"].casefold() for part in original_parts] == expected_files
                    and all(isinstance(cid, int) and cid > 0 for cid in original_cids)
                    and original_cids == [part.get("cid") for part in post.local["parts"]]
                )
            if len(set(expected_files)) != expected or (actual_files != expected_files and not unchanged_cids):
                raise ValueError(f"{video_id} 正式分 P 文件顺序与原导入不一致")
        posts[video_id] = imported, post
    return posts


def confirmed_part_title(title: str, index: int) -> str:
    match = MAIN_LINE_RE.fullmatch(title)
    if (not match or int(match["index"]) != index
            or any(marker in title for marker in UNRESOLVED_MARKERS + PENDING_MARKERS)):
        raise ValueError(f"第 {index} P 正式标题不符合歌单格式")
    return title


def posted_part_titles(run_dir: Path, video_id: str, post: PostReceipt) -> list[str]:
    parts = post.local["parts"]
    titles = [part["title"] for part in parts]
    if not re.fullmatch(r"BV[0-9A-Za-z]{10}", post.bvid):
        raise ValueError("本地投稿回执的 BV 号无效")
    correction_path = run_dir / f"biliup_part_numbering_{post.bvid}.json"
    if correction_path.is_file():
        correction = read_json(correction_path)
        new_titles = correction.get("newTitles")
        if (correction.get("status") != "verified" or correction.get("bvid") != post.bvid
                or correction.get("aid") != post.aid or correction.get("sourceVideoId") != video_id
                or correction.get("cids") != [part["cid"] for part in parts]
                or correction.get("oldTitles") != titles or correction.get("verifiedPartCount") != len(parts)
                or not isinstance(new_titles, list) or len(new_titles) != len(parts)):
            raise ValueError(f"{video_id} 本地分 P 编号更正无法和原投稿回执对齐")
        for old, new in zip(titles, new_titles, strict=True):
            old_title = MAIN_LINE_RE.fullmatch(old)
            new_title = MAIN_LINE_RE.fullmatch(new) if isinstance(new, str) else None
            if not old_title or not new_title or old[old_title.end('index'):] != new[new_title.end('index'):]:
                raise ValueError(f"{video_id} 本地编号更正改变了分 P 标题内容")
        titles = new_titles
    return [confirmed_part_title(title, index) for index, title in enumerate(titles, 1)]


def song_blocks(titles: list[str], times: list[tuple[str, str]]) -> list[str]:
    starts, ranges = [], []
    for index, (title, (start, end)) in enumerate(zip(titles, times, strict=True), 1):
        song = MAIN_LINE_RE.fullmatch(confirmed_part_title(title, index))
        label = f"{index:02d}. {song['title']} / {song['artist']}"
        starts.append(f"{start} {label}")
        ranges.append(f"{start} ~ {end} {label}")
    return ["\n".join(block) for block in (titles, starts, ranges)]


def replace_posted_titles(download: Download, titles_by_source: dict[str, list[str]]) -> Download:
    text = download.body.decode("utf-8-sig").replace("\r\n", "\n")
    items = json.loads(V3_JSON.search(text)[1])
    for item in items["items"]:
        source = item["video_id"]
        titles = titles_by_source.get(source)
        if not titles or titles == item["part_titles"]:
            continue
        _, section = download.sections[source]
        matches = list(TEXT_BLOCK_RE.finditer(section))
        spans = _parse_block(matches[2][1], RANGE_LINE_RE, download.path, source)
        blocks = iter(song_blocks(titles, [(span["start"], span["end"]) for span in spans]))
        replacement = TEXT_BLOCK_RE.sub(lambda _: f"```text\n{next(blocks)}\n```", section)
        text = text.replace(section, replacement, 1)
        item["part_titles"] = titles
    if all(download.items[item["video_id"]]["part_titles"] == item["part_titles"] for item in items["items"]):
        return download
    text = V3_JSON.sub(lambda _: "```json\n" + json.dumps(items, ensure_ascii=False, indent=2) + "\n```", text, count=1)
    return load_download(download.path, text.encode("utf-8"))


def archive_from_posts(run_dir: Path, number: int, sources: list[dict], posts: dict,
                       titles: dict[str, list[str]]) -> Download:
    stem = f"Timeline {number}"
    groups = _group_all_timeline_pairs([TimelinePair(stem, run_dir / f"{stem}.edl", run_dir / f"{stem}.ale")])
    sections, items, markdown = {}, {}, []
    for source in sources:
        video_id = source["video_id"]
        if video_id not in posts:
            continue
        _, post = posts[video_id]
        date = source["clip_date"]
        excluded = {item["event_number"] for item in source["short_slice_events"]}
        times = [(event.src_in, event.src_out) for event in groups[video_id] if event.index not in excluded]
        blocks = song_blocks(titles[video_id], times)
        section = f"\n正式稿件：{post.bvid}\n\n" + "\n\n".join(
            f"## {heading}\n\n```text\n{block}\n```"
            for heading, block in zip(("主歌单", "起始时间索引", "起止时间索引"), blocks, strict=True)
        ) + "\n\n"
        sections[video_id] = (date, section)
        items[video_id] = {"part_titles": titles[video_id]}
        markdown.append(f"# [{date}][{video_id}] VTuber\n{section}")
    body = ("".join(markdown).rstrip("\n") + "\n").encode("utf-8")
    return Download(run_dir, body, sections, items, posted_archive_only=True)


def publish(paths: set[Path]) -> None:
    def git(*args: str) -> bytes:
        return subprocess.run(
            ["git", "-c", "core.autocrlf=false", "-c", "core.whitespace=cr-at-eol", *args], cwd=ROOT,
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
    parser.add_argument("--local-corrections", type=Path, help="旧日志缺分 P 时使用的已核验本地更正记录")
    parser.add_argument("--publish", action="store_true", help="保存已定稿歌单，提交到私库并逐文件读回")
    args = parser.parse_args()
    evidence = read_json(args.evidence) if args.evidence else {}
    corrections = read_json(args.local_corrections) if args.local_corrections else {}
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
            local_correction_path = run_dir / "songlist_local_corrections.json"
            run_corrections = corrections.get(run_dir.name)
            if run_corrections is None:
                run_corrections = read_json(local_correction_path) if local_correction_path.is_file() else []
            posts = posted_imports(run_dir, sources, receipts)
            posted_titles = {
                source: posted_part_titles(run_dir, source, post)
                for source, (_, post) in posts.items() if post.local
            }
            versions = []
            for download in downloads.get(key, {}).values():
                try:
                    validate(download, run_dir, sources, number, allow_unresolved=True)
                    merged = dict(posted_titles)
                    for correction in run_corrections:
                        source, index = correction["video_id"], correction["part"]
                        if source in posted_titles:
                            continue
                        if (source not in posts or correction["bvid"] != posts[source][1].bvid
                                or not correction["evidence"]):
                            raise ValueError("旧稿更正无法与本地投稿证据对齐")
                        titles = merged.setdefault(source, download.items[source]["part_titles"].copy())
                        if (not isinstance(index, int) or not 1 <= index <= len(titles)
                                or not any(marker in titles[index - 1] for marker in UNRESOLVED_MARKERS + PENDING_MARKERS)):
                            raise ValueError("旧稿更正须指向下载版的未定稿分 P")
                        titles[index - 1] = confirmed_part_title(correction["title"], index)
                    download = replace_posted_titles(download, merged)
                    versions.append((download, validate(download, run_dir, sources, number)))
                except (ValueError, KeyError, TypeError, OSError) as exc:
                    print(f"待处理 {run_dir.name} {download.path.name}：{exc}")
            if not versions and set(posted_titles) == key:
                download = archive_from_posts(run_dir, number, sources, posts, posted_titles)
                versions.append((download, validate(download, run_dir, sources, number)))
            if len(versions) != 1:
                print(f"待处理 {run_dir.name}：通过结构核验的下载版本 {len(versions)}")
                continue
            download, counts = versions[0]
            bvids = "、".join(f"{source} → {post.bvid}" for source, (_, post) in posts.items())
            reason = evidence.get(run_dir.name) or (f"Biliup 本地投稿回执与原导入相符，{bvids}" if posts else "")
            if reason and posted_titles:
                reason += f"。正式分 P 来自本地投稿日志（{len(posted_titles)} 个来源）"
            if reason and run_corrections:
                reason += "。旧稿更正依据：" + "、".join(row["evidence"] for row in run_corrections)
            label = "本地投稿日志" if download.posted_archive_only else download.path.name
            print(f"已核验 {run_dir.name} {len(key)} 来源 {counts[0]} 首 {label} 定稿={bool(reason)}")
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
