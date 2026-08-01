"""Combine final songlists using the established GPT merged-file format."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.songfind.comment_precheck import final_song_identity_error  # noqa: E402


FILE_RE = re.compile(r"^歌单_\[(?P<date>[^]]+)\]\[(?P<video_id>[^]]+)\]_VTuber\.md$")
SONG_LINE_RE = re.compile(
    r"^(?:(?:\d+:\d{2}:\d{2})(?: ~ \d+:\d{2}:\d{2})? )?"
    r"\d{2}\. (?P<title>.+) (?:-|/) (?P<artist>.+)$"
)
UNCONFIRMED_MARKER = "未确认"


def consolidate(root: Path, output: Path, date: str, group: str = "01") -> tuple[int, int, int]:
    files = sorted(path for path in root.glob("歌单_*_VTuber.md") if FILE_RE.match(path.name))
    if not files:
        raise ValueError(f"no per-video songlists under {root}")

    documents: list[str] = []
    unresolved: list[str] = []
    songs = 0
    for path in files:
        match = FILE_RE.match(path.name)
        assert match
        video_id = match.group("video_id")
        text = path.read_text(encoding="utf-8-sig").strip()
        if not text.startswith(f"文件名：{path.name}"):
            raise ValueError(f"{path}: missing exact 文件名 line")
        for line_number, line in enumerate(text.splitlines(), 1):
            match_line = SONG_LINE_RE.fullmatch(line.strip())
            if not match_line:
                continue
            title = match_line.group("title")
            artist = match_line.group("artist")
            if title == UNCONFIRMED_MARKER or artist == UNCONFIRMED_MARKER:
                if title == artist == UNCONFIRMED_MARKER:
                    continue
                raise ValueError(
                    f"{path.name}: invalid partial unconfirmed identity at line {line_number}"
                )
            naming_error = final_song_identity_error(
                title,
                artist,
            )
            if naming_error:
                raise ValueError(
                    f"{path.name}: invalid song identity at line {line_number}: "
                    f"{naming_error}"
                )
        try:
            main = text.split("命名用歌单：", 1)[1].split("```text", 1)[1].split("```", 1)[0]
        except IndexError as exc:
            raise ValueError(f"{path}: missing main songlist block") from exc
        songs += len(re.findall(r"^\d{2}\. ", main, re.MULTILINE))
        manual = text.split("### 需人工核对：未识别到的未确定歌曲", 1)
        if len(manual) == 2:
            for line in manual[1].splitlines():
                # Every bullet in this section is an unresolved row.  The reason
                # may be “评论候选缺少独立核验证据” and therefore not contain
                # the literal 未确认 marker; filtering by marker used to lose
                # those rows from the merged footer.
                if line.startswith("- ") and line[2:].strip() not in {"无", "无。"}:
                    unresolved.append(f"- {video_id}：{line[2:]}")
        documents.append(text)

    header = "\n".join(
        [
            f"文件名：{output.name}",
            "",
            "# 完整汇总歌单",
            "",
            f"本文件按 EDL source in/out 对齐，共收录 {len(files)} 个视频、{songs} 个切片。评论区或简介时间戳仅作为候选；最终曲名与原唱名义结合本地 ASR、原始 JSON、ALE/EDL 及可靠线上资料交叉核对。",
        ]
    )
    footer = "\n".join(["# 本组未确定歌曲汇总", "", *(unresolved or ["无"])])
    output.write_text(header + "\n\n" + "\n\n---\n\n".join(documents) + "\n\n" + footer + "\n", encoding="utf-8")
    return len(files), songs, len(unresolved)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--date", default="2026-07-27")
    parser.add_argument("--group", default="01")
    args = parser.parse_args()
    report = consolidate(args.root, args.output, args.date, args.group)
    print(f"CONSOLIDATE_OK files={report[0]} songs={report[1]} unresolved={report[2]} output={args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
