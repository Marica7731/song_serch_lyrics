"""YouTube comment timestamp precheck for large web-GPT song prompts."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


VIDEO_ID_RE = re.compile(r"\[(?P<date>\d{4}-\d{2}-\d{2})\]\[(?P<id>[A-Za-z0-9_-]{6,})\]")
EDL_EVENT_RE = re.compile(
    r"^\s*(?P<num>\d{3,})\s+\S+\s+\S+\s+\S+\s+"
    r"(?P<src_in>\d{2}:\d{2}:\d{2}:\d{2})\s+"
    r"(?P<src_out>\d{2}:\d{2}:\d{2}:\d{2})\s+"
    r"(?P<rec_in>\d{2}:\d{2}:\d{2}:\d{2})\s+"
    r"(?P<rec_out>\d{2}:\d{2}:\d{2}:\d{2})"
)
TIMESTAMP_RE = re.compile(r"(?<!\d)(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?!\d)")
INDEX_RE = re.compile(r"^\s*(?:\d{1,3}[.)、\s]+)+")


@dataclass(frozen=True)
class TimelineEvent:
    index: int
    timeline: str
    video_id: str
    source_name: str
    rec_in: str
    rec_out: str
    src_in: str
    src_out: str


@dataclass(frozen=True)
class CommentSong:
    time: str
    title: str
    artist: str
    raw: str

    @property
    def has_artist(self) -> bool:
        return bool(self.artist and self.artist != "未記載")


@dataclass(frozen=True)
class VideoPrecheck:
    video_id: str
    date: str
    folder_name: str
    expected_count: int
    local_file_count: int
    comment_song_count: int
    missing_artist_count: int
    decision: str
    reasons: list[str]
    events: list[TimelineEvent]
    comment_songs: list[CommentSong]
    fetch_error: str = ""


@dataclass(frozen=True)
class TimelinePair:
    stem: str
    edl: Path
    ale: Path


def prepare_comment_timestamp_prompt(
    root_dir: str | Path,
    edl_path: str | Path | None = None,
    ale_path: str | Path | None = None,
    output_path: str | Path | None = None,
    video_ids: list[str] | None = None,
    limit_videos: int | None = None,
    fetch_comments: bool = True,
    max_time_drift_seconds: int = 120,
) -> dict[str, Any]:
    root = Path(root_dir).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"root_dir not found: {root}")
    timeline_pairs = _resolve_timeline_pairs(root, edl_path, ale_path)
    out = Path(output_path).resolve() if output_path else root / "网页版GPT评论预检大提示词.md"

    folders = _discover_video_folders(root)
    events = _group_all_timeline_pairs(timeline_pairs)
    selected_ids = _select_video_ids(folders, events, video_ids, limit_videos)
    checks: list[VideoPrecheck] = []
    for video_id in selected_ids:
        folder = folders.get(video_id)
        grouped_events = events.get(video_id, [])
        comment_songs: list[CommentSong] = []
        fetch_error = ""
        if fetch_comments:
            try:
                comment_songs = fetch_youtube_timestamp_songs(video_id)
            except Exception as exc:  # noqa: BLE001 - surface network/parser failure as data.
                fetch_error = f"{type(exc).__name__}: {exc}"
        checks.append(
            _build_video_precheck(
                video_id,
                folder,
                grouped_events,
                comment_songs,
                fetch_error,
                max_time_drift_seconds=max_time_drift_seconds,
            )
        )

    prompt = build_precheck_prompt(root, timeline_pairs, checks)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(prompt.rstrip() + "\n", encoding="utf-8")

    return {
        "root_dir": str(root),
        "timeline_pairs": [
            {"stem": pair.stem, "edl": str(pair.edl), "ale": str(pair.ale)}
            for pair in timeline_pairs
        ],
        "output": str(out),
        "video_count": len(checks),
        "comment_ok_count": sum(1 for item in checks if item.decision == "comment_ok"),
        "needs_asr_count": sum(1 for item in checks if item.decision == "needs_asr"),
        "items": [
            {
                "video_id": item.video_id,
                "date": item.date,
                "folder_name": item.folder_name,
                "expected_count": item.expected_count,
                "local_file_count": item.local_file_count,
                "comment_song_count": item.comment_song_count,
                "missing_artist_count": item.missing_artist_count,
                "decision": item.decision,
                "reasons": item.reasons,
                "fetch_error": item.fetch_error,
            }
            for item in checks
        ],
    }


def _resolve_timeline_pairs(root: Path, edl_path: str | Path | None, ale_path: str | Path | None) -> list[TimelinePair]:
    if edl_path or ale_path:
        if not edl_path or not ale_path:
            raise ValueError("--edl and --ale must be provided together")
        edl = Path(edl_path).resolve()
        ale = Path(ale_path).resolve()
        if not edl.is_file():
            raise FileNotFoundError(f"EDL not found: {edl}")
        if not ale.is_file():
            raise FileNotFoundError(f"ALE not found: {ale}")
        return [TimelinePair(stem=edl.stem, edl=edl, ale=ale)]

    edls = {path.stem: path.resolve() for path in root.glob("*.edl")}
    ales = {path.stem: path.resolve() for path in root.glob("*.ale")}
    stems = sorted(set(edls) & set(ales))
    if not stems:
        raise FileNotFoundError(f"No same-stem .edl/.ale pairs found under {root}")
    return [TimelinePair(stem=stem, edl=edls[stem], ale=ales[stem]) for stem in stems]


def _discover_video_folders(root: Path) -> dict[str, Path]:
    folders: dict[str, Path] = {}
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        match = VIDEO_ID_RE.search(child.name)
        if match:
            folders[match.group("id")] = child
    return folders


def parse_edl_events(path: Path) -> list[dict[str, str]]:
    events: list[dict[str, str]] = []
    for line in path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        match = EDL_EVENT_RE.match(line)
        if not match:
            continue
        events.append(
            {
                "index": str(int(match.group("num"))),
                "src_in": _format_timecode(match.group("src_in")),
                "src_out": _format_timecode(match.group("src_out")),
                "rec_in": _format_timecode(match.group("rec_in")),
                "rec_out": _format_timecode(match.group("rec_out")),
            }
        )
    if not events:
        raise ValueError(f"No EDL events found in {path}")
    return events


def parse_ale_sources(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8-sig", errors="ignore")
    lines = text.splitlines()
    header: list[str] | None = None
    sources: list[str] = []
    in_data = False
    for line in lines:
        if line.strip() == "Column":
            header = None
            continue
        if header is None and "\t" in line and "Name" in line.split("\t"):
            header = line.split("\t")
            continue
        if line.strip() == "Data":
            in_data = True
            continue
        if not in_data or not header or not line.strip():
            continue
        cells = line.split("\t")
        row = {name: cells[idx] if idx < len(cells) else "" for idx, name in enumerate(header)}
        sources.append(row.get("Name") or row.get("Display Name") or "")
    if not sources:
        raise ValueError(f"No ALE data rows found in {path}")
    return sources


def _group_all_timeline_pairs(pairs: list[TimelinePair]) -> dict[str, list[TimelineEvent]]:
    groups: dict[str, list[TimelineEvent]] = {}
    for pair in pairs:
        pair_groups = group_events_by_video(parse_edl_events(pair.edl), parse_ale_sources(pair.ale), pair.stem)
        for video_id, events in pair_groups.items():
            groups.setdefault(video_id, []).extend(events)
    return groups


def group_events_by_video(
    edl_events: list[dict[str, str]],
    ale_sources: list[str],
    timeline: str,
) -> dict[str, list[TimelineEvent]]:
    groups: dict[str, list[TimelineEvent]] = {}
    for pos, event in enumerate(edl_events):
        source = ale_sources[pos] if pos < len(ale_sources) else ""
        match = VIDEO_ID_RE.search(source)
        video_id = match.group("id") if match else "UNKNOWN"
        timeline_event = TimelineEvent(
            index=int(event["index"]),
            timeline=timeline,
            video_id=video_id,
            source_name=source,
            rec_in=event["rec_in"],
            rec_out=event["rec_out"],
            src_in=event["src_in"],
            src_out=event["src_out"],
        )
        groups.setdefault(video_id, []).append(timeline_event)
    return groups


def _select_video_ids(
    folders: dict[str, Path],
    events: dict[str, list[TimelineEvent]],
    video_ids: list[str] | None,
    limit_videos: int | None,
) -> list[str]:
    if video_ids:
        selected = [item for item in video_ids if item in folders or item in events]
    else:
        selected = [item for item in events if item != "UNKNOWN"]
        selected += [item for item in folders if item not in events]
    if limit_videos and limit_videos > 0:
        selected = selected[:limit_videos]
    return selected


def _build_video_precheck(
    video_id: str,
    folder: Path | None,
    events: list[TimelineEvent],
    comment_songs: list[CommentSong],
    fetch_error: str,
    max_time_drift_seconds: int,
) -> VideoPrecheck:
    expected_count = len(events)
    local_file_count = _count_video_files(folder) if folder else 0
    missing_artist_count = sum(1 for item in comment_songs if not item.has_artist)
    reasons: list[str] = []
    if fetch_error:
        reasons.append(f"评论区抓取失败：{fetch_error}")
    if folder is None:
        reasons.append("根目录未找到该视频 ID 对应的视频文件夹")
    if folder is not None and expected_count and local_file_count == 0:
        reasons.append("对应视频文件夹内未找到视频切片文件")
    if comment_songs and expected_count and len(comment_songs) < expected_count:
        reasons.append(f"评论区时间戳数量少 {expected_count - len(comment_songs)} 行；缺口 EDL 段直接进入 ASR")
    if comment_songs and expected_count and len(comment_songs) > expected_count:
        reasons.append(f"评论区时间戳数量多 {len(comment_songs) - expected_count} 行；多余时间戳作为补切/单曲 ASR 队列候选")
    if local_file_count and expected_count and local_file_count < expected_count:
        reasons.append(f"本地切片数量少 {expected_count - local_file_count} 个；需要补切或确认忽略")
    if local_file_count and expected_count and local_file_count > expected_count:
        reasons.append(f"本地切片数量多 {local_file_count - expected_count} 个；多余切片按大小规则处理")
    if not comment_songs:
        reasons.append("未抓到可用评论区时间戳歌单")
    if missing_artist_count:
        reasons.append(f"评论区有 {missing_artist_count} 行缺歌手")
    drift_reasons = _time_drift_reasons(events, comment_songs, max_time_drift_seconds)
    reasons.extend(drift_reasons)
    if expected_count == 0:
        reasons.append("ALE/EDL 未匹配到该视频切片")
    decision = "comment_ok" if not reasons and len(comment_songs) == expected_count else "needs_asr"
    date = ""
    folder_name = ""
    if folder:
        folder_name = folder.name
        match = VIDEO_ID_RE.search(folder.name)
        if match:
            date = match.group("date")
    return VideoPrecheck(
        video_id=video_id,
        date=date,
        folder_name=folder_name,
        expected_count=expected_count,
        local_file_count=local_file_count,
        comment_song_count=len(comment_songs),
        missing_artist_count=missing_artist_count,
        decision=decision,
        reasons=reasons,
        events=events,
        comment_songs=comment_songs,
        fetch_error=fetch_error,
    )


def _time_drift_reasons(
    events: list[TimelineEvent],
    comment_songs: list[CommentSong],
    max_time_drift_seconds: int,
) -> list[str]:
    if not events or not comment_songs or len(events) != len(comment_songs):
        return []
    drifted: list[str] = []
    for idx, (event, song) in enumerate(zip(events, comment_songs, strict=False), 1):
        drift = abs(_time_to_seconds(song.time) - _time_to_seconds(event.src_in))
        if drift > max_time_drift_seconds:
            drifted.append(f"{idx:02d} 段评论时间 {song.time} 与 EDL source {event.src_in} 相差 {drift}s")
    if not drifted:
        return []
    return [f"评论区时间戳与 EDL source 时间偏差过大：{'；'.join(drifted)}"]


def _count_video_files(folder: Path | None) -> int:
    if not folder:
        return 0
    exts = {".mp4", ".mkv", ".mov", ".webm", ".m4v"}
    return sum(1 for item in folder.iterdir() if item.is_file() and item.suffix.lower() in exts)


def fetch_youtube_timestamp_songs(video_id: str) -> list[CommentSong]:
    html = _http_get(f"https://www.youtube.com/watch?v={video_id}&hl=ja&persist_hl=1")
    api_key = _extract_re(html, r'"INNERTUBE_API_KEY":"([^"]+)"')
    client_version = _extract_re(html, r'"INNERTUBE_CLIENT_VERSION":"([^"]+)"') or "2.20260601.00.00"
    initial_data = _extract_json_after(html, "ytInitialData")
    continuation = _find_comments_continuation(initial_data)
    comments: list[str] = []
    if continuation:
        payload = {
            "context": {
                "client": {
                    "clientName": "WEB",
                    "clientVersion": client_version,
                    "hl": "ja",
                    "gl": "JP",
                }
            },
            "continuation": continuation,
        }
        response = _http_post_json(f"https://www.youtube.com/youtubei/v1/next?prettyPrint=false&key={api_key}", payload)
        comments.extend(_extract_comment_texts(response))
    comments.extend(_extract_description_candidates(initial_data))
    return _dedupe_comment_songs(_parse_timestamp_songs(comments))


def _http_get(url: str) -> str:
    req = urllib.request.Request(url, headers=_headers())
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _http_post_json(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={**_headers(), "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _headers() -> dict[str, str]:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
        ),
        "Accept-Language": "ja,en-US;q=0.8,en;q=0.6",
    }


def _extract_re(text: str, pattern: str) -> str:
    match = re.search(pattern, text)
    return match.group(1) if match else ""


def _extract_json_after(text: str, marker: str) -> Any:
    idx = text.find(marker)
    if idx < 0:
        raise ValueError(f"{marker} not found")
    start = text.find("{", idx)
    if start < 0:
        raise ValueError(f"{marker} object start not found")
    depth = 0
    in_string = False
    escape = False
    for pos in range(start, len(text)):
        ch = text[pos]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(text[start : pos + 1])
    raise ValueError(f"{marker} object end not found")


def _find_comments_continuation(data: Any) -> str:
    for item in _walk_dicts(data):
        endpoint = item.get("continuationEndpoint")
        if not isinstance(endpoint, dict):
            continue
        token = endpoint.get("continuationCommand", {}).get("token")
        if token and _looks_like_comments_continuation(item):
            return token
    for item in _walk_dicts(data):
        token = item.get("continuationCommand", {}).get("token")
        if token:
            return token
    return ""


def _looks_like_comments_continuation(item: dict[str, Any]) -> bool:
    text = json.dumps(item, ensure_ascii=False)
    return "comment" in text.lower() or "コメント" in text


def _walk_dicts(value: Any):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_dicts(child)


def _extract_comment_texts(data: dict[str, Any]) -> list[str]:
    comments: list[str] = []
    for item in _walk_dicts(data):
        payload = item.get("commentEntityPayload")
        if not isinstance(payload, dict):
            continue
        content = payload.get("properties", {}).get("content", {}).get("content")
        if isinstance(content, str):
            comments.append(content)
    return comments


def _extract_description_candidates(data: Any) -> list[str]:
    texts: list[str] = []
    for item in _walk_dicts(data):
        simple_text = item.get("simpleText")
        if isinstance(simple_text, str) and TIMESTAMP_RE.search(simple_text):
            texts.append(simple_text)
        runs = item.get("runs")
        if isinstance(runs, list):
            joined = "".join(run.get("text", "") for run in runs if isinstance(run, dict))
            if TIMESTAMP_RE.search(joined):
                texts.append(joined)
    return texts


def _parse_timestamp_songs(comments: list[str]) -> list[CommentSong]:
    songs: list[CommentSong] = []
    for comment in comments:
        for raw_line in comment.splitlines():
            line = raw_line.strip()
            match = TIMESTAMP_RE.search(line)
            if not match:
                continue
            tail = line[match.end() :].strip(" \t-–—:：.、")
            tail = INDEX_RE.sub("", tail).strip()
            if not tail:
                continue
            title, artist = _split_title_artist(tail)
            songs.append(CommentSong(time=_normalize_comment_time(match.group(0)), title=title, artist=artist, raw=line))
    return songs


def _split_title_artist(text: str) -> tuple[str, str]:
    for sep in (" / ", "／", " - ", " – ", " — ", "／"):
        if sep in text:
            left, right = text.split(sep, 1)
            return left.strip(), right.strip()
    if "/" in text:
        left, right = text.split("/", 1)
        return left.strip(), right.strip()
    return text.strip(), "未記載"


def _dedupe_comment_songs(songs: list[CommentSong]) -> list[CommentSong]:
    deduped: list[CommentSong] = []
    seen: set[tuple[str, str, str]] = set()
    for song in songs:
        key = (song.time, song.title, song.artist)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(song)
    return deduped


def build_precheck_prompt(root: Path, timeline_pairs: list[TimelinePair], checks: list[VideoPrecheck]) -> str:
    lines: list[str] = [
        "# 网页版 GPT 评论区预检大搜歌提示词",
        "",
        "## 任务",
        "",
        "请根据下面的 YouTube 评论区/简介时间戳候选与 Timeline 对齐结果，输出最终歌单 Markdown。评论区只作为候选，不能直接照抄；歌名、歌手、来源必须通过官方/可信页面二次核对和规范化。",
        "",
        "## 固定输出格式",
        "",
        "1. 每个视频单独输出一份最终歌单，文件名格式 `歌单_[YYYY-MM-DD][VIDEO_ID]_VTuber.md`。",
        "2. 主歌单只写 `NN. 歌名 - 歌手`，不要写来源。",
        "3. 开始时间版索引写 `开始时间 NN. 歌名 / 歌手`，有来源时追加一个 tab 和 `「来源」`。",
        "4. 起止时间版索引写 `开始时间 ~ 结束时间 NN. 歌名 / 歌手`，来源写法同上。",
        "5. 时间戳以 EDL 的 record in/out 为准，也就是 EDL 每条事件后两个时间码；不要使用前两个 source in/out。",
        "6. 判定为 `comment_ok` 的视频，评论区数量已等于 EDL 切片数且每行有歌手，不需要 ASR；但仍必须搜索核对歌名、歌手和作品/版本来源，修正评论区错字、错人、翻唱者误写原唱等问题。",
        "7. 判定为 `needs_asr` 的视频，评论区不足以直接定稿；需要 ASR 或人工补充后再输出，不能硬凑。",
        "8. 术力口按 `P主 feat. 音源` 写法；不要把翻唱者、直播主、频道名写成原唱。",
        "9. 可参考官方 MV、发行页、音乐平台、歌词站、作品官网或可信数据库做核对；主歌单和时间戳索引不要写链接、证据编号、网页名或评论作者。若修正了评论区候选，只在该视频末尾用简短备注说明修正点。",
        "",
        "## 输入文件",
        "",
        f"- 根目录：{root}",
        f"- Timeline 对数：{len(timeline_pairs)}",
    ]
    for pair in timeline_pairs:
        lines.append(f"- {pair.stem}: EDL={pair.edl} / ALE={pair.ale}")
    lines.extend([
        "",
        "## 预检汇总",
        "",
        "| 视频ID | 日期 | Timeline | EDL数 | 本地文件数 | 评论候选数 | 缺歌手 | 判定 | 原因 |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | --- | --- |",
    ])
    for item in checks:
        reasons = "；".join(item.reasons) if item.reasons else "评论区数量和歌手字段完整"
        timelines = ", ".join(sorted({event.timeline for event in item.events})) or "-"
        lines.append(
            f"| {item.video_id} | {item.date or '-'} | {timelines} | {item.expected_count} | {item.local_file_count} | "
            f"{item.comment_song_count} | {item.missing_artist_count} | {item.decision} | {reasons} |"
        )
    for item in checks:
        lines.extend(_format_video_section(item))
    return "\n".join(lines)


def _format_video_section(item: VideoPrecheck) -> list[str]:
    title = item.folder_name or item.video_id
    lines = [
        "",
        f"## {title}",
        "",
        f"- 视频ID：{item.video_id}",
        f"- 判定：{item.decision}",
        f"- 原因：{'；'.join(item.reasons) if item.reasons else '评论区数量和歌手字段完整'}",
        "",
        "### EDL record in/out 对齐",
        "",
        "```text",
    ]
    for idx, event in enumerate(item.events, 1):
        lines.append(f"{idx:02d}. [{event.timeline} #{event.index:03d}] {event.rec_in} ~ {event.rec_out}")
    lines.extend(["```", "", "### 评论区/简介时间戳候选", "", "```text"])
    if item.comment_songs:
        for idx, song in enumerate(item.comment_songs, 1):
            artist = song.artist if song.artist else "未記載"
            suffix = " [多余候选，补切后进入单曲 ASR 队列]" if idx > item.expected_count else ""
            lines.append(f"{idx:02d}. {song.time} {song.title} / {artist}{suffix}")
    else:
        lines.append("未抓到可用评论区时间戳候选。")
    lines.extend(["```"])
    queue_lines = _format_asr_queue_suggestions(item)
    if queue_lines:
        lines.extend(["", "### ASR 队列建议", "", "```text", *queue_lines, "```"])
    return lines


def _format_asr_queue_suggestions(item: VideoPrecheck) -> list[str]:
    if item.decision != "needs_asr":
        return []
    suggestions: list[str] = []
    if not item.comment_songs:
        for idx, event in enumerate(item.events, 1):
            suggestions.append(f"{idx:02d}. 缺评论候选：[{event.timeline} #{event.index:03d}] {event.rec_in} ~ {event.rec_out}")
        return suggestions
    if len(item.comment_songs) < len(item.events):
        for idx, event in enumerate(item.events[len(item.comment_songs) :], len(item.comment_songs) + 1):
            suggestions.append(f"{idx:02d}. 评论缺口：[{event.timeline} #{event.index:03d}] {event.rec_in} ~ {event.rec_out}")
    if len(item.comment_songs) > len(item.events):
        for idx, song in enumerate(item.comment_songs[len(item.events) :], len(item.events) + 1):
            suggestions.append(f"{idx:02d}. 评论多出：{song.time} {song.title} / {song.artist}；补切后加入单曲 ASR 队列")
    for idx, song in enumerate(item.comment_songs, 1):
        if not song.has_artist:
            suggestions.append(f"{idx:02d}. 缺歌手：{song.time} {song.title}；需要 ASR/网页核对补足歌手")
    return suggestions


def _format_timecode(value: str) -> str:
    hour, minute, second, _frame = value.split(":")
    return f"{int(hour)}:{minute}:{second}"


def _normalize_comment_time(value: str) -> str:
    parts = value.split(":")
    if len(parts) == 2:
        return f"0:{int(parts[0]):02d}:{parts[1]}"
    return f"{int(parts[0])}:{parts[1]}:{parts[2]}"


def _time_to_seconds(value: str) -> int:
    parts = [int(part) for part in value.split(":")]
    if len(parts) != 3:
        return 0
    return parts[0] * 3600 + parts[1] * 60 + parts[2]
